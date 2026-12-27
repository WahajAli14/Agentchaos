import logging
import subprocess
from pathlib import Path

import pytest

from agentchaos.config import Settings, log_provider_statuses, mask_secret

REPO = Path(__file__).resolve().parents[1]
FAKE_KEY = "gsk_test0000000000000000abcd1234"  # not a real key
ENV_KEYS = [
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "OLLAMA_BASE_URL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "AGENTCHAOS_ENV",
    "AGENTCHAOS_DEFAULT_SEED",
    "AGENTCHAOS_LIVE_MODE_ENABLED",
]


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def settings() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_mask_secret() -> None:
    assert mask_secret(FAKE_KEY) == "gsk_****1234"
    assert mask_secret("abcdefghijklmnop") == "****mnop"
    assert mask_secret("short") == "****"
    assert mask_secret("") == ""
    assert mask_secret(None) == ""


def test_blank_keys_disable_providers_without_error(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("GROQ_API_KEY", "")
    clean_env.setenv("MISTRAL_API_KEY", "   ")
    statuses = {s.name: s for s in settings().provider_statuses()}
    assert not statuses["groq"].enabled
    assert statuses["groq"].reason == "disabled: no key"
    assert not statuses["mistral"].enabled
    assert not statuses["ollama"].enabled


def test_key_value_never_appears_in_repr_dump_or_logs(
    clean_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clean_env.setenv("GROQ_API_KEY", FAKE_KEY)
    s = settings()
    statuses = {st.name: st for st in s.provider_statuses()}
    assert statuses["groq"].enabled
    assert statuses["groq"].masked_key == "gsk_****1234"
    with caplog.at_level(logging.INFO, logger="agentchaos.config"):
        log_provider_statuses(s)
    rendered = "\n".join([repr(s), str(s), s.model_dump_json(), repr(statuses), caplog.text])
    assert FAKE_KEY not in rendered
    assert "provider mistral disabled: no key" in caplog.text


def test_defaults(clean_env: pytest.MonkeyPatch) -> None:
    s = settings()
    assert s.default_seed == 42
    assert s.live_mode_enabled is False
    assert s.results_db_path.name == "results.db"


def test_env_example_has_exactly_the_contract_keys() -> None:
    lines = (REPO / ".env.example").read_text().splitlines()
    keys = [line.split("=", 1)[0] for line in lines if line and not line.startswith("#")]
    assert keys == ENV_KEYS
    for line in lines:
        if line.endswith("_API_KEY=") or "_API_KEY=" not in line:
            continue
        pytest.fail(f".env.example must not contain a key value: {line.split('=')[0]}")


def test_dotenv_is_git_ignored_and_example_is_not() -> None:
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    ignored = subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=REPO, check=False)
    assert ignored.returncode == 0, ".env must be ignored"
    tracked_or_addable = subprocess.run(
        ["git", "add", "--dry-run", ".env.example"], cwd=REPO, check=False, capture_output=True
    )
    assert tracked_or_addable.returncode == 0, ".env.example must be committable"


async def test_endpoint_credentials_never_reach_logs_or_the_settings_api(
    clean_env: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # An OTLP endpoint can carry userinfo (https://user:token@host). /api/settings
    # says "non-secret settings only", and tracing logs the endpoint it uses.
    import httpx
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from agentchaos import tracing
    from agentchaos.api import create_app
    from agentchaos.config import get_settings, redact_url
    from agentchaos.results.store import ResultsStore

    secret = "s3cr3t-token-value"
    endpoint = f"https://svc:{secret}@127.0.0.1:1"
    assert redact_url(endpoint) == "https://****"
    assert redact_url("http://localhost:4317") == "http://localhost:4317"
    assert redact_url(None) is None
    # Forms urlsplit misreads: no scheme, and reserved characters in the password.
    for leaky in (
        f"svc:{secret}@collector:4317",
        f"https://u:{secret}#x@host:1",
        f"https://u:{secret}?x@host:1",
        f"https://u:{secret}/x@host:4317",
        f"https://host:1/?api_key={secret}",
        f"https://host:1/v1?a=b@c&token={secret}",
        f"https://host:1/v1#tok={secret}?x",
        f"https://u:{secret}#x@host:1/v1?q=1",
    ):
        assert secret not in (redact_url(leaky) or ""), leaky
    # Anything that may hold a secret is shown as the scheme alone.
    assert redact_url(f"svc:{secret}@collector:4317") == "****"
    assert redact_url(f"https://host:1/v1?api_key={secret}") == "https://****"

    clean_env.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    get_settings.cache_clear()
    caplog.set_level(logging.INFO)
    try:
        tracing.setup_tracing(endpoint)
        tracing.setup_tracing(endpoint, exporter=InMemorySpanExporter())
        store = ResultsStore(tmp_path / "results" / "results.db")
        app = create_app(store, web_dist=Path("/nonexistent"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://api"
        ) as client:
            body = (await client.get("/api/settings")).text
    finally:
        tracing.configure(None)
        get_settings.cache_clear()
    assert secret not in body
    assert "https://****" in body
    assert secret not in caplog.text


def test_tracing_refuses_an_endpoint_that_carries_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The OTLP exporter keeps the raw endpoint and logs it on export errors, and
    # gRPC cannot authenticate with userinfo, so such an endpoint only leaks.
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from agentchaos import tracing

    caplog.set_level(logging.INFO)
    secret = "s3cr3t-token-value"
    for endpoint in (f"https://svc:{secret}@127.0.0.1:1", f"svc:{secret}@127.0.0.1:1"):
        assert tracing.setup_tracing(endpoint) is False
    assert "OTEL_EXPORTER_OTLP_HEADERS" in caplog.text
    assert secret not in caplog.text
    # A custom exporter (tests) is still accepted; the endpoint is only logged.
    try:
        assert tracing.setup_tracing(None, exporter=InMemorySpanExporter()) is True
    finally:
        tracing.configure(None)


def test_the_otlp_exporter_uses_tls_for_an_https_endpoint() -> None:
    # tracing passes insecure=True; the exporter must still use TLS for https://,
    # or credentials sent in OTEL_EXPORTER_OTLP_HEADERS would travel in clear text.
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    secure = OTLPSpanExporter(endpoint="https://collector.example:4317", insecure=True)
    plain = OTLPSpanExporter(endpoint="http://collector.example:4317", insecure=True)
    try:
        assert secure._insecure is False
        assert plain._insecure is True
    finally:
        secure.shutdown()
        plain.shutdown()
