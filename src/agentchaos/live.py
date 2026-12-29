"""Live-mode runner: a real LLM agent against the fault proxy.

    python -m agentchaos.live smoke --runs 3
    python -m agentchaos.live replay data/traces/run_000123.json --controls all
    python -m agentchaos.live report

Smoke runs are a demonstration, not a measurement. With n this small no rate or
percentage is reported, and results are always shown per model.
"""

import argparse
import asyncio
import json
import sys
from collections import Counter
from contextlib import ExitStack
from itertools import product
from pathlib import Path
from typing import Any

import httpx

from agentchaos.bench import ALL_CONTROLS, positive_int
from agentchaos.config import Settings, get_settings
from agentchaos.engine import Engine, RunConfig, RunSummary
from agentchaos.faults import LIVE_FAULT_TYPES
from agentchaos.interfaces import CallNext, WorkflowSpec
from agentchaos.live_agent import LiveAgent, ReplayAgent
from agentchaos.llm import LLMProvider
from agentchaos.llm_pool import ProviderPool
from agentchaos.metrics import AGENT_CRASHED, PROVIDER_ABORTED, controls_label, live_exclusions
from agentchaos.proxy import Recorder
from agentchaos.results.store import ResultsStore
from agentchaos.results.verdicts import verdict
from agentchaos.services.cluster import ServiceCluster
from agentchaos.tracing import setup_tracing, shutdown_tracing
from agentchaos.workdirs import work_dirs

SMOKE_CONTROLS: tuple[tuple[str, ...], ...] = ((), ALL_CONTROLS)
EXCLUDED = "excluded:"
EXCLUSION_PHRASES = {
    PROVIDER_ABORTED: "cut short by the provider",
    AGENT_CRASHED: "ended by a harness crash",
}


def save_trace(
    traces_dir: Path, summary: RunSummary, config: RunConfig, provider: LLMProvider
) -> Path:
    traces_dir.mkdir(parents=True, exist_ok=True)
    path = traces_dir / f"{summary.run_id}.json"
    path.write_text(
        json.dumps(
            {
                "run_id": summary.run_id,
                "provider": provider.name,
                "model": provider.model,
                "seed": config.seed,
                "fault_type": config.fault_type,
                "target_step": summary.target_step,
                "controls": list(config.controls),
                "trace": summary.trace,
            },
            indent=2,
        )
    )
    return path


async def run_live(
    engine: Engine, provider: LLMProvider, config: RunConfig, traces_dir: Path | None = None
) -> RunSummary:
    def factory(spec: WorkflowSpec, send: CallNext, recorder: Recorder, run_id: str) -> LiveAgent:
        return LiveAgent(provider, spec, send, recorder, run_id)

    summary = await engine.run(config, agent_factory=factory, provider=provider.config)
    if traces_dir is not None:
        save_trace(traces_dir, summary, config, provider)
    return summary


async def replay_trace(
    engine: Engine, recorded: dict[str, Any], controls: tuple[str, ...], batch_id: str | None = None
) -> RunSummary:
    """Re-run a recorded live run's decisions, without an LLM, under `controls`."""
    config = RunConfig(
        scenario=f"replay/{recorded['run_id']}/{controls_label(controls)}",
        seed=recorded["seed"],
        fault_type=recorded["fault_type"],
        target_step=recorded["target_step"],
        controls=controls,
        batch_id=batch_id,
        mode="replay",
    )

    def factory(spec: WorkflowSpec, send: CallNext, recorder: Recorder, run_id: str) -> ReplayAgent:
        return ReplayAgent(recorded["trace"], spec, send, recorder, run_id)

    return await engine.run(config, agent_factory=factory)


