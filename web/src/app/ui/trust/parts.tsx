"use client";
// Pieces the trust pages share. Their styles are in trust.css, under `.trust`.
import type { ReactNode } from "react";
import "./trust.css";
import { ExtLink } from "@/components/AppLink";
import { Empty, Th, type TipProps, Waiting } from "@/components/ui";
import type { Json } from "@/lib/api";
import { until } from "@/lib/format";
import { safeUrl } from "@/lib/links";
import { day, pct1, prName } from "./fmt";

export const Code = ({ children }: { children: ReactNode }) => <span className="mono">{children}</span>;
export const Source = ({ children }: { children: ReactNode }) => <span className="muted mono source">{children}</span>;

export const Tag = ({ tone = "", title, children }: { tone?: "" | "warn" | "ok"; title?: string; children: ReactNode }) =>
  <span className={`tag ${tone}`} title={title}>{children}</span>;

const TONE: Record<string, string> = { pass: "ok", as_expected: "ok", fail: "critical", contrary: "critical" };
const STATE: Record<string, string> = {
  pass: "pass", fail: "fail", insufficient: "needs data", pending: "not built",
  waiting: "waiting", as_expected: "as expected", no_change: "no change", contrary: "contrary",
};
/** A gate's or a change's verdict. */
export const Verdict = ({ state, label }: { state: string; label?: string }) =>
  <span className={`verdict status ${TONE[state] ?? ""}`}>{label ?? STATE[state] ?? state}</span>;

/** A date, with the exact time on hover. */
export const On = ({ iso }: { iso: string | null | undefined }) => <span title={iso ?? undefined}>{day(iso)}</span>;
export const Expires = ({ iso }: { iso: string }) => <span title={iso}>{until(iso)}</span>;

/** A PR by its address: a link only for an https one. */
export const PrLink = ({ url }: { url: string | null | undefined }) =>
  <ExtLink href={url}>{safeUrl(url) ? prName(String(url)) : url || "—"}</ExtLink>;

export function Bar({ fraction, label }: { fraction: number; label: string }) {
  return (
    <div className="run-bar" role="img" aria-label={label}>
      <div className="track"><div className="fill" style={{ width: `${Math.max(0, Math.min(1, fraction || 0)) * 100}%` }} /></div>
      <div className="muted">{label}</div>
    </div>
  );
}

type Bounds = { lower: number; upper: number; tolerance: number; rate?: number | null };
/** The 95% bounds drawn against the tolerance. The scale runs from 0 to a little past the larger of the two. `mini`
 *  is the bar alone, for a table cell that prints the numbers beside it. */
export function BoundsBar({ of, mini = false }: { of: Bounds; mini?: boolean }) {
  const top = Math.min(1, Math.max(of.upper || 0, (of.tolerance || 0) * 2, 0.1));
  const at = (x: number) => (Math.min(top, x || 0) / top) * 100;
  return (
    <>
      <div className={`bounds${mini ? " mini" : ""}`} role="img" aria-label={`95% bounds ${pct1(of.lower)} to ${pct1(of.upper)} against the tolerance ${pct1(of.tolerance)}`}>
        <i className="span" style={{ left: `${at(of.lower)}%`, width: `${at(of.upper) - at(of.lower)}%` }} />
        {of.rate != null && <i className="rate" style={{ left: `${at(of.rate)}%` }} />}
        <i className="tolerance" style={{ left: `${at(of.tolerance)}%` }} />
      </div>
      {!mini && <div className="muted">0 to {pct1(top)} · the line is the tolerance {pct1(of.tolerance)}</div>}
    </>
  );
}

type Head = string | { num: string } | ({ label: string; num?: boolean } & TipProps);
const headOf = (h: Head) => (typeof h === "string" ? { label: h, num: false } : "label" in h ? h : { label: h.num, num: true });
/** A plain table. A head given as `{num}` is a number column; one given as `{label, term}` or `{label, info}` has an
 *  info tip. New tables use the kit's `DataTable`, which also feeds "View data". */
export function Table<T>({ id, heads, rows, cells, keyOf, empty }: {
  id?: string; heads: readonly Head[]; rows: readonly T[]; cells: (row: T) => ReactNode[]; keyOf?: (row: T) => string; empty: ReactNode;
}) {
  const cols = heads.map(headOf);
  const num = (i: number) => (cols[i]?.num ? "num" : undefined);
  return (
    <div className="table-wrap" id={id}>
      <table>
        <thead><tr>{cols.map((h, i) => <Th key={i} num={h.num} term={"term" in h ? h.term : undefined} info={"info" in h ? h.info : undefined}>{h.label}</Th>)}</tr></thead>
        <tbody>
          {rows.map((r, n) => <tr key={keyOf?.(r) ?? n}>{cells(r).map((c, i) => <td key={i} className={num(i)}>{c}</td>)}</tr>)}
          {!rows.length && <tr><td colSpan={heads.length} className="muted">{empty}</td></tr>}
        </tbody>
      </table>
    </div>
  );
}

/** Before a page's data: a 404 means nothing is measured yet, and the server's own words say what makes it. */
export function NotYet({ error }: { error: string }) {
  return error.startsWith("404 ") ? <Empty>{error.slice(4)}</Empty> : <Waiting error={error} />;
}

/** The refusal codes and what each says. */
export const Codes = ({ codes }: { codes: readonly { code: string; text: string }[] }) =>
  <>{codes.map((k) => <div key={k.code}><Code>{k.code}</Code>: {k.text}</div>)}</>;

/** Values in a row, "none" when there are none. */
export const List = ({ of }: { of: readonly string[] }) => of.length
  ? <>{of.map((x, i) => <span key={x}>{i > 0 && ", "}<Code>{x}</Code></span>)}</> : <span className="muted">none</span>;

export const Issue = ({ n, children }: { n: number; children: ReactNode }) =>
  <ExtLink href={`https://github.com/smk762/ai-code-auditor/issues/${n}`}>{children}</ExtLink>;

type Badges = Json<"/audit/trust/units.json">["units"][number]["badges"];
/** What holds a rank down or lifts it, after the rank itself. */
export function RankBadges({ of: b }: { of: Badges }) {
  return (
    <span className="badges">
      {b.provisional && <>{" "}<Tag title="one rank below its predecessor until its own record earns it">provisional{b.inherited_from && ` (from ${b.inherited_from})`}</Tag></>}
      {b.pinned && <>{" "}<Tag tone="warn" title={b.pinned.reason}>pinned {b.pinned.rank}</Tag></>}
      {b.repo_pins.map((p) => <span key={p.repo}>{" "}<Tag title={p.reason}>pinned {p.rank} in {p.repo}</Tag></span>)}
      {b.suspended.map((s) => <span key={s.id}>{" "}<Tag tone="warn" title={s.reason}>suspended {s.id} ({s.repo}/{s.finding_class}/{s.agent})</Tag></span>)}
      {b.grants.map((g) => <span key={g.id}>{" "}<Tag tone="ok" title={g.reason}>grant {g.id}, expires <Expires iso={g.expires} /></Tag></span>)}
      {b.eligible_for && <>{" "}<Tag title="its record earns this; held below it">eligible for {b.eligible_for}</Tag></>}
    </span>
  );
}
