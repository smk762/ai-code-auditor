import { defineConfig, devices } from "@playwright/test";

// Browser tests of the built app (npm run build first), served as nginx serves it, with no API running: every API
// call is answered from fixtures/ (e2e/mock.ts).
const PORT = Number(process.env.WEB_TEST_PORT || 3116); // set it to run two checkouts at once
export default defineConfig({
  testDir: "e2e",
  forbidOnly: !!process.env.CI,
  retries: 0,
  // Every test opens its own page and mocks its own calls, so the tests of one file can run side by side too: by file,
  // the longest file held up the end of the run.
  fullyParallel: true,
  workers: process.env.CI ? 4 : undefined, // a GitHub runner's four cores
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: { baseURL: `http://127.0.0.1:${PORT}`, trace: "retain-on-failure", locale: "en-GB", timezoneId: "UTC" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: { command: "node scripts/serve.mjs", env: { PORT: String(PORT) }, url: `http://127.0.0.1:${PORT}/ui/runs`, reuseExistingServer: false },
});
