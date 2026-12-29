"""HTTP API over the results database, and the web UI.

    uvicorn agentchaos.api:app --factory

Reads come straight from the append-only results store. Two endpoints execute
deterministic runs (one scenario, or the whole benchmark matrix); they share
one engine and run one at a time. If the built frontend exists it is served
from `/`; otherwise two plain HTML pages are.
"""

import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agentchaos.bench import ALL_CONTROLS, check_seed_range, run_matrix
from agentchaos.config import get_settings, log_provider_statuses, redact_url
from agentchaos.controls import CONTROL_NAMES
from agentchaos.engine import Engine, RunConfig
from agentchaos.faults import ELIGIBLE_STEPS, FAULT_TYPES
from agentchaos.invariants.order import order_invariants
from agentchaos.llm_pool import ProviderPool
from agentchaos.metrics import (
    benchmark_matrix,
    controls_delta,
    controls_label,
    invariant_breakdown,
    live_exclusions,
    live_model_stats,
)
from agentchaos.results.store import ResultsStore
from agentchaos.results.verdicts import verdict, verdicts
from agentchaos.services.cluster import ServiceCluster
from agentchaos.tracing import setup_tracing

STATIC = Path(__file__).parent / "static"
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"

FAULT_DESCRIPTIONS = {
    "timeout_after_commit": "The first call the service accepts commits, and its response is "
    "lost, so the agent sees a timeout. Rejected calls pass through; the fault fires once.",
    "duplicate_delivery": "The first call the service accepts is delivered twice. The agent sees "
    "one normal response. Rejected calls pass through; the fault fires once.",
    "partial_commit": "Earlier steps commit, then the next step's service is unavailable for "
    "every attempt.",
    "stale_read": "The first call the service accepts commits, and its response is lost. The next "
    "check of that step returns the state from before the write. Deterministic mode only.",
}
CONTROL_DESCRIPTIONS = {
    "idempotency": "Per-operation idempotency key, honoured by the services.",
    "idempotency_client_only": "Idempotency key sent, but the services ignore it. Shows that "
    "keys need server cooperation.",
    "saga": "On workflow failure, run compensations in reverse order. Compensation is a new "
    "operation, not a rollback.",
    "verify_after_write": "After a timeout or 5xx, query actual state before retrying.",
}


class RunRequest(BaseModel):
    fault_type: str | None = None
    controls: list[str] = Field(default_factory=list)
    # None: AGENTCHAOS_DEFAULT_SEED, as the Settings page says.
    seed: int | None = None
    target_step: str | None = None


class BenchmarkRequest(BaseModel):
    seeds: int = Field(default=20, ge=1, le=200)
    # None: AGENTCHAOS_DEFAULT_SEED, as the Settings page says.
    start_seed: int | None = None


