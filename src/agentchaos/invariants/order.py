"""Invariants for the order workflow.

Only `issued` invoices and `active` reservations count; voided invoices and
released reservations are history, not current state.
"""

from collections import defaultdict
from dataclasses import dataclass

from agentchaos.invariants.base import GroundTruth, InvariantResult, Row, Violation


def _issued_invoices_by_order(truth: GroundTruth) -> dict[str, list[Row]]:
    grouped: dict[str, list[Row]] = defaultdict(list)
    for invoice in truth.invoices:
        if invoice["status"] == "issued":
            grouped[invoice["order_id"]].append(invoice)
    return grouped


def _active_reservations(truth: GroundTruth) -> list[Row]:
    return [r for r in truth.reservations if r["status"] == "active"]


def _confirmed_orders(truth: GroundTruth) -> list[Row]:
    return [o for o in truth.orders if o["status"] == "confirmed"]


@dataclass(frozen=True)
class SingleInvoicePerConfirmedOrder:
    """More than one issued invoice for a confirmed order.

    Together with `ConfirmedOrderHasInvoice` this is "exactly one invoice per
    confirmed order"; they are split so a missing invoice is counted once.
    """

    name: str = "single_invoice_per_confirmed_order"
    description: str = "A confirmed order has at most one issued invoice"

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        invoices = _issued_invoices_by_order(truth)
        violations = tuple(
            Violation(
                self.name,
                "order",
                order["id"],
                {"issued_invoice_ids": sorted(i["id"] for i in invoices[order["id"]])},
            )
            for order in _confirmed_orders(truth)
            if len(invoices.get(order["id"], [])) > 1
        )
        return InvariantResult(self.name, violations)


@dataclass(frozen=True)
class ReservedStockMatchesConfirmedOrders:
    name: str = "reserved_stock_matches_confirmed_orders"
    description: str = "Per SKU, reserved stock equals the quantity of confirmed orders"

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        confirmed: dict[str, int] = defaultdict(int)
        for order in _confirmed_orders(truth):
            confirmed[order["sku"]] += order["quantity"]
        active: dict[str, int] = defaultdict(int)
        for reservation in _active_reservations(truth):
            active[reservation["sku"]] += reservation["quantity"]
        reserved = {row["sku"]: row["reserved"] for row in truth.stock}
        violations = []
        for sku in sorted(set(confirmed) | set(active) | set(reserved)):
            counts = {
                "stock_reserved": reserved.get(sku, 0),
                "active_reservation_quantity": active.get(sku, 0),
                "confirmed_order_quantity": confirmed.get(sku, 0),
            }
            if len(set(counts.values())) > 1:
                violations.append(Violation(self.name, "sku", sku, counts))
        return InvariantResult(self.name, tuple(violations))


@dataclass(frozen=True)
class InvoiceHasReservation:
    name: str = "no_invoice_without_reservation"
    description: str = "Every issued invoice belongs to an order with an active reservation"

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        reserved_orders = {r["order_id"] for r in _active_reservations(truth)}
        violations = tuple(
            Violation(self.name, "invoice", invoice["id"], {"order_id": invoice["order_id"]})
            for invoice in truth.invoices
            if invoice["status"] == "issued" and invoice["order_id"] not in reserved_orders
        )
        return InvariantResult(self.name, violations)


@dataclass(frozen=True)
class ConfirmedOrderHasInvoice:
    name: str = "no_confirmed_order_without_invoice"
    description: str = "Every confirmed order has an issued invoice"

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        invoices = _issued_invoices_by_order(truth)
        violations = tuple(
            Violation(self.name, "order", order["id"], {})
            for order in _confirmed_orders(truth)
            if not invoices.get(order["id"])
        )
        return InvariantResult(self.name, violations)


