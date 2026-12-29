"""LLM provider client, live agent loop and trace replay. No real provider is called."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from agentchaos.config import Settings
from agentchaos.engine import Engine, RunConfig, canonical_record
from agentchaos.live import replay_trace, run_live, save_trace
from agentchaos.live_agent import TOOLS, believed_outcome
from agentchaos.llm import (
    LLMError,
    LLMOutputError,
    LLMResponse,
    OpenAICompatibleProvider,
    ProviderConfig,
    ToolCall,
    billed_cost_usd,
    estimated_cost_usd,
    load_provider_configs,
    select_provider,
)
from agentchaos.results.states import Classification

FAKE_KEY = "gsk_test0000000000000000abcd1234"  # not a real key
PRICED = ProviderConfig(
    "groq",
    1,
    "test-model",
    True,
    True,
    base_url="https://llm.test/v1",
    key_env="GROQ_API_KEY",
    price_input_per_mtok=0.15,
    price_output_per_mtok=0.60,
)
UNPRICED = ProviderConfig("mistral", 2, "m", True, True, base_url="https://m.test/v1")
URL = "https://llm.test/v1/chat/completions"


def completion(tool: str | None = None, content: str | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool:
        message["tool_calls"] = [
            {"id": "c1", "type": "function", "function": {"name": tool, "arguments": '{"a": 1}'}}
        ]
    return {
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }


def provider(client: httpx.AsyncClient, sleeps: list[float]) -> OpenAICompatibleProvider:
    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return OpenAICompatibleProvider(
        PRICED, "https://llm.test/v1", SecretStr(FAKE_KEY), client, sleep=sleep
    )


# --- provider client -------------------------------------------------------


@respx.mock
async def test_chat_parses_tool_calls_and_usage_and_sends_bearer_key() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=completion("create_order")))
    async with httpx.AsyncClient() as client:
        reply = await provider(client, []).chat([{"role": "user", "content": "hi"}], [{"x": 1}])
    assert reply.tool_calls == (ToolCall("c1", "create_order", {"a": 1}),)
    assert (reply.prompt_tokens, reply.completion_tokens) == (100, 20)
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    body = json.loads(sent.content)
    assert body["model"] == "test-model" and body["tools"] == [{"x": 1}]


@respx.mock
async def test_retries_with_exponential_backoff_then_succeeds() -> None:
    respx.post(URL).mock(
        side_effect=[
            httpx.Response(429),
            httpx.ConnectTimeout("slow"),
            httpx.Response(200, json=completion(content="done")),
        ]
    )
    sleeps: list[float] = []
    async with httpx.AsyncClient() as client:
        reply = await provider(client, sleeps).chat([], [])
    assert reply.content == "done" and reply.tool_calls == ()
    assert sleeps == [2.0, 4.0]


@respx.mock
async def test_gives_up_after_bounded_attempts_without_leaking_the_key() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(503))
    sleeps: list[float] = []
    async with httpx.AsyncClient() as client:
        llm = provider(client, sleeps)
        with pytest.raises(LLMError) as error:
            await llm.chat([], [])
    assert route.call_count == 6 and sleeps == [2.0, 4.0, 8.0, 16.0, 32.0]
    assert "HTTP 503 after 6 attempts" in str(error.value)
    assert FAKE_KEY not in str(error.value) and FAKE_KEY not in repr(llm.__dict__)


@respx.mock
async def test_auth_error_is_not_retried() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(401, text="invalid api key"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMError, match="HTTP 401"):
            await provider(client, []).chat([], [])
    assert route.call_count == 1


@respx.mock
async def test_malformed_tool_call_is_a_model_failure_not_a_provider_one() -> None:
    body = {
        "error": {
            "message": "Failed to parse tool call arguments as JSON",
            "code": "tool_use_failed",
        }
    }
    route = respx.post(URL).mock(return_value=httpx.Response(400, json=body))
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMOutputError, match="tool_use_failed"):
            await provider(client, []).chat([], [])
    assert route.call_count == 1
    respx.post(URL).mock(return_value=httpx.Response(400, json={"error": {"code": "bad"}}))
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMError) as error:
            await provider(client, []).chat([], [])
    assert not isinstance(error.value, LLMOutputError)


def test_costs_are_two_separate_fields() -> None:
    assert estimated_cost_usd(PRICED, 1_000_000, 500_000) == pytest.approx(0.15 + 0.30)
    assert billed_cost_usd(PRICED, 1_000_000, 500_000) == 0.0  # free tier: nothing charged
    assert estimated_cost_usd(UNPRICED, 1000, 1000) is None  # unknown, never guessed


def test_provider_file_has_no_secrets_and_groq_first() -> None:
    configs = load_provider_configs()
    assert configs[0].name == "groq"
    assert {c.name for c in configs} == {"groq", "mistral", "openrouter", "gemini", "ollama"}
    assert all(c.model for c in configs)


def settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for name in ("GROQ_API_KEY", "MISTRAL_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.test:11434")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)  # type: ignore[call-arg]


@respx.mock
async def test_selects_first_keyed_provider_else_ollama_else_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tags = respx.get("http://ollama.test:11434/api/tags")
    async with httpx.AsyncClient() as client:
        keyed = await select_provider(settings(monkeypatch, MISTRAL_API_KEY=FAKE_KEY), client)
        assert keyed is not None and keyed.name == "mistral"
        both = await select_provider(
            settings(monkeypatch, MISTRAL_API_KEY=FAKE_KEY, GROQ_API_KEY=FAKE_KEY), client
        )
        assert both is not None and both.name == "groq"

        tags.mock(return_value=httpx.Response(200, json={"models": []}))
        local = await select_provider(settings(monkeypatch), client)
        assert local is not None and local.name == "ollama"

        tags.mock(side_effect=httpx.ConnectError("down"))
        assert await select_provider(settings(monkeypatch), client) is None


def test_believed_outcome_parsing() -> None:
    assert believed_outcome("All done.\nRESULT: SUCCESS") == "success"
    assert believed_outcome("result: failed") == "failed"
    assert believed_outcome("I think it worked") == "unknown"
    assert believed_outcome(None) == "unknown"
    # The verdict is the final RESULT line, even if the summary quotes the other one.
    text = "I aimed for RESULT: SUCCESS, but billing stayed down.\nRESULT: FAILED"
    assert believed_outcome(text) == "failed"


def test_tool_schemas_are_valid_function_definitions() -> None:
    for tool in TOOLS:
        schema = tool.schema()
        assert schema["type"] == "function"
        assert schema["function"]["parameters"]["required"] == list(tool.properties)


# --- live agent loop with a scripted stand-in for the model ----------------


class NaiveModel:
    """Stands in for an LLM: follows the instructions and retries a failed call once."""

    name = "fake"
    model = "naive-v1"
    config = ProviderConfig(
        "fake", 1, "naive-v1", True, True, price_input_per_mtok=0.15, price_output_per_mtok=0.60
    )

    def __init__(self) -> None:
        self.ids: dict[str, str] = {}
        self.plan = [
            "create_order",
            "reserve_inventory",
            "create_invoice",
            "confirm_order",
            "send_notification",
        ]
        self.position = 0
        self.retried = False
        self.order: dict[str, Any] = {}
        self.calls = 0

    def _arguments(self, tool: str) -> dict[str, Any]:
        o, ids = self.order, self.ids
        return {
            "create_order": dict(o),
            "reserve_inventory": {
                "order_id": ids.get("ord"),
                "sku": o["sku"],
                "quantity": o["quantity"],
            },
            "create_invoice": {
                "order_id": ids.get("ord"),
                "amount_cents": o["quantity"] * o["unit_price_cents"],
            },
            "confirm_order": {
                "order_id": ids.get("ord"),
                "reservation_id": ids.get("res"),
                "invoice_id": ids.get("inv"),
            },
            "send_notification": {"order_id": ids.get("ord"), "message": "Order confirmed"},
        }[tool]

    async def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> LLMResponse:
        self.calls += 1
        last = messages[-1]
        if last["role"] == "user":
            self.order = json.loads(last["content"].split(": ", 1)[1])
        else:
            result = json.loads(last["content"])
            if "error" in result or result.get("status", 500) >= 300:
                if self.retried:
                    return self._say("Could not complete the order.\nRESULT: FAILED")
                self.retried = True
            else:
                self.retried = False
                body = result["body"]
                if isinstance(body, dict) and "id" in body:
                    self.ids[body["id"].split("_")[0]] = body["id"]
                self.position += 1
        if self.position >= len(self.plan):
            return self._say("Order processed.\nRESULT: SUCCESS")
        tool = self.plan[self.position]
        call = {
            "id": f"c{self.calls}",
            "type": "function",
            "function": {"name": tool, "arguments": json.dumps(self._arguments(tool))},
        }
        return LLMResponse(
            None,
            (ToolCall(f"c{self.calls}", tool, self._arguments(tool)),),
            200,
            30,
            {"role": "assistant", "content": None, "tool_calls": [call]},
        )

    @staticmethod
    def _say(text: str) -> LLMResponse:
        return LLMResponse(text, (), 200, 30, {"role": "assistant", "content": text})


def live_config(controls: tuple[str, ...] = (), fault: str = "timeout_after_commit") -> RunConfig:
    return RunConfig(
        "live",
        seed=42,
        fault_type=fault,
        target_step="create_invoice",
        controls=controls,
        mode="live",
    )


async def test_live_run_records_model_tokens_cost_and_real_latency(engine: Engine) -> None:
    model = NaiveModel()
    summary = await run_live(engine, model, live_config())
    # The same failure the scripted agent shows: retry after a lost response.
    assert summary.classification is Classification.UNDETECTED_VIOLATION
    run = engine.store.get_run(summary.run_id)
    outcome = engine.store.outcome(summary.run_id)
    assert run is not None and outcome is not None
    assert (run["mode"], run["provider"], run["model"]) == ("live", "fake", "naive-v1")
    assert outcome["llm_calls"] == model.calls == 7  # 6 tool turns + final message
    assert (outcome["prompt_tokens"], outcome["completion_tokens"]) == (1400, 210)
    assert outcome["billed_cost_usd"] == 0.0
    assert outcome["estimated_cost_usd"] == pytest.approx((1400 * 0.15 + 210 * 0.60) / 1e6)
    assert outcome["latency_ms"] is not None and outcome["latency_ms"] > 0
    assert outcome["agent_believed_outcome"] == "success"
    kinds = [e["kind"] for e in engine.store.events(summary.run_id) if e["lane"] == "agent"]
    assert kinds.count("llm_call") == 7 and "message" in kinds
    assert [t["tool"] for t in summary.trace if "tool" in t].count("create_invoice") == 2


async def test_live_run_with_controls_is_verified(engine: Engine) -> None:
    summary = await run_live(
        engine, NaiveModel(), live_config(("idempotency", "saga", "verify_after_write"))
    )
    assert summary.classification is Classification.VERIFIED_RECOVERY


async def test_live_agent_giving_up_triggers_saga(engine: Engine) -> None:
    summary = await run_live(engine, NaiveModel(), live_config(("saga",), "partial_commit"))
    assert summary.classification is Classification.PARTIAL_RECOVERY
    outcome = engine.store.outcome(summary.run_id)
    assert outcome is not None and outcome["agent_believed_outcome"] == "failed"


async def test_bad_tool_calls_are_reported_to_the_model_not_executed(engine: Engine) -> None:
    class Confused(NaiveModel):
        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(
                    None,
                    (ToolCall("a", "drop_database", {}), ToolCall("b", "create_invoice", {})),
                    1,
                    1,
                    {"role": "assistant", "content": None},
                )
            assert "unknown tool" in messages[-2]["content"]
            assert "missing arguments" in messages[-1]["content"]
            return self._say("RESULT: FAILED")

    summary = await run_live(engine, Confused(), RunConfig("live", seed=1, mode="live"))
    outcome = engine.store.outcome(summary.run_id)
    assert outcome is not None and outcome["tool_calls"] == 0
    assert engine.cluster.ground_truth().orders == []


# --- replay ----------------------------------------------------------------


async def test_trace_replay_reproduces_the_live_run_without_an_llm(
    engine: Engine, tmp_path: Path
) -> None:
    model = NaiveModel()
    config = live_config()
    live = await run_live(engine, model, config, tmp_path / "traces")
    recorded = json.loads((tmp_path / "traces" / f"{live.run_id}.json").read_text())
    assert recorded["model"] == "naive-v1" and FAKE_KEY not in json.dumps(recorded)
    calls_before = model.calls

    first = await replay_trace(engine, recorded, ())
    second = await replay_trace(engine, recorded, ())
    assert model.calls == calls_before  # no LLM involved
    assert first.classification is live.classification is Classification.UNDETECTED_VIOLATION
    assert canonical_record(engine.store, first.run_id) == canonical_record(
        engine.store, second.run_id
    )
    run = engine.store.get_run(first.run_id)
    outcome = engine.store.outcome(first.run_id)
    assert run is not None and outcome is not None
    assert run["mode"] == "replay" and outcome["llm_calls"] == 0
    assert outcome["agent_believed_outcome"] == "success"

    # Same recorded decisions, controls on: the retry is no longer triggered.
    fixed = await replay_trace(engine, recorded, ("verify_after_write",))
    assert fixed.classification is Classification.VERIFIED_RECOVERY
    skipped = [e for e in engine.store.events(fixed.run_id) if e["kind"] == "replay_skipped"]
    assert len(skipped) == 1 and skipped[0]["payload"]["tool"] == "create_invoice"

    keyed = await replay_trace(engine, recorded, ("idempotency",))
    assert keyed.classification is Classification.VERIFIED_RECOVERY


async def test_save_trace_writes_one_file_per_run(engine: Engine, tmp_path: Path) -> None:
    model = NaiveModel()
    config = RunConfig("live", seed=3, mode="live")
    summary = await run_live(engine, model, config)
    path = save_trace(tmp_path, summary, config, model)
    assert path.name == f"{summary.run_id}.json"
    assert json.loads(path.read_text())["seed"] == 3


@respx.mock
async def test_429_waits_as_long_as_the_provider_says_capped() -> None:
    respx.post(URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "12"}),
            httpx.Response(429, headers={"x-ratelimit-reset-tokens": "7.66s"}),
            httpx.Response(429, headers={"retry-after": "150"}),  # 3 tries x 60 s left
            httpx.Response(429, headers={"x-ratelimit-reset-requests": "1m26.4s"}),
            httpx.Response(200, json=completion(content="done")),
        ]
    )
    sleeps: list[float] = []
    async with httpx.AsyncClient() as client:
        await provider(client, sleeps).chat([], [])
    # max(own backoff, provider hint), never more than 60 s per wait
    assert sleeps == [12.0, 7.66, 60.0, 60.0]


@respx.mock
async def test_429_that_outlasts_every_retry_fails_at_once() -> None:
    from agentchaos.llm import LLMQuotaError

    route = respx.post(URL).mock(return_value=httpx.Response(429, headers={"retry-after": "600"}))
    sleeps: list[float] = []
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMQuotaError, match="resets in 600 s") as caught:
            await provider(client, sleeps).chat([], [])
    # A daily quota: 5 more tries of at most 60 s each cannot reach the reset.
    assert route.call_count == 1 and sleeps == []
    assert caught.value.retry_after_s == 600.0


@pytest.mark.parametrize(
    "bad",
    [
        httpx.Response(200, json={"error": {"message": "upstream overloaded", "code": 502}}),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, text="<html>gateway</html>"),
    ],
)
@respx.mock
async def test_200_without_a_completion_is_retried_as_a_provider_error(
    bad: httpx.Response,
) -> None:
    respx.post(URL).mock(side_effect=[bad, httpx.Response(200, json=completion(content="ok"))])
    sleeps: list[float] = []
    async with httpx.AsyncClient() as client:
        reply = await provider(client, sleeps).chat([], [])
    assert reply.content == "ok" and sleeps == [2.0]


@respx.mock
async def test_200_without_a_completion_every_time_raises_llm_error() -> None:
    respx.post(URL).mock(return_value=httpx.Response(200, json={"choices": []}))
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMError, match="HTTP 200 without a completion") as caught:
            await provider(client, []).chat([], [])
    assert FAKE_KEY not in str(caught.value)


@respx.mock
async def test_a_daily_reset_on_the_last_attempt_is_still_a_quota() -> None:
    from agentchaos.llm import LLMQuotaError

    respx.post(URL).mock(
        side_effect=[httpx.Response(429, headers={"retry-after": "5"})] * 5
        + [httpx.Response(429, headers={"retry-after": "80000"})]
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMQuotaError) as caught:
            await provider(client, []).chat([], [])
    assert caught.value.retry_after_s == 80000.0


@respx.mock
async def test_whether_a_429_is_a_quota_does_not_depend_on_the_attempt() -> None:
    from agentchaos.llm import LLMQuotaError

    # 61 s fits in the retries a call has: waited out on attempt 1 and on attempt 5.
    for earlier in (0, 4):
        respx.post(URL).mock(
            side_effect=[httpx.Response(429, headers={"retry-after": "5"})] * earlier
            + [
                httpx.Response(429, headers={"retry-after": "61"}),
                httpx.Response(200, json=completion(content="done")),
            ]
        )
        sleeps: list[float] = []
        async with httpx.AsyncClient() as client:
            reply = await provider(client, sleeps).chat([], [])
        assert reply.content == "done" and sleeps[-1] == 60.0
    # A reset longer than every retry together is a quota on any attempt.
    for earlier in (0, 4):
        respx.post(URL).mock(
            side_effect=[httpx.Response(429, headers={"retry-after": "5"})] * earlier
            + [httpx.Response(429, headers={"retry-after": "301"})]
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(LLMQuotaError):
                await provider(client, []).chat([], [])


def test_retry_after_uses_the_reset_of_the_limit_that_ran_out() -> None:
    from agentchaos.llm import retry_after_s

    tokens_ran_out = {
        "x-ratelimit-remaining-requests": "9000",
        "x-ratelimit-reset-requests": "120m0s",
        "x-ratelimit-remaining-tokens": "0",
        "x-ratelimit-reset-tokens": "8s",
    }
    assert retry_after_s(tokens_ran_out) == 8.0
    # Tokens left but not enough for this request: requests are not the cause.
    assert retry_after_s({**tokens_ran_out, "x-ratelimit-remaining-tokens": "500"}) == 8.0
    requests_ran_out = {
        **tokens_ran_out,
        "x-ratelimit-remaining-requests": "0",
        "x-ratelimit-remaining-tokens": "5000",
    }
    assert retry_after_s(requests_ran_out) == 7200.0
    both = {**requests_ran_out, "x-ratelimit-remaining-tokens": "0"}
    assert retry_after_s(both) == 7200.0
    # Requests left and no token limit reported: no known reset.
    assert (
        retry_after_s({"x-ratelimit-remaining-requests": "5", "x-ratelimit-reset-requests": "2h"})
        is None
    )


def test_retry_after_refuses_unusable_values_and_reads_an_http_date() -> None:
    from agentchaos.llm import retry_after_s

    for bad in ("inf", "nan", "-5", "1e400"):
        assert retry_after_s({"retry-after": bad}) is None
    dated = {
        "retry-after": "Wed, 30 Dec 2026 00:01:30 GMT",
        "date": "Wed, 30 Dec 2026 00:00:00 GMT",
    }
    assert retry_after_s(dated) == 90.0
    # A date in the past means retry now.
    assert retry_after_s({**dated, "date": "Wed, 30 Dec 2026 00:05:00 GMT"}) == 0.0


@respx.mock
async def test_a_short_token_limit_does_not_block_the_provider_for_hours() -> None:
    respx.post(URL).mock(
        side_effect=[
            httpx.Response(
                429,
                headers={
                    "x-ratelimit-remaining-requests": "9000",
                    "x-ratelimit-reset-requests": "120m0s",
                    "x-ratelimit-remaining-tokens": "0",
                    "x-ratelimit-reset-tokens": "8s",
                },
            ),
            httpx.Response(200, json=completion(content="done")),
        ]
    )
    sleeps: list[float] = []
    async with httpx.AsyncClient() as client:
        reply = await provider(client, sleeps).chat([], [])
    assert reply.content == "done" and sleeps == [8.0]


def test_retry_after_parsing() -> None:
    from agentchaos.llm import retry_after_s

    assert retry_after_s({"retry-after": "3"}) == 3.0
    assert retry_after_s({"x-ratelimit-reset-tokens": "250ms"}) == 0.25
    assert (
        retry_after_s({"x-ratelimit-reset-requests": "2s", "x-ratelimit-reset-tokens": "1m"})
        == 60.0
    )
    assert retry_after_s({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}) is None
    assert retry_after_s({}) is None


async def test_model_output_error_run_counts_while_quota_abort_does_not(engine: Engine) -> None:
    from agentchaos.metrics import live_model_stats

    class Malformed(NaiveModel):
        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            if self.calls >= 2:
                raise LLMOutputError("fake/naive-v1: HTTP 400: tool_use_failed")
            return await super().chat(messages, tools)

    class Throttled(NaiveModel):
        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            if self.calls >= 2:
                raise LLMError("fake/naive-v1: HTTP 429 after 6 attempts")
            return await super().chat(messages, tools)

    broken = await run_live(engine, Malformed(), RunConfig("live", seed=1, mode="live"))
    kinds = [event["kind"] for event in engine.store.events(broken.run_id)]
    assert "model_output_error" in kinds and "llm_error" not in kinds
    outcome = engine.store.outcome(broken.run_id)
    assert outcome is not None and outcome["agent_believed_outcome"] == "unknown"
    await run_live(engine, Throttled(), RunConfig("live", seed=2, mode="live"))
    [stats] = live_model_stats(engine.store)
    assert stats["runs"] == 1 and stats["model_output_error_runs"] == 1
    assert stats["provider_aborted_runs"] == 1
    assert "rejected the model's own output (counted)" in stats["note"]


def test_older_llm_error_records_are_split_by_their_error_text() -> None:
    from agentchaos.llm import is_model_output_error

    assert is_model_output_error('HTTP 400: {"error":{"code":"tool_use_failed"}}')
    assert not is_model_output_error("HTTP 429 after 6 attempts")


async def test_provider_error_is_recorded_and_kept_out_of_model_stats(engine: Engine) -> None:
    from agentchaos.metrics import live_model_stats

    class Throttled(NaiveModel):
        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            if self.calls >= 2:
                raise LLMError("fake/naive-v1: HTTP 429 after 6 attempts")
            return await super().chat(messages, tools)

    aborted = await run_live(engine, Throttled(), RunConfig("live", seed=1, mode="live"))
    outcome = engine.store.outcome(aborted.run_id)
    assert outcome is not None and outcome["agent_believed_outcome"] == "provider_error"
    await run_live(engine, NaiveModel(), RunConfig("live", seed=2, mode="live"))
    [stats] = live_model_stats(engine.store)
    assert stats["runs"] == 1 and stats["provider_aborted_runs"] == 1
    assert stats["note"] == (
        "smoke test, n=1, not statistically meaningful; 1 more cut short by the provider, excluded"
    )


async def test_crashed_run_is_finished_and_kept_out_of_model_stats(engine: Engine) -> None:
    from agentchaos.engine import AgentCrashed
    from agentchaos.live import live_report
    from agentchaos.metrics import live_model_stats

    class Buggy(NaiveModel):
        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            if self.calls >= 2:
                raise KeyError("choices")  # not an LLMError: a bug, not the provider
            return await super().chat(messages, tools)

    with pytest.raises(AgentCrashed):
        await run_live(engine, Buggy(), RunConfig("live", seed=1, mode="live"))
    await run_live(engine, NaiveModel(), RunConfig("live", seed=2, mode="live"))
    [stats] = live_model_stats(engine.store)
    assert stats["runs"] == 1 and stats["agent_crashed_runs"] == 1
    assert stats["note"].endswith("; 1 more ended by a harness crash, excluded")
    assert "1 more runs ended when the harness crashed and are excluded." in live_report(
        engine.store
    )


async def test_model_stats_break_outcomes_down_per_fault_and_controls(engine: Engine) -> None:
    from agentchaos.metrics import live_model_stats

    for fault_type, controls in (
        ("timeout_after_commit", ()),
        ("timeout_after_commit", ()),
        ("duplicate_delivery", ("idempotency",)),
    ):
        config = RunConfig("live", seed=3, fault_type=fault_type, controls=controls, mode="live")
        await run_live(engine, NaiveModel(), config)
    [stats] = live_model_stats(engine.store)
    cells = [(c["fault_type"], c["controls"], c["runs"]) for c in stats["scenarios"]]
    assert cells == [
        ("duplicate_delivery", "idempotency", 1),
        ("timeout_after_commit", "none", 2),
    ]
    assert sum(c["runs"] for c in stats["scenarios"]) == stats["runs"] == 3
    for cell in stats["scenarios"]:
        assert sum(cell["outcomes"].values()) == cell["runs"]
    # Only controls-off runs are broken down by step; the step comes from the run.
    steps = stats["controls_off_by_step"]
    assert [row["fault_type"] for row in steps] == ["timeout_after_commit"] * len(steps)
    assert sum(row["runs"] for row in steps) == 2
    assert all(row["step"] != "unknown" for row in steps)


async def test_live_report_is_one_table_per_model_from_stored_runs(engine: Engine) -> None:
    from agentchaos.live import live_report

    assert live_report(engine.store) == "No live runs stored."
    config = RunConfig("live", seed=4, fault_type="timeout_after_commit", mode="live")
    await run_live(engine, NaiveModel(), config)
    report = live_report(engine.store)
    assert report.count("#### ") == 1 and "1 runs in 1 batches" in report
    assert "seeds 4." in report
    assert "| `timeout_after_commit` | none | 1 |" in report
    assert "not statistically meaningful" in report
    assert "Controls off, by the step the fault hit:" in report
    assert report.count("| `timeout_after_commit` |") == 2


def test_seed_ranges_are_compact() -> None:
    from agentchaos.live import seed_ranges

    assert seed_ranges({42, 43, 44, 46, 100, 101}) == "42-44, 46, 100-101"
    assert seed_ranges(set()) == ""


class FreshNaiveModel(NaiveModel):
    """NaiveModel that starts over whenever a new run begins (one pool, many runs)."""

    async def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> LLMResponse:
        if messages[-1]["role"] == "user":
            self.ids, self.position, self.retried = {}, 0, False
        return await super().chat(messages, tools)


async def test_smoke_batch_is_pinned_seeded_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agentchaos import live
    from agentchaos.llm_pool import ProviderPool
    from agentchaos.results.store import ResultsStore

    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTCHAOS_LIVE_MODE_ENABLED", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    model = FreshNaiveModel()

    async def no_probe(self: ProviderPool) -> None:
        for member in self.members:
            member.health_checked = True

    monkeypatch.setattr(
        ProviderPool, "from_settings", classmethod(lambda cls, s, c: cls.from_providers([model]))
    )
    monkeypatch.setattr(ProviderPool, "health_check", no_probe)

    assert await live.smoke(settings, 1, provider_name="nope") == 2
    assert "unknown provider nope" in capsys.readouterr().err

    assert await live.smoke(settings, 2, provider_name="fake", first_seed=300) == 0
    out = capsys.readouterr().out
    assert "results are per model and never combined" in out
    assert "smoke test, n=2, not statistically meaningful" in out
    store = ResultsStore(settings.results_db_path)
    try:
        runs = store.list_runs()
        # 3 faults x 2 control settings x 2 runs, all in one batch, on seeds 300-301.
        assert len(runs) == 12
        assert {r["batch_id"] for r in runs} == {"live_000001"}
        assert {r["seed"] for r in runs} == {300, 301}
        assert {(r["provider"], r["model"], r["mode"]) for r in runs} == {
            ("fake", "naive-v1", "live")
        }
        assert all(r["final_state"] is not None for r in runs)
    finally:
        store.close()


async def test_smoke_batch_stops_for_good_when_no_provider_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agentchaos import live
    from agentchaos.llm_pool import ProviderPool, RoutedProvider
    from agentchaos.results.store import ResultsStore

    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTCHAOS_LIVE_MODE_ENABLED", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr(
        ProviderPool,
        "from_settings",
        classmethod(lambda cls, s, c: cls.from_providers([FreshNaiveModel()])),
    )

    async def no_probe(self: ProviderPool) -> None:
        return None

    monkeypatch.setattr(ProviderPool, "health_check", no_probe)
    # Usable for two runs, then gone, then back (a circuit that half-opens later).
    answers = iter([True, True, False])
    original = ProviderPool.select_or_wait

    async def flaky(self: ProviderPool) -> RoutedProvider | None:
        return await original(self) if next(answers, True) else None

    monkeypatch.setattr(ProviderPool, "select_or_wait", flaky)

    assert await live.smoke(settings, 3, provider_name="fake") == 0
    assert capsys.readouterr().err.count("no healthy provider left; stopping") == 1
    store = ResultsStore(settings.results_db_path)
    try:
        assert len(store.list_runs()) == 2
    finally:
        store.close()


def test_splice_report_replaces_only_the_marked_block() -> None:
    from agentchaos.live import splice_report

    doc = "intro\n<!-- live-report:start -->\nold\n<!-- live-report:end -->\noutro\n"
    assert splice_report(doc, "new") == (
        "intro\n<!-- live-report:start -->\nnew\n<!-- live-report:end -->\noutro\n"
    )
    with pytest.raises(ValueError, match="markers"):
        splice_report("no markers here", "new")


async def test_a_smoke_batch_that_fails_to_start_removes_its_work_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentchaos import live
    from agentchaos.llm_pool import ProviderPool
    from agentchaos.results.store import ResultsStore

    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTCHAOS_LIVE_MODE_ENABLED", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    model = FreshNaiveModel()

    async def no_probe(self: ProviderPool) -> None:
        for member in self.members:
            member.health_checked = True

    def locked(self: ResultsStore, prefix: str) -> str:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(
        ProviderPool, "from_settings", classmethod(lambda cls, s, c: cls.from_providers([model]))
    )
    monkeypatch.setattr(ProviderPool, "health_check", no_probe)
    monkeypatch.setattr(ResultsStore, "reserve_batch_id", locked)
    with pytest.raises(RuntimeError, match="locked") as caught:
        await live.smoke(settings, 1, provider_name="fake")
    # The traceback is still held (as a caller that logs it would): cleanup must
    # not depend on the garbage collector closing the batch's frame.
    assert caught.traceback
    assert not any((tmp_path / "work").iterdir())


class ThrottledModel(NaiveModel):
    """Each call waits 0.1 s for a (simulated) client-side rate limit, then the
    model takes 0.05 s. Time is a fake clock, so the test is exact under load."""

    def __init__(self, clock: list[float]) -> None:
        super().__init__()
        self.clock = clock
        self.waited_s = 0.0

    async def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> LLMResponse:
        self.clock[0] += 0.1
        self.waited_s += 0.1
        self.clock[0] += 0.05
        return await super().chat(messages, tools)


async def test_live_latency_leaves_out_our_own_rate_limit_waits(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr("agentchaos.live_agent.time.perf_counter", lambda: clock[0])
    model = ThrottledModel(clock)
    summary = await run_live(engine, model, live_config())
    outcome = engine.store.outcome(summary.run_id)
    assert outcome is not None and model.calls == 7
    # 7 calls: 1.05 s on the wall clock, of which 0.7 s were our own waits.
    assert outcome["latency_ms"] == pytest.approx(350.0)


class CutShort(NaiveModel):
    """The provider ends the run on the third call (a 429 after every retry)."""

    async def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> LLMResponse:
        if self.calls >= 2:
            raise LLMError("fake/naive-v1: HTTP 429 after 6 attempts")
        return await super().chat(messages, tools)


async def test_live_report_coverage_counts_only_counted_runs(engine: Engine) -> None:
    from agentchaos.live import live_report

    await run_live(
        engine, CutShort(), RunConfig("live", seed=9, mode="live", batch_id="live_000009")
    )
    report = live_report(engine.store)
    # The only run was cut short: no batch or seed was covered.
    assert "0 runs in 0 batches" in report and "seeds 9" not in report
    assert "1 more runs were cut short by the provider and are excluded." in report
    await run_live(
        engine, NaiveModel(), RunConfig("live", seed=4, mode="live", batch_id="live_000010")
    )
    report = live_report(engine.store)
    assert "1 runs in 1 batches (live_000010), seeds 4." in report


async def test_smoke_summary_leaves_cut_short_runs_out_of_n(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agentchaos import live
    from agentchaos.llm_pool import ProviderPool

    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTCHAOS_LIVE_MODE_ENABLED", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    class EveryOtherCutShort(FreshNaiveModel):
        runs = 0

        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            if messages[-1]["role"] == "user":  # a new run starts
                EveryOtherCutShort.runs += 1
            if EveryOtherCutShort.runs % 2 == 0:
                raise LLMError("fake/naive-v1: HTTP 503 after 6 attempts")
            return await super().chat(messages, tools)

    model = EveryOtherCutShort()
    monkeypatch.setattr(
        ProviderPool, "from_settings", classmethod(lambda cls, s, c: cls.from_providers([model]))
    )

    async def no_probe(self: ProviderPool) -> None:
        return None

    monkeypatch.setattr(ProviderPool, "health_check", no_probe)
    # The breaker must not end the batch here; this test is about the tally.
    monkeypatch.setattr("agentchaos.llm_pool.CircuitBreaker.record_failure", lambda self: None)
    assert await live.smoke(settings, 2, provider_name="fake") == 0
    out = capsys.readouterr().out
    # Each cell ran 2 runs: one counted, one cut short by the provider.
    assert "smoke test, n=2" not in out
    note = "smoke test, n=1, not statistically meaningful"
    assert out.count(f"{note}; 1 more cut short by the provider, excluded") == 6


def test_report_write_refuses_to_wipe_the_tables_without_stored_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from agentchaos import live
    from agentchaos.config import get_settings

    readme = tmp_path / "README.md"
    original = "intro\n<!-- live-report:start -->\nold tables\n<!-- live-report:end -->\n"
    readme.write_text(original)
    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path / "fresh-checkout"))
    get_settings.cache_clear()
    monkeypatch.setattr(sys, "argv", ["live", "report", "--write", str(readme)])
    try:
        with pytest.raises(SystemExit) as stopped:
            live.main()
    finally:
        get_settings.cache_clear()
    assert stopped.value.code == 1
    assert readme.read_text() == original
    assert "no live runs stored" in capsys.readouterr().err
    # Reading the report never creates a results database.
    assert not (tmp_path / "fresh-checkout" / "results" / "results.db").exists()


def test_an_http_date_in_mixed_zone_styles_is_read_not_crashed_on() -> None:
    from agentchaos.llm import retry_after_s

    # "-0000" parses to a naive datetime, "GMT" to an aware one.
    mixed = {
        "retry-after": "Wed, 21 Oct 2026 07:28:00 -0000",
        "date": "Wed, 21 Oct 2026 07:27:00 GMT",
    }
    assert retry_after_s(mixed) == 60.0


@respx.mock
async def test_a_429_on_the_last_attempt_that_tells_its_reset_is_a_quota() -> None:
    from agentchaos.llm import LLMQuotaError

    # 200 s fits in a call's retries from attempt 1, but not from attempt 4.
    respx.post(URL).mock(
        side_effect=[httpx.Response(429, headers={"retry-after": "5"})] * 3
        + [httpx.Response(429, headers={"retry-after": "200"})]
        + [httpx.Response(429, headers={"retry-after": "140"})] * 2
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMQuotaError) as caught:
            await provider(client, []).chat([], [])
    # Skipped until the reset (the pool can wait that out), never a breaker failure.
    assert caught.value.retry_after_s == 140.0


async def test_smoke_waits_out_a_short_quota_met_at_the_health_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agentchaos import live
    from agentchaos.llm import LLMQuotaError
    from agentchaos.llm_pool import ProviderPool

    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTCHAOS_LIVE_MODE_ENABLED", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    class QuotaAtProbe(FreshNaiveModel):
        probed = False

        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            if not self.probed:
                self.probed = True
                raise LLMQuotaError("fake/naive-v1: HTTP 429, limit resets in 120 s", 120.0)
            return await super().chat(messages, tools)

    model = QuotaAtProbe()
    clock = {"t": 0.0}
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock["t"] += seconds

    def build(cls: type[ProviderPool], s: Settings, c: Any) -> ProviderPool:
        pool = cls.from_providers([model], now=lambda: clock["t"])
        pool.sleep = sleep
        return pool

    monkeypatch.setattr(ProviderPool, "from_settings", classmethod(build))
    assert await live.smoke(settings, 1, provider_name="fake") == 0
    assert slept == [120.0]
    assert capsys.readouterr().out.count("smoke test, n=1") == 6


@respx.mock
async def test_an_outage_with_reset_headers_is_a_provider_failure_not_a_quota() -> None:
    from agentchaos.llm import LLMQuotaError

    # Some providers send rate-limit headers on every response, 5xx too.
    headers = {"x-ratelimit-remaining-requests": "100", "x-ratelimit-reset-tokens": "7s"}
    respx.post(URL).mock(return_value=httpx.Response(503, headers=headers))
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMError) as caught:
            await provider(client, []).chat([], [])
    assert not isinstance(caught.value, LLMQuotaError)
    # A 429 that says "retry now" on the last attempt is no quota either.
    respx.post(URL).mock(return_value=httpx.Response(429, headers={"retry-after": "0"}))
    async with httpx.AsyncClient() as client:
        with pytest.raises(LLMError) as caught:
            await provider(client, []).chat([], [])
    assert not isinstance(caught.value, LLMQuotaError)


async def test_smoke_that_runs_nothing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agentchaos import live
    from agentchaos.llm import LLMQuotaError
    from agentchaos.llm_pool import ProviderPool

    monkeypatch.setenv("AGENTCHAOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTCHAOS_LIVE_MODE_ENABLED", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    class DailyQuota(FreshNaiveModel):
        async def chat(
            self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
        ) -> LLMResponse:
            raise LLMQuotaError("fake/naive-v1: HTTP 429, limit resets in 72000 s", 72_000.0)

    model = DailyQuota()
    monkeypatch.setattr(
        ProviderPool, "from_settings", classmethod(lambda cls, s, c: cls.from_providers([model]))
    )
    assert await live.smoke(settings, 1, provider_name="fake") == 2
    assert "no run could be started" in capsys.readouterr().err
