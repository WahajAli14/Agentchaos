"""Provider pool: health checks, routing, client-side rate limits, circuit breakers.

Routing picks the highest-priority provider that is healthy, has tool support,
is under its rate limits and whose circuit is closed. One provider is chosen
per run and kept for the whole run, so a run's statistics always belong to a
single model. When a provider fails (after its own exponential backoff), its
breaker records the failure and the next selection fails over to the next
provider.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from agentchaos.config import Settings, mask_secret
from agentchaos.llm import (
    LLMClientLimitError,
    LLMError,
    LLMOutputError,
    LLMProvider,
    LLMQuotaError,
    LLMResponse,
    OpenAICompatibleProvider,
    ProviderConfig,
    load_provider_configs,
)

logger = logging.getLogger("agentchaos.llm")
Now = Callable[[], float]
# A batch waits out a quota that resets within one more 60 s retry wait past
# what a call retries for (300 s); a longer one, such as a daily quota, ends the
# batch (D58, D73).
QUOTA_WAIT_CAP_S = 360.0

PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "ping",
        "description": "Health probe. Call this tool.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}
PROBE_MESSAGES = [{"role": "user", "content": "Call the ping tool."}]


class RateLimiter:
    """Sliding-window limit on requests per minute and per day."""

    def __init__(self, rpm: int | None, rpd: int | None, now: Now) -> None:
        self.rpm, self.rpd = rpm, rpd
        self._now = now
        self._minute: deque[float] = deque()
        self._day: deque[float] = deque()

    def _trim(self) -> None:
        current = self._now()
        while self._minute and current - self._minute[0] >= 60:
            self._minute.popleft()
        while self._day and current - self._day[0] >= 86_400:
            self._day.popleft()

    def allow(self) -> bool:
        self._trim()
        if self.rpm is not None and len(self._minute) >= self.rpm:
            return False
        return not (self.rpd is not None and len(self._day) >= self.rpd)

    def record(self) -> None:
        current = self._now()
        self._minute.append(current)
        self._day.append(current)

    def wait_s(self) -> float | None:
        """Seconds until a request is allowed: 0 if now, None if the daily budget is spent."""
        self._trim()
        if self.rpd is not None and len(self._day) >= self.rpd:
            return None
        if self.rpm is not None and len(self._minute) >= self.rpm:
            return max(0.0, 60 - (self._now() - self._minute[0]))
        return 0.0

    def usage(self) -> dict[str, int | None]:
        self._trim()
        return {
            "used_last_minute": len(self._minute),
            "rpm": self.rpm,
            "used_last_day": len(self._day),
            "rpd": self.rpd,
        }


class CircuitBreaker:
    """Opens after consecutive failures; lets one trial call through after a cool-down."""

    def __init__(self, now: Now, failure_threshold: int = 3, reset_after_s: float = 60.0) -> None:
        self._now = now
        self._threshold = failure_threshold
        self._reset_after_s = reset_after_s
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self._now() - self._opened_at >= self._reset_after_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        return self.state != "open"

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self.state == "half_open" or self._failures >= self._threshold:
            self._opened_at = self._now()


@dataclass
class Member:
    provider: LLMProvider
    limiter: RateLimiter
    breaker: CircuitBreaker
    masked_key: str = ""
    healthy: bool = True
    disabled_reason: str | None = None
    health_checked: bool = False
    calls: int = 0
    failures: int = 0
    # Set when the provider says its limit resets later than we retry for.
    blocked_until: float | None = None
    # The provider calls `gate` itself before each HTTP request (retries too).
    gated: bool = False
    # Seconds spent waiting for a per-minute slot inside runs.
    rate_wait_s: float = 0.0


@dataclass
class FailoverEvent:
    at: float
    skipped: str
    reason: str
    chosen: str | None


async def wait_for_slot(member: Member, sleep: Callable[[float], Awaitable[None]]) -> None:
    """Wait for a per-minute slot and count the request; fail if the day's budget is spent.

    A run is slowed by a busy minute, not cut short. A spent daily budget fails
    the call; the pool then skips this provider for later runs.
    """
    while (wait := member.limiter.wait_s()) != 0.0:
        if wait is None:
            raise LLMClientLimitError(
                f"{member.provider.name}/{member.provider.model}: "
                "client-side daily request limit reached"
            )
        member.rate_wait_s += wait
        await sleep(wait)
    member.limiter.record()


class RoutedProvider:
    """A pool member pinned for one run. Reports each call back to the pool."""

    def __init__(
        self,
        member: Member,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now: Now = time.monotonic,
    ) -> None:
        self._member = member
        self._sleep = sleep
        self._now = now
        self.name = member.provider.name
        self.model = member.provider.model
        self.config: ProviderConfig = member.provider.config

    @property
    def waited_s(self) -> float:
        """Seconds this provider's calls spent waiting on our side: rate-limit slots
        and the client's own retry backoff. A live run leaves them out of its latency."""
        member = self._member
        return member.rate_wait_s + float(getattr(member.provider, "waited_s", 0.0))

    async def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> LLMResponse:
        member = self._member
        try:
            if not member.gated:
                await wait_for_slot(member, self._sleep)
            member.calls += 1
            reply = await member.provider.chat(messages, tools)
        except LLMOutputError:
            # The provider answered; the model's output was unusable. That is an
            # agent result (D57), so it is no reason to route around the provider.
            member.breaker.record_success()
            raise
        except LLMQuotaError as error:
            # Not a fault in the provider: skip it until its limit resets.
            member.failures += 1
            member.blocked_until = self._now() + error.retry_after_s
            raise
        except LLMClientLimitError:
            member.failures += 1
            raise
        except LLMError:
            member.failures += 1
            member.breaker.record_failure()
            raise
        member.breaker.record_success()
        return reply


