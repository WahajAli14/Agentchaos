"""Metrics math, the benchmark runner, and the read-only API over stored runs."""

import re
from pathlib import Path

import httpx
import pytest

from agentchaos.api import create_app
from agentchaos.bench import ALL_CONTROLS, CONTROL_CONFIGS, run_benchmark
from agentchaos.engine import Engine, RunConfig
from agentchaos.faults import FAULT_TYPES
from agentchaos.metrics import (
    benchmark_matrix,
    controls_delta,
    controls_label,
    format_matrix,
    percentile,
)
from agentchaos.results.store import ResultsStore
from agentchaos.services.cluster import ServiceCluster

STATIC = Path(__file__).resolve().parents[1] / "src" / "agentchaos" / "static"


def test_percentile_nearest_rank() -> None:
    assert percentile([], 50) is None
    assert percentile([5.0], 95) == 5.0
    values = [float(n) for n in range(1, 21)]
    assert percentile(values, 50) == 10.0
    assert percentile(values, 95) == 19.0
    assert percentile(values, 100) == 20.0
    assert percentile([3.0, 1.0, 2.0], 50) == 2.0


def test_controls_label() -> None:
    assert controls_label([]) == "none"
    assert controls_label(["saga", "idempotency"]) == "idempotency+saga"


async def test_matrix_counts_come_from_stored_runs(engine: Engine) -> None:
    for controls in ((), ("verify_after_write",)):
        for step in ("create_invoice", "reserve_inventory", "confirm_order"):
            await engine.run(
                RunConfig(
                    "m",
                    seed=42,
                    fault_type="timeout_after_commit",
                    target_step=step,
                    controls=controls,
                    batch_id="b1",
                )
            )
    await engine.run(RunConfig("other", seed=1, batch_id="b2"))

    cells = {c.controls: c for c in benchmark_matrix(engine.store, "b1")}
    off, on = cells["none"].as_dict(), cells["verify_after_write"].as_dict()
    assert (off["runs"], on["runs"]) == (3, 3)
    assert off["outcomes"]["undetected_violation"] == 2
    assert off["outcomes"]["verified_recovery"] == 1  # confirm is naturally idempotent
    assert off["verified_pct"] == pytest.approx(100 / 3)
    assert off["violations_by_type"] == {
        "reserved_stock_matches_confirmed_orders": 1,
        "single_invoice_per_confirmed_order": 1,
    }
    # Three retried requests reached a service; only two of them changed state.
    assert (off["duplicate_requests"], off["duplicate_committed_operations"]) == (3, 2)
    assert on["outcomes"]["verified_recovery"] == 3
    assert (on["duplicate_requests"], on["duplicate_committed_operations"]) == (0, 0)
    assert sum(off["outcomes"].values()) == off["runs"]
    assert len(off["run_ids"]) == 3  # every cell links to its runs

    delta = controls_delta(list(cells.values()), "timeout_after_commit", "verify_after_write")
    assert delta is not None
    assert delta["verified"] == 2
    assert delta["undetected_violation"] == -2
    assert delta["invariant_violations"] == -2
    assert delta["duplicate_committed_operations"] == -2
    assert controls_delta(list(cells.values()), "partial_commit", "saga") is None
    assert "timeout_after_commit" in format_matrix(list(cells.values()))


async def test_indeterminate_runs_are_their_own_column(engine: Engine) -> None:
    await engine.run(RunConfig("a", seed=1, async_delay_ms={"billing": 90_000}, batch_id="b"))
    await engine.run(RunConfig("a", seed=2, batch_id="b"))
    cell = benchmark_matrix(engine.store, "b")[0].as_dict()
    assert cell["outcomes"]["indeterminate"] == 1
    assert cell["outcomes"]["verified_recovery"] == 1
    assert cell["verified_pct"] == 50.0


async def test_unfinished_runs_are_counted_apart_from_the_denominator(engine: Engine) -> None:
    await engine.run(RunConfig("a", seed=2, batch_id="b"))
    # A run whose process died mid-run: created, never finished.
    engine.store.create_run(
        "run_dead",
        scenario="a",
        workflow="order_fulfilment",
        mode="deterministic",
        seed=3,
        fault_type=None,
        controls=[],
        logical_ms=0,
        batch_id="b",
    )
    cell = benchmark_matrix(engine.store, "b")[0].as_dict()
    assert cell["runs"] == 1 and cell["unfinished"] == 1
    assert sum(cell["outcomes"].values()) == cell["runs"]
    assert cell["verified_pct"] == 100.0
    assert cell["violations_per_run_mean"] == 0.0


