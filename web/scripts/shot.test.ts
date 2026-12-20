import { spawn } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createConnection, createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const web = join(import.meta.dirname, "..");

/** A free 127.0.0.1 port. shot.mjs listens on WEB_TEST_PORT + 100, so the caller passes port - 100. */
function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      server.close(() => {
        if (addr === null || typeof addr === "string") reject(new Error("no port"));
        else resolve(addr.port);
      });
    });
  });
}

function portOpen(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = createConnection({ port, host: "127.0.0.1" });
    const done = (open: boolean) => { socket.destroy(); resolve(open); };
    socket.once("connect", () => done(true));
    socket.once("error", () => done(false));
  });
}

/** Stub @playwright/test so chromium.launch() rejects the way a missing browser binary does. */
function writeLaunchStub(dir: string): string {
  writeFileSync(join(dir, "stub-playwright.mjs"), [
    "export const chromium = {",
    "  launch() { return Promise.reject(new Error(\"shot-test: browser failed to launch\")); },",
    "};",
    "",
  ].join("\n"));
  writeFileSync(join(dir, "hook.mjs"), [
    "const stub = new URL(\"./stub-playwright.mjs\", import.meta.url).href;",
    "export async function resolve(specifier, context, nextResolve) {",
    "  if (specifier === \"@playwright/test\") return { shortCircuit: true, url: stub };",
    "  return nextResolve(specifier, context);",
    "}",
    "",
  ].join("\n"));
  const preload = join(dir, "preload.mjs");
  writeFileSync(preload, [
    "import { register } from \"node:module\";",
    "await register(new URL(\"./hook.mjs\", import.meta.url).href, import.meta.url);",
    "",
  ].join("\n"));
  return preload;
}

function killTree(pid: number | undefined): void {
  if (pid === undefined) return;
  try { process.kill(-pid, "SIGKILL"); } catch { /* already gone */ }
}

describe("shot", () => {
  it("kills the fixture server when the browser fails to launch", async () => {
    const port = await freePort();
    const dir = mkdtempSync(join(tmpdir(), "shot-leak-"));
    const preload = writeLaunchStub(dir);
    const child = spawn(process.execPath, ["--import", preload, join(web, "scripts/shot.mjs"), join(dir, "out"), "/"], {
      cwd: web,
      detached: true,
      env: { ...process.env, WEB_TEST_PORT: String(port - 100), PLAYWRIGHT_BROWSERS_PATH: dir, NODE_OPTIONS: "" },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let output = "";
    child.stdout?.on("data", (chunk: Buffer) => { output += String(chunk); });
    child.stderr?.on("data", (chunk: Buffer) => { output += String(chunk); });
    child.once("error", (err) => { output += String(err); });

    let exited = false;
    let open = true;
    try {
      exited = await new Promise((resolve) => {
        const timer = setTimeout(() => resolve(false), 15_000);
        child.once("close", () => { clearTimeout(timer); resolve(true); });
      });
      for (let i = 0; i < 40 && open; i++) {
        open = await portOpen(port);
        if (open) await new Promise((r) => setTimeout(r, 50));
      }
    } finally {
      killTree(child.pid);
      rmSync(dir, { recursive: true, force: true });
    }

    expect(output, output).toContain("shot-test: browser failed to launch");
    expect(exited, output).toBe(true);
    expect(open, output).toBe(false);
  }, 20_000);
});
