"""LLM providers behind one interface.

One OpenAI-compatible client covers every provider. P1 uses the first provider
with a key (by priority, Groq first), falling back to a local Ollama if it
answers. API keys are read from settings and only ever sent in the
Authorization header: never logged, stored or put in an exception message.
"""

import asyncio
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
import yaml
from pydantic import SecretStr

from agentchaos.config import Settings

logger = logging.getLogger("agentchaos.llm")
PROVIDERS_FILE = Path(__file__).parent / "providers.yaml"
RETRYABLE = {408, 409, 429, 500, 502, 503, 504}


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    priority: int
    model: str
    supports_tools: bool
    free_tier: bool
    base_url: str | None = None
    key_env: str | None = None
    base_url_env: str | None = None
    rpm: int | None = None
    rpd: int | None = None
    price_input_per_mtok: float | None = None
    price_output_per_mtok: float | None = None


def load_provider_configs(path: Path = PROVIDERS_FILE) -> list[ProviderConfig]:
    raw = yaml.safe_load(path.read_text())["providers"]
    configs = []
    for name, entry in raw.items():
        price = entry.get("price_per_mtok_usd") or {}
        configs.append(
            ProviderConfig(
                name=name,
                priority=entry["priority"],
                model=entry["model"],
                supports_tools=entry["supports_tools"],
                free_tier=entry["free_tier"],
                base_url=entry.get("base_url"),
                key_env=entry.get("key_env"),
                base_url_env=entry.get("base_url_env"),
                rpm=entry.get("rpm"),
                rpd=entry.get("rpd"),
                price_input_per_mtok=price.get("input"),
                price_output_per_mtok=price.get("output"),
            )
        )
    return sorted(configs, key=lambda c: c.priority)


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class LLMResponse:
    content: str | None
    tool_calls: tuple[ToolCall, ...]
    prompt_tokens: int
    completion_tokens: int
    # The assistant message as returned, to append to the conversation.
    message: dict[str, Any] = field(default_factory=dict)


class LLMError(Exception):
    """A provider call failed after retries. Never contains a key."""


class LLMQuotaError(LLMError):
    """The provider's limit resets later than this client is willing to wait."""

    def __init__(self, message: str, retry_after_s: float) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class LLMClientLimitError(LLMError):
    """Our own client-side daily request budget is spent; the provider was not asked."""


class LLMOutputError(LLMError):
    """The provider rejected the model's own output (e.g. malformed tool-call JSON).

    Unlike quota or availability errors this says something about the model, so a
    run ended this way still counts as an agent result.
    """


# Provider error codes meaning the model produced output that could not be used.
MODEL_OUTPUT_ERROR_MARKERS = ("tool_use_failed",)


def is_model_output_error(message: str) -> bool:
    return any(marker in message for marker in MODEL_OUTPUT_ERROR_MARKERS)


class LLMProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def config(self) -> ProviderConfig: ...

    async def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> LLMResponse: ...


def parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class OpenAICompatibleProvider:
    def __init__(
        self,
        config: ProviderConfig,
        base_url: str,
        api_key: SecretStr | None,
        client: httpx.AsyncClient,
        *,
        max_attempts: int = 6,
        backoff_s: float = 2.0,
        max_wait_s: float = 60.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.name = config.name
        self.model = config.model
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._client = client
        self._max_attempts = max_attempts
        self._backoff_s = backoff_s
        self._max_wait_s = max_wait_s
        self._sleep = sleep
        # Awaited before every HTTP request, retries included: the pool's
        # client-side rate limit, which must count each request it sends.
        self.before_attempt: Callable[[], Awaitable[None]] | None = None
        # Seconds this client slept between retries; not the model's latency.
        self.waited_s = 0.0

    async def _wait(self, seconds: float) -> None:
        self.waited_s += seconds
        await self._sleep(seconds)

    def _headers(self) -> dict[str, str]:
        if self._api_key is None:
            return {}
        return {"Authorization": f"Bearer {self._api_key.get_secret_value()}"}

    async def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "temperature": 0,
        }
        if tools:
            payload["tools"] = list(tools)
            payload["tool_choice"] = "auto"
        last = "no attempt made"
        retry_after: float | None = None
        # Only a 429 is a rate limit; other statuses may carry the same headers.
        rate_limited = False
        for attempt in range(1, self._max_attempts + 1):
            if self.before_attempt is not None:
                await self.before_attempt()
            rate_limited = False
            try:
                response = await self._client.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=60.0,
                )
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}"
            else:
                if response.status_code == 200:
                    try:
                        return self._parse(response.json())
                    except (ValueError, KeyError, IndexError, TypeError):
                        # Some routers return 200 with an error body or no choices.
                        # That is the provider failing, so retry it like a 5xx.
                        detail = response.text[:300]
                        if is_model_output_error(detail):
                            raise LLMOutputError(
                                f"{self.name}/{self.model}: HTTP 200: {detail}"
                            ) from None
                        last = f"HTTP 200 without a completion: {detail}"
                else:
                    last = f"HTTP {response.status_code}"
                    retry_after = retry_after_s(response.headers)
                    rate_limited = response.status_code == 429
                if response.status_code not in RETRYABLE | {200}:
                    detail = response.text[:300]
                    message = f"{self.name}/{self.model}: {last}: {detail}"
                    if is_model_output_error(detail):
                        raise LLMOutputError(message)
                    raise LLMError(message)
            # Every retry a call has, together. A limit that resets later than
            # that is a quota (e.g. a daily one) on whichever attempt it shows.
            budget = self._max_wait_s * (self._max_attempts - 1)
            # On the last attempt nothing is left to wait with: a 429 that says
            # when it resets is a quota until then (the pool can wait it out),
            # not a provider failure that counts against the circuit.
            last_429 = attempt == self._max_attempts and bool(retry_after)
            if rate_limited and retry_after is not None and (retry_after > budget or last_429):
                raise LLMQuotaError(
                    f"{self.name}/{self.model}: {last}, limit resets in {retry_after:.0f} s, "
                    + (
                        f"after the last of {self._max_attempts} attempts"
                        if retry_after <= budget
                        else f"longer than the {budget:.0f} s a call retries for"
                    ),
                    retry_after,
                )
            if attempt < self._max_attempts:
                # The provider knows when its limit resets; trust it over our guess.
                backoff = self._backoff_s * 2 ** (attempt - 1)
                await self._wait(min(self._max_wait_s, max(backoff, retry_after or 0.0)))
                retry_after = None
        raise LLMError(f"{self.name}/{self.model}: {last} after {self._max_attempts} attempts")

    @staticmethod
    def _parse(data: dict[str, Any]) -> LLMResponse:
        message = data["choices"][0]["message"]
        calls = tuple(
            ToolCall(
                id=call.get("id") or f"call_{index}",
                name=call["function"]["name"],
                arguments=parse_arguments(call["function"].get("arguments")),
            )
            for index, call in enumerate(message.get("tool_calls") or [])
        )
        usage = data.get("usage") or {}
        return LLMResponse(
            content=message.get("content"),
            tool_calls=calls,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            message={
                "role": "assistant",
                "content": message.get("content"),
                **({"tool_calls": message["tool_calls"]} if message.get("tool_calls") else {}),
            },
        )


_DURATION = re.compile(r"(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?$")


def _duration_s(value: str) -> float | None:
    """Parse '12', '7.66s', '1m26.4s' or '250ms' into seconds."""
    value = value.strip()
    try:
        return float(value)
    except ValueError:
        pass
    match = _DURATION.fullmatch(value)
    if not match or not any(match.groups()):
        return None
    minutes, seconds, millis = (float(g) if g else 0.0 for g in match.groups())
    return minutes * 60 + seconds + millis / 1000


