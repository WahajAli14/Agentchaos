import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError } from "./api";

const respond = (status: number, body: unknown) =>
  vi.spyOn(globalThis, "fetch").mockResolvedValue(
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }),
  );

afterEach(() => vi.restoreAllMocks());

describe("api errors", () => {
  it("shows a FastAPI validation error as field and message, not raw JSON", async () => {
    respond(422, {
      detail: [
        { type: "greater_than_equal", loc: ["body", "seeds"], msg: "Input should be greater than or equal to 1", input: 0, ctx: { ge: 1 } },
        { type: "int_parsing", loc: ["body", "start_seed"], msg: "Input should be a valid integer", input: "x" },
      ],
    });
    const error = await api.startBenchmark(0).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(422);
    expect((error as ApiError).message).toBe(
      "HTTP 422 from /api/benchmark: seeds: Input should be greater than or equal to 1; start_seed: Input should be a valid integer",
    );
  });

  it("keeps a plain string detail as it is", async () => {
    respond(404, { detail: "run run_9 not found" });
    await expect(api.run("run_9")).rejects.toThrow("HTTP 404 from /api/runs/run_9: run run_9 not found");
  });

  it("falls back to the status text when the body is not JSON", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("<html>bad gateway</html>", { status: 502, statusText: "Bad Gateway" }));
    await expect(api.settings()).rejects.toThrow("HTTP 502 from /api/settings: Bad Gateway");
  });

  it("keeps the status text when a JSON error body has no detail", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ error: "x" }), { status: 503, statusText: "Service Unavailable" }),
    );
    await expect(api.settings()).rejects.toThrow("HTTP 503 from /api/settings: Service Unavailable");
  });

  it("says the API is unreachable when fetch itself fails", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(api.settings()).rejects.toMatchObject({ status: 0 });
  });
});
