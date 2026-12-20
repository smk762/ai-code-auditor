// Dev aid: screenshots of the built app over the fixtures.  node scripts/shot.mjs <outDir> <path[@WxH][#dark]> ...
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { spawn } from "node:child_process";
import { chromium } from "@playwright/test";

const root = join(import.meta.dirname, "..");
const dir = join(root, "fixtures");
const index = Object.fromEntries(readdirSync(dir).flatMap((area) =>
  Object.entries(JSON.parse(readFileSync(join(dir, area, "index.json"), "utf8"))).map(([f, p]) => [`${area}/${f}`, p])));
const [out, ...shots] = process.argv.slice(2);
const port = Number(process.env.WEB_TEST_PORT || 3116) + 100;
const server = spawn("node", [join(root, "scripts/serve.mjs")], { env: { ...process.env, PORT: String(port) } });
await new Promise((r) => server.stdout.once("data", r));
let browser;
try {
  browser = await chromium.launch();
  for (const [i, spec] of shots.entries()) {
    const [, path, w = "1440", h = "900", dark] = /^(.*?)(?:@(\d+)x(\d+))?(#dark)?$/.exec(spec);
    const page = await browser.newPage({ viewport: { width: +w, height: +h }, colorScheme: dark ? "dark" : "light" });
    page.on("pageerror", (e) => console.log(`${path}: ${e}`));
    await page.route(/^https?:\/\/[^/]+\/(audit|reports)(\/|$|\?)/, (route) => {
      const u = new URL(route.request().url());
      const hit = Object.entries(index).map(([f, p]) => [f, new URL(p, "http://x")])
        .filter(([, p]) => p.pathname === u.pathname && [...p.searchParams].every(([k, v]) => u.searchParams.get(k) === v))
        .sort((a, b) => b[1].searchParams.size - a[1].searchParams.size)[0];
      return hit ? route.fulfill({ contentType: "application/json", body: readFileSync(join(root, "fixtures", hit[0]), "utf8") })
        : (console.log(`no fixture: ${u.pathname}${u.search}`), route.fulfill({ status: 404, body: "{}" }));
    });
    await page.goto(`http://127.0.0.1:${port}${path}`);
    await page.waitForTimeout(600);
    await page.screenshot({ path: join(out, `shot-${i}.png`) });
    await page.close();
  }
} finally { await browser?.close(); server.kill(); }