def _json_safe(row: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


def mismatches(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Places where what the agent was told differs from what actually happened."""
    return [
        {
            "seq": event["seq"],
            "logical_ms": event["logical_ms"],
            "step": event["payload"]["step"],
            "fault_type": event["payload"]["fault_type"],
            "explanation": event["payload"]["explanation"],
        }
        for event in events
        if event["kind"] == "fault_injected"
    ]


def create_app(
    store: ResultsStore,
    engine: Engine | None = None,
    web_dist: Path | None = None,
    pool: ProviderPool | None = None,
) -> FastAPI:
    api = FastAPI(title="agentchaos")
    lock = asyncio.Lock()

    def need_engine() -> Engine:
        if engine is None:
            raise HTTPException(503, "this server is read-only: no run engine configured")
        return engine

    @api.get("/api/scenarios")
    async def scenarios() -> dict[str, Any]:
        return {
            "default_seed": get_settings().default_seed,
            "can_run": engine is not None,
            "faults": [
                {
                    "fault_type": name,
                    "description": FAULT_DESCRIPTIONS[name],
                    "eligible_steps": list(ELIGIBLE_STEPS[name]),
                }
                for name in FAULT_TYPES
            ],
            "controls": [
                {"name": name, "description": CONTROL_DESCRIPTIONS[name]} for name in CONTROL_NAMES
            ],
        }

    @api.get("/api/runs")
    async def list_runs(batch_id: str | None = None) -> list[dict[str, Any]]:
        # Today's verdict, with the stored one beside it where they differ (D67).
        rows = store.list_runs(batch_id)
        found = verdicts(store, batch_id, runs=rows)
        # Live runs every report leaves out, and why (D46, D61).
        excluded = live_exclusions(store, runs=rows)
        out = []
        for run in rows:
            judged = found[run["run_id"]]
            out.append(
                _json_safe(
                    {
                        **run,
                        "classification": judged.current,
                        "stored_classification": judged.stored,
                        "rejudged": judged.changed,
                        "excluded": excluded.get(run["run_id"]),
                    }
                )
            )
        return out

    @api.post("/api/runs", status_code=201)
    async def start_run(body: RunRequest) -> dict[str, Any]:
        runner = need_engine()
        try:
            config = RunConfig(
                scenario=f"{body.fault_type or 'no_fault'}/{controls_label(body.controls)}",
                seed=get_settings().default_seed if body.seed is None else body.seed,
                fault_type=body.fault_type,
                controls=tuple(body.controls),
                target_step=body.target_step,
                batch_id="adhoc",
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        async with lock:
            summary = await runner.run(config)
        return {
            "run_id": summary.run_id,
            "state": summary.state.value,
            "classification": summary.classification.value if summary.classification else None,
        }

    @api.get("/api/runs/{run_id}")
    async def run_detail(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, f"run {run_id} not found")
        events = store.events(run_id)
        outcome = store.outcome(run_id)
        judged = verdict(store, run_id)
        if judged is None:
            raise HTTPException(404, f"run {run_id} not found")
        if outcome is not None:
            # Each verdict travels with its own explanation; the stored pair is
            # kept under stored_* (D67).
            outcome = {
                **outcome,
                "classification": judged.current,
                "explanation": judged.current_explanation
                if judged.changed
                else outcome["explanation"],
                "stored_classification": judged.stored,
                "stored_explanation": outcome["explanation"],
            }
        rechecked = [
            {
                "invariant": r.invariant,
                "passed": r.passed,
                "violations": [asdict(v) for v in r.violations],
                "rechecked": True,
            }
            for r in judged.rechecked
        ]
        return {
            "run": _json_safe(run),
            "states": [state.value for state in store.state_history(run_id)],
            "events": [
                {k: e[k] for k in ("seq", "lane", "kind", "logical_ms", "payload")} for e in events
            ],
            "mismatches": mismatches(events),
            "reconciliation": [_json_safe(a) for a in store.reconciliation_log(run_id)],
            "invariants": [
                {**{k: r[k] for k in ("invariant", "passed", "violations")}, "rechecked": False}
                for r in store.invariant_results(run_id)
            ]
            + rechecked,
            "outcome": _json_safe(outcome) if outcome else None,
            "verdict": judged.as_dict(),
            "excluded": live_exclusions(store, run_id).get(run_id),
        }

    @api.get("/api/batches")
    async def batches() -> list[dict[str, Any]]:
        return [_json_safe(batch) for batch in store.list_batches()]

    def refuse_live_batch(batch_id: str | None) -> None:
        """Benchmark and invariant views are for deterministic batches only.

        Live results are smoke tests: shown per model, with no rates, and with
        runs the provider cut short left out (D46). That view is the Providers page.
        """
        if batch_id is None:
            return
        modes = store.batch_modes(batch_id)
        if modes - {"deterministic"}:
            raise HTTPException(
                422,
                f"batch {batch_id} holds {', '.join(sorted(modes))} runs, not a deterministic "
                "benchmark; live runs are reported per model on the Providers page",
            )

    @api.get("/api/benchmark")
    async def benchmark(batch_id: str | None = None) -> dict[str, Any]:
        refuse_live_batch(batch_id)
        batch = batch_id or latest_matrix_batch()
        if batch is None:
            return {"batch_id": None, "cells": [], "deltas": []}
        cells = benchmark_matrix(store, batch)
        all_on = controls_label(ALL_CONTROLS)
        deltas = [controls_delta(cells, fault, all_on) for fault in FAULT_TYPES]
        return {
            "batch_id": batch,
            "cells": [cell.as_dict() for cell in cells],
            "deltas": [d for d in deltas if d is not None],
        }

    @api.post("/api/benchmark", status_code=201)
    async def start_benchmark(body: BenchmarkRequest) -> dict[str, Any]:
        runner = need_engine()
        start = get_settings().default_seed if body.start_seed is None else body.start_seed
        try:
            check_seed_range(start, body.seeds)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        async with lock:
            batch_id = await run_matrix(runner, body.seeds, start)
        return {"batch_id": batch_id}

    def latest_matrix_batch() -> str | None:
        return next(
            (b["batch_id"] for b in store.list_batches() if b["batch_id"].startswith("batch_")),
            None,
        )

    @api.get("/api/invariants")
    async def invariants(batch_id: str | None = None) -> dict[str, Any]:
        refuse_live_batch(batch_id)
        descriptions = {inv.name: inv.description for inv in order_invariants()}
        batch = batch_id or latest_matrix_batch()
        if batch is None:
            return {"batch_id": None, "invariants": []}
        return {
            "batch_id": batch,
            "invariants": invariant_breakdown(store, batch, descriptions),
        }

    @api.get("/api/providers")
    async def providers() -> dict[str, Any]:
        """Provider state. Keys are only ever present masked."""
        return {
            "providers": pool.status() if pool else [],
            "failovers": pool.failover_log() if pool else [],
            "live_models": live_model_stats(store),
        }

    @api.post("/api/providers/check")
    async def check_providers() -> dict[str, Any]:
        if pool is None:
            raise HTTPException(503, "no provider pool configured")
        async with lock:
            await pool.health_check()
        return {"providers": pool.status()}

    @api.get("/api/settings")
    async def settings_view() -> dict[str, Any]:
        """Non-secret settings only."""
        current = get_settings()
        return {
            "env": current.env,
            "default_seed": current.default_seed,
            "live_mode_enabled": current.live_mode_enabled,
            "data_dir": str(current.data_dir),
            "results_db": str(store.db_path),
            "otel_endpoint": redact_url(current.otel_exporter_otlp_endpoint),
            "runs_stored": store.count_runs(),
        }

    dist = web_dist if web_dist is not None else WEB_DIST
    if (dist / "index.html").exists():
        api.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @api.get("/{path:path}", include_in_schema=False)
        async def spa(path: str) -> FileResponse:
            if path.startswith("api/"):
                raise HTTPException(404, "not found")
            return FileResponse(dist / "index.html")

    else:

        @api.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            return FileResponse(STATIC / "runs.html")

        @api.get("/runs/{run_id}", include_in_schema=False)
        async def run_page(run_id: str) -> FileResponse:
            return FileResponse(STATIC / "run.html")

    return api


def app() -> FastAPI:
    settings = get_settings()
    log_provider_statuses(settings)
    setup_tracing(settings.otel_exporter_otlp_endpoint)
    store = ResultsStore(settings.results_db_path)
    # The API runs scenarios on its own copy of the mock services, separate from
    # the standalone service processes.
    cluster = ServiceCluster(settings.data_dir / "api-services", seed=settings.default_seed)
    engine = Engine(cluster, store, settings.data_dir / "api-control")
    # Built without network calls; health checks run only when asked for.
    pool = ProviderPool.from_settings(settings, httpx.AsyncClient())
    return create_app(store, engine, settings.web_dist, pool)
