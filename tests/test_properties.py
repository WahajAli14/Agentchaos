"""Property: whatever sequence of extra writes hits the services, the checker
agrees with an independent model of the state, and a violated run can never be
stored as `verified_recovery`."""

import asyncio
import tempfile
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from agentchaos.invariants import InvariantChecker
from agentchaos.results.states import Classification, ExecutionState, InvalidOutcome
from agentchaos.results.store import ResultsStore
from agentchaos.services.cluster import ServiceCluster
from agentchaos.workflows.order import DEFAULT_ORDER_INPUT, OrderWorkflow
from tests.conftest import run_workflow

OPS = (
    "add_invoice",
    "add_wrong_invoice",
    "void_invoice",
    "add_reservation",
    "release_reservation",
    "notify_unknown_order",
)
TOTAL = DEFAULT_ORDER_INPUT["quantity"] * DEFAULT_ORDER_INPUT["unit_price_cents"]


async def apply(cluster: ServiceCluster, ops: list[str]) -> tuple[list[int], int, bool, int]:
    """Happy path, then `ops`.

    Returns the model's issued invoice amounts, active reservation count,
    whether the invoice and reservation the order was confirmed with are still
    live, and how many notifications went to an order that does not exist.
    """
    spec = OrderWorkflow()
    async with cluster.client() as client:
        ctx = await run_workflow(spec, client, DEFAULT_ORDER_INPUT)
        invoices = [(ctx["invoice_id"], TOTAL)]
        reservations = [ctx["reservation_id"]]
        stray = 0
        for op in ops:
            if op in ("add_invoice", "add_wrong_invoice"):
                amount = TOTAL if op == "add_invoice" else TOTAL - 1
                r = await client.post(
                    "http://billing/invoices",
                    json={"order_id": ctx["order_id"], "amount_cents": amount},
                )
                invoices.append((r.json()["id"], amount))
            elif op == "void_invoice" and invoices:
                await client.post(f"http://billing/invoices/{invoices.pop()[0]}/void")
            elif op == "add_reservation":
                r = await client.post(
                    "http://inventory/reservations",
                    json={"order_id": ctx["order_id"], "sku": ctx["sku"], "quantity": 3},
                )
                reservations.append(r.json()["id"])
            elif op == "release_reservation" and reservations:
                await client.post(f"http://inventory/reservations/{reservations.pop()}/release")
            elif op == "notify_unknown_order":
                r = await client.post(
                    "http://notifications/notifications",
                    json={"order_id": f"{ctx['order_id']}?", "kind": f"typo_{stray}"},
                )
                stray += r.status_code == 201
    originals_live = (
        bool(invoices)
        and invoices[0][0] == ctx["invoice_id"]
        and bool(reservations)
        and reservations[0] == ctx["reservation_id"]
    )
    return [amount for _, amount in invoices], len(reservations), originals_live, stray


@settings(max_examples=40, deadline=None)
@given(ops=st.lists(st.sampled_from(OPS), max_size=8), seed=st.integers(0, 2**16))
# One invoice left, but for the wrong total: only the amount invariant sees it.
@example(ops=["void_invoice", "add_wrong_invoice"], seed=0)
# Counts balance, but the order points at the released reservation.
@example(ops=["release_reservation", "add_reservation"], seed=0)
# Every record is right, but the confirmation went to a mistyped order id.
@example(ops=["notify_unknown_order"], seed=0)
def test_violated_state_is_always_detected_and_never_verified(ops: list[str], seed: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cluster = ServiceCluster(Path(tmp) / "services", seed=seed)
        store = ResultsStore(Path(tmp) / "results" / "results.db")
        try:
            cluster.reset(seed)
            issued, active, originals_live, stray = asyncio.run(apply(cluster, ops))
            report = InvariantChecker(OrderWorkflow().invariants()).check(
                cluster.ground_truth(), cluster.runtime.clock.now_ms()
            )
            # Exactly one issued invoice, for the order total, and one active
            # reservation, and they are the ones the order was confirmed with;
            # no notification for an order that does not exist.
            assert report.passed == (
                issued == [TOTAL] and active == 1 and originals_live and stray == 0
            )

            store.create_run(
                "run",
                scenario="property",
                workflow="order_fulfilment",
                mode="deterministic",
                seed=seed,
                fault_type=None,
                controls=[],
                logical_ms=0,
            )
            store.record_invariant_report("run", report)
            store.transition("run", ExecutionState.RESOLVED, 1, "done")
            if report.passed:
                store.record_outcome(
                    "run", classification=Classification.VERIFIED_RECOVERY, explanation="ok"
                )
            else:
                with pytest.raises(InvalidOutcome):
                    store.record_outcome(
                        "run", classification=Classification.VERIFIED_RECOVERY, explanation="no"
                    )
                assert store.outcome("run") is None
        finally:
            cluster.close()
            store.close()
