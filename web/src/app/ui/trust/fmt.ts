// Numbers and lines as the trust pages write them. No React here, so the tests can hold them to the figures.
import type { Json } from "@/lib/api";
import { int, plural } from "@/lib/format";

/** "34%", for rates read at a glance. */
export const pct = (x: number | null | undefined) => (x == null ? "—" : `${Math.round(x * 100)}%`);
/** "3.4%", where a tenth of a point can be the difference between a pass and a fail. */
export const pct1 = (x: number | null | undefined) => (x == null ? "—" : `${(x * 100).toFixed(1).replace(/\.0$/, "")}%`);
export const usd = (x: number | null | undefined, none = "—") => (x == null ? none : `$${Number(x).toFixed(2)}`);
export const signed = (x: number | null | undefined) => (x == null ? "—" : `${x > 0 ? "+" : ""}${Math.round(x * 1e4) / 1e4}`);
export const day = (iso: string | null | undefined) => (iso ? String(iso).slice(0, 10) : "—");
export const sha = (s: string | null | undefined, n = 12) => String(s || "").slice(0, n);

/** A gate whose threshold is at most 1 is a share; any other is a count. */
export const gateNumber = (value: number | null | undefined, threshold: number) =>
  value == null ? "—" : threshold <= 1 ? pct1(value) : String(value);

type Exit = NonNullable<Json<"/audit/trust/gates.json">["exit"]>;
/** What the epic still needs, in words: each part of `trust_eval.evaluate`'s `exit.met` that doesn't hold. */
export const epicNeeds = (exit: { [K in "gates_two_weeks" | "metrics_four_weeks"]: Pick<Exit[K], "met"> }, pending: number) => [
  !exit.gates_two_weeks.met && "gates green two weeks running",
  !exit.metrics_four_weeks.met && "numbers no worse over four weeks",
  !!pending && `${plural(pending, "gate")} built`,
].filter(Boolean).join(" and ");

type Change = Json<"/audit/trust/harness-changes.json">["changes"][number];

/** A reading of a change's metric: a share as a percentage, anything above 1 as it is. */
export const reading = (r: { value?: number | null } | null | undefined) =>
  r?.value == null ? "—" : r.value <= 1 ? pct(r.value) : String(r.value);

/** What a change still waits for: work since it (a counted gate), a fresh run (a point gate), or a date; or why it waits for nothing. */
export function waitingFor(c: Pick<Change, "window" | "judge_after" | "give_up_after" | "before" | "unjudgeable">): string {
  if (c.unjudgeable) return `can't get a verdict: ${c.unjudgeable}`;
  const by = c.give_up_after ? `, by ${day(c.give_up_after)}` : "";
  if (c.window === "since_change") {
    return `${c.before.min_n ? `${int(c.before.min_n)} resolutions` : "enough resolutions"} since it, after ${day(c.judge_after)}${by}`;
  }
  if (c.window === "point") return `a run after it, after ${day(c.judge_after)}${by}`;
  return `after ${day(c.judge_after)}`;
}

const DAY = 86_400_000;
/** The time `days` from `now`, as the server takes it. Whatever is typed gives a real time: toISOString() throws on one
 *  past the year 275760, and the form draws the line on every key. */
export const daysAhead = (days: string, now: number) =>
  new Date(now + Math.min(Math.max(Number(days) || 0, 0), 36_500) * DAY).toISOString();

/** Text as one shell argument. */
export const sq = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`;

/** The line an agent runs with its own token. `$AI_AUDIT_AGENT_TOKEN` is a name, never a value,
 *  and the agent fills in who it is: the API refuses the write when the token is another agent's. */
export const agentLine = (path: string, body: object) =>
  `curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL${path}" -H 'Content-Type: application/json' ` +
  `-H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" -H "X-Audit-Agent: <your listed agent id>" -d ${sq(JSON.stringify(body))}`;

/** The request a person's form sends, as a line for a shell. */
export const personLine = (path: string, body: object, origin: string) =>
  `curl -s -X POST -H "X-API-Token: $AI_AUDIT_API_TOKEN" -H 'Content-Type: application/json' ` +
  `-d ${sq(JSON.stringify(body))} "${origin}${path}"`;

/** "owner/forge/pull/12" of a GitHub address → "forge#12"; anything else as it is. */
export const prName = (url: string) => url.replace(/^https:\/\/github\.com\/[^/]+\//, "").replace("/pull/", "#");

/** The pack a recurrence's evidence names, and the rest of its words. */
export function cameBackAs(evidence: string): { pack: string | null; text: string } {
  const pack = /^pack (pack-[\w-]+)/.exec(evidence)?.[1] ?? null;
  return { pack, text: pack ? evidence.replace(/^pack [\w-]+:?\s*/, "") || pack : evidence };
}
