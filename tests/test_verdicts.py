"""Stored runs judged again by invariants added after they were recorded (D67)."""

import itertools
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentchaos.api import create_app
from agentchaos.engine import Engine, RunConfig
from agentchaos.invariants import InvariantChecker
from agentchaos.invariants.order import order_invariants
from agentchaos.live import live_report
from agentchaos.metrics import benchmark_matrix, invariant_breakdown, live_model_stats
from agentchaos.results.states import Classification, ExecutionState
from agentchaos.results.store import ResultsStore, RunMetrics
from agentchaos.results.verdicts import rebuild_ground_truth, verdict, verdicts
from agentchaos.services.cluster import ServiceCluster

NEW = "notification_references_existing_order"


def _rows(truth: Any, name: str) -> list[dict[str, Any]]:
    return sorted((dict(row) for row in getattr(truth, name)), key=lambda r: str(r))


@pytest.mark.parametrize(
    ("fault_type", "controls"),
    list(
        itertools.product(
            (None, "timeout_after_commit", "duplicate_delivery", "partial_commit"),
            ((), ("idempotency", "saga", "verify_after_write")),
        )
    ),
)
async def test_final_state_is_rebuilt_exactly_from_the_events(
    engine: Engine, cluster: ServiceCluster, fault_type: str | None, controls: tuple[str, ...]
) -> None:
    summary = await engine.run(RunConfig("r", seed=7, fault_type=fault_type, controls=controls))
    events = engine.store.events(summary.run_id)
    rebuilt = rebuild_ground_truth(e["payload"] for e in events if e["kind"] == "state_change")
    actual = cluster.ground_truth()
    for name in ("orders", "reservations", "invoices", "notifications"):
        assert _rows(rebuilt, name) == _rows(actual, name), name
    # Stock seeded before the run is only known once it changes; a row that
    # never changed has nothing reserved.
    rebuilt_reserved = {row["sku"]: row["reserved"] for row in rebuilt.stock}
    actual_reserved = {row["sku"]: row["reserved"] for row in actual.stock}
    assert actual_reserved == {sku: 0 for sku in actual_reserved} | rebuilt_reserved
    checker = InvariantChecker(order_invariants())
    now = cluster.runtime.clock.now_ms()
    assert checker.check(rebuilt, now) == checker.check(actual, now)


def store_old_run(
    store: ResultsStore,
    run_id: str,
    *,
    notified: str,
    mode: str = "deterministic",
    batch_id: str = "batch_old",
    metrics: RunMetrics | None = None,
) -> None:
    """A run recorded before `notification_references_existing_order` existed."""
    store.create_run(
        run_id,
        scenario="old",
        workflow="order_fulfilment",
        mode=mode,
        seed=1,
        fault_type="timeout_after_commit",
        controls=["idempotency", "saga", "verify_after_write"],
        logical_ms=0,
        batch_id=batch_id,
        provider="groq" if mode == "live" else None,
        model="m" if mode == "live" else None,
    )
    order = {
        "id": "ord_1",
        "status": "confirmed",
        "sku": "W",
        "quantity": 3,
        "unit_price_cents": 500,
        "reservation_id": "res_1",
        "invoice_id": "inv_1",
    }
    changes: list[tuple[str, str, dict[str, Any]]] = [
        ("orders", "orders", order),
        (
            "inventory",
            "reservations",
            {
                "id": "res_1",
                "order_id": "ord_1",
                "sku": "W",
                "quantity": 3,
                "status": "active",
                "created_at_ms": 0,
            },
        ),
        (
            "billing",
            "invoices",
            {"id": "inv_1", "order_id": "ord_1", "status": "issued", "amount_cents": 1500},
        ),
        (
            "notifications",
            "notifications",
            {"id": "ntf_1", "order_id": notified, "kind": "order_confirmed", "message": ""},
        ),
    ]
    for service, table, row in changes:
        store.append_event(
            run_id,
            lane="ground_truth",
            kind="state_change",
            logical_ms=1,
            payload={
                "service": service,
                "table": table,
                "id": row["id"],
                "change": "inserted",
                "row": row,
            },
        )
    store.append_event(
        run_id,
        lane="ground_truth",
        kind="state_change",
        logical_ms=1,
        payload={
            "service": "inventory",
            "table": "stock",
            "id": "W",
            "change": "updated",
            "fields": {"reserved": [0, 3]},
        },
    )
    old = [inv for inv in order_invariants() if inv.name != NEW]
    truth = rebuild_ground_truth(
        e["payload"] for e in store.events(run_id) if e["kind"] == "state_change"
    )
    report = InvariantChecker(old).check(truth, 10**6)
    assert report.passed
    store.record_invariant_report(run_id, report)
    store.transition(run_id, ExecutionState.RESOLVED, 10**6, "final state verified")
    store.record_outcome(
        run_id,
        classification=Classification.VERIFIED_RECOVERY,
        explanation="Order confirmed; every invariant holds.",
        goal_achieved=True,
        metrics=metrics,
    )


def test_a_run_missing_an_invariant_is_judged_again_without_rewriting_it(
    store: ResultsStore,
) -> None:
    store_old_run(store, "run_typo", notified="ord_1?")
    store_old_run(store, "run_fine", notified="ord_1")
    before = (store.outcome("run_typo"), store.invariant_results("run_typo"))

    found = verdicts(store)
    typo, fine = found["run_typo"], found["run_fine"]
    assert (typo.stored, typo.current, typo.changed) == (
        "verified_recovery",
        "undetected_violation",
        True,
    )
    assert typo.reason is not None and NEW in typo.reason and "verified_recovery" in typo.reason
    assert [r.invariant for r in typo.rechecked if not r.passed] == [NEW]
    assert (fine.current, fine.changed, fine.reason) == ("verified_recovery", False, None)
    assert [r.invariant for r in fine.rechecked] == [NEW]
    assert verdict(store, "run_typo") == typo
    assert verdict(store, "run_missing") is None
    # Nothing stored changed.
    assert (store.outcome("run_typo"), store.invariant_results("run_typo")) == before


