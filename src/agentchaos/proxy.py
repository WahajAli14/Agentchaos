"""Fault injection proxy between the agent and the services.

Also records the three timeline lanes' raw material: what was delivered, what
the agent was told, and what actually changed in the service databases.
"""

from dataclasses import dataclass, field
from typing import Any

import httpx

from agentchaos.faults import AFTER_ACCEPT_ACTIONS
from agentchaos.interfaces import FaultDecision, FaultPolicy, ProxyRequest, ProxyResponse
from agentchaos.results.store import ResultsStore
from agentchaos.services.cluster import ServiceCluster
from agentchaos.tracing import get_tracer

DOMAIN_TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    "orders": (("orders", "id"),),
    "inventory": (("stock", "sku"), ("reservations", "id")),
    "billing": (("invoices", "id"),),
    "notifications": (("notifications", "id"),),
}


class Recorder:
    """Appends timeline events for one run, stamped with logical time."""

    def __init__(self, store: ResultsStore, run_id: str, cluster: ServiceCluster) -> None:
        self._store = store
        self._run_id = run_id
        self._clock = cluster.runtime.clock

    def emit(self, lane: str, kind: str, **payload: Any) -> None:
        self._store.append_event(
            self._run_id, lane=lane, kind=kind, logical_ms=self._clock.now_ms(), payload=payload
        )


class GroundTruthTracker:
    """Diffs the service databases and emits one event per real state change."""

    def __init__(self, cluster: ServiceCluster, recorder: Recorder) -> None:
        self._cluster = cluster
        self._recorder = recorder
        self._last = self._read()

    def _read(self) -> dict[tuple[str, str, str], dict[str, Any]]:
        rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        snapshot = self._cluster.snapshot()
        for service, tables in DOMAIN_TABLES.items():
            for table, key in tables:
                for row in snapshot[service][table]:
                    rows[(service, table, str(row[key]))] = row
        return rows

    def read(self) -> dict[tuple[str, str, str], dict[str, Any]]:
        """The state of the service databases right now, without recording it."""
        return self._read()

    def rows(self) -> dict[tuple[str, str, str], dict[str, Any]]:
        """The state as of the last sync."""
        return dict(self._last)

    def sync(self) -> int:
        current = self._read()
        changes = 0
        for ident in sorted(current):
            service, table, row_id = ident
            before, after = self._last.get(ident), current[ident]
            if before is None:
                self._recorder.emit(
                    "ground_truth",
                    "state_change",
                    service=service,
                    table=table,
                    id=row_id,
                    change="inserted",
                    row=after,
                )
                changes += 1
            elif before != after:
                fields = {k: [before[k], after[k]] for k in after if before[k] != after[k]}
                self._recorder.emit(
                    "ground_truth",
                    "state_change",
                    service=service,
                    table=table,
                    id=row_id,
                    change="updated",
                    fields=fields,
                )
                changes += 1
        self._last = current
        return changes


