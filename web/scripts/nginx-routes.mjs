// Write nginx's half of routes.mjs: for each page with an id in its address, serve the page itself if it was exported
// under that name, else the placeholder.   node scripts/nginx-routes.mjs > routes.conf   (web/Dockerfile)
import { DYNAMIC } from "../routes.mjs";

/** @param {{ base: string, depth: number }[]} routes */
export const locations = (routes) => routes.map(({ base, depth }) => {
  if (!/^(\/[a-z][a-z-]*)+$/.test(base) || !Number.isInteger(depth) || depth < 1) throw new Error(`bad route ${base}:${depth}`);
  const file = `${base}${"/_".repeat(depth)}.html`;
  return `location ~ ^${base}${"/[^/]+".repeat(depth)}$ { try_files $uri $uri.html ${file} =404; include /etc/nginx/audit-headers.conf; }\n`;
}).join("");

if (process.argv[1]?.endsWith("nginx-routes.mjs")) process.stdout.write(locations(DYNAMIC));
