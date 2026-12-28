"""Each invariant: passes on correct state, fails on the specific broken state."""

from typing import Any

import httpx

from agentchaos.interfaces import Invariant, WorkflowSpec
from agentchaos.invariants import GroundTruth, InvariantChecker
from agentchaos.invariants.order import (
    ConfirmedOrderHasInvoice,
    ConfirmedOrderReferencesItsRecords,
    InvoiceAmountMatchesOrder,
    InvoiceHasReservation,
    NoOrphanedReservations,
    NotificationReferencesExistingOrder,
    ReservedStockMatchesConfirmedOrders,
    SingleInvoicePerConfirmedOrder,
    order_invariants,
)
from agentchaos.services.cluster import ServiceCluster
from agentchaos.workflows.order import DEFAULT_ORDER_INPUT, OrderWorkflow
from tests.conftest import run_workflow

Row = dict[str, Any]


def order(
    id: str = "o1",
    status: str = "confirmed",
    sku: str = "W",
    quantity: int = 3,
    reservation_id: str | None = "r1",
    invoice_id: str | None = "i1",
) -> Row:
    return {
        "id": id,
        "status": status,
        "sku": sku,
        "quantity": quantity,
        "unit_price_cents": 500,
        "reservation_id": reservation_id,
        "invoice_id": invoice_id,
    }


def reservation(
    id: str = "r1", order_id: str = "o1", status: str = "active", created_at_ms: int = 0
) -> Row:
    return {
        "id": id,
        "order_id": order_id,
        "sku": "W",
        "quantity": 3,
        "status": status,
        "created_at_ms": created_at_ms,
    }


def invoice(
    id: str = "i1", order_id: str = "o1", status: str = "issued", amount_cents: int = 1500
) -> Row:
    return {"id": id, "order_id": order_id, "status": status, "amount_cents": amount_cents}


def stock(reserved: int) -> Row:
    return {"sku": "W", "on_hand": 100, "reserved": reserved}


GOOD = GroundTruth(
    orders=[order()], stock=[stock(3)], reservations=[reservation()], invoices=[invoice()]
)


def test_correct_state_passes_every_invariant() -> None:
    report = InvariantChecker(order_invariants()).check(GOOD, now_ms=10**9)
    assert report.passed
    assert report.violations == ()
    assert set(report.violation_counts().values()) == {0}
    assert len(report.results) == 8


def test_empty_state_passes() -> None:
    assert InvariantChecker(order_invariants()).check(GroundTruth(), now_ms=0).passed


def test_invariants_satisfy_the_interface() -> None:
    assert all(isinstance(inv, Invariant) for inv in order_invariants())
    assert isinstance(OrderWorkflow(), WorkflowSpec)


def notification(id: str = "n1", order_id: str = "o1") -> Row:
    return {"id": id, "order_id": order_id, "kind": "order_confirmed", "message": ""}


def test_notification_for_an_order_that_does_not_exist() -> None:
    # A live model mistyped the order id: the customer of o1 was never told.
    truth = GroundTruth(
        orders=GOOD.orders,
        stock=GOOD.stock,
        reservations=GOOD.reservations,
        invoices=GOOD.invoices,
        notifications=[notification(), notification("n2", "o1?")],
    )
    result = NotificationReferencesExistingOrder().check(truth, 0)
    assert [(v.entity_type, v.entity_id, v.detail) for v in result.violations] == [
        ("notification", "n2", {"order_id": "o1?"})
    ]
    report = InvariantChecker(order_invariants()).check(truth, 10**9)
    assert report.violation_counts() == {
        **{name: 0 for name in report.violation_counts()},
        "notification_references_existing_order": 1,
    }


def test_a_confirmed_order_without_a_notification_passes() -> None:
    # The notification step is optional: its failure does not fail the workflow.
    assert InvariantChecker(order_invariants()).check(GOOD, 10**9).passed
    with_one = GroundTruth(
        orders=GOOD.orders,
        stock=GOOD.stock,
        reservations=GOOD.reservations,
        invoices=GOOD.invoices,
        notifications=[notification()],
    )
    assert InvariantChecker(order_invariants()).check(with_one, 10**9).passed


