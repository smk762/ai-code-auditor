// Write nginx's half of routes.mjs: a redirect for each address that moved, and for each page with an id in its address, serve the page itself if it was exported
// under that name, else the placeholder.   node scripts/nginx-routes.mjs > routes.conf   (web/Dockerfile)
import { DYNAMIC, REDIRECTS } from "../routes.mjs";

/** @param {{ base: string, depth: number }[]} routes */
export const locations = (routes) => routes.map(({ base, depth }) => {
  if (!/^(\/[a-z][a-z-]*)+$/.test(base) || !Number.isInteger(depth) || depth < 1) throw new Error(`bad route ${base}:${depth}`);
  const file = `${base}${"/_".repeat(depth)}.html`;
  return `location ~ ^${base}${"/[^/]+".repeat(depth)}$ { try_files $uri $uri.html ${file} =404; include /etc/nginx/audit-headers.conf; }\n`;
}).join("");

/** An exact match, so `/audit/usage.json` is still the API's, and for reading only: `POST /audit/agents/tokens` issues a
 *  token at an old page's address. @param {Readonly<Record<string, string>>} moved */
export const redirects = (moved) => Object.entries(moved).map(([from, to]) => {
  if (![from, to].every((p) => /^(\/[a-z-]*)+$/.test(p))) throw new Error(`bad redirect ${from}`);
  const api = from.startsWith("/audit/") ? " proxy_pass $audit_api; include /etc/nginx/audit-proxy.conf;" : "";
  return `location = ${from} { if ($request_method ~ ^(GET|HEAD)$) { return 302 ${to}$is_args$args; }${api} }\n`;
}).join("");

if (process.argv[1]?.endsWith("nginx-routes.mjs")) process.stdout.write(redirects(REDIRECTS) + locations(DYNAMIC));
