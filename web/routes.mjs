// Pages whose last part is an id the build can't know. Each is exported once, as `<base>/_.html`, and served for
// any id under its base. Both servers read this list: scripts/serve.mjs directly, and nginx through
// scripts/nginx-routes.mjs. A test holds it to the `[id]` folders in src/app (src/lib/nav.test.ts).
/** @type {{ base: string, depth: number }[]} `depth`: how many path parts follow the base (wiki pages have two). */
export const DYNAMIC = [
  { base: "/ui/runs", depth: 1 },
  { base: "/ui/findings", depth: 1 },
  { base: "/ui/packs", depth: 1 },
  { base: "/ui/architecture/extraction", depth: 1 },
  { base: "/ui/architecture/cycles", depth: 1 },
  { base: "/ui/repos", depth: 1 },
  { base: "/ui/wiki", depth: 1 },
  { base: "/ui/wiki", depth: 2 },
  { base: "/ui/reports", depth: 1 },
];

// Addresses that changed, old to new. A link handed out with the old one still works: both servers redirect it, keeping
// the query, and the API sends its own old page addresses here (auditor/routes/moved.py).
/** @type {Readonly<Record<string, string>>} */
export const REDIRECTS = {
  "/ui": "/",
  "/audit/usage": "/ui/usage",
  "/audit/prs": "/ui/prs",
  "/audit/agents/usage": "/ui/agents",
  "/audit/agents/tokens": "/ui/agents/tokens",
  "/ui/packs": "/ui/work", // the packs list, merged into Work: its filters read the same (a pack's page stays)
  "/ui/trust/tagging": "/ui/trust/policy/tag-grants", // merged into the tag grants page, which repeated its grants
  "/ui/trust/evidence": "/ui/trust/gates", // its per-repo and cause reports, now under the gates they explain
  // its packs that came back are on the gates; the page sends #prs, #flow and #actions on (ACTIVITY_SECTIONS)
  "/ui/trust/activity": "/ui/trust/gates",
  "/ui/usage/forecast": "/ui/usage", // the burn chart and scheduled runs, merged into Budget (its ?show= reads the same)
};

/**
 * The exported file for a request path, given `exists(file)`: the page itself, else the placeholder of the dynamic
 * route it falls under, else null (a 404).
 * @param {string} path @param {(file: string) => boolean} exists @returns {string | null}
 */
export function resolveFile(path, exists) {
  const clean = path.replace(/\/+$/, "") || "/index";
  for (const f of [clean, `${clean}.html`]) if (exists(f)) return f;
  for (const { base, depth } of DYNAMIC) {
    if (!clean.startsWith(`${base}/`)) continue;
    const parts = clean.slice(base.length + 1).split("/");
    if (parts.length === depth && parts.every(Boolean)) return `${base}/${parts.map(() => "_").join("/")}.html`;
  }
  return null;
}

// Every page with a fixed address. Links between them change the page without a load (src/components/AppLink.tsx);
// any other link is a plain one. A test holds it to src/app (src/lib/nav.test.ts).
/** @type {readonly string[]} */
export const STATIC = [
  "/",
  "/ui/decisions",
  "/ui/repos",
  "/ui/runs",
  "/ui/labelling", "/ui/outcome-labels", "/ui/harm-labels", "/ui/introduced-labels", "/ui/recurrence-labels",
  "/ui/repro-labels", "/ui/class-review", "/ui/class-relabel", "/ui/class-gold",
  "/ui/trust",
  "/ui/trust/comparisons",
  "/ui/trust/flow",
  "/ui/trust/flow/earned",
  "/ui/trust/gates",
  "/ui/trust/harness-changes",
  "/ui/trust/policy",
  "/ui/trust/policy/merge-grants",
  "/ui/trust/policy/tag-grants",
  "/ui/usage",
  "/ui/usage/agents",
  "/ui/usage/lanes",
  "/ui/usage/models", "/ui/usage/google",
  "/ui/cost",
  "/ui/pack-savings",
  "/ui/night",
  "/ui/timers",
  "/ui/findings",
  "/ui/findings/trends",
  "/ui/findings/dropped",
  "/ui/architecture",
  "/ui/architecture/extraction",
  "/ui/architecture/cycles",
  "/ui/architecture/patterns",
  "/ui/topology",
  "/ui/live",
  "/ui/prs",
  "/ui/prs/agents",
  "/ui/prs/fixes",
  "/ui/wiki",
  "/ui/mcp",
  "/ui/kit",
  "/ui/agents",
  "/ui/agents/tokens",
  "/ui/work",
  "/ui/work/history",
  "/ui/work/pack-loop",
  "/ui/work/triage",
];
