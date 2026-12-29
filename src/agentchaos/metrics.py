"""Benchmark metrics. Every number is computed from rows in the results database."""

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from agentchaos.llm import is_model_output_error
from agentchaos.results.states import Classification
from agentchaos.results.store import ResultsStore
from agentchaos.results.verdicts import (
    current_classification,
    judged_invariant_results,
    verdicts,
)

INDETERMINATE = "indeterminate"
# Counter key for runs whose fault never fired (D68); not an outcome.
FAULT_NOT_FIRED = "fault_not_fired"
OUTCOME_COLUMNS = (*[c.value for c in Classification], INDETERMINATE)


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile, q in (0, 100]."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def variance(values: Sequence[float]) -> float | None:
    """Population variance across the runs in a cell."""
    avg = mean(values)
    if avg is None:
        return None
    return sum((v - avg) ** 2 for v in values) / len(values)


def controls_label(controls: Sequence[str]) -> str:
    return "+".join(sorted(controls)) if controls else "none"


@dataclass
class Cell:
    fault_type: str
    controls: str
    # Finished runs only: the denominator for every count and rate below.
    runs: int = 0
    # Created but never finished (the process died mid-run). Shown, never counted.
    unfinished: int = 0
    # Of `runs`: the fault found no accepted call, so the run never faced it (D68).
    # Still counted (an agent or control outcome), and shown so it is not read as
    # a recovery from the fault.
    fault_not_fired: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)
    violations: Counter[str] = field(default_factory=Counter)
    duplicate_requests: int = 0
    duplicate_committed_operations: int = 0
    tool_calls: int = 0
    latencies: list[float] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)
    violations_per_run: list[int] = field(default_factory=list)

    @property
    def verified(self) -> int:
        return self.outcomes[Classification.VERIFIED_RECOVERY.value]

    @property
    def verified_pct(self) -> float | None:
        return 100 * self.verified / self.runs if self.runs else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "fault_type": self.fault_type,
            "controls": self.controls,
            "runs": self.runs,
            "unfinished": self.unfinished,
            "fault_not_fired": self.fault_not_fired,
            "outcomes": {name: self.outcomes[name] for name in OUTCOME_COLUMNS},
            "verified_pct": self.verified_pct,
            "violations_by_type": dict(sorted(self.violations.items())),
            "invariant_violations": sum(self.violations.values()),
            "duplicate_requests": self.duplicate_requests,
            "duplicate_committed_operations": self.duplicate_committed_operations,
            "tool_calls": self.tool_calls,
            "violations_per_run_mean": mean(self.violations_per_run),
            "violations_per_run_variance": variance(self.violations_per_run),
            "latency_p50_ms": percentile(self.latencies, 50),
            "latency_p95_ms": percentile(self.latencies, 95),
            "run_ids": self.run_ids,
        }


def benchmark_matrix(store: ResultsStore, batch_id: str) -> list[Cell]:
    """One cell per (fault type, controls) for a batch, in first-seen order."""
    cells: dict[tuple[str, str], Cell] = {}
    by_run: dict[str, Cell] = {}
    # Counted by today's invariants; stored verdicts are kept beside them (D67).
    rows = store.list_runs(batch_id)
    found = verdicts(store, batch_id, runs=rows)
    unfired = store.run_ids_with_event("fault_not_fired")
    for run in rows:
        key = (run["fault_type"] or "no_fault", controls_label(run["controls"]))
        cell = cells.setdefault(key, Cell(*key))
        cell.run_ids.append(run["run_id"])
        if run["final_state"] is None:
            cell.unfinished += 1
            continue
        by_run[run["run_id"]] = cell
        if run["run_id"] in unfired:
            cell.fault_not_fired += 1
        cell.runs += 1
        cell.outcomes[current_classification(run, found) or INDETERMINATE] += 1
        cell.duplicate_requests += run["duplicate_requests"]
        cell.duplicate_committed_operations += run["duplicate_committed_operations"]
        cell.tool_calls += run["tool_calls"]
        if run["latency_ms"] is not None:
            cell.latencies.append(run["latency_ms"])
    per_run: Counter[str] = Counter()
    for result in judged_invariant_results(store, batch_id, found):
        if not result["passed"] and result["run_id"] in by_run:
            by_run[result["run_id"]].violations[result["invariant"]] += len(result["violations"])
            per_run[result["run_id"]] += len(result["violations"])
    for run_id, cell in by_run.items():
        cell.violations_per_run.append(per_run[run_id])
    return list(cells.values())


