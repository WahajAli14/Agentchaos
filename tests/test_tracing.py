"""Tracing: spans per run and per proxied call, with no secrets in attributes."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agentchaos import tracing
from agentchaos.engine import Engine, RunConfig, canonical_record
from agentchaos.live import run_live
from tests.test_live import FAKE_KEY, NaiveModel


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing.configure(provider)
    yield exporter
    tracing.configure(None)


CONFIG = RunConfig(
    "trace",
    seed=42,
    fault_type="timeout_after_commit",
    target_step="create_invoice",
    controls=("idempotency",),
)


async def test_one_trace_per_run_with_a_span_per_proxied_call(
    engine: Engine, spans: InMemorySpanExporter
) -> None:
    summary = await engine.run(CONFIG)
    finished = spans.get_finished_spans()
    root = next(s for s in finished if s.name == "agentchaos.run")
    calls = [s for s in finished if s.name == "agentchaos.proxy.send"]
    assert root.attributes is not None
    assert root.attributes["agentchaos.run_id"] == summary.run_id
    assert root.attributes["agentchaos.classification"] == "verified_recovery"
    assert root.attributes["agentchaos.controls"] == "idempotency"
    assert len(calls) == 6  # five steps plus the retried invoice
    assert all(s.parent is not None and s.parent.span_id == root.context.span_id for s in calls)
    faulted = [s for s in calls if s.attributes and s.attributes["agentchaos.fault_injected"]]
    assert len(faulted) == 1
    assert faulted[0].attributes is not None
    assert faulted[0].attributes["agentchaos.step"] == "create_invoice"
    assert faulted[0].attributes["agentchaos.timed_out"] is True
    # Request headers (the idempotency key) are never recorded on spans.
    rendered = repr([dict(s.attributes or {}) for s in finished])
    assert "idem_" not in rendered and "Idempotency" not in rendered


async def test_llm_spans_carry_model_and_tokens_but_no_key_or_content(
    engine: Engine, spans: InMemorySpanExporter
) -> None:
    await run_live(engine, NaiveModel(), RunConfig("live", seed=42, mode="live"))
    llm = [s for s in spans.get_finished_spans() if s.name == "agentchaos.llm.chat"]
    assert len(llm) == 6
    assert llm[0].attributes is not None
    assert llm[0].attributes["gen_ai.request.model"] == "naive-v1"
    assert llm[0].attributes["gen_ai.usage.input_tokens"] == 200
    rendered = repr([dict(s.attributes or {}) for s in spans.get_finished_spans()])
    assert FAKE_KEY not in rendered and "cust_acme" not in rendered


async def test_tracing_does_not_change_the_canonical_record(
    engine: Engine, spans: InMemorySpanExporter
) -> None:
    traced = await engine.run(CONFIG)
    tracing.configure(None)
    untraced = await engine.run(CONFIG)
    assert canonical_record(engine.store, traced.run_id) == canonical_record(
        engine.store, untraced.run_id
    )


def test_setup_is_off_without_an_endpoint_or_a_reachable_collector() -> None:
    assert tracing.setup_tracing(None) is False
    assert tracing.setup_tracing("http://127.0.0.1:1") is False
    assert isinstance(tracing.get_tracer().start_span("x").get_span_context().trace_id, int)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:99999",
        "http://localhost:abc",
        "http://[::1",
        "http://collector..local:4317",
    ],
)
def test_a_malformed_endpoint_turns_tracing_off_instead_of_raising(endpoint: str) -> None:
    # The API factory calls setup_tracing at startup. urlparse raises ValueError
    # for a bad port or bracket, and the connect raises UnicodeError (a ValueError)
    # for a hostname IDNA cannot encode, so a typo in an optional .env value
    # stopped the server from starting.
    assert tracing.setup_tracing(endpoint) is False


def _capture_exports(
    monkeypatch: pytest.MonkeyPatch, module: object
) -> tuple[InMemorySpanExporter, list[str | None]]:
    """Swap the OTLP exporter for an in-memory one; record the endpoint asked for."""
    exporter, asked = InMemorySpanExporter(), []

    def setup(endpoint: str | None) -> bool:
        asked.append(endpoint)
        return tracing.setup_tracing(endpoint, exporter=exporter)

    monkeypatch.setattr(module, "setup_tracing", setup)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.test:4317")
    return exporter, asked


def test_a_live_batch_exports_its_llm_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from agentchaos import live
    from agentchaos.config import get_settings
    from agentchaos.llm_pool import ProviderPool
    from tests.test_live import FreshNaiveModel

    exporter, asked = _capture_exports(monkeypatch, live)
    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTCHAOS_LIVE_MODE_ENABLED", "true")
    monkeypatch.setattr(
        ProviderPool,
        "from_settings",
        classmethod(lambda cls, s, c: cls.from_providers([FreshNaiveModel()])),
    )

    async def no_probe(self: ProviderPool) -> None:
        return None

    monkeypatch.setattr(ProviderPool, "health_check", no_probe)
    monkeypatch.setattr(sys, "argv", ["live", "smoke", "--runs", "1", "--provider", "fake"])
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as done:
            live.main()
    finally:
        get_settings.cache_clear()
        tracing.configure(None)
    assert done.value.code == 0
    assert asked == ["http://collector.test:4317"]
    names = [span.name for span in exporter.get_finished_spans()]
    # Exported before the process exits: one root per run, and the LLM calls.
    assert names.count("agentchaos.run") == 6
    assert "agentchaos.llm.chat" in names


def test_a_benchmark_from_the_command_line_exports_its_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from agentchaos import bench
    from agentchaos.config import get_settings

    exporter, asked = _capture_exports(monkeypatch, bench)
    monkeypatch.setattr(sys, "argv", ["bench", "--seeds", "1", "--data-dir", str(tmp_path)])
    get_settings.cache_clear()
    try:
        bench.main()
    finally:
        get_settings.cache_clear()
        tracing.configure(None)
    assert asked == ["http://collector.test:4317"]
    names = [span.name for span in exporter.get_finished_spans()]
    assert names.count("agentchaos.run") == 24
