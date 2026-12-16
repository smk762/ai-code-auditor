// Numbers and lines as the trust pages write them. No React here, so the tests can hold them to the figures.
import type { Json } from "@/lib/api";
import { int } from "@/lib/format";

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

type Change = Json<"/audit/trust/harness-changes.json">["changes"][number];

/** A reading of a change's metric: a share as a percentage, anything above 1 as it is. */
export const reading = (r: { value?: number | null } | null | undefined) =>
  r?.value == null ? "—" : r.value <= 1 ? pct(r.value) : String(r.value);

/** What a change still waits for: work since it (a counted gate), a fresh run (a point gate), or a date. */
export function waitingFor(c: Pick<Change, "window" | "judge_after" | "give_up_after" | "before">): string {
  const by = c.give_up_after ? `, by ${day(c.give_up_after)}` : "";
  if (c.window === "since_change") {
    return `${c.before.min_n ? `${int(c.before.min_n)} resolutions` : "enough resolutions"} since it, after ${day(c.judge_after)}${by}`;
  }
  if (c.window === "point") return `a run after it, after ${day(c.judge_after)}${by}`;
  return `after ${day(c.judge_after)}`;
}

/** Text as one shell argument. */
export const sq = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`;

/** The line an agent runs with its own token. `$AI_AUDIT_AGENT_TOKEN` is a name, never a value. */
export const agentLine = (path: string, body: object) =>
  `curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL${path}" -H 'Content-Type: application/json' ` +
  `-H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" -d ${sq(JSON.stringify(body))}`;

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