@dataclass(frozen=True)
class ConfirmedOrderReferencesItsRecords:
    """A confirmed order points at its own issued invoice and active reservation.

    The orders service trusts the caller and stores whatever ids confirm_order
    is given, so an agent that voids and re-issues an invoice (or re-makes a
    reservation) and then confirms with the old id passes every count-based check.
    """

    name: str = "confirmed_order_references_its_records"
    description: str = (
        "A confirmed order points at its own issued invoice and its own active reservation"
    )

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        tables = {
            "invoice": ({row["id"]: row for row in truth.invoices}, "issued"),
            "reservation": ({row["id"]: row for row in truth.reservations}, "active"),
        }
        violations = []
        for order in _confirmed_orders(truth):
            for kind, (rows, live_status) in tables.items():
                field = f"{kind}_id"
                ref = order.get(field)
                record = rows.get(ref) if ref else None
                if not ref:
                    problem = f"no {field}"
                elif record is None:
                    problem = f"{kind} {ref} does not exist"
                elif record["order_id"] != order["id"]:
                    problem = f"{kind} belongs to order {record['order_id']}"
                elif record["status"] != live_status:
                    problem = f"{kind} is {record['status']}"
                else:
                    continue
                violations.append(
                    Violation(
                        self.name,
                        "order",
                        order["id"],
                        {"field": field, "points_to": ref, "problem": problem},
                    )
                )
        return InvariantResult(self.name, tuple(violations))


@dataclass(frozen=True)
class InvoiceAmountMatchesOrder:
    """An issued invoice bills exactly quantity x unit price of its order.

    Billing accepts any amount, and a live model computes it itself, so a wrong
    total would otherwise pass every other invariant.
    """

    name: str = "invoice_amount_matches_order"
    description: str = "Every issued invoice bills quantity x unit price of its order"

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        orders = {order["id"]: order for order in truth.orders}
        violations = []
        for invoice in truth.invoices:
            order = orders.get(invoice["order_id"])
            if invoice["status"] != "issued" or order is None:
                continue
            total = order["quantity"] * order["unit_price_cents"]
            if invoice["amount_cents"] != total:
                violations.append(
                    Violation(
                        self.name,
                        "invoice",
                        invoice["id"],
                        {
                            "order_id": invoice["order_id"],
                            "amount_cents": invoice["amount_cents"],
                            "order_total_cents": total,
                        },
                    )
                )
        return InvariantResult(self.name, tuple(violations))


@dataclass(frozen=True)
class NotificationReferencesExistingOrder:
    """Every notification is for an order that exists (D67).

    The notifications service accepts any order id, so a confirmation sent to a
    mistyped id is stored and the real customer is never told. A confirmed order
    without a notification is not a violation: the notification step is
    optional, and its failure does not fail the workflow.
    """

    name: str = "notification_references_existing_order"
    description: str = "Every notification is for an order that exists"

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        orders = {order["id"] for order in truth.orders}
        violations = tuple(
            Violation(self.name, "notification", note["id"], {"order_id": note["order_id"]})
            for note in truth.notifications
            if note["order_id"] not in orders
        )
        return InvariantResult(self.name, violations)


@dataclass(frozen=True)
class NoOrphanedReservations:
    """An active reservation older than the grace period whose order is not confirmed."""

    grace_ms: int = 30_000
    name: str = "no_orphaned_reservations"
    description: str = "No active reservation outlives the grace period without a confirmed order"

    def check(self, truth: GroundTruth, now_ms: int) -> InvariantResult:
        status = {order["id"]: order["status"] for order in truth.orders}
        violations = tuple(
            Violation(
                self.name,
                "reservation",
                reservation["id"],
                {
                    "order_id": reservation["order_id"],
                    "order_status": status.get(reservation["order_id"], "missing"),
                    "age_ms": now_ms - reservation["created_at_ms"],
                },
            )
            for reservation in _active_reservations(truth)
            if status.get(reservation["order_id"]) != "confirmed"
            and now_ms - reservation["created_at_ms"] > self.grace_ms
        )
        return InvariantResult(self.name, violations)


def order_invariants(
    orphan_grace_ms: int = 30_000,
) -> tuple[
    SingleInvoicePerConfirmedOrder,
    ReservedStockMatchesConfirmedOrders,
    InvoiceHasReservation,
    ConfirmedOrderHasInvoice,
    ConfirmedOrderReferencesItsRecords,
    InvoiceAmountMatchesOrder,
    NotificationReferencesExistingOrder,
    NoOrphanedReservations,
]:
    return (
        SingleInvoicePerConfirmedOrder(),
        ReservedStockMatchesConfirmedOrders(),
        InvoiceHasReservation(),
        ConfirmedOrderHasInvoice(),
        ConfirmedOrderReferencesItsRecords(),
        InvoiceAmountMatchesOrder(),
        NotificationReferencesExistingOrder(),
        NoOrphanedReservations(grace_ms=orphan_grace_ms),
    )