async def test_benchmark_runs_the_full_matrix_and_appends(tmp_path: Path) -> None:
    batch_1, store = await run_benchmark(tmp_path, seeds=2, start_seed=42)
    expected = len(FAULT_TYPES) * len(CONTROL_CONFIGS) * 2
    cells = benchmark_matrix(store, batch_1)
    assert sum(c.runs for c in cells) == expected == store.count_runs()
    assert len(cells) == len(FAULT_TYPES) * len(CONTROL_CONFIGS)
    by_key = {(c.fault_type, c.controls): c for c in cells}
    all_on = controls_label(ALL_CONTROLS)
    for fault in FAULT_TYPES:
        # With all controls on, nothing is left undetected or violated.
        cell = by_key[(fault, all_on)].as_dict()
        assert cell["outcomes"]["undetected_violation"] == 0
        assert cell["invariant_violations"] == 0
    store.close()

    batch_2, store = await run_benchmark(tmp_path, seeds=2, start_seed=42)
    assert batch_2 != batch_1
    assert store.count_runs() == 2 * expected  # history kept, not replaced
    first = [c.as_dict() for c in benchmark_matrix(store, batch_1)]
    second = [c.as_dict() for c in benchmark_matrix(store, batch_2)]
    for a, b in zip(first, second, strict=True):
        a.pop("run_ids"), b.pop("run_ids")
        assert a == b  # same seeds reproduce the same numbers
    store.close()


async def test_api_serves_run_detail_with_three_lanes_and_mismatch(engine: Engine) -> None:
    summary = await engine.run(
        RunConfig(
            "api",
            seed=42,
            fault_type="timeout_after_commit",
            target_step="create_invoice",
            batch_id="b",
        )
    )
    transport = httpx.ASGITransport(app=create_app(engine.store, web_dist=Path("/nonexistent")))
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        runs = (await client.get("/api/runs")).json()
        assert [r["run_id"] for r in runs] == [summary.run_id]
        assert runs[0]["classification"] == "undetected_violation"

        detail = (await client.get(f"/api/runs/{summary.run_id}")).json()
        assert {e["lane"] for e in detail["events"]} == {"agent", "proxy", "ground_truth"}
        assert detail["states"] == ["running", "resolved"]
        assert [m["fault_type"] for m in detail["mismatches"]] == ["timeout_after_commit"]
        assert detail["mismatches"][0]["step"] == "create_invoice"
        assert detail["outcome"]["agent_believed_outcome"] == "success"
        violated = [i["invariant"] for i in detail["invariants"] if not i["passed"]]
        assert violated == ["single_invoice_per_confirmed_order"]

        assert (await client.get("/api/runs/run_missing")).status_code == 404
        bench = (await client.get("/api/benchmark")).json()
        bench = (await client.get("/api/benchmark?batch_id=b")).json()
        assert bench["batch_id"] == "b" and bench["cells"][0]["runs"] == 1
        for path in ("/", f"/runs/{summary.run_id}"):
            page = await client.get(path)
            assert page.status_code == 200 and "<table" in page.text


async def test_api_with_no_runs(store: ResultsStore) -> None:
    transport = httpx.ASGITransport(app=create_app(store, web_dist=Path("/nonexistent")))
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        assert (await client.get("/api/runs")).json() == []
        assert (await client.get("/api/benchmark")).json() == {
            "batch_id": None,
            "cells": [],
            "deltas": [],
        }
        assert (await client.post("/api/runs", json={})).status_code == 503


def test_pages_follow_the_design_bans() -> None:
    for page in STATIC.glob("*.html"):
        text = page.read_text()
        assert "gradient" not in text and "blur" not in text and "box-shadow" not in text
        assert not re.search(r"border-radius:\s*([7-9]|\d{2,})px", text)
        assert not re.search("[\U0001f300-\U0001faff☀-➿]", text)