def controls_delta(cells: Sequence[Cell], fault_type: str, on: str) -> dict[str, Any] | None:
    """Change from controls `none` to `on` for one fault type."""
    lookup = {(c.fault_type, c.controls): c for c in cells}
    off_cell, on_cell = lookup.get((fault_type, "none")), lookup.get((fault_type, on))
    if off_cell is None or on_cell is None:
        return None

    def diff(name: str) -> int:
        return int(on_cell.as_dict()[name]) - int(off_cell.as_dict()[name])

    return {
        "fault_type": fault_type,
        "off": "none",
        "on": on,
        "verified": on_cell.verified - off_cell.verified,
        "undetected_violation": on_cell.outcomes[Classification.UNDETECTED_VIOLATION.value]
        - off_cell.outcomes[Classification.UNDETECTED_VIOLATION.value],
        "invariant_violations": diff("invariant_violations"),
        "duplicate_committed_operations": diff("duplicate_committed_operations"),
    }


def format_matrix(cells: Sequence[Cell]) -> str:
    """Plain-text table of the matrix (counts, not rates, plus % verified)."""
    header = (
        f"{'fault':<22}{'controls':<46}{'n':>4}{'verified':>9}{'partial':>8}{'manual':>7}"
        f"{'undetect':>9}{'indet':>6}{'viol':>6}{'dupReq':>7}{'dupCommit':>10}{'p50ms':>7}"
    )
    lines = [header, "-" * len(header)]
    for cell in cells:
        d = cell.as_dict()
        o = d["outcomes"]
        lines.append(
            f"{cell.fault_type:<22}{cell.controls:<46}{cell.runs:>4}"
            f"{o['verified_recovery']:>9}{o['partial_recovery']:>8}"
            f"{o['manual_intervention_required']:>7}{o['undetected_violation']:>9}"
            f"{o['indeterminate']:>6}{d['invariant_violations']:>6}"
            f"{d['duplicate_requests']:>7}{d['duplicate_committed_operations']:>10}"
            f"{d['latency_p50_ms'] or 0:>7.0f}"
        )
    return "\n".join(lines)


PROVIDER_ABORTED, AGENT_CRASHED = "provider_aborted", "agent_crashed"


def model_output_error_runs(store: ResultsStore) -> set[str]:
    """Runs ended by the provider rejecting the model's own output (malformed tool
    call). That is the model failing, so they count as agent results. Older runs
    recorded it as llm_error; the stored error text tells them apart."""
    failed = store.run_ids_with_event("model_output_error")
    for run_id, payload in store.event_payloads("llm_error"):
        if is_model_output_error(str(payload.get("error", ""))):
            failed.add(run_id)
    return failed


def live_exclusions(
    store: ResultsStore, run_id: str | None = None, runs: list[dict[str, Any]] | None = None
) -> dict[str, str]:
    """Live runs kept out of per-model statistics, and why. One rule for every report.

    `provider_aborted`: the LLM provider cut the run short (e.g. HTTP 429); it
    says nothing about the agent (D46). `agent_crashed`: the harness crashed
    (D61). Model-output errors are not excluded. Deterministic and replay runs
    are never excluded. With `run_id`, only that run is looked at; with `runs`,
    only those already-loaded rows.
    """
    if run_id is not None:
        run = store.get_run(run_id)
        if run is None or run["mode"] != "live":
            return {}
        events = store.events(run_id)
        if any(
            e["kind"] == "llm_error"
            and not is_model_output_error(str(e["payload"].get("error", "")))
            for e in events
        ):
            return {run_id: PROVIDER_ABORTED}
        if any(e["kind"] == "agent_crashed" for e in events):
            return {run_id: AGENT_CRASHED}
        return {}
    rows = runs if runs is not None else store.list_runs()
    live = {run["run_id"] for run in rows if run["mode"] == "live"}
    out: dict[str, str] = {}
    if not live:
        return out
    for rid, payload in store.event_payloads("llm_error"):
        if rid in live and not is_model_output_error(str(payload.get("error", ""))):
            out[rid] = PROVIDER_ABORTED
    for rid in store.run_ids_with_event("agent_crashed"):
        if rid in live:
            out.setdefault(rid, AGENT_CRASHED)
    return out