async def test_a_run_with_every_invariant_stored_is_not_rechecked(engine: Engine) -> None:
    summary = await engine.run(RunConfig("r", seed=3))
    found = verdict(engine.store, summary.run_id)
    assert found is not None
    assert (found.rechecked, found.changed) == ((), False)
    assert found.current == summary.classification.value  # type: ignore[union-attr]


async def test_every_report_counts_the_current_verdict(store: ResultsStore, tmp_path: Path) -> None:
    store_old_run(store, "run_000001", notified="ord_1?")
    store_old_run(store, "run_000002", notified="ord_1?", mode="live", batch_id="live_000002")

    (cell,) = benchmark_matrix(store, "batch_old")
    assert cell.outcomes["undetected_violation"] == 1 and cell.outcomes["verified_recovery"] == 0
    assert cell.as_dict()["violations_by_type"] == {NEW: 1}
    (model,) = live_model_stats(store)
    assert model["outcomes"]["undetected_violation"] == 1
    assert model["outcomes"]["verified_recovery"] == 0
    assert model["rejudged_runs"] == 1
    report = live_report(store)
    assert "judged again" in report and NEW in report
    by_name = {
        entry["invariant"]: entry
        for entry in invariant_breakdown(
            store, "batch_old", {inv.name: inv.description for inv in order_invariants()}
        )
    }
    assert (by_name[NEW]["runs_checked"], by_name[NEW]["runs_violated"]) == (1, 1)
    assert by_name[NEW]["examples"][0]["run_id"] == "run_000001"

    app = create_app(store, None, web_dist=Path("/nonexistent"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        runs = {r["run_id"]: r for r in (await client.get("/api/runs")).json()}
        listed = runs["run_000001"]
        assert listed["classification"] == "undetected_violation"
        assert listed["stored_classification"] == "verified_recovery"
        assert listed["rejudged"] is True
        detail = (await client.get("/api/runs/run_000001")).json()
        assert detail["outcome"]["classification"] == "undetected_violation"
        assert detail["outcome"]["stored_classification"] == "verified_recovery"
        assert NEW in detail["verdict"]["reason"]
        rechecked = [i for i in detail["invariants"] if i["invariant"] == NEW]
        assert rechecked == [
            {
                "invariant": NEW,
                "passed": False,
                "violations": [
                    {
                        "invariant": NEW,
                        "entity_type": "notification",
                        "entity_id": "ntf_1",
                        "detail": {"order_id": "ord_1?"},
                    }
                ],
                "rechecked": True,
            }
        ]
        assert all(i["rechecked"] is False for i in detail["invariants"] if i["invariant"] != NEW)
        assert (await client.get("/api/runs/run_nope")).status_code == 404


async def test_run_detail_pairs_each_verdict_with_its_own_explanation(store: ResultsStore) -> None:
    store_old_run(store, "run_000001", notified="ord_1?")
    app = create_app(store, None, web_dist=Path("/nonexistent"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        outcome = (await client.get("/api/runs/run_000001")).json()["outcome"]
    assert outcome["classification"] == "undetected_violation"
    assert outcome["explanation"].startswith("Invariants violated (" + NEW)
    assert outcome["stored_classification"] == "verified_recovery"
    assert outcome["stored_explanation"] == "Order confirmed; every invariant holds."
    # The plain HTML fallback page shows the stored verdict and the reason too.
    page = (Path(__file__).resolve().parents[1] / "src/agentchaos/static/run.html").read_text()
    assert "stored_classification" in page and "verdict.reason" in page


async def test_run_list_survives_a_run_written_while_it_is_read(
    store: ResultsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process (a live batch, a benchmark) appends runs while the API reads."""
    store_old_run(store, "run_000001", notified="ord_1?")
    original = store.list_runs
    calls = 0

    def racing(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 2:
            store_old_run(store, f"run_00000{calls}", notified="ord_1")
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "list_runs", racing)
    app = create_app(store, None, web_dist=Path("/nonexistent"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://api"
    ) as client:
        response = await client.get("/api/runs")
    assert response.status_code == 200
    runs = response.json()
    assert all(r["classification"] is not None for r in runs if r["final_state"] == "resolved")


SCRIPTS = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "live-batch" / "scripts"


def test_live_batch_findings_count_the_current_verdict(tmp_path: Path) -> None:
    db = tmp_path / "results.db"
    store = ResultsStore(db)
    store_old_run(
        store,
        "run_000001",
        notified="ord_1?",
        mode="live",
        batch_id="live_000001",
        metrics=RunMetrics(estimated_cost_usd=0.001, latency_ms=10.0),
    )
    store.close()
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run(
        [sys.executable, str(SCRIPTS / "findings.py"), str(db)],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
    ).stdout
    controls_on = out.split("== controls on")[1].split("==")[0]
    assert "'undetected_violation': 1" in controls_on
    assert "verified_recovery" not in controls_on
    # The garbled-id list shows both verdicts.
    assert "('run_000001', 'groq', True, 'undetected_violation', 'stored verified_recovery')" in out
