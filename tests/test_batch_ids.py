"""Batch ids: two batches started at the same moment never share an id."""

import asyncio
import multiprocessing
import os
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


def test_two_benchmark_processes_on_one_data_dir_each_get_the_solo_result(
    tmp_path: Path,
) -> None:
    """Concurrent batches must not share the mock services or the dedupe store."""
    import subprocess
    import sys

    def bench(data_dir: Path) -> "subprocess.Popen[str]":
        return subprocess.Popen(
            [sys.executable, "-m", "agentchaos.bench", "--seeds", "2", "--data-dir", str(data_dir)],
            # macOS can hide the editable install's .pth from a child process.
            env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def outcomes(db: Path) -> dict[str, list[tuple[str, int, str | None]]]:
        store = ResultsStore(db)
        try:
            return {
                b["batch_id"]: sorted(
                    (r["scenario"], r["seed"], r["classification"])
                    for r in store.list_runs(b["batch_id"])
                )
                for b in store.list_batches()
            }
        finally:
            store.close()

    solo = bench(tmp_path / "solo")
    assert solo.wait(timeout=300) == 0, solo.stdout.read() if solo.stdout else ""
    (expected,) = outcomes(tmp_path / "solo" / "results" / "results.db").values()

    shared = tmp_path / "shared"
    procs = [bench(shared) for _ in range(3)]
    logs = [p.communicate(timeout=300)[0] for p in procs]
    assert [p.returncode for p in procs] == [0, 0, 0], logs
    found = outcomes(shared / "results" / "results.db")
    assert len(found) == 3
    assert all(runs == expected for runs in found.values())
    # Each process worked in its own folder, removed when it ended.
    assert not any((shared / "work").iterdir())


def test_schema_creation_keeps_checking_while_other_processes_race_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lose the race on every one of the schema's objects in turn; still open."""
    from sqlalchemy.exc import OperationalError

    from agentchaos.results import store as store_module

    real = store_module.metadata.create_all
    losses = {"left": 12}

    def racing(bind: object, **kwargs: object) -> None:
        if losses["left"]:
            losses["left"] -= 1
            message = (
                "database is locked" if losses["left"] in (3, 7) else "table runs already exists"
            )
            raise OperationalError("CREATE TABLE", {}, Exception(message))
        real(bind, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store_module.metadata, "create_all", racing)
    ResultsStore(tmp_path / "results.db").close()
    assert losses["left"] == 0


def test_a_work_folder_left_by_a_killed_process_is_removed_on_the_next_start(
    tmp_path: Path,
) -> None:
    import subprocess
    import sys

    from agentchaos.workdirs import work_dirs, work_host

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    host = work_host()
    left = tmp_path / "work" / f"live-{host}-{dead.pid}-abcd1234"
    (left / "services").mkdir(parents=True)
    alive = tmp_path / "work" / f"bench-{host}-{os.getppid()}-efgh5678"  # a running process
    alive.mkdir()
    # Another container or machine on a shared data dir: its pids are not ours to check.
    elsewhere = tmp_path / "work" / f"bench-otherhost-{dead.pid}-ijkl9012"
    elsewhere.mkdir()
    huge = tmp_path / "work" / f"live-{host}-99999999999999999999-x"  # os.kill overflows
    huge.mkdir()
    other = tmp_path / "work" / "notes"  # not a work folder: left alone
    other.mkdir()
    with work_dirs(tmp_path, "bench") as work:
        assert not left.exists()
        assert alive.exists() and elsewhere.exists() and huge.exists() and other.exists()
        assert work.services.parent.name.startswith(f"bench-{host}-{os.getpid()}-")
    assert not work.services.parent.exists()


def test_a_lock_that_is_never_released_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only "already exists" means progress; a held lock is retried twice, not ~110 times."""
    from sqlalchemy.exc import OperationalError

    from agentchaos.results import store as store_module

    calls = {"n": 0}

    def locked(bind: object, **kwargs: object) -> None:
        calls["n"] += 1
        raise OperationalError("CREATE TABLE", {}, Exception("database is locked"))

    monkeypatch.setattr(store_module.metadata, "create_all", locked)
    with pytest.raises(OperationalError, match="locked"):
        ResultsStore(tmp_path / "results.db")
    assert calls["n"] == 3