def _seconds(value: str | None) -> float | None:
    """A finite, non-negative wait in seconds, or None."""
    if value is None:
        return None
    seconds = _duration_s(value)
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _http_date_delay(value: str, headers: Mapping[str, str]) -> float | None:
    """A Retry-After date, measured from the response's own Date header (RFC 9110)."""
    try:
        until, sent = (
            # "-0000" parses as naive; read every date as UTC so the two compare.
            moment if moment.tzinfo else moment.replace(tzinfo=UTC)
            for moment in (parsedate_to_datetime(value), parsedate_to_datetime(headers["date"]))
        )
        return max(0.0, (until - sent).total_seconds())
    except (KeyError, TypeError, ValueError, IndexError, OverflowError):
        return None


def _count(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def retry_after_s(headers: Mapping[str, str]) -> float | None:
    """How long the provider says to wait: Retry-After, else the reset of the limit that ran out.

    A request limit with requests left did not cause the 429, so its reset is
    ignored; otherwise a short token limit next to a long request window would
    block the provider for hours. Tokens left are not proof the token limit is
    fine (the request may need more), so the token reset counts unless the
    request limit is the one at zero.
    """
    if "retry-after" in headers:
        value = headers["retry-after"]
        seconds = _seconds(value)
        return seconds if seconds is not None else _http_date_delay(value, headers)
    requests_reset = _seconds(headers.get("x-ratelimit-reset-requests"))
    tokens_reset = _seconds(headers.get("x-ratelimit-reset-tokens"))
    requests_left = _count(headers.get("x-ratelimit-remaining-requests"))
    tokens_left = _count(headers.get("x-ratelimit-remaining-tokens"))
    if requests_left is not None and requests_left > 0:
        requests_reset = None
    if requests_left == 0 and tokens_left is not None and tokens_left > 0:
        tokens_reset = None
    known = [r for r in (requests_reset, tokens_reset) if r is not None]
    return max(known) if known else None


def estimated_cost_usd(
    config: ProviderConfig, prompt_tokens: int, completion_tokens: int
) -> float | None:
    """Token-equivalent cost at the public list price, or None if no price is known."""
    if config.price_input_per_mtok is None or config.price_output_per_mtok is None:
        return None
    return (
        prompt_tokens * config.price_input_per_mtok
        + completion_tokens * config.price_output_per_mtok
    ) / 1_000_000


def billed_cost_usd(config: ProviderConfig, prompt_tokens: int, completion_tokens: int) -> float:
    """What was actually charged: zero on a free tier."""
    if config.free_tier:
        return 0.0
    return estimated_cost_usd(config, prompt_tokens, completion_tokens) or 0.0


async def _ollama_responds(base_url: str, client: httpx.AsyncClient) -> bool:
    try:
        response = await client.get(f"{base_url.rstrip('/')}/api/tags", timeout=2.0)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


async def select_provider(
    settings: Settings,
    client: httpx.AsyncClient,
    configs: Sequence[ProviderConfig] | None = None,
) -> LLMProvider | None:
    """First keyed provider by priority; otherwise Ollama if it answers; otherwise None."""
    configs = configs if configs is not None else load_provider_configs()
    for config in configs:
        if not config.supports_tools or config.key_env is None or config.base_url is None:
            continue
        key = settings.provider_key(config.name)
        if key is not None:
            return OpenAICompatibleProvider(config, config.base_url, key, client)
        logger.info("provider %s disabled: no key", config.name)
    for config in configs:
        if config.base_url_env is None or not config.supports_tools:
            continue
        base = settings.ollama_base_url
        if base and await _ollama_responds(base, client):
            return OpenAICompatibleProvider(config, f"{base.rstrip('/')}/v1", None, client)
        logger.info("provider %s disabled: %s not reachable", config.name, base or "no base URL")
    return None
