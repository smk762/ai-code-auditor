import type { NextConfig } from "next";
import { DYNAMIC } from "./routes.mjs";

// `next build` writes a static export to out/, which the audit-web container's nginx serves. Nothing here runs
// on a server in production.
//
// Detail pages (/ui/runs/<id>, /ui/packs/<id>, ...) can't be listed at build time, so each has one placeholder
// page (`[id]` with the single param `_`) and reads its id from the address bar (src/lib/location.ts). The
// server maps every unknown id to that page: routes.mjs is the one list of them.
const dev = process.env.NODE_ENV === "development";
const api = process.env.AUDIT_API_URL || "http://127.0.0.1:8765";

const nextConfig: NextConfig = {
  ...(dev
    ? {
        // `npm run dev` against a running API: one origin, as nginx gives in production.
        rewrites: async () => [
          ...["/audit", "/mcp", "/docs", "/openapi.json", "/reports"].map((p) => ({
            source: `${p}/:path*`, destination: `${api}${p}/:path*`,
          })),
          // any id → the placeholder page, as nginx does: the dev server has no page under the real id
          ...DYNAMIC.map(({ base, depth }) => ({
            source: base + Array.from({ length: depth }, (_, i) => `/:id${i}`).join(""), destination: base + "/_".repeat(depth),
          })),
        ],
        agentRules: false, // else `next dev` writes an AGENTS.md here, beside the repo's own
      }
    : { output: "export" as const }),
  images: { unoptimized: true },
};

export default nextConfig;
