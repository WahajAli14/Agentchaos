import { defineConfig } from "@playwright/test";

// Screenshots of the Providers page with the stored live runs, from a read-only
// copy of the local results database. Not run in CI (CI has no live runs).
export default defineConfig({
  testDir: "e2e-live",
  workers: 1,
  timeout: 120_000,
  reporter: [["list"]],
  use: { baseURL: "http://localhost:8124", viewport: { width: 1440, height: 1000 } },
  webServer: {
    command: "bash e2e-live/serve.sh",
    url: "http://localhost:8124/api/scenarios",
    timeout: 120_000,
    reuseExistingServer: false,
  },
});