async def smoke(
    settings: Settings,
    runs: int,
    provider_name: str | None = None,
    first_seed: int | None = None,
) -> int:
    if not settings.live_mode_enabled:
        print("Live mode is off. Set AGENTCHAOS_LIVE_MODE_ENABLED=true in .env.", file=sys.stderr)
        return 2
    data_dir = settings.data_dir
    # Seeds pick the order and the faulted step; new seeds sample new cases.
    start_seed = settings.default_seed if first_seed is None else first_seed
    async with httpx.AsyncClient() as http:
        pool = ProviderPool.from_settings(settings, http)
        if provider_name is not None:
            problem = pool.only(provider_name)
            if problem is not None:
                print(problem, file=sys.stderr)
                return 2
        await pool.health_check()
        for row in pool.status():
            state = "healthy" if row["healthy"] else row["reason"]
            print(f"  provider {row['name']}: {state}")
        # Healthy is enough to start: a per-minute limit or a short quota met at
        # the health check is waited out by the first select_or_wait below.
        if not any(member.healthy for member in pool.members):
            print(
                "No healthy LLM provider. Put one provider key in .env "
                "(GROQ_API_KEY is the default) or start Ollama.",
                file=sys.stderr,
            )
            return 2
        store = ResultsStore(settings.results_db_path)
        # Closed in reverse: engine, cluster, then the work folder is removed.
        cleanup = ExitStack()
        tally: dict[tuple[str, str, str], Counter[str]] = {}
        try:
            work = cleanup.enter_context(work_dirs(data_dir, "live"))
            cluster = ServiceCluster(work.services, seed=settings.default_seed)
            cleanup.callback(cluster.close)
            engine = Engine(cluster, store, work.control)
            cleanup.callback(engine.close)
            batch_id = store.reserve_batch_id("live")
            # One loop, so that running out of providers ends the whole batch.
            for fault_type, controls, k in product(LIVE_FAULT_TYPES, SMOKE_CONTROLS, range(runs)):
                label = controls_label(controls)
                # One provider per run; a failed provider is skipped next time.
                provider = await pool.select_or_wait()
                if provider is None:
                    print("  no healthy provider left; stopping", file=sys.stderr)
                    break
                model = f"{provider.name}/{provider.model}"
                summary = await run_live(
                    engine,
                    provider,
                    RunConfig(
                        scenario=f"live/{fault_type}/{label}",
                        seed=start_seed + k,
                        fault_type=fault_type,
                        controls=controls,
                        batch_id=batch_id,
                        mode="live",
                    ),
                    data_dir / "traces",
                )
                outcome = judged_outcome(store, summary)
                # The same rule every report uses (D46, D61): excluded runs are
                # listed, but never counted in n.
                excluded = live_exclusions(store, summary.run_id).get(summary.run_id)
                counts = tally.setdefault((model, fault_type, label), Counter())
                if excluded is None:
                    counts[outcome] += 1
                else:
                    counts[f"{EXCLUDED}{excluded}"] += 1
                    outcome = f"{excluded} ({outcome} in the databases), excluded"
                print(f"  {summary.run_id} {model} {fault_type} [{label}] -> {outcome}")
        finally:
            cleanup.close()
            store.close()
    if not tally:
        # Healthy at the check, but no provider could serve (e.g. a daily quota).
        print(f"no run could be started; batch {batch_id} is empty", file=sys.stderr)
        for event in pool.failover_log():
            print(f"  skipped {event['skipped']} ({event['reason']})", file=sys.stderr)
        return 2
    print(f"\nbatch {batch_id}; results are per model and never combined across models")
    for (model, fault_type, label), counts in tally.items():
        counted = {k: v for k, v in counts.items() if not k.startswith(EXCLUDED)}
        n = sum(counted.values())
        detail = ", ".join(f"{name} {count}" for name, count in sorted(counted.items()))
        print(f"  {model}  {fault_type:<22}{label:<40}{detail or 'no counted runs'}")
        note = f"    smoke test, n={n}, not statistically meaningful"
        for reason, phrase in EXCLUSION_PHRASES.items():
            if counts[f"{EXCLUDED}{reason}"]:
                note += f"; {counts[f'{EXCLUDED}{reason}']} more {phrase}, excluded"
        print(note)
    for event in pool.failover_log():
        print(f"  failover: skipped {event['skipped']} ({event['reason']}) -> {event['chosen']}")
    if pool.rate_limit_wait_s:
        print(f"  waited {pool.rate_limit_wait_s:.0f} s between runs for per-minute rate limits")
    return 0


