import type { Json } from "@/lib/api";

export type Report = Json<"/audit/prs.json">;
export type Pr = Report["prs"][number];
export type Step = Report["plan"][number];

/** The states a person filters by. `p0` and `idle` cut across the others. */
export const STATES = [
  ["", "Open"], ["p0", "P0"], ["blocked", "Blocked"], ["waiting", "Waiting"], ["pending", "Checks or review"], ["ready", "Ready"],
  ["draft", "Drafts"], ["idle", "Idle"],
] as const;

export const inState = (p: Pr, state: string, staleDays: number) =>
  state === "" || (state === "p0" ? p.p0 : state === "idle" ? p.idle_days >= staleDays : p.state === state);

/** Linchpins and cycles a repo has a part in: its own, and those that hold it up. A linchpin on a cycle is shown as
 *  the cycle. */
export function held(d: Report, repo: string) {
  const holding = new Set(d.linchpins.filter((l) => l.repos_held.includes(repo)).map((l) => l.cycle));
  return {
    cycles: d.cycles.filter((c) => !repo || c.repos.includes(repo) || holding.has(c.id)),
    roots: d.linchpins.filter((l) => !l.reasons.includes("cycle") && (!repo || l.repo === repo || l.repos_held.includes(repo))),
  };
}

export type PlanRow = { at: number; step: Step } | { at: number; merges: Step[] };

/** The order to clear things in: each step that needs a thought on its own row, and a run of plain merges as one. */
export function planRows(steps: readonly Step[]): PlanRow[] {
  const rows: PlanRow[] = [];
  steps.forEach((step, i) => {
    const plain = step.action === "Merge" && !step.release && !step.p0 && !step.unblocks.length && !step.after.length;
    const last = rows.at(-1);
    if (!plain) rows.push({ at: i + 1, step });
    else if (last && "merges" in last) last.merges.push(step);
    else rows.push({ at: i + 1, merges: [step] });
  });
  return rows;
}

export const ofRepo = (ref: string, repo: string) => !repo || ref.startsWith(`${repo}#`);
