"use client";
import { useMemo, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { type Column, useTable } from "@/components/DataTable";
import { Pager } from "@/components/Pager";
import { Card, Pick, Severity, StaleNote, Th, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { ago, int, severityLevel } from "@/lib/format";
import { useKept } from "@/lib/kept";
import { findingUrl, packUrl } from "@/lib/links";

type Row = Json<"/audit/findings/wontfix.json">["findings"][number];
const LIMIT = 15;
/** A reason longer than this is folded after its first words. */
const LONG = 260;
const KINDS: Record<Row["kind"], string> = {
  false_positive: "false positive", fixed: "already fixed", bulk: "closed in bulk", other: "other reason", none: "no reason given",
};

/** The whole reason: the note, and what the pack's feedback says where the note only points at it. */
const reason = (r: Row) => [r.note, r.feedback].filter(Boolean).join("\n");

function Why({ r }: { r: Row }) {
  const text = reason(r);
  if (!text) return <span className="muted">no reason given</span>;
  if (text.length <= LONG) return <div className="why">{text}</div>;
  const cut = text.lastIndexOf(" ", LONG);
  const at = cut > 0 ? cut : LONG;
  return <details className="why"><summary>{text.slice(0, at)}<span className="more"> … more</span></summary>{text.slice(at).trimStart()}</details>;
}

const COLUMNS: Column<Row>[] = [
  { key: "severity", label: "Severity", term: "severity", first: "desc", sort: (r) => severityLevel(r.severity), render: (r) => <Severity value={r.severity} /> },
  { key: "title", label: "Finding", wide: true, search: (r) => `${r.repo} ${r.path}`,
    render: (r) => <><AppLink href={findingUrl(r.id)}>{r.title}</AppLink><div className="muted">{r.repo} · <span className="mono">{r.path}{r.line ? `:${r.line}` : ""}</span></div></> },
  { key: "kind", label: "Kind", value: (r) => KINDS[r.kind], className: "nowrap",
    info: "Read from how the note opens. “Closed in bulk” is one note that closed more than 20 packs within a day, so nobody checked this finding on its own. “Other reason” is a note that doesn’t open with a known phrase: read it." },
  { key: "why", label: "Why", wide: true, value: reason, render: (r) => <Why r={r} /> },
  { key: "decided_at", label: "Decided", first: "desc", render: (r) => <a className="nowrap" href={packUrl(r.pack_id)} title={`${r.decided_at ?? "no date"} · open the pack`}>{r.decided_at ? ago(r.decided_at) : "pack"}</a> },
];
/** The download also has what the page folds into other columns. */
const ALL: Column<Row>[] = [...COLUMNS.slice(0, 2), { key: "repo", label: "Repo" }, { key: "path", label: "File" }, { key: "line", label: "Line", num: true },
  { key: "source", label: "Source", term: "source" }, ...COLUMNS.slice(2), { key: "pack_id", label: "Pack", cellClass: "mono" }];

function Table({ rows }: { rows: Row[] }) {
  const [offset, setOffset] = useState(0);
  const { shown, head, tools, none } = useTable(COLUMNS, rows, { label: "Wontfix findings", changed: () => setOffset(0) });
  const at = offset < shown.length ? offset : 0;
  return (
    <>
      {tools}
      <div className="table-wrap" role="region" aria-label="Wontfix findings" tabIndex={0}>
        <table className="rows">
          <thead><tr>{COLUMNS.map((c) => <Th key={c.key} term={c.term} info={c.info} className={c.className} sort={head(c)}>{c.label}</Th>)}</tr></thead>
          <tbody>
            {shown.slice(at, at + LIMIT).map((r) => (
              <tr key={r.id}>{COLUMNS.map((c) => <td key={c.key} className={[c.wide ? "longtext" : "", c.className ?? ""].filter(Boolean).join(" ") || undefined}>{c.render ? c.render(r) : String(c.value?.(r) ?? "—")}</td>)}</tr>
            ))}
            {!shown.length && <tr><td colSpan={COLUMNS.length} className="muted">{none ?? "none"}</td></tr>}
          </tbody>
        </table>
      </div>
      <Pager offset={at} limit={LIMIT} total={shown.length} go={setOffset} />
    </>
  );
}

/** The findings someone decided not to fix, with the reason: what the chart above leaves out of its newest column.
 *  Its own request, so the chart stays if it fails. */
export function Wontfix({ runId, repo }: { runId: string; repo: string }) {
  const answer = useApi("/audit/findings/wontfix.json", { query: { run_id: runId } });
  const data = useKept(answer);
  const [kind, setKind] = useState("");
  const mine = useMemo(() => (data?.findings ?? []).filter((r) => !repo || r.repo === repo), [data, repo]);
  const kinds = useMemo(() => Object.fromEntries((Object.keys(KINDS) as Row["kind"][])
    .map((k) => [k, mine.filter((r) => r.kind === k).length] as const).filter(([, n]) => n)), [mine]);
  const picked = kinds[kind] ? kind : "";
  const rows = useMemo(() => (picked ? mine.filter((r) => r.kind === picked) : mine), [mine, picked]);
  if (!data) return <Card title="Wontfix"><Waiting error={answer.error} /></Card>;
  return (
    <Card title={`Wontfix · ${repo || "all repos"}`} term="wontfix"
      hint={`${int(mine.length)} left out of the chart's newest column, every repo at its latest audit. The scan reports them again each time it reads the file.`}>
      <StaleNote error={answer.error} />
      {!!mine.length && (
        <>
          <div className="toolbar">
            <Pick label="Kind" value={picked} onChange={setKind} options={kinds} names={KINDS} />
            <ViewData id="wontfix" title="Wontfix findings" columns={ALL} rows={rows} keyOf={(r) => String(r.id)} note={picked ? KINDS[picked as Row["kind"]] : "Every kind"} />
          </div>
          <Table key={`${repo} ${picked}`} rows={rows} />
        </>
      )}
    </Card>
  );
}