def judged_outcome(store: ResultsStore, summary: RunSummary) -> str:
    """A finished run's outcome as every report counts it (D67)."""
    judged = verdict(store, summary.run_id)
    return (judged.current if judged else None) or summary.state.value


async def replay(settings: Settings, trace_file: Path, controls: tuple[str, ...]) -> int:
    store = ResultsStore(settings.results_db_path)
    with work_dirs(settings.data_dir, "replay") as work:
        cluster = ServiceCluster(work.services, seed=settings.default_seed)
        engine = Engine(cluster, store, work.control)
        try:
            summary = await replay_trace(engine, json.loads(trace_file.read_text()), controls)
            outcome = judged_outcome(store, summary)
        finally:
            engine.close()
            cluster.close()
            store.close()
    print(f"{summary.run_id} replay [{controls_label(controls)}] -> {outcome}")
    print(summary.explanation)
    return 0


SHORT_OUTCOMES = {
    "verified_recovery": "verified",
    "partial_recovery": "partial",
    "manual_intervention_required": "manual",
    "undetected_violation": "undetected",
    "indeterminate": "indeterminate",
}


def seed_ranges(seeds: set[int]) -> str:
    """Compact seed list, e.g. {42, 43, 44, 100} -> '42-44, 100'."""
    parts: list[str] = []
    ordered = sorted(seeds)
    i = 0
    while i < len(ordered):
        j = i
        while j + 1 < len(ordered) and ordered[j + 1] == ordered[j] + 1:
            j += 1
        parts.append(str(ordered[i]) if i == j else f"{ordered[i]}-{ordered[j]}")
        i = j + 1
    return ", ".join(parts)


def live_report(store: ResultsStore) -> str:
    """Markdown tables of every stored live run, one table per model.

    Counts come straight from the results database. Models are never combined,
    and runs a provider cut short are excluded and counted separately.
    """
    from agentchaos.metrics import OUTCOME_COLUMNS, live_model_stats

    lines: list[str] = []
    for model in live_model_stats(store):
        # Coverage counts only the runs that are counted (excluded runs cover nothing).
        names = model["batches"]
        coverage = (
            f"{model['runs']} runs in {len(names)} batches ({', '.join(names)}), "
            f"seeds {seed_ranges(set(model['seeds']))}."
            if names
            else f"{model['runs']} runs in 0 batches."
        )
        lines += [
            f"#### `{model['provider']}/{model['model']}`",
            "",
            f"{coverage} Each row is a smoke test, not statistically meaningful.",
        ]
        if model["model_output_error_runs"]:
            lines.append(
                f"{model['model_output_error_runs']} of these runs ended when the provider "
                "rejected the model's own output (malformed tool call); they count as agent "
                "results."
            )
        if model["provider_aborted_runs"]:
            lines.append(
                f"{model['provider_aborted_runs']} more runs were cut short by the provider "
                "and are excluded."
            )
        if model["agent_crashed_runs"]:
            lines.append(
                f"{model['agent_crashed_runs']} more runs ended when the harness crashed "
                "and are excluded."
            )
        if model["fault_not_fired_runs"]:
            lines.append(
                f"{model['fault_not_fired_runs']} of these runs had a fault that never fired "
                "(no call to the faulted step was accepted); they are counted, but did not "
                "face the fault (D68)."
            )
        if model["rejudged"]:
            changed = ", ".join(
                f"`{r['run_id']}` ({r['stored']} -> {r['current']}: {', '.join(r['invariants'])})"
                for r in model["rejudged"]
            )
            lines.append(
                f"{model['rejudged_runs']} runs were judged again by invariants added after "
                f"they were recorded and are counted by the current verdict; the stored "
                f"verdict is kept (D67): {changed}."
            )
        header = " | ".join(SHORT_OUTCOMES.get(name, name) for name in OUTCOME_COLUMNS)
        lines += [
            "",
            f"| Fault | Controls | n | {header} |",
            "|---|---|---|" + "---|" * len(OUTCOME_COLUMNS),
        ]
        for cell in model["scenarios"]:
            counts = " | ".join(str(cell["outcomes"][name]) for name in OUTCOME_COLUMNS)
            lines.append(
                f"| `{cell['fault_type']}` | {cell['controls']} | {cell['runs']} | {counts} |"
            )
        lines.append("")
        steps = model["controls_off_by_step"]
        if steps:
            lines += [
                "Controls off, by the step the fault hit:",
                "",
                f"| Fault | Step | n | {header} |",
                "|---|---|---|" + "---|" * len(OUTCOME_COLUMNS),
            ]
            for row in steps:
                counts = " | ".join(str(row["outcomes"][name]) for name in OUTCOME_COLUMNS)
                lines.append(
                    f"| `{row['fault_type']}` | `{row['step']}` | {row['runs']} | {counts} |"
                )
            lines.append("")
    return "\n".join(lines) if lines else NO_LIVE_RUNS


