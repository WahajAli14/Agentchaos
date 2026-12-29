import { expect, test, type Page } from "@playwright/test";

const SHOTS = "../docs/screenshots";

test.describe.configure({ mode: "serial" });

async function useTheme(page: Page, theme: "dark" | "light") {
  await page.addInitScript((value) => localStorage.setItem("theme", value), theme);
}

for (const theme of ["dark", "light"] as const) {
  test(`screenshots with real benchmark data (${theme})`, async ({ page, request }) => {
    await useTheme(page, theme);
    const runs = await (await request.get("/api/runs?batch_id=batch_000001")).json();
    const failing = runs.find(
      (r: { fault_type: string; controls: string[]; classification: string }) =>
        r.fault_type === "timeout_after_commit" && r.controls.length === 0 && r.classification === "undetected_violation",
    );
    expect(failing, "the benchmark must contain a reproduced failure").toBeTruthy();

    await page.goto(`/runs/${failing.run_id}?batch=batch_000001&fault=timeout_after_commit&controls=none`);
    await expect(page.getByTestId("run-detail")).toBeVisible();
    await expect(page.getByTestId("mismatch")).toBeVisible();
    await page.setViewportSize({ width: 1600, height: 1500 });
    await page.screenshot({ path: `${SHOTS}/run-detail-${theme}.png` });
    await page.setViewportSize({ width: 1440, height: 1000 });

    await page.goto("/benchmark?batch=batch_000001");
    await expect(page.getByTestId("batch-summary")).toContainText("480");
    await page.waitForSelector(".recharts-bar-rectangle");
    await page.setViewportSize({ width: 1600, height: 1750 });
    await page.screenshot({ path: `${SHOTS}/benchmark-${theme}.png` });
    await page.setViewportSize({ width: 1440, height: 1000 });

    await page.goto("/scenarios/timeout_after_commit");
    await expect(page.getByRole("button", { name: /Run scenario/ })).toBeVisible();
    // The evidence panel loads separately; shoot it with the benchmark data in.
    await expect(page.getByText("runs per controls config")).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/scenarios-${theme}.png` });

    await page.goto("/runs?batch=batch_000001");
    await expect(page.locator("#row-run_000480")).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/runs-${theme}.png` });

    await page.goto("/invariants/reserved_stock_matches_confirmed_orders?batch=batch_000001");
    await expect(page.getByText("Example violating records")).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/invariants-${theme}.png` });

    await page.goto("/providers");
    await expect(page.getByText("Configured providers, in routing order")).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/providers-${theme}.png` });

    await page.goto("/settings");
    await expect(page.getByText("AGENTCHAOS_DEFAULT_SEED")).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/settings-${theme}.png` });
  });
}

test("run a scenario from the UI, read its timeline, then the benchmark updates", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveURL(/\/scenarios/);
  await page.getByRole("link", { name: /timeout_after_commit/ }).click();
  await page.getByLabel("Step the fault hits").selectOption("create_invoice");
  await page.getByRole("button", { name: /Run scenario/ }).click();

  // Controls off: the failure is reproduced and explained on the timeline.
  await expect(page).toHaveURL(/\/runs\/run_\d+/);
  const detail = page.getByTestId("run-detail");
  await expect(detail).toBeVisible();
  await expect(detail.locator('[data-outcome="undetected_violation"]')).toBeVisible();
  await expect(detail.getByText("decisions and tool calls")).toBeVisible();
  await expect(detail.getByText("injected faults, real responses")).toBeVisible();
  await expect(detail.getByText("service databases", { exact: true })).toBeVisible();
  await expect(page.getByTestId("mismatch")).toContainText("agent was told: TIMEOUT");
  await expect(page.getByTestId("mismatch")).toContainText("billing.invoices");
  const failedUrl = page.url();

  // Same scenario with verify-after-write: verified from database state.
  await page.goto("/scenarios/timeout_after_commit");
  await page.getByLabel("Step the fault hits").selectOption("create_invoice");
  await page.getByLabel(/verify_after_write/).check();
  await page.getByRole("button", { name: /Run scenario/ }).click();
  await expect(page.getByTestId("run-detail").locator('[data-outcome="verified_recovery"]')).toBeVisible();
  expect(page.url()).not.toBe(failedUrl);

  // A shared link opens the same run.
  await page.goto(failedUrl);
  await expect(page.getByTestId("run-detail").locator('[data-outcome="undetected_violation"]')).toBeVisible();

  // Benchmark: run a new matrix and see the screen switch to the new batch.
  await page.goto("/benchmark");
  const summary = page.getByTestId("batch-summary");
  await expect(summary).toContainText("batch_000001");
  await page.getByLabel("Seeds per cell").fill("2");
  await page.getByRole("button", { name: "Run matrix" }).click();
  await expect(summary).toContainText("48 runs", { timeout: 60_000 });
  await expect(summary).not.toContainText("batch_000001");

  // Each matrix cell links to the runs behind it.
  await page.locator("tbody td a").first().click();
  await expect(page).toHaveURL(/\/runs\?batch=.*fault=timeout_after_commit.*controls=none/);
  await expect(page.locator("tbody tr")).toHaveCount(2);
});

test("stale_read: verify-after-write is told the write did not happen (D70)", async ({ page }) => {
  await page.goto("/benchmark?batch=batch_000001");
  await expect(page.getByRole("columnheader", { name: "stale_read" })).toBeVisible();

  await page.goto("/scenarios/stale_read");
  await expect(page.getByText(/state from before the write/).first()).toBeVisible();
  await page.getByLabel("Step the fault hits").selectOption("create_invoice");
  await page.getByLabel(/verify_after_write/).check();
  await page.getByRole("button", { name: /Run scenario/ }).click();
  const detail = page.getByTestId("run-detail");
  await expect(detail.locator('[data-outcome="undetected_violation"]')).toBeVisible();
  await expect(detail.getByText("Fault: stale_read, response lost")).toBeVisible();
  await expect(detail.getByText("Fault: stale_read, stale check")).toBeVisible();
  await expect(detail.getByText(/check of create_invoice showed the state before the write: 1 row hidden/)).toBeVisible();
});

test("the Runs count never claims 0 runs while loading or after an error", async ({ page }) => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  await page.route("**/api/runs", async (route) => {
    await gate;
    await route.fulfill({ status: 500, json: { detail: "results database unavailable" } });
  });
  await page.goto("/runs");
  const count = page.getByTestId("runs-count");
  await expect(count).toHaveText("loading runs");
  release();
  await expect(page.getByRole("alert")).toContainText("HTTP 500");
  await expect(count).toHaveText("runs not loaded");
  await page.unroute("**/api/runs");

  // A failed background refetch keeps the cached rows on screen; the count
  // must describe those rows, not claim nothing loaded.
  await page.goto("/runs?batch=batch_000001");
  await expect(count).toHaveText("480 runs");
  await page.route("**/api/runs*", (route) => route.fulfill({ status: 500, json: { detail: "gone" } }));
  await page.getByRole("link", { name: "Settings" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Settings");
  await page.goBack();
  await expect(page.getByRole("alert")).toContainText("HTTP 500");
  await expect(page.locator("tbody tr")).toHaveCount(480);
  await expect(count).toHaveText("480 runs");
});

test("empty and failed-action states say what is true", async ({ page }) => {
  // The empty Invariants screen claimed "the five invariants"; there are seven.
  await page.route("**/api/invariants*", (route) => route.fulfill({ json: { batch_id: null, invariants: [] } }));
  await page.goto("/invariants");
  await expect(page.getByText("No benchmark batch stored yet")).toBeVisible();
  await expect(page.getByText(/every invariant/)).toBeVisible();
  await expect(page.getByText(/five invariants/)).toHaveCount(0);

  // A failed "Run matrix" offered "Retry", which only cleared the message.
  await page.goto("/benchmark");
  await expect(page.getByTestId("batch-summary")).toBeVisible();
  await page.getByLabel("Seeds per cell").fill("0");
  await page.getByRole("button", { name: "Run matrix" }).click();
  await expect(page.getByRole("alert")).toContainText(
    "HTTP 422 from /api/benchmark: seeds: Input should be greater than or equal to 1",
  );
  await expect(page.getByRole("alert")).not.toContainText('"loc"');
  await expect(page.getByRole("alert").getByRole("button", { name: "Retry" })).toHaveCount(0);
  await page.getByRole("alert").getByRole("button", { name: "Dismiss" }).click();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("an unknown run shows the real error and a retry", async ({ page }) => {
  await page.goto("/runs/run_999999");
  await expect(page.getByRole("alert")).toContainText("HTTP 404");
  await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
});

test("keyboard: Enter on a focused control activates it on the Runs screen", async ({ page }) => {
  // The Runs screen binds Enter to "open the highlighted row". It used to
  // cancel Enter everywhere, so a focused sort button or link did nothing.
  await page.goto("/runs?batch=batch_000001&sort=run_id&dir=asc");
  await expect(page.locator("#row-run_000001")).toBeVisible();
  await page.getByRole("button", { name: "Seed" }).focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/sort=seed/);
  await page.getByRole("link", { name: "run_000003" }).focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/runs\/run_000003/);
  await expect(page.getByTestId("run-detail")).toContainText("run_000003");

  // A clicked control keeps focus, but once j/k moves the cursor, Enter opens
  // the highlighted row again ("Enter: open the highlighted row").
  await page.goto("/runs?batch=batch_000001&sort=run_id&dir=asc");
  // j moves through loaded rows: wait for them, as the first half does.
  await expect(page.locator("#row-run_000001")).toBeVisible();
  await page.getByRole("button", { name: "Seed" }).click();
  await expect(page).toHaveURL(/sort=seed&dir=asc/);
  // Route changes render in a transition: wait for the re-sorted table itself.
  await expect(page.getByRole("columnheader", { name: "Seed" })).toHaveAttribute("aria-sort", "ascending");
  await page.keyboard.press("j");
  const highlighted = await page.locator('tr[data-cursor="true"] a').innerText();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`/runs/${highlighted}`));
  await expect(page).toHaveURL(/sort=seed&dir=asc/);
});

test("keyboard: j/k and Enter in Runs, slash to filter, r to run, ? for help", async ({ page }) => {
  await page.goto("/runs?batch=batch_000001&sort=run_id&dir=asc");
  await expect(page.locator("#row-run_000001")).toBeVisible();
  await page.keyboard.press("j");
  await page.keyboard.press("j");
  await page.keyboard.press("k");
  await expect(page.locator('tr[data-cursor="true"]')).toContainText("run_000001");
  await page.keyboard.press("j");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/runs\/run_000002/);
  await expect(page.getByTestId("run-detail")).toContainText("run_000002");

  await page.keyboard.press("/");
  await expect(page.getByLabel("Filter runs")).toBeFocused();
  await page.keyboard.type("j");
  await expect(page.getByLabel("Filter runs")).toHaveValue("j");
  await page.keyboard.press("Escape");

  await page.keyboard.press("?");
  await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);

  await page.goto("/scenarios/timeout_after_commit");
  await expect(page.getByRole("button", { name: /Run scenario/ })).toBeVisible();
  await page.keyboard.press("j");
  await expect(page).toHaveURL(/\/scenarios\/duplicate_delivery/);
  // React Router 7 renders route changes in a transition: wait until the
  // screen shows the new scenario, because `r` runs the scenario on screen.
  await expect(page.getByRole("heading", { name: "duplicate_delivery", level: 2 })).toBeVisible();
  await page.keyboard.press("r");
  await expect(page).toHaveURL(/\/runs\/run_\d+/);
  await expect(page.getByTestId("run-detail")).toContainText("duplicate_delivery");
});

test("providers screen never shows a key and explains disabled providers", async ({ page }) => {
  await page.goto("/providers");
  await expect(page.getByText("disabled: no key").first()).toBeVisible();
  await expect(page.getByText("No live runs stored")).toBeVisible();
  expect(await page.content()).not.toMatch(/gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}/);
});

test("a stored run judged again by a newer invariant shows both verdicts and why", async ({ page }) => {
  // The e2e data is a fresh benchmark, so no run is old; patch one run the
  // way the API reports a run recorded before notification_references_existing_order.
  const reason =
    "Judged again with invariants added after this run was recorded: " +
    "notification_references_existing_order fails. The stored verdict is kept; " +
    "it was verified_recovery when the run ended.";
  const patch = (run: Record<string, unknown>) => ({
    ...run,
    classification: "undetected_violation",
    stored_classification: "verified_recovery",
    rejudged: true,
  });
  // With or without a batch filter (?batch_id=...).
  await page.route(/\/api\/runs(\?[^/]*)?$/, async (route) => {
    const response = await route.fetch();
    const runs = (await response.json()) as Record<string, unknown>[];
    await route.fulfill({ response, json: runs.map((r) => (r.run_id === "run_000001" ? patch(r) : r)) });
  });
  await page.route("**/api/runs/run_000001", async (route) => {
    const response = await route.fetch();
    const detail = await response.json();
    detail.outcome = {
      ...patch(detail.outcome),
      explanation:
        "Invariants violated (notification_references_existing_order x1) and nothing in the run detected it.",
      stored_explanation: "Order confirmed; every invariant holds.",
    };
    detail.verdict = {
      stored_classification: "verified_recovery",
      classification: "undetected_violation",
      changed: true,
      reason,
      current_explanation:
        "Invariants violated (notification_references_existing_order x1) and nothing in the run detected it.",
      rechecked_invariants: [],
    };
    // An old run has no stored result for the new invariant: only the rechecked one.
    detail.invariants = detail.invariants.filter(
      (i: { invariant: string }) => i.invariant !== "notification_references_existing_order",
    );
    detail.invariants.push({
      invariant: "notification_references_existing_order",
      passed: false,
      violations: [
        { invariant: "notification_references_existing_order", entity_type: "notification", entity_id: "ntf_x", detail: { order_id: "ord_typo" } },
      ],
      rechecked: true,
    });
    await route.fulfill({ response, json: detail });
  });
  // Within its batch: the unfiltered list shows the newest 500 runs, and the
  // other tests add runs after the 480-run benchmark.
  await page.goto("/runs/run_000001?batch=batch_000001");
  const row = page.getByRole("row").filter({ hasText: "run_000001" });
  await expect(row.locator('[data-outcome="undetected_violation"]')).toBeVisible();
  // The Outcome column has room for a marker only; the footer explains it.
  await expect(row.getByTitle("judged again by a newer invariant; stored as verified_recovery")).toBeVisible();
  await expect(page.getByTestId("runs-count")).toContainText("* judged again by a newer invariant");
  const detail = page.getByTestId("run-detail");
  const verdict = detail.getByTestId("verdict");
  await expect(verdict.locator('[data-outcome="undetected_violation"]')).toBeVisible();
  await expect(verdict).toContainText("Invariants violated (notification_references_existing_order x1)");
  await expect(verdict.getByTestId("stored-verdict")).toContainText(reason);
  await expect(verdict.getByTestId("stored-verdict")).toContainText(
    "Stored explanation: Order confirmed; every invariant holds.",
  );
  await expect(verdict.getByTestId("stored-verdict").locator('[data-outcome="verified_recovery"]')).toBeVisible();
  const rechecked = detail.getByRole("row").filter({ hasText: "notification_references_existing_order" });
  await expect(rechecked).toContainText("checked now, added after this run");
  await expect(rechecked).toContainText("ord_typo");
});

test("scenarios: a step chosen for one fault is never sent for another, and r starts one run", async ({ page }) => {
  const sent: Record<string, unknown>[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/runs") sent.push(request.postDataJSON());
  });
  await page.goto("/scenarios/duplicate_delivery");
  await expect(page.getByRole("heading", { name: "duplicate_delivery", level: 2 })).toBeVisible();
  await page.getByLabel("Step the fault hits").selectOption("notify_customer");
  await page.locator("body").click({ position: { x: 1, y: 1 } }); // leave the select, so shortcuts work
  // partial_commit cannot hit notify_customer: the seed must choose instead.
  await page.keyboard.press("j");
  await expect(page.getByRole("heading", { name: "partial_commit", level: 2 })).toBeVisible();
  await expect(page.getByLabel("Step the fault hits")).toHaveValue("");
  // Two presses before the first run returns: one run, not two.
  await page.keyboard.press("r");
  await page.keyboard.press("r");
  await expect(page).toHaveURL(/\/runs\/run_\d+/);
  await expect(page.getByTestId("run-detail")).toContainText("partial_commit");
  expect(sent).toHaveLength(1);
  expect(sent[0]).toMatchObject({ fault_type: "partial_commit", target_step: null });
});

test("scenarios: r sends nothing on a server that cannot run scenarios", async ({ page }) => {
  let posts = 0;
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/runs") posts += 1;
  });
  await page.route("**/api/scenarios", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), can_run: false } });
  });
  await page.goto("/scenarios/timeout_after_commit");
  await expect(page.getByText("This server is read-only")).toBeVisible();
  await page.keyboard.press("r");
  await page.waitForTimeout(300);
  expect(posts).toBe(0);
  await expect(page).toHaveURL(/\/scenarios\/timeout_after_commit$/);
});

test("live batches stay off the Benchmark screen, and cut-short runs say they are not counted", async ({ page }) => {
  await page.route("**/api/batches", async (route) => {
    const response = await route.fetch();
    const live = { batch_id: "live_000643", runs: 18, first_seed: 1, last_seed: 3, recorded_at: "2026-12-18T00:00:00", modes: "live", models: "m" };
    await route.fulfill({ response, json: [live, ...(await response.json())] });
  });
  await page.goto("/benchmark");
  await expect(page.getByTestId("batch-summary")).toBeVisible();
  await expect(page.locator("#bench-batch option", { hasText: "batch_000001" })).toHaveCount(1);
  await expect(page.locator("#bench-batch option", { hasText: "live_000643" })).toHaveCount(0);
  await page.unroute("**/api/batches");
  // A link to a live batch gets the server's reason, not a matrix of rates.
  await page.route("**/api/invariants?batch_id=live_000643", (route) =>
    route.fulfill({ status: 422, json: { detail: "batch live_000643 holds live runs, not a deterministic benchmark; live runs are reported per model on the Providers page" } }),
  );
  await page.goto("/invariants?batch=live_000643");
  await expect(page.getByRole("alert")).toContainText("reported per model on the Providers page");

  const mark = (run: Record<string, unknown>) => ({ ...run, excluded: "provider_aborted" });
  await page.route(/\/api\/runs(\?[^/]*)?$/, async (route) => {
    const response = await route.fetch();
    const runs = (await response.json()) as Record<string, unknown>[];
    await route.fulfill({ response, json: runs.map((r) => (r.run_id === "run_000001" ? mark(r) : r)) });
  });
  await page.route("**/api/runs/run_000001", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), excluded: "provider_aborted" } });
  });
  await page.goto("/runs/run_000001?batch=batch_000001");
  await expect(page.locator("#row-run_000001").getByTestId("excluded")).toBeVisible();
  await expect(page.locator("#row-run_000002").getByTestId("excluded")).toHaveCount(0);
  await expect(page.getByTestId("excluded-note")).toContainText("cut short by the provider");
});