def live_model_stats(store: ResultsStore) -> list[dict[str, Any]]:
    """Live-run totals per model. Models are never combined into one statistic."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    rows = store.list_runs()
    excluded = live_exclusions(store, runs=rows)
    model_failed = model_output_error_runs(store)
    # A run whose fault found no accepted call never faced it (D68).
    unfired = store.run_ids_with_event("fault_not_fired")
    found = verdicts(store, runs=rows)
    for run in rows:
        if run["mode"] != "live" or run["final_state"] is None:
            continue
        key = (run["provider"] or "unknown", run["model"] or "unknown")
        group = groups.setdefault(
            key,
            {
                "provider": key[0],
                "model": key[1],
                "runs": 0,
                "outcomes": Counter(),
                "llm_calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "billed_cost_usd": 0.0,
                "estimated_cost_usd": 0.0,
                "latencies": [],
                "provider_aborted_runs": 0,
                "agent_crashed_runs": 0,
                "fault_not_fired_runs": 0,
                "model_output_error_runs": 0,
                "batches": set(),
                "seeds": set(),
                "rejudged": [],
                "scenarios": {},
                "steps": {},
            },
        )
        reason = excluded.get(run["run_id"])
        if reason is not None:
            group[f"{reason}_runs"] += 1
            continue
        group["runs"] += 1
        # Coverage is what was counted: an excluded run covers no batch or seed.
        group["batches"].add(run["batch_id"] or "no batch")
        group["seeds"].add(run["seed"])
        if run["run_id"] in unfired:
            group["fault_not_fired_runs"] += 1
        if run["run_id"] in model_failed:
            group["model_output_error_runs"] += 1
        outcome = current_classification(run, found) or INDETERMINATE
        judged = found.get(run["run_id"])
        if judged is not None and judged.changed:
            group["rejudged"].append(
                {
                    "run_id": run["run_id"],
                    "stored": judged.stored,
                    "current": judged.current,
                    "invariants": sorted(r.invariant for r in judged.rechecked if not r.passed),
                }
            )
        group["outcomes"][outcome] += 1
        # Totals mix faults and controls; per scenario is the comparable view.
        cell = (run["fault_type"] or "no_fault", controls_label(run["controls"]))
        group["scenarios"].setdefault(cell, Counter())[outcome] += 1
        if run["run_id"] in unfired:
            group["scenarios"][cell][FAULT_NOT_FIRED] += 1
        # Controls off, the faulted step decides the damage (a repeated
        # confirm_order is harmless; a repeated create_invoice is not).
        if not run["controls"] and run["fault_type"]:
            started = next(
                (e for e in store.events(run["run_id"]) if e["kind"] == "run_started"), None
            )
            step = (started or {}).get("payload", {}).get("fault_target_step") or "unknown"
            if run["run_id"] in unfired:
                step = "fault never fired"  # it hit no step (D68)
            group["steps"].setdefault((run["fault_type"], step), Counter())[outcome] += 1
        for name in ("llm_calls", "prompt_tokens", "completion_tokens", "billed_cost_usd"):
            group[name] += run[name]
        # One unknown estimate makes the total unknown; it is never guessed.
        if run["estimated_cost_usd"] is None or group["estimated_cost_usd"] is None:
            group["estimated_cost_usd"] = None
        else:
            group["estimated_cost_usd"] += run["estimated_cost_usd"]
        if run["latency_ms"] is not None:
            group["latencies"].append(run["latency_ms"])
    out = []
    for group in groups.values():
        verified = group["outcomes"][Classification.VERIFIED_RECOVERY.value]
        latencies = group.pop("latencies")
        scenarios = group.pop("scenarios")
        steps = group.pop("steps")
        out.append(
            {
                **group,
                "batches": sorted(group["batches"]),
                "seeds": sorted(group["seeds"]),
                "scenarios": [
                    {
                        "fault_type": fault_type,
                        "controls": label,
                        "runs": sum(counts[name] for name in OUTCOME_COLUMNS),
                        "fault_not_fired": counts[FAULT_NOT_FIRED],
                        "outcomes": {name: counts[name] for name in OUTCOME_COLUMNS},
                    }
                    for (fault_type, label), counts in sorted(scenarios.items())
                ],
                "controls_off_by_step": [
                    {
                        "fault_type": fault_type,
                        "step": step,
                        "runs": sum(counts.values()),
                        "outcomes": {name: counts[name] for name in OUTCOME_COLUMNS},
                    }
                    for (fault_type, step), counts in sorted(steps.items())
                ],
                "outcomes": {name: group["outcomes"][name] for name in OUTCOME_COLUMNS},
                "rejudged_runs": len(group["rejudged"]),
                "verified_runs": verified,
                "tokens_per_verified_run": (group["prompt_tokens"] + group["completion_tokens"])
                / verified
                if verified
                else None,
                "llm_calls_per_verified_run": group["llm_calls"] / verified if verified else None,
                "latency_p50_ms": percentile(latencies, 50),
                "latency_p95_ms": percentile(latencies, 95),
                # Every live run comes from a smoke batch, and the total mixes
                # scenarios, so a large n here is still not a measurement.
                "note": f"smoke test, n={group['runs']}, not statistically meaningful"
                + (
                    f"; {group['model_output_error_runs']} of these ended when the provider"
                    " rejected the model's own output (counted)"
                    if group["model_output_error_runs"]
                    else ""
                )
                + (
                    f"; {len(group['rejudged'])} judged again by invariants added after they"
                    " were recorded, counted by the current verdict"
                    if group["rejudged"]
                    else ""
                )
                + (
                    f"; {group['provider_aborted_runs']} more cut short by the provider, excluded"
                    if group["provider_aborted_runs"]
                    else ""
                )
                + (
                    f"; {group['agent_crashed_runs']} more ended by a harness crash, excluded"
                    if group["agent_crashed_runs"]
                    else ""
                )
                + (
                    f"; {group['fault_not_fired_runs']} of these had a fault that never fired"
                    " (no call to the faulted step was accepted), counted"
                    if group["fault_not_fired_runs"]
                    else ""
                ),
            }
        )
    return sorted(out, key=lambda g: (g["provider"], g["model"]))


def invariant_breakdown(
    store: ResultsStore, batch_id: str, descriptions: dict[str, str]
) -> list[dict[str, Any]]:
    """Per invariant: where it was violated in a batch, with example records."""
    rows = store.list_runs(batch_id)
    runs = {run["run_id"]: run for run in rows}
    found = verdicts(store, batch_id, runs=rows)
    out: dict[str, dict[str, Any]] = {
        name: {
            "invariant": name,
            "description": description,
            "runs_checked": 0,
            "runs_violated": 0,
            "violations": 0,
            "by_cell": {},
            "examples": [],
        }
        for name, description in descriptions.items()
    }
    for result in judged_invariant_results(store, batch_id, found):
        entry = out.get(result["invariant"])
        run = runs.get(result["run_id"])
        if entry is None or run is None:
            continue
        entry["runs_checked"] += 1
        if result["passed"]:
            continue
        entry["runs_violated"] += 1
        entry["violations"] += len(result["violations"])
        key = (run["fault_type"] or "no_fault", controls_label(run["controls"]))
        cell = entry["by_cell"].setdefault(
            key,
            {"fault_type": key[0], "controls": key[1], "runs_violated": 0, "violations": 0},
        )
        cell["runs_violated"] += 1
        cell["violations"] += len(result["violations"])
        if len(entry["examples"]) < 10:
            entry["examples"].extend(
                {"run_id": result["run_id"], **violation} for violation in result["violations"][:1]
            )
    return [{**entry, "by_cell": list(entry["by_cell"].values())} for entry in out.values()]