@dataclass
class ProviderPool:
    members: list[Member]
    now: Now = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    disabled: dict[str, str] = field(default_factory=dict)
    # Config of providers that are listed but not enabled, for display.
    disabled_configs: dict[str, ProviderConfig] = field(default_factory=dict)
    failovers: list[FailoverEvent] = field(default_factory=list)
    # Seconds spent between runs waiting for a per-minute slot (not failovers).
    rate_limit_wait_s: float = 0.0

    def __post_init__(self) -> None:
        for member in self.members:
            self._install_gate(member)

    def _install_gate(self, member: Member) -> None:
        """Rate-limit every HTTP request, not every call, where the provider allows it."""
        if not hasattr(member.provider, "before_attempt"):
            return

        async def gate(member: Member = member) -> None:
            await wait_for_slot(member, self.sleep)

        member.provider.before_attempt = gate
        member.gated = True

    @classmethod
    def from_providers(
        cls,
        providers: Sequence[LLMProvider],
        now: Now = time.monotonic,
        disabled: dict[str, str] | None = None,
        masked_keys: dict[str, str] | None = None,
    ) -> "ProviderPool":
        ordered = sorted(providers, key=lambda p: p.config.priority)
        members = [
            Member(
                provider,
                RateLimiter(provider.config.rpm, provider.config.rpd, now),
                CircuitBreaker(now),
                masked_key=(masked_keys or {}).get(provider.name, ""),
            )
            for provider in ordered
        ]
        return cls(members, now=now, disabled=dict(disabled or {}))

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        client: httpx.AsyncClient,
        configs: Sequence[ProviderConfig] | None = None,
    ) -> "ProviderPool":
        """Every provider with a key or URL in settings. Others are listed as disabled."""
        providers: list[LLMProvider] = []
        disabled: dict[str, str] = {}
        disabled_configs: dict[str, ProviderConfig] = {}
        masked: dict[str, str] = {}
        for config in configs if configs is not None else load_provider_configs():
            if config.key_env is not None and config.base_url is not None:
                key = settings.provider_key(config.name)
                if key is None:
                    disabled[config.name] = "disabled: no key"
                    disabled_configs[config.name] = config
                    continue
                masked[config.name] = mask_secret(key.get_secret_value())
                providers.append(OpenAICompatibleProvider(config, config.base_url, key, client))
            elif config.base_url_env is not None:
                base = settings.ollama_base_url
                if base is None:
                    disabled[config.name] = "disabled: no base URL"
                    disabled_configs[config.name] = config
                    continue
                providers.append(
                    OpenAICompatibleProvider(config, f"{base.rstrip('/')}/v1", None, client)
                )
        for name, reason in disabled.items():
            logger.info("provider %s %s", name, reason)
        pool = cls.from_providers(providers, disabled=disabled, masked_keys=masked)
        pool.disabled_configs = disabled_configs
        return pool

    def only(self, name: str) -> str | None:
        """Keep just the named provider, so a batch measures one chosen model.

        Returns None on success, or why that provider cannot be used. The pool is
        left unchanged on failure.
        """
        if name in self.disabled:
            return f"provider {name} is {self.disabled[name]}"
        kept = [member for member in self.members if member.provider.name == name]
        if not kept:
            known = sorted([m.provider.name for m in self.members] + list(self.disabled))
            return f"unknown provider {name}; known: {', '.join(known)}"
        self.members = kept
        return None

    async def health_check(self) -> None:
        """One tiny tool-calling probe per provider; disable any that fail, and say why."""
        for member in self.members:
            member.health_checked = True
            if not member.provider.config.supports_tools:
                member.healthy, member.disabled_reason = False, "disabled: no tool support"
                continue
            # The probe is a real request: count it, or the first runs can overrun the limit.
            if not member.gated:
                member.limiter.record()
            try:
                reply = await member.provider.chat(PROBE_MESSAGES, [PROBE_TOOL])
            except LLMQuotaError as error:
                # The provider is up but out of quota: skip it until the reset,
                # then let it serve again without another check.
                member.healthy, member.disabled_reason = True, None
                member.blocked_until = self.now() + error.retry_after_s
                logger.warning("provider %s out of quota: %s", member.provider.name, error)
                continue
            except LLMError as error:
                member.healthy, member.disabled_reason = False, f"health check failed: {error}"
            else:
                if reply.tool_calls:
                    member.healthy, member.disabled_reason = True, None
                else:
                    member.healthy = False
                    member.disabled_reason = "health check failed: model did not call the tool"
            if not member.healthy:
                logger.warning(
                    "provider %s disabled: %s", member.provider.name, member.disabled_reason
                )

    def _skip_reason(self, member: Member) -> str | None:
        if not member.healthy:
            return member.disabled_reason or "unhealthy"
        if not member.provider.config.supports_tools:
            return "no tool support"
        if not member.breaker.allow():
            return "circuit open"
        if member.blocked_until is not None and self.now() < member.blocked_until:
            return "provider quota exhausted"
        if not member.limiter.allow():
            return "rate limited"
        return None

    def select(self, *, record: bool = True) -> RoutedProvider | None:
        """The provider to use for the next run, or None if none is usable.

        With record=False nothing is logged; used to look before deciding to wait.
        """
        skipped: list[tuple[str, str]] = []
        chosen: Member | None = None
        for member in self.members:
            reason = self._skip_reason(member)
            if reason is None:
                chosen = member
                break
            skipped.append((member.provider.name, reason))
        for name, reason in skipped if record else ():
            self.failovers.append(
                FailoverEvent(self.now(), name, reason, chosen.provider.name if chosen else None)
            )
        return RoutedProvider(chosen, self.sleep, self.now) if chosen else None

    async def select_or_wait(self) -> RoutedProvider | None:
        """Like select(), but wait out a per-minute limit when nothing else is usable.

        Returns None only when no provider can serve again soon: unhealthy, circuit
        open, or its daily budget spent. Without this, a batch pinned to one
        provider would stop at the first busy minute.
        """
        # Waiting is not a failover: only the final choice (or failure) is logged.
        while self.select(record=False) is None:
            # Only a per-minute limit or a quota that resets soon is worth
            # waiting for; anything else would make this loop spin.
            waits = [
                wait
                for member in self.members
                if self._skip_reason(member) == "rate limited"
                and (wait := member.limiter.wait_s()) is not None
            ] + [
                left
                for member in self.members
                if self._skip_reason(member) == "provider quota exhausted"
                and member.blocked_until is not None
                and (left := member.blocked_until - self.now()) <= QUOTA_WAIT_CAP_S
                # Once the quota resets, the member must be usable, or this loops.
                and member.healthy
                and member.breaker.allow()
            ]
            if not waits:
                return self.select()
            pause = max(min(waits), 0.1)
            self.rate_limit_wait_s += pause
            await self.sleep(pause)
        return self.select()

    def status(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = [
            {
                "name": member.provider.name,
                "model": member.provider.model,
                "priority": member.provider.config.priority,
                "enabled": True,
                "healthy": member.healthy,
                "health_checked": member.health_checked,
                "reason": member.disabled_reason,
                "masked_key": member.masked_key,
                "supports_tools": member.provider.config.supports_tools,
                "circuit": member.breaker.state,
                "quota_resets_in_s": max(0.0, member.blocked_until - self.now())
                if member.blocked_until is not None
                else None,
                "rate_limit": member.limiter.usage(),
                "calls": member.calls,
                "failures": member.failures,
            }
            for member in self.members
        ]
        rows.extend(
            {
                "name": name,
                "model": self.disabled_configs[name].model
                if name in self.disabled_configs
                else None,
                "priority": self.disabled_configs[name].priority
                if name in self.disabled_configs
                else None,
                "enabled": False,
                "healthy": False,
                "health_checked": False,
                "reason": reason,
                "masked_key": "",
                "supports_tools": None,
                "circuit": None,
                "quota_resets_in_s": None,
                "rate_limit": None,
                "calls": 0,
                "failures": 0,
            }
            for name, reason in self.disabled.items()
        )
        return sorted(rows, key=lambda row: (row["priority"] is None, row["priority"] or 0))

    def failover_log(self) -> list[dict[str, Any]]:
        return [
            {"skipped": e.skipped, "reason": e.reason, "chosen": e.chosen} for e in self.failovers
        ]
