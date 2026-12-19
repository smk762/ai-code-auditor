// Post-build: give every exported page a strict, hash-based Content-Security-Policy.
//
// `next build` (output: "export") writes Next's bootstrap as inline <script>s and no server can mint nonces for a
// static file, so each page gets a <meta http-equiv> CSP listing the sha256 of exactly the inline scripts it
// shipped with. Hashing at build time is safe because the pages hold no data: it all arrives as JSON at run time.
// The page holds the API token (sessionStorage), so no script but the app's own may run in it.
// nginx adds frame-ancestors, which a <meta> can't carry. Adapted from argus-sightline's scripts/csp.mjs.
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// External means a bare `src` attribute. `data-src` does not count, and neither does `src=` inside a quoted
// value — walk attributes as units so a value is never scanned as a name (a `>` in a value is not the tag end).
const INLINE_SCRIPT = /<script\b(?:\s+(?!src\s*=)[\w:-]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*>([\s\S]*?)<\/script>/gi;

/** @param {string} html @returns {string[]} */
export function inlineScriptHashes(html) {
  const hashes = new Set();
  for (const [, body] of html.matchAll(INLINE_SCRIPT)) {
    if (body) hashes.add(`'sha256-${createHash("sha256").update(body, "utf8").digest("base64")}'`);
  }
  return [...hashes];
}

/** @param {string[]} hashes */
export const policy = (hashes) => [
  "default-src 'self'",
  `script-src 'self' ${hashes.join(" ")}`.trim(),
  "style-src 'self' 'unsafe-inline'", // React and the charts set inline styles
  "img-src 'self' data:",
  "connect-src 'self'",
  "object-src 'none'",
  "base-uri 'none'",
  "form-action 'self'",
].join("; ");

/** @param {string} html @returns {string} html with the policy ahead of any script. */
export function withCsp(html) {
  if (html.includes('http-equiv="Content-Security-Policy"')) throw new Error("page already has a CSP <meta>");
  // `<head[^>]*>` also matches `<header>` / `<headroom>`; require the end of the tag name.
  const head = /<head(\s[^>]*)?>/i.exec(html);
  if (!head) throw new Error("no <head> to put the CSP in");
  const charset = /<meta charset=[^>]*>/i.exec(html);
  let anchor = head;
  if (charset) {
    const headEnd = head.index + head[0].length;
    // A CSP <meta> after another element does not govern earlier scripts. Whitespace is not an element.
    if (charset.index < headEnd || html.slice(headEnd, charset.index).trim() !== "") {
      throw new Error("charset meta is not the first element in <head>");
    }
    anchor = charset;
  }
  const end = anchor.index + anchor[0].length;
  return `${html.slice(0, end)}<meta http-equiv="Content-Security-Policy" content="${policy(inlineScriptHashes(html))}"/>${html.slice(end)}`;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === realpathSync(process.argv[1])) {
  const out = process.argv[2] ?? "out";
  const pages = readdirSync(out, { withFileTypes: true, recursive: true })
    .filter((e) => e.isFile() && e.name.endsWith(".html")).map((e) => join(e.parentPath, e.name));
  if (!pages.length) throw new Error(`no pages in ${out}`);
  for (const f of pages) writeFileSync(f, withCsp(readFileSync(f, "utf8")));
  console.log(`csp: ${pages.length} page(s)`);
}