@dataclass
class WriteDiff:
    """What one write changed, per (table, id): rows it inserted, fields it changed."""

    service: str
    inserted: set[tuple[str, str]] = field(default_factory=set)
    before: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def between(
        cls,
        service: str,
        old: dict[tuple[str, str, str], dict[str, Any]],
        new: dict[tuple[str, str, str], dict[str, Any]],
    ) -> "WriteDiff":
        diff = cls(service)
        for (svc, table, row_id), row in new.items():
            if svc != service:
                continue
            previous = old.get((svc, table, row_id))
            if previous is None:
                diff.inserted.add((table, row_id))
            elif previous != row:
                diff.before[(table, row_id)] = {
                    k: previous[k] for k in row if previous.get(k) != row[k]
                }
        return diff

    def add(self, other: "WriteDiff") -> None:
        """Add a later part of the same write (its deferred commit)."""
        for ident in other.inserted:
            if ident not in self.before:
                self.inserted.add(ident)
        for ident, fields in other.before.items():
            if ident in self.inserted:
                continue
            merged = self.before.setdefault(ident, {})
            for name, value in fields.items():
                merged.setdefault(name, value)

    def _match(self, row: dict[str, Any]) -> tuple[str, str] | None:
        # Match a row by its own table's key only: a reservation also carries a
        # sku, and must not be taken for the stock row the write updated.
        tables = DOMAIN_TABLES[self.service]
        keyed = [t for t in tables if t[1] == "id"] if "id" in row else list(tables)
        for table, key in keyed:
            if key in row:
                ident = (table, str(row[key]))
                if ident in self.inserted or ident in self.before:
                    return ident
        return None

    def stale(self, response: "ProxyResponse") -> tuple["ProxyResponse", int, int]:
        """The response as it was before the write: (response, rows hidden, rows reverted)."""
        hidden = reverted = 0

        def revert(row: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal hidden, reverted
            ident = self._match(row) if isinstance(row, dict) else None
            if ident is None:
                return row
            if ident in self.inserted:
                hidden += 1
                return None
            reverted += 1
            return {**row, **{k: v for k, v in self.before[ident].items() if k in row}}

        body = response.body
        if isinstance(body, list):
            rows = [r for r in (revert(row) for row in body) if r is not None]
            return ProxyResponse(response.status_code, rows), hidden, reverted
        if isinstance(body, dict):
            row = revert(body)
            if row is None:
                return ProxyResponse(404, {"error": "not_found"}), hidden, reverted
            return ProxyResponse(response.status_code, row), hidden, reverted
        return response, hidden, reverted


class FaultProxy:
    def __init__(
        self,
        cluster: ServiceCluster,
        client: httpx.AsyncClient,
        recorder: Recorder,
        tracker: GroundTruthTracker,
        policy: FaultPolicy | None = None,
        *,
        latency_ms: int = 20,
        timeout_ms: int = 1000,
    ) -> None:
        self._cluster = cluster
        self._client = client
        self._recorder = recorder
        self._tracker = tracker
        self._policy = policy
        self._latency_ms = latency_ms
        self._timeout_ms = timeout_ms
        self.calls = 0
        self.injections = 0
        # D68: an after-accept fault fires once, on the first accepted call.
        self.fired = False
        self.rejected_target_calls = 0
        # D70: the write a stale_read fault will hide from the next check of its step.
        self.stale_write: WriteDiff | None = None

    def advance(self, ms: int) -> None:
        """Move logical time, letting deferred commits fire, and record what changed."""
        self._cluster.runtime.scheduler.advance(ms)
        self._tracker.sync()

    async def _deliver(
        self,
        request: ProxyRequest,
        before: list[dict[tuple[str, str, str], dict[str, Any]]] | None = None,
    ) -> ProxyResponse:
        self.advance(self._latency_ms)
        if before is not None:
            before.append(self._tracker.rows())
        req = request.request
        response = await self._client.request(
            req.method,
            f"http://{req.service}{req.path}",
            json=req.json,
            params=req.params,
            headers=dict(request.headers),
        )
        self._recorder.emit(
            "proxy",
            "delivered",
            step=request.step,
            purpose=request.purpose,
            service=req.service,
            method=req.method,
            path=req.path,
            status=response.status_code,
            idempotent_replay=response.headers.get("Idempotent-Replay") == "true",
        )
        self._tracker.sync()
        return ProxyResponse(response.status_code, response.json())

    async def send(self, request: ProxyRequest) -> ProxyResponse:
        with get_tracer().start_as_current_span("agentchaos.proxy.send") as span:
            span.set_attribute("agentchaos.step", request.step)
            span.set_attribute("agentchaos.purpose", request.purpose)
            span.set_attribute("agentchaos.attempt", request.attempt)
            span.set_attribute("http.request.method", request.request.method)
            span.set_attribute("url.path", request.request.path)
            span.set_attribute("agentchaos.service", request.request.service)
            before = self.injections
            result = await self._send(request)
            span.set_attribute("agentchaos.fault_injected", self.injections > before)
            span.set_attribute("agentchaos.timed_out", result.timed_out)
            if result.status_code is not None:
                span.set_attribute("http.response.status_code", result.status_code)
            return result

    def _inject(self, decision: FaultDecision, request: ProxyRequest, **extra: Any) -> None:
        self.injections += 1
        self._recorder.emit(
            "proxy",
            "fault_injected",
            fault_type=decision.fault_type,
            step=request.step,
            attempt=request.attempt,
            explanation=decision.explanation,
            **extra,
        )

    async def _send(self, request: ProxyRequest) -> ProxyResponse:
        self.calls += 1
        decision = self._policy.decide(request) if self._policy else None
        action = decision.action if decision else "pass"

        if (
            self.stale_write is not None
            and request.purpose == "verify"
            and self._policy is not None
            and request.step == self._policy.target_step
        ):
            result = await self._stale_check(request, self.stale_write)
            self.stale_write = None
        elif decision is not None and action == "fail_before_commit":
            self.fired = True
            self._inject(decision, request)
            self.advance(self._latency_ms)
            result = ProxyResponse(503, {"error": "service_unavailable"})
        else:
            after_accept = (
                decision is not None and action in AFTER_ACCEPT_ACTIONS and not self.fired
            )
            before: list[dict[tuple[str, str, str], dict[str, Any]]] = []
            scheduled = {e.seq for e in self._cluster.runtime.scheduler.pending()}
            actual = await self._deliver(request, before if action == "stale_read" else None)
            result = actual
            if decision is not None and after_accept:
                accepted = actual.status_code is not None and 200 <= actual.status_code < 300
                if not accepted:
                    # Unchanged: the agent sees the service's own rejection.
                    self.rejected_target_calls += 1
                else:
                    self.fired = True
                    extra: dict[str, Any] = (
                        {"rejected_before": self.rejected_target_calls}
                        if self.rejected_target_calls
                        else {}
                    )
                    if action == "stale_read":
                        extra["stage"] = "write"
                        self.stale_write = WriteDiff.between(
                            request.request.service, before[0], self._tracker.rows()
                        )
                        self._follow_deferred_commits(scheduled, self.stale_write)
                    self._inject(decision, request, **extra)
                    if action == "duplicate_delivery":
                        await self._deliver(request)
                    else:
                        self.advance(self._timeout_ms)
                        result = ProxyResponse(None, None, timed_out=True)

        self._recorder.emit(
            "proxy",
            "response_to_agent",
            step=request.step,
            purpose=request.purpose,
            attempt=request.attempt,
            status=result.status_code,
            timed_out=result.timed_out,
        )
        return result

    def _follow_deferred_commits(self, scheduled: set[int], write: WriteDiff) -> None:
        """A write answered 202 commits later: add what that commit changes to the write.

        Only the commit this write scheduled is followed, so a later retry's rows
        are never taken for the write's.
        """
        for event in self._cluster.runtime.scheduler.pending():
            if event.seq in scheduled:
                continue
            commit = event.callback

            def followed(commit: Any = commit) -> None:
                old = self._tracker.read()
                commit()
                write.add(WriteDiff.between(write.service, old, self._tracker.read()))

            event.callback = followed

    async def _stale_check(self, request: ProxyRequest, write: WriteDiff) -> ProxyResponse:
        """Deliver the check for real, then answer with the state from before the write."""
        actual = await self._deliver(request)
        if not actual.ok:
            return actual
        stale, hidden, reverted = write.stale(actual)
        explanation = (
            f"The check of {request.step} was answered with the state from before the "
            f"write: {hidden} row(s) hidden, {reverted} reverted."
            if hidden or reverted
            else f"The check of {request.step} showed nothing of the write to hide, so it "
            "was passed through unchanged."
        )
        self._inject(
            FaultDecision("stale_read", "stale_read", explanation),
            request,
            stage="stale_check",
            hidden=hidden,
            reverted=reverted,
            changed_nothing=not (hidden or reverted),
        )
        return stale

    def finish(self) -> None:
        """Record a fault that never fired: no call to its step was accepted (D68),
        or the agent never called that step at all."""
        policy = self._policy
        if policy is None or self.fired:
            return
        explanation = (
            f"No call to {policy.target_step} was accepted by the service, so the fault "
            f"never fired ({self.rejected_target_calls} rejected)."
            if self.rejected_target_calls
            else f"The agent never called {policy.target_step}, so the fault never fired."
        )
        self._recorder.emit(
            "proxy",
            "fault_not_fired",
            fault_type=policy.name,
            step=policy.target_step,
            rejected_calls=self.rejected_target_calls,
            explanation=explanation,
        )
