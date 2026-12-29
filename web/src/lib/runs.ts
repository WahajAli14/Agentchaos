import type { Batch, ProviderStatus } from "./api";

/** Batches the Benchmark and Invariants screens can show: deterministic matrices only.
 * Live batches are smoke tests, reported per model on the Providers screen. */
export function matrixBatches(batches: Batch[]): Batch[] {
  return batches.filter((b) => b.batch_id !== "adhoc" && b.modes === "deterministic");
}

/** The step to send: the chosen one only if the fault on screen can hit it, else the seed picks. */
export function stepToSend(eligibleSteps: string[], step: string): string | null {
  return step && eligibleSteps.includes(step) ? step : null;
}

export type Exclusion = "provider_aborted" | "agent_crashed";

/** Why a live run is left out of every statistic, or null if it is counted. */
export function exclusionNote(excluded: Exclusion | null | undefined): string | null {
  if (excluded === "provider_aborted") return "cut short by the provider; left out of the live statistics";
  if (excluded === "agent_crashed") return "the harness crashed; left out of the live statistics";
  return null;
}

/** A provider skipped until its quota resets (its circuit stays closed). */
export function quotaNote(provider: ProviderStatus): string | null {
  const s = provider.quota_resets_in_s;
  if (s === null || s <= 0) return null;
  return `quota exhausted, resets in ${s >= 120 ? `${Math.round(s / 60)} min` : `${Math.round(s)} s`}`;
}
