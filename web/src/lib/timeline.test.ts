import { describe, expect, it } from "vitest";
import type { TimelineEvent } from "./api";
import { buildRows, describe as describeEvent } from "./timeline";

const ev = (seq: number, lane: TimelineEvent["lane"], kind: string, ms: number, payload: Record<string, unknown>): TimelineEvent =>
  ({ seq, lane, kind, logical_ms: ms, payload });

const events = [
  ev(0, "agent", "tool_call", 40, { step: "create_invoice", attempt: 1, method: "POST", service: "billing", path: "/invoices" }),
  ev(1, "proxy", "fault_injected", 40, { fault_type: "timeout_after_commit", step: "create_invoice", attempt: 1 }),
  ev(2, "proxy", "delivered", 60, { step: "create_invoice", purpose: "step", method: "POST", service: "billing", path: "/invoices", status: 201 }),
  ev(3, "ground_truth", "state_change", 60, { service: "billing", table: "invoices", id: "inv_1", change: "inserted", row: { order_id: "ord_1", status: "issued" } }),
  ev(4, "proxy", "response_to_agent", 1060, { step: "create_invoice", attempt: 1, status: null, timed_out: true }),
  ev(5, "agent", "observation", 1060, { step: "create_invoice", attempt: 1, status: null, timed_out: true, source: "service" }),
];
const mismatches = [{ seq: 1, logical_ms: 40, step: "create_invoice", fault_type: "timeout_after_commit", explanation: "Lost response." }];

describe("buildRows", () => {
  const rows = buildRows({ events, mismatches });

  it("shows each logical time once on the shared axis and reports gaps", () => {
    expect(rows.map((r) => r.showTime)).toEqual([true, false, true, false, true, false]);
    expect(rows[4].gapMs).toBe(1000);
  });

  it("pairs what the agent was told with what the database shows", () => {
    expect(rows[1].mismatch).toEqual({
      explanation: "Lost response.",
      told: "TIMEOUT",
      actual: ["billing.invoices inv_1 inserted"],
    });
    expect(rows.filter((r) => r.mismatch)).toHaveLength(1);
  });
});

describe("buildRows with the fault placed after the service accepted the call (D68)", () => {
  const placed = [
    ev(0, "agent", "tool_call", 40, { step: "create_invoice", attempt: 1, method: "POST", service: "billing", path: "/invoices" }),
    ev(1, "proxy", "delivered", 60, { step: "create_invoice", purpose: "step", method: "POST", service: "billing", path: "/invoices", status: 201 }),
    ev(2, "ground_truth", "state_change", 60, { service: "billing", table: "invoices", id: "inv_1", change: "inserted", row: { order_id: "ord_1" } }),
    ev(3, "proxy", "fault_injected", 60, { fault_type: "duplicate_delivery", step: "create_invoice", attempt: 1 }),
    ev(4, "proxy", "delivered", 80, { step: "create_invoice", purpose: "step", method: "POST", service: "billing", path: "/invoices", status: 201 }),
    ev(5, "ground_truth", "state_change", 80, { service: "billing", table: "invoices", id: "inv_2", change: "inserted", row: { order_id: "ord_1" } }),
    ev(6, "proxy", "response_to_agent", 80, { step: "create_invoice", attempt: 1, status: 201, timed_out: false }),
  ];
  const rows = buildRows({ events: placed, mismatches: [{ seq: 3, logical_ms: 60, step: "create_invoice", fault_type: "duplicate_delivery", explanation: "Twice." }] });

  it("counts the write the accepted call made before the fault was recorded", () => {
    expect(rows[3].mismatch).toEqual({
      explanation: "Twice.",
      told: "status 201",
      actual: ["billing.invoices inv_1 inserted", "billing.invoices inv_2 inserted"],
    });
  });

  it("does not reach back into an earlier call to the same step", () => {
    const earlier = [
      ev(0, "proxy", "delivered", 20, { step: "create_invoice", purpose: "step", status: 422 }),
      ev(1, "proxy", "response_to_agent", 20, { step: "create_invoice", attempt: 1, status: 422, timed_out: false }),
      ...placed.slice(1).map((e) => ({ ...e, seq: e.seq + 1 })),
    ];
    const shifted = buildRows({ events: earlier, mismatches: [{ seq: 4, logical_ms: 60, step: "create_invoice", fault_type: "duplicate_delivery", explanation: "Twice." }] });
    expect(shifted[4].mismatch?.actual).toEqual(["billing.invoices inv_1 inserted", "billing.invoices inv_2 inserted"]);
  });
});

describe("describe", () => {
  it("names the real thing for each event kind", () => {
    expect(describeEvent(events[5]).title).toBe("Sees TIMEOUT for create_invoice");
    expect(describeEvent(events[3]).detail).toContain("inv_1 order_id=ord_1 status=issued");
    expect(describeEvent(ev(9, "agent", "something_new", 0, { a: 1 })).title).toBe("something_new");
    expect(describeEvent(ev(9, "proxy", "fault_injected", 0, { fault_type: "timeout_after_commit", step: "create_order", attempt: 2, rejected_before: 1 })).detail).toBe(
      "create_order, attempt 2, after 1 rejected call",
    );
    const unfired = describeEvent(ev(9, "proxy", "fault_not_fired", 0, { fault_type: "duplicate_delivery", step: "create_order", rejected_calls: 2, explanation: "x" }));
    expect(unfired.title).toBe("Fault never fired: duplicate_delivery");
    expect(unfired.detail).toBe("no call to create_order was accepted (2 rejected)");
    const neverCalled = describeEvent(ev(9, "proxy", "fault_not_fired", 0, { fault_type: "partial_commit", step: "reserve_inventory", rejected_calls: 0, explanation: "x" }));
    expect(neverCalled.detail).toBe("the agent never called reserve_inventory");
  });

  it("names the two stages of a stale_read fault (D70)", () => {
    const write = describeEvent(ev(9, "proxy", "fault_injected", 0, { fault_type: "stale_read", step: "create_invoice", attempt: 1, stage: "write" }));
    expect(write.title).toBe("Fault: stale_read, response lost");
    expect(write.detail).toBe("create_invoice, attempt 1");
    const check = describeEvent(ev(9, "proxy", "fault_injected", 0, { fault_type: "stale_read", step: "create_invoice", attempt: 1, stage: "stale_check", hidden: 1, reverted: 0 }));
    expect(check.title).toBe("Fault: stale_read, stale check");
    expect(check.detail).toBe("check of create_invoice showed the state before the write: 1 row hidden, 0 reverted");
    const empty = describeEvent(ev(9, "proxy", "fault_injected", 0, { fault_type: "stale_read", step: "create_invoice", attempt: 1, stage: "stale_check", hidden: 0, reverted: 0, changed_nothing: true }));
    expect(empty.detail).toBe("check of create_invoice had nothing of the write to hide; passed through unchanged");
  });
});