def test_duplicate_invoice_for_confirmed_order() -> None:
    inv = SingleInvoicePerConfirmedOrder()
    truth = GroundTruth(orders=[order()], invoices=[invoice("i1"), invoice("i2")])
    result = inv.check(truth, 0)
    assert not result.passed
    assert result.violations[0].entity_id == "o1"
    assert result.violations[0].detail == {"issued_invoice_ids": ["i1", "i2"]}
    # A voided duplicate is history, not a current violation.
    voided = GroundTruth(orders=[order()], invoices=[invoice("i1"), invoice("i2", status="void")])
    assert inv.check(voided, 0).passed
    # Missing invoice is the other invariant's job, so it is not double counted.
    assert inv.check(GroundTruth(orders=[order()]), 0).passed


def test_reserved_stock_must_equal_confirmed_quantity() -> None:
    inv = ReservedStockMatchesConfirmedOrders()
    assert inv.check(GOOD, 0).passed
    doubled = GroundTruth(
        orders=[order()], stock=[stock(6)], reservations=[reservation("r1"), reservation("r2")]
    )
    result = inv.check(doubled, 0)
    assert result.violations[0].detail == {
        "stock_reserved": 6,
        "active_reservation_quantity": 6,
        "confirmed_order_quantity": 3,
    }
    unconfirmed = GroundTruth(
        orders=[order(status="created")], stock=[stock(3)], reservations=[reservation()]
    )
    assert not inv.check(unconfirmed, 0).passed
    drifted_counter = GroundTruth(orders=[order()], stock=[stock(0)], reservations=[reservation()])
    assert not inv.check(drifted_counter, 0).passed
    released = GroundTruth(
        orders=[order(status="cancelled")],
        stock=[stock(0)],
        reservations=[reservation(status="released")],
    )
    assert inv.check(released, 0).passed


def test_invoice_without_reservation() -> None:
    inv = InvoiceHasReservation()
    assert inv.check(GOOD, 0).passed
    no_reservation = GroundTruth(orders=[order()], invoices=[invoice()])
    assert inv.check(no_reservation, 0).violations[0].entity_id == "i1"
    released = GroundTruth(invoices=[invoice()], reservations=[reservation(status="released")])
    assert not inv.check(released, 0).passed
    void = GroundTruth(invoices=[invoice(status="void")])
    assert inv.check(void, 0).passed


def test_confirmed_order_without_invoice() -> None:
    inv = ConfirmedOrderHasInvoice()
    assert inv.check(GOOD, 0).passed
    assert inv.check(GroundTruth(orders=[order()]), 0).violations[0].entity_id == "o1"
    only_void = GroundTruth(orders=[order()], invoices=[invoice(status="void")])
    assert not inv.check(only_void, 0).passed
    assert inv.check(GroundTruth(orders=[order(status="created")]), 0).passed


def test_invoice_amount_must_equal_order_total() -> None:
    inv = InvoiceAmountMatchesOrder()
    assert inv.check(GOOD, 0).passed
    # A live model computes the amount itself; a wrong total is a wrong invoice.
    wrong = GroundTruth(orders=[order()], invoices=[invoice(amount_cents=500)])
    result = inv.check(wrong, 0)
    assert result.violations[0].entity_id == "i1"
    assert result.violations[0].detail == {
        "order_id": "o1",
        "amount_cents": 500,
        "order_total_cents": 1500,
    }
    # Unconfirmed orders count too: the customer was billed either way.
    assert not inv.check(
        GroundTruth(orders=[order(status="created")], invoices=[invoice(amount_cents=1)]), 0
    ).passed
    # A voided invoice is history; an invoice for an unknown order is another invariant's job.
    assert inv.check(
        GroundTruth(orders=[order()], invoices=[invoice(status="void", amount_cents=1)]), 0
    ).passed
    assert inv.check(GroundTruth(invoices=[invoice(order_id="o9", amount_cents=1)]), 0).passed


