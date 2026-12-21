// Serve out/ the way the audit-web container's nginx does (same route list, no API): what the browser tests run
// against. `AUDIT_API_URL` also proxies the API's paths, to look at a build beside a running API.
import { createReadStream, statSync } from "node:fs";
import { createServer, request } from "node:http";
import { extname, join, normalize } from "node:path";
import { fileURLToPath } from "node:url";
import { REDIRECTS, resolveFile } from "../routes.mjs";

const OUT = fileURLToPath(new URL("../out", import.meta.url));
const PORT = Number(process.env.PORT || 3116);
const API = process.env.AUDIT_API_URL;
const TYPES = {
  ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".json": "application/json",
  ".svg": "image/svg+xml", ".txt": "text/plain; charset=utf-8", ".ico": "image/x-icon", ".woff2": "font/woff2",
};
const API_PATHS = /^\/(audit|mcp|docs|openapi\.json|reports)(\/|$|\?)/;
const isFile = (p) => { try { return statSync(join(OUT, p)).isFile(); } catch { return false; } };

createServer((req, res) => {
  const [asked = "", query] = (req.url ?? "").split(/\?(.*)/s);
  if (["GET", "HEAD"].includes(req.method) && Object.hasOwn(REDIRECTS, asked)) {
    res.writeHead(302, { Location: REDIRECTS[asked] + (query ? `?${query}` : "") }).end();
    return;
  }
  if (API && API_PATHS.test(req.url)) {
    const up = request(new URL(req.url, API), { method: req.method, headers: req.headers }, (r) => {
      res.writeHead(r.statusCode, r.headers);
      r.pipe(res);
    });
    up.on("error", () => { res.writeHead(502).end("API unreachable"); });
    req.pipe(up);
    return;
  }
  let path;
  try { path = normalize(decodeURIComponent(new URL(req.url, "http://x").pathname)); } catch { res.writeHead(400).end(); return; }
  const file = resolveFile(path, isFile);
  const found = file && isFile(file);
  const send = found ? file : "/404.html";
  res.writeHead(found ? 200 : 404, { "Content-Type": TYPES[extname(send)] ?? "application/octet-stream" });
  createReadStream(join(OUT, send)).on("error", () => res.end()).pipe(res);
}).listen(PORT, "127.0.0.1", () => console.log(`serving out/ on http://127.0.0.1:${PORT}`));
