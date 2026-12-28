"""Batch ids: two batches started at the same moment never share an id."""

import asyncio
import multiprocessing
from pathlib import Path
from typing import Any

import pytest

from agentchaos.bench import run_matrix
from agentchaos.engine import Engine
from agentchaos.results.store import ResultsStore
from agentchaos.services.cluster import ServiceCluster

PER_PROCESS = 25


def _reserve_many(
    db: str,
    prefix: str,
    barrier: "multiprocessing.synchronize.Barrier",
    out: "multiprocessing.Queue[list[str]]",
) -> None:
    store = ResultsStore(Path(db))
    try:
        barrier.wait()
        out.put([store.reserve_batch_id(prefix) for _ in range(PER_PROCESS)])
    finally:
        store.close()


@pytest.mark.parametrize("prefix", ["batch", "live"])
def test_batches_started_together_in_separate_processes_get_distinct_ids(
    tmp_path: Path, prefix: str
) -> None:
    db = tmp_path / "results.db"
    # A database from before batch reservations: no `batches` table yet. The
    # workers race to create it on their first reservation as well.
    ResultsStore(db).close()
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    out: multiprocessing.Queue[list[str]] = ctx.Queue()
    workers = [
        ctx.Process(target=_reserve_many, args=(str(db), prefix, barrier, out)) for _ in range(4)
    ]
    for worker in workers:
        worker.start()
    ids = [batch_id for _ in workers for batch_id in out.get(timeout=60)]
    for worker in workers:
        worker.join(timeout=60)
        assert worker.exitcode == 0
    assert len(ids) == 4 * PER_PROCESS
    assert len(set(ids)) == len(ids), sorted(ids)
    assert all(i.startswith(f"{prefix}_") and len(i) == len(prefix) + 7 for i in ids)


def test_reserved_ids_keep_the_old_format_and_skip_ids_stored_runs_use(
    store: ResultsStore,
) -> None:
    # An id written by the old code, before reservations existed.
    store.create_run(
        "run_000001",
        scenario="s",
        workflow="order_fulfilment",
        mode="deterministic",
        seed=1,
        fault_type=None,
        controls=[],
        logical_ms=0,
        batch_id="batch_000002",
    )
    # count_runs() + 1 is 2, as before; that id is taken by stored runs, so skip it.
    assert store.reserve_batch_id("batch") == "batch_000003"
    assert store.reserve_batch_id("batch") == "batch_000004"
    assert store.reserve_batch_id("live") == "live_000002"
    with pytest.raises(ValueError):
        store.reserve_batch_id("adhoc")


async def test_two_benchmarks_started_together_store_two_batches(tmp_path: Path) -> None:
    """Two engines (two API workers, or the CLI and the API) on one results database."""
    db = tmp_path / "results" / "results.db"
    engines = []
    for name in ("a", "b"):
        cluster = ServiceCluster(tmp_path / name / "services", seed=42)
        engines.append((Engine(cluster, ResultsStore(db), tmp_path / name / "control"), cluster))
    # Hold each engine's first run until both benchmarks have chosen their batch
    # id: the moment two processes race, made deterministic.
    gate, entered = asyncio.Event(), 0
    for engine, _ in engines:
        original = engine.run

        async def gated(config: Any, *args: Any, _run: Any = original, **kwargs: Any) -> Any:
            nonlocal entered
            entered += 1
            if entered >= 2:
                gate.set()
            await gate.wait()
            return await _run(config, *args, **kwargs)

        engine.run = gated  # type: ignore[method-assign]
    try:
        first, second = await asyncio.gather(*(run_matrix(engine, 1, 42) for engine, _ in engines))
        assert first != second
        store = engines[0][0].store
        assert {b["batch_id"]: b["runs"] for b in store.list_batches()} == {first: 24, second: 24}
    finally:
        for engine, cluster in engines:
            engine.close()
            cluster.close()
            engine.store.close()


def test_opening_the_store_to_read_never_changes_the_schema(tmp_path: Path) -> None:
    """Reports open the evidence database; only reserving a batch may add the table."""
    import sqlite3

    db = tmp_path / "results.db"
    ResultsStore(db).close()

    def tables() -> set[str]:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            return {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
                )
            }

    before = tables()
    store = ResultsStore(db)
    store.list_runs()
    store.close()
    assert tables() == before and "batches" not in before
    store = ResultsStore(db)
    store.reserve_batch_id("batch")
    store.close()
    assert {"batches", "batches_no_update", "batches_no_delete"} <= tables()
