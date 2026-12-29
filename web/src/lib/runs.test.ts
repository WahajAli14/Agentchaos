import { describe, expect, it } from "vitest";
import type { Batch, ProviderStatus } from "./api";
import { exclusionNote, matrixBatches, quotaNote, stepToSend } from "./runs";

const batch = (batch_id: string, modes: string): Batch => ({
  batch_id, modes, runs: 1, first_seed: 1, last_seed: 1, recorded_at: "", models: null,
});

describe("matrixBatches", () => {
  it("offers only deterministic benchmark batches, never live or ad hoc ones", () => {
    const listed = [batch("live_000643", "live"), batch("batch_000002", "deterministic"), batch("adhoc", "deterministic"), batch("live_000700", "live,deterministic")];
    expect(matrixBatches(listed).map((b) => b.batch_id)).toEqual(["batch_000002"]);
  });
});

describe("stepToSend", () => {
  it("sends a chosen step only when the shown fault can hit it", () => {
    expect(stepToSend(["create_order", "notify_customer"], "notify_customer")).toBe("notify_customer");
    // Moved to a fault that cannot hit it (or to no_fault): the seed chooses.
    expect(stepToSend(["create_order", "create_invoice"], "notify_customer")).toBeNull();
    expect(stepToSend([], "notify_customer")).toBeNull();
    expect(stepToSend(["create_order"], "")).toBeNull();
  });
});

describe("exclusionNote", () => {
  it("says why a run is left out of the live statistics", () => {
    expect(exclusionNote("provider_aborted")).toMatch(/cut short by the provider/);
    expect(exclusionNote("agent_crashed")).toMatch(/harness crashed/);
    expect(exclusionNote(null)).toBeNull();
    expect(exclusionNote(undefined)).toBeNull();
  });
});

describe("quotaNote", () => {
  const provider = (quota: number | null): ProviderStatus => ({
    name: "groq", model: "m", priority: 1, enabled: true, healthy: true, health_checked: true, reason: null,
    masked_key: "", supports_tools: true, circuit: "closed", quota_resets_in_s: quota, rate_limit: null, calls: 0, failures: 0,
  });
  it("shows a quota block, which a closed circuit hides", () => {
    expect(quotaNote(provider(600))).toBe("quota exhausted, resets in 10 min");
    expect(quotaNote(provider(42))).toBe("quota exhausted, resets in 42 s");
    expect(quotaNote(provider(0))).toBeNull();
    expect(quotaNote(provider(null))).toBeNull();
  });
});