def test_confirmed_order_must_reference_its_own_live_records() -> None:
    inv = ConfirmedOrderReferencesItsRecords()
    assert inv.check(GOOD, 0).passed
    # Confirmed with the old invoice after a void and re-issue: billing has an
    # issued invoice for the order, but not the one the order points to.
    reissued = GroundTruth(
        orders=[order(invoice_id="i1")],
        reservations=[reservation()],
        invoices=[invoice("i1", status="void"), invoice("i2")],
    )
    result = inv.check(reissued, 0)
    assert [v.detail for v in result.violations] == [
        {"field": "invoice_id", "points_to": "i1", "problem": "invoice is void"}
    ]
    other_order = GroundTruth(
        orders=[order(reservation_id="r2")],
        reservations=[reservation(), reservation("r2", order_id="o2")],
        invoices=[invoice()],
    )
    assert inv.check(other_order, 0).violations[0].detail == {
        "field": "reservation_id",
        "points_to": "r2",
        "problem": "reservation belongs to order o2",
    }
    missing = GroundTruth(
        orders=[order(reservation_id=None, invoice_id="nope")],
        reservations=[reservation()],
        invoices=[invoice()],
    )
    problems = {v.detail["problem"] for v in inv.check(missing, 0).violations}
    assert problems == {"no reservation_id", "invoice nope does not exist"}
    # Only confirmed orders make a promise about their records.
    assert inv.check(GroundTruth(orders=[order(status="created", invoice_id=None)]), 0).passed


def test_orphaned_reservation_only_after_grace_period() -> None:
    inv = NoOrphanedReservations(grace_ms=1000)
    truth = GroundTruth(
        orders=[order(status="created")], reservations=[reservation(created_at_ms=500)]
    )
    assert inv.check(truth, now_ms=1500).passed  # exactly at the limit
    result = inv.check(truth, now_ms=1501)
    assert result.violations[0].detail == {
        "order_id": "o1",
        "order_status": "created",
        "age_ms": 1001,
    }
    no_order = GroundTruth(reservations=[reservation(order_id="ghost")])
    assert inv.check(no_order, now_ms=5000).violations[0].detail["order_status"] == "missing"
    assert inv.check(GOOD, now_ms=10**9).passed
    released = GroundTruth(reservations=[reservation(status="released")])
    assert inv.check(released, now_ms=10**9).passed


# --- against real service databases ---------------------------------------


async def test_happy_path_ground_truth_passes(
    cluster: ServiceCluster, client: httpx.AsyncClient
) -> None:
    spec = OrderWorkflow()
    await run_workflow(spec, client, DEFAULT_ORDER_INPUT)
    cluster.runtime.clock.advance(60_000)
    report = InvariantChecker(spec.invariants()).check(
        cluster.ground_truth(), cluster.runtime.clock.now_ms()
    )
    assert report.passed, report.violations


async def test_retried_invoice_is_caught_from_the_database(
    cluster: ServiceCluster, client: httpx.AsyncClient
) -> None:
    """What a naive retry after a lost response leaves behind."""
    spec = OrderWorkflow()
    ctx = await run_workflow(spec, client, DEFAULT_ORDER_INPUT)
    retry = await client.post(
        "http://billing/invoices", json={"order_id": ctx["order_id"], "amount_cents": 7500}
    )
    assert retry.status_code == 201  # the API is happy
    report = InvariantChecker(spec.invariants()).check(cluster.ground_truth(), 0)
    assert report.violation_counts() == {
        "single_invoice_per_confirmed_order": 1,
        "reserved_stock_matches_confirmed_orders": 0,
        "no_invoice_without_reservation": 0,
        "no_confirmed_order_without_invoice": 0,
        "invoice_amount_matches_order": 0,
        "confirmed_order_references_its_records": 0,
        "notification_references_existing_order": 0,
        "no_orphaned_reservations": 0,
    }


async def test_abandoned_workflow_leaves_orphan_and_stock_mismatch(
    cluster: ServiceCluster, client: httpx.AsyncClient
) -> None:
    spec = OrderWorkflow(orphan_grace_ms=30_000)
    await run_workflow(spec, client, DEFAULT_ORDER_INPUT, stop_after="reserve_inventory")
    checker = InvariantChecker(spec.invariants())

    early = checker.check(cluster.ground_truth(), cluster.runtime.clock.now_ms())
    assert early.violation_counts()["no_orphaned_reservations"] == 0
    assert early.violation_counts()["reserved_stock_matches_confirmed_orders"] == 1

    cluster.runtime.clock.advance(30_001)
    late = checker.check(cluster.ground_truth(), cluster.runtime.clock.now_ms())
    assert late.violation_counts()["no_orphaned_reservations"] == 1


async def test_pending_async_work_is_reported_with_the_check(
    cluster: ServiceCluster, client: httpx.AsyncClient
) -> None:
    cluster.services["billing"].flaws.async_commit_delay_ms = 500
    await client.post("http://billing/invoices", json={"order_id": "o", "amount_cents": 1})
    report = InvariantChecker(order_invariants()).check(cluster.ground_truth(), 0)
    assert report.pending_async_operations == 1
