// What the cost page's cards share: the report's type, its names for work, and how a dollar figure reads.
import type { ReactNode } from "react";
import type { Json } from "@/lib/api";
import { money, words } from "@/lib/format";

export type Report = Json<"/audit/cost/efficiency.json">;
/** A [low, high] pair as the API sends it; a bound it couldn't work out is null. */
export type Interval = readonly (number | null)[] | null | undefined;

const WORK: Record<string, string> = { session: "Pack-loop session", ci_fix: "CI fix session", interactive: "Interactive work" };
export const WORKS: Record<string, string> = { session: "Pack-loop sessions", ci_fix: "CI fix sessions", interactive: "Interactive work" };
export const BUCKET: Record<string, string> = { resolved: "resolved", correct_verdict: "correct verdict", nothing: "nothing" };
export const work = (type: string) => WORK[type] ?? words(type);

export const dash = <span className="muted">—</span>;
/** A dollar figure, or a dash for one nobody priced: never $0. */
export const usd = (x: number | null | undefined) => (x == null ? dash : money(x));
/** An estimate always says so: it is never money spent. */
export const est = (x: number | null | undefined) => (x == null ? dash : <>{money(x)} <span className="muted">est.</span></>);
export const Mono = ({ children }: { children: ReactNode }) => <span className="mono">{children}</span>;
export const low = (i: Interval) => (i?.length === 2 ? i[0] ?? null : null);
export const high = (i: Interval) => (i?.length === 2 ? i[1] ?? null : null);