NO_LIVE_RUNS = "No live runs stored."
REPORT_START, REPORT_END = "<!-- live-report:start -->", "<!-- live-report:end -->"


def splice_report(document: str, report: str) -> str:
    """Replace the text between the live-report markers with a fresh report."""
    start, end = document.find(REPORT_START), document.find(REPORT_END)
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"markers {REPORT_START} ... {REPORT_END} not found")
    return document[: start + len(REPORT_START)] + "\n" + report + "\n" + document[end:]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    smoke_cmd = commands.add_parser("smoke", help="live runs per fault, controls off and on")
    smoke_cmd.add_argument("--runs", type=positive_int, default=3)
    smoke_cmd.add_argument(
        "--provider", default=None, help="use only this provider (default: by priority)"
    )
    smoke_cmd.add_argument(
        "--seed", type=int, default=None, help="first seed (default: AGENTCHAOS_DEFAULT_SEED)"
    )
    replay_cmd = commands.add_parser("replay", help="replay a recorded trace without an LLM")
    replay_cmd.add_argument("trace", type=Path)
    replay_cmd.add_argument("--controls", default="none", help="none | all | comma-separated")
    report_cmd = commands.add_parser(
        "report", help="markdown tables of all stored live runs, per model"
    )
    report_cmd.add_argument(
        "--write", type=Path, default=None, help="update this file between the report markers"
    )
    args = parser.parse_args()
    settings = get_settings()
    if args.command != "report":
        # Live runs (and their LLM calls) and replays are traced like any run.
        setup_tracing(settings.otel_exporter_otlp_endpoint)
        try:
            _run_command(args, settings)
        finally:
            shutdown_tracing()
        return
    _report(args, settings)


def _report(args: argparse.Namespace, settings: Settings) -> None:
    # Reading never creates a results database (data/ is not in git).
    report = NO_LIVE_RUNS
    if settings.results_db_path.exists():
        store = ResultsStore(settings.results_db_path)
        try:
            report = live_report(store)
        finally:
            store.close()
    if args.write is None:
        print(report)
        return
    if report == NO_LIVE_RUNS:
        # A fresh checkout has no results database: refreshing from it would
        # wipe the published tables.
        print(
            f"no live runs stored in {settings.results_db_path}; {args.write} left unchanged",
            file=sys.stderr,
        )
        raise SystemExit(1)
    args.write.write_text(splice_report(args.write.read_text(), report))
    print(f"updated {args.write}")


def _run_command(args: argparse.Namespace, settings: Settings) -> None:
    if args.command == "smoke":
        raise SystemExit(asyncio.run(smoke(settings, args.runs, args.provider, args.seed)))
    controls: tuple[str, ...]
    if args.controls == "none":
        controls = ()
    elif args.controls == "all":
        controls = ALL_CONTROLS
    else:
        controls = tuple(args.controls.split(","))
    raise SystemExit(asyncio.run(replay(settings, args.trace, controls)))


if __name__ == "__main__":
    main()
