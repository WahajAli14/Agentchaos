import { expect, test } from "@playwright/test";

// Opt-in (make screenshots-live): needs live runs in the local results database.
// The server has no provider keys, so the providers list shows every one as
// disabled; the live-model tables come from the stored runs.
for (const theme of ["dark", "light"] as const) {
  test(`providers page with stored live runs (${theme})`, async ({ page, request }) => {
    const body = await (await request.get("/api/providers")).json();
    expect(body.live_models.length, "needs stored live runs").toBeGreaterThan(0);
    expect(JSON.stringify(body)).not.toMatch(/\*\*\*\*/); // no masked key at all

    await page.addInitScript((value) => localStorage.setItem("theme", value), theme);
    await page.goto("/providers");
    await expect(page.getByText("Outcomes per model and scenario")).toBeVisible();
    // The page scrolls inside an inner panel, so grow the viewport to fit it instead of fullPage.
    const height = await page
      .locator("main")
      .evaluate((main) =>
        Math.max(...[...main.querySelectorAll("*")].map((el) => el.scrollHeight - el.clientHeight)),
      );
    await page.setViewportSize({ width: 1440, height: Math.min(1000 + height + 40, 6000) });
    await page.screenshot({ path: `../docs/screenshots/providers-live-${theme}.png` });
  });
}
