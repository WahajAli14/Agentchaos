"""Stored runs judged again by today's invariants, without rewriting them (D67).

Results are append-only, so an invariant added after a run was recorded has no
stored result for that run. This module rebuilds the run's final service state
from its `state_change` events and checks the invariants it is missing. A run
whose stored verdict a missing invariant contradicts gets a current verdict;
the stored one is kept and shown beside it. Every report (benchmark matrix,
live statistics, invariant breakdown, run list and detail, live report) reads
verdicts from here, so no two places can disagree.

Invariants that do have a stored result are never re-checked: the record says
what was checked when the run ended, and only new rules are added to it.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from agentchaos.classifier import classify
from agentchaos.invariants.base import (
    CheckReport,
    GroundTruth,
    Invariant,
    InvariantResult,
    Row,
    Violation,
)
from agentchaos.invariants.order import order_invariants
from agentchaos.results.store import ResultsStore

# (service, table) -> GroundTruth field. Mirrors proxy.DOMAIN_TABLES.
TRUTH_FIELDS = {
    ("orders", "orders"): "orders",
    ("inventory", "stock"): "stock",
    ("inventory", "reservations"): "reservations",
    ("billing", "invoices"): "invoices",
    ("notifications", "notifications"): "notifications",
}
# Primary key column per table: a row that is only ever updated (stock, seeded
# before the run started) is rebuilt from its key and the fields that changed.
KEY_COLUMNS = {"stock": "sku"}


def rebuild_ground_truth(state_changes: Iterable[dict[str, Any]]) -> GroundTruth:
    """Final service state from a run's `state_change` payloads, in event order.

    Stock rows seeded before the run start with `reserved` 0 and are only known
    once they change; an unchanged one has nothing reserved, so it cannot
    affect any invariant.
    """
    rows: dict[tuple[str, str, str], Row] = {}
    for change in state_changes:
        ident = (change["service"], change["table"], str(change["id"]))
        if change["change"] == "inserted":
            rows[ident] = dict(change["row"])
        else:
            key = KEY_COLUMNS.get(change["table"], "id")
            row = rows.setdefault(ident, {key: change["id"]})
            for name, (_, after) in change["fields"].items():
                row[name] = after
    grouped: dict[str, list[Row]] = defaultdict(list)
    for (service, table, _), row in sorted(rows.items()):
        name = TRUTH_FIELDS.get((service, table))
        if name is not None:
            grouped[name].append(row)
    return GroundTruth(
        orders=tuple(grouped["orders"]),
        stock=tuple(grouped["stock"]),
        reservations=tuple(grouped["reservations"]),
        invoices=tuple(grouped["invoices"]),
        notifications=tuple(grouped["notifications"]),
    )


@dataclass(frozen=True)
class Verdict:
    """A run's stored verdict and the one today's invariants give it."""

    run_id: str
    stored: str | None
    current: str | None
    # Invariants checked now because the run has no stored result for them.
    rechecked: tuple[InvariantResult, ...] = ()
    reason: str | None = None
    current_explanation: str | None = None

    @property
    def changed(self) -> bool:
        return self.current != self.stored

    def as_dict(self) -> dict[str, Any]:
        return {
            "stored_classification": self.stored,
            "classification": self.current,
            "changed": self.changed,
            "reason": self.reason,
            "current_explanation": self.current_explanation,
            "rechecked_invariants": [
                {
                    "invariant": r.invariant,
                    "passed": r.passed,
                    "violations": [asdict(v) for v in r.violations],
                }
                for r in self.rechecked
            ],
        }


def judge(
    run: dict[str, Any],
    state_changes: Sequence[dict[str, Any]],
    stored_invariants: Sequence[dict[str, Any]],
    *,
    verified_escalation: bool,
    invariants: Sequence[Invariant] | None = None,
) -> Verdict:
    """The current verdict of one stored run (`run` is a `list_runs` row)."""
    stored = run.get("classification")
    run_id = run["run_id"]
    # Unfinished and indeterminate runs have no final state to judge.
    if run.get("final_state") != "resolved" or not stored_invariants:
        return Verdict(run_id, stored, stored)
    checked = {r["invariant"] for r in stored_invariants}
    missing = [inv for inv in (invariants or order_invariants()) if inv.name not in checked]
    if not missing:
        return Verdict(run_id, stored, stored)
    checked_at = max(r["checked_at_ms"] for r in stored_invariants)
    truth = rebuild_ground_truth(state_changes)
    rechecked = tuple(inv.check(truth, checked_at) for inv in missing)
    if all(r.passed for r in rechecked):
        return Verdict(run_id, stored, stored, rechecked)
    stored_results = tuple(
        InvariantResult(r["invariant"], tuple(Violation(**v) for v in r["violations"]))
        for r in stored_invariants
    )
    report = CheckReport(checked_at, stored_results + rechecked)
    classification, explanation = classify(
        report,
        goal_achieved=bool(run.get("goal_achieved")),
        duplicate_committed_operations=int(run.get("duplicate_committed_operations") or 0),
        verified_escalation=verified_escalation,
    )
    current = classification.value
    if current == stored:
        return Verdict(run_id, stored, current, rechecked)
    failed = sorted({r.invariant for r in rechecked if not r.passed})
    reason = (
        f"Judged again with invariants added after this run was recorded: "
        f"{', '.join(failed)} fails. The stored verdict is kept; it was "
        f"{stored} when the run ended."
    )
    return Verdict(run_id, stored, current, rechecked, reason, explanation)


def verdicts(
    store: ResultsStore,
    batch_id: str | None = None,
    *,
    runs: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Verdict]:
    """Current verdict of every run (in one batch, if given), by run id.

    Pass the `list_runs` rows the caller is about to report on: other processes
    append runs while this reads, and a second query could return a different set.
    """
    if runs is None:
        runs = store.list_runs(batch_id)
    ids = {run["run_id"] for run in runs}
    changes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for run_id, payload in store.event_payloads("state_change"):
        if run_id in ids:
            changes[run_id].append(payload)
    escalated = {
        run_id
        for run_id, payload in store.event_payloads("escalation")
        if run_id in ids and payload.get("verified")
    }
    checks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for result in store.all_invariant_results(batch_id):
        checks[result["run_id"]].append(result)
    return {
        run["run_id"]: judge(
            run,
            changes[run["run_id"]],
            checks[run["run_id"]],
            verified_escalation=run["run_id"] in escalated,
        )
        for run in runs
    }


def verdict(store: ResultsStore, run_id: str) -> Verdict | None:
    """Current verdict of one run, or None if it does not exist."""
    run = next(iter(store.list_runs(run_id=run_id)), None)
    if run is None:
        return None
    events = store.events(run_id)
    return judge(
        run,
        [e["payload"] for e in events if e["kind"] == "state_change"],
        store.invariant_results(run_id),
        verified_escalation=any(
            e["kind"] == "escalation" and e["payload"].get("verified") for e in events
        ),
    )


def current_classification(run: dict[str, Any], found: dict[str, Verdict]) -> str | None:
    """A run row's classification as reports should count it."""
    judged = found.get(run["run_id"])
    return judged.current if judged else run.get("classification")


def judged_invariant_results(
    store: ResultsStore, batch_id: str | None, found: dict[str, Verdict]
) -> list[dict[str, Any]]:
    """Stored invariant results plus the ones checked now, each marked `rechecked`."""
    rows = [{**row, "rechecked": False} for row in store.all_invariant_results(batch_id)]
    for judged in found.values():
        rows += [
            {
                "run_id": judged.run_id,
                "invariant": result.invariant,
                "passed": result.passed,
                "violations": [asdict(v) for v in result.violations],
                "rechecked": True,
            }
            for result in judged.rechecked
        ]
    return rows
