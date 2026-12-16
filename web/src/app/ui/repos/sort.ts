import type { Repo } from "./RepoDetail";

const by = (key: (r: Repo) => number) => (a: Repo, b: Repo) => key(b) - key(a);
const tip = (r: Repo) => Date.parse(r.tip?.committed_at ?? "") || 0;

const SORTS: Record<string, [string, (a: Repo, b: Repo) => number]> = {
  name: ["name", () => 0],
  open_high: ["open high-severity packs", (a, b) => by((r) => r.packs.open_high)(a, b) || by((r) => r.packs.open)(a, b)],
  findings: ["findings", by((r) => r.findings?.total ?? 0)],
  new: ["new findings", by((r) => r.findings?.new ?? 0)],
  tip: ["latest dev commit", by(tip)],
};
export const SORT_OPTIONS = Object.entries(SORTS).map(([value, [label]]) => ({ value, label }));

/** The repos a filter and sort leave, in order; equal ones by name. */
export function shown(repos: readonly Repo[], q: string, sort: string): Repo[] {
  const want = q.trim().toLowerCase();
  const order = (SORTS[sort] ?? SORTS.name)?.[1] ?? (() => 0);
  return repos.filter((r) => r.name.toLowerCase().includes(want)).sort((a, b) => order(a, b) || a.name.localeCompare(b.name));
}