async def test_api_runs_a_scenario_and_the_matrix(engine: Engine) -> None:
    app = create_app(engine.store, engine, web_dist=Path("/nonexistent"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        info = (await client.get("/api/scenarios")).json()
        assert info["can_run"] is True
        assert [f["fault_type"] for f in info["faults"]] == list(FAULT_TYPES)
        assert {c["name"] for c in info["controls"]} >= {"saga", "verify_after_write"}

        started = await client.post(
            "/api/runs",
            json={"fault_type": "timeout_after_commit", "target_step": "create_invoice"},
        )
        assert started.status_code == 201
        assert started.json()["classification"] == "undetected_violation"
        fixed = await client.post(
            "/api/runs",
            json={
                "fault_type": "timeout_after_commit",
                "target_step": "create_invoice",
                "controls": ["verify_after_write"],
            },
        )
        assert fixed.json()["classification"] == "verified_recovery"
        detail = await client.get(f"/api/runs/{fixed.json()['run_id']}")
        assert detail.json()["run"]["batch_id"] == "adhoc"
        runs_before = len((await client.get("/api/runs")).json())
        for bad in (
            {"fault_type": "nope"},
            {"controls": ["prayer"]},
            # A step the fault cannot hit would store a "recovery" where nothing fired.
            {"fault_type": "partial_commit", "target_step": "bogus"},
            {"fault_type": "partial_commit", "target_step": "notify_customer"},
            {"target_step": "create_invoice"},
        ):
            assert (await client.post("/api/runs", json=bad)).status_code == 422
        assert len((await client.get("/api/runs")).json()) == runs_before  # nothing stored

        batch = (await client.post("/api/benchmark", json={"seeds": 1})).json()["batch_id"]
        bench = (await client.get("/api/benchmark")).json()
        assert bench["batch_id"] == batch  # latest matrix batch, not the ad hoc runs
        assert len(bench["cells"]) == 24 and len(bench["deltas"]) == 4
        cell = bench["cells"][0]
        assert cell["violations_per_run_mean"] is not None
        assert cell["violations_per_run_variance"] is not None
        listed = (await client.get("/api/batches")).json()
        assert {b["batch_id"] for b in listed} == {"adhoc", batch}
        assert next(b for b in listed if b["batch_id"] == batch)["runs"] == 24


def test_variance_is_population_variance() -> None:
    from agentchaos.metrics import mean, variance

    assert mean([]) is None and variance([]) is None
    assert mean([0, 0, 2, 2]) == 1.0
    assert variance([0, 0, 2, 2]) == 1.0
    assert variance([3, 3, 3]) == 0.0


async def test_invariants_providers_and_settings_endpoints(engine: Engine) -> None:
    from agentchaos.live import run_live
    from agentchaos.llm_pool import ProviderPool
    from tests.test_live import NaiveModel
    from tests.test_llm_pool import FakeProvider

    await run_matrix_once(engine)
    model = NaiveModel()
    for controls in ((), ("verify_after_write",)):
        await run_live(
            engine,
            model.__class__(),
            RunConfig(
                "live",
                seed=42,
                fault_type="timeout_after_commit",
                target_step="create_invoice",
                controls=controls,
                mode="live",
            ),
        )
    down = FakeProvider("groq", 1)
    down.failing = True
    pool = ProviderPool.from_providers(
        [down, FakeProvider("mistral", 2)], disabled={"gemini": "disabled: no key"}
    )
    app = create_app(engine.store, engine, web_dist=Path("/nonexistent"), pool=pool)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        inv = (await client.get("/api/invariants")).json()
        by_name = {i["invariant"]: i for i in inv["invariants"]}
        assert len(by_name) == 8 and inv["batch_id"].startswith("batch_")
        single = by_name["single_invoice_per_confirmed_order"]
        assert single["description"] and single["runs_checked"] == 24
        assert single["violations"] == sum(c["violations"] for c in single["by_cell"])
        assert all(e["run_id"].startswith("run_") for e in single["examples"])

        checked = (await client.post("/api/providers/check")).json()["providers"]
        assert {p["name"]: p["healthy"] for p in checked} == {
            "groq": False,
            "mistral": True,
            "gemini": False,
        }
        info = (await client.get("/api/providers")).json()
        groq = next(p for p in info["providers"] if p["name"] == "groq")
        assert "health check failed" in groq["reason"]
        models = info["live_models"]
        assert len(models) == 1 and models[0]["model"] == "naive-v1"
        assert models[0]["runs"] == 2 and models[0]["verified_runs"] == 1
        assert models[0]["note"] == "smoke test, n=2, not statistically meaningful"
        assert models[0]["billed_cost_usd"] == 0.0 and models[0]["estimated_cost_usd"] > 0
        assert models[0]["tokens_per_verified_run"] == pytest.approx(
            models[0]["prompt_tokens"] + models[0]["completion_tokens"]
        )

        settings = (await client.get("/api/settings")).json()
        assert settings["runs_stored"] == engine.store.count_runs()
        assert not any("key" in name.lower() for name in settings)


async def run_matrix_once(engine: Engine) -> str:
    from agentchaos.bench import run_matrix

    return await run_matrix(engine, 1, 42)


def test_seed_and_run_counts_must_be_positive() -> None:
    import argparse

    from agentchaos.bench import positive_int

    assert positive_int("3") == 3
    for bad in ("0", "-2"):
        with pytest.raises(argparse.ArgumentTypeError, match="at least 1"):
            positive_int(bad)


async def test_seeds_beyond_sqlite_range_are_refused_before_anything_runs(
    engine: Engine,
) -> None:
    # runs.seed is a SQLite INTEGER (signed 64-bit). A larger seed passed every
    # check, ran the workflow on the mock services, then raised on the insert
    # and answered 500.
    app = create_app(engine.store, engine, web_dist=Path("/nonexistent"))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        too_big = 2**63
        run = await client.post("/api/runs", json={"seed": too_big})
        assert run.status_code == 422
        # The last seed of the batch must fit too, not only the first.
        bench = await client.post("/api/benchmark", json={"seeds": 2, "start_seed": too_big - 1})
        assert bench.status_code == 422
        assert (await client.post("/api/runs", json={"seed": -too_big - 1})).status_code == 422
    assert engine.store.count_runs() == 0
    with pytest.raises(ValueError, match="seed"):
        RunConfig("s", seed=too_big)


async def test_runs_whose_fault_never_fired_stay_counted_and_are_flagged(engine: Engine) -> None:
    """D68: the run is still an agent result (it may never have reached the
    faulted step, or a control blocked it), so it is counted, and every view
    says how many runs in it never faced the fault."""
    from agentchaos.invariants.order import order_invariants
    from agentchaos.live import live_report
    from agentchaos.metrics import invariant_breakdown, live_model_stats
    from tests.conftest import RejectedOnlyAgent

    for mode in ("deterministic", "live"):
        await engine.run(
            RunConfig(
                "unfired",
                seed=42,
                fault_type="timeout_after_commit",
                target_step="create_order",
                batch_id=f"b_{mode}",
                mode=mode,
            ),
            agent_factory=RejectedOnlyAgent,
        )
        await engine.run(
            RunConfig(
                "fired",
                seed=42,
                fault_type="timeout_after_commit",
                target_step="create_order",
                batch_id=f"b_{mode}",
                mode=mode,
            )
        )

    (cell,) = benchmark_matrix(engine.store, "b_deterministic")
    summary = cell.as_dict()
    assert (summary["runs"], summary["fault_not_fired"]) == (2, 1)
    assert sum(summary["outcomes"].values()) == 2 and len(summary["run_ids"]) == 2
    # The Invariants view covers the same runs as the matrix.
    breakdown = invariant_breakdown(
        engine.store, "b_deterministic", {i.name: i.description for i in order_invariants()}
    )
    assert {entry["runs_checked"] for entry in breakdown} == {2}

    (model,) = live_model_stats(engine.store)
    assert (model["runs"], model["fault_not_fired_runs"]) == (2, 1)
    assert sum(model["outcomes"].values()) == 2
    assert [(c["runs"], c["fault_not_fired"]) for c in model["scenarios"]] == [(2, 1)]
    assert "1 of these had a fault that never fired" in model["note"]
    assert "1 of these runs had a fault that never fired" in live_report(engine.store)
    # The fault hit no step, so the by-step table does not file it under one.
    assert [(r["step"], r["runs"]) for r in model["controls_off_by_step"]] == [
        ("create_order", 1),
        ("fault never fired", 1),
    ]


async def test_live_findings_script_reads_a_run_whose_fault_never_fired(
    cluster: ServiceCluster, tmp_path: Path
) -> None:
    """A live run that never got its faulted step accepted has no timed-out
    observation; the findings script must not crash on it (D68)."""
    import os
    import subprocess
    import sys

    from tests.conftest import RejectedOnlyAgent

    store = ResultsStore(tmp_path / "live.db")
    engine = Engine(cluster, store, tmp_path / "control")
    try:
        await engine.run(
            RunConfig(
                "unfired",
                seed=42,
                fault_type="timeout_after_commit",
                target_step="create_order",
                batch_id="live_000001",
                mode="live",
            ),
            agent_factory=RejectedOnlyAgent,
        )
    finally:
        engine.close()
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run(
        [
            sys.executable,
            str(root / ".claude/skills/live-batch/scripts/findings.py"),
            str(store.db_path),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
    )
    store.close()
    assert out.returncode == 0, out.stderr
    assert "== fault never fired (counted): ['run_000001']" in out.stdout


async def test_api_runs_start_from_the_configured_default_seed(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentchaos.config import get_settings

    monkeypatch.setenv("AGENTCHAOS_DEFAULT_SEED", "77")
    get_settings.cache_clear()
    try:
        app = create_app(engine.store, engine, web_dist=Path("/nonexistent"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://api"
        ) as client:
            # The UI sends no seed: the Settings page says this one is used.
            batch = (await client.post("/api/benchmark", json={"seeds": 1})).json()["batch_id"]
            run = (await client.post("/api/runs", json={})).json()
            explicit = await client.post("/api/benchmark", json={"seeds": 1, "start_seed": 5})
    finally:
        get_settings.cache_clear()
    listed = {b["batch_id"]: b for b in engine.store.list_batches()}
    assert (listed[batch]["first_seed"], listed[batch]["last_seed"]) == (77, 77)
    assert engine.store.get_run(run["run_id"])["seed"] == 77  # type: ignore[index]
    assert listed[explicit.json()["batch_id"]]["first_seed"] == 5


def test_a_run_refuses_a_control_listed_twice() -> None:
    with pytest.raises(ValueError, match="more than once"):
        RunConfig("x", seed=1, controls=("saga", "saga"))


async def test_api_refuses_duplicated_controls(engine: Engine) -> None:
    app = create_app(engine.store, engine, web_dist=Path("/nonexistent"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        refused = await client.post("/api/runs", json={"controls": ["saga", "saga"]})
    assert refused.status_code == 422 and "saga" in refused.json()["detail"]
    assert engine.store.list_runs() == []


async def test_live_batches_are_not_benchmark_matrices_and_cut_short_runs_are_flagged(
    engine: Engine,
) -> None:
    from agentchaos.live import run_live
    from tests.test_live import CutShort, NaiveModel

    cut = await run_live(
        engine, CutShort(), RunConfig("live", seed=1, mode="live", batch_id="live_000001")
    )
    kept = await run_live(
        engine, NaiveModel(), RunConfig("live", seed=2, mode="live", batch_id="live_000001")
    )
    app = create_app(engine.store, engine, web_dist=Path("/nonexistent"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        for path in ("/api/benchmark", "/api/invariants"):
            refused = await client.get(path, params={"batch_id": "live_000001"})
            assert refused.status_code == 422, path
            assert "Providers" in refused.json()["detail"]
        runs = {r["run_id"]: r for r in (await client.get("/api/runs")).json()}
        assert runs[cut.run_id]["excluded"] == "provider_aborted"
        assert runs[kept.run_id]["excluded"] is None
        detail = (await client.get(f"/api/runs/{cut.run_id}")).json()
        assert detail["excluded"] == "provider_aborted"
        assert (await client.get(f"/api/runs/{kept.run_id}")).json()["excluded"] is None
        # A matrix batch still works.
        batch = (await client.post("/api/benchmark", json={"seeds": 1})).json()["batch_id"]
        assert (await client.get("/api/benchmark", params={"batch_id": batch})).status_code == 200
        assert (await client.get("/api/invariants", params={"batch_id": batch})).status_code == 200
        assert runs and all(
            r["excluded"] is None
            for r in (await client.get("/api/runs", params={"batch_id": batch})).json()
        )
