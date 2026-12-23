"use client";
import { type Column, useTable } from "@/components/DataTable";
import { Bars } from "@/components/marks";
import { Pager } from "@/components/Pager";
import { StackBar } from "@/components/StackBar";
import { Card, StaleNote, Th } from "@/components/ui";
import type { Json } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { neutral, series } from "@/lib/palette";
import { cameBackAs } from "../fmt";
import { Tag } from "../parts";

type Activity = Json<"/audit/trust/activity.json">;
const LIMIT = 10;
// a kind keeps its colour in the bar and in each repo's count
const KINDS = [{ key: "regressed", label: "regressed", color: series(1) }, { key: "disputed", label: "disputed", color: series(0) }];

function CameBack({ evidence }: { evidence: string }) {
  const { pack, text } = cameBackAs(evidence);
  return pack ? <a href={packUrl(pack)}>{text}</a> : <>{text}</>;
}

type Came = Activity["recurrences"][number];
const KIND: Column<Came> = { key: "kind", label: "Kind" };
const REPO: Column<Came> = { key: "repo", label: "Repo" };
const PACK: Column<Came> = { key: "title", label: "Resolved pack", value: (e) => [e.title, e.path, e.resolve_note].filter(Boolean).join("\n"), sort: (e) => e.title };
const BACK: Column<Came> = { key: "evidence", label: "Came back as", value: (e) => cameBackAs(e.evidence).text };
const RESOLVED: Column<Came> = { key: "resolved_at", label: "Resolved" };
const COLUMNS = [KIND, REPO, PACK, BACK, RESOLVED];

const tally = (of: readonly string[]) => of.reduce<Record<string, number>>((a, k) => ({ ...a, [k]: (a[k] ?? 0) + 1 }), {});

/** The packs that came back by kind and by repo, so the list below is read against its shape. Drawn only when the
 *  list holds every one of them: past its cap the server lists the first it walked, which can all be one repo's, and
 *  their shape is then the cap's. The whole record per repo is in the "Per repo" table. */
function Summary({ rows }: { rows: Activity["recurrences"] }) {
  const kinds = tally(rows.map((e) => e.kind));
  const parts = [...KINDS, ...Object.keys(kinds).filter((k) => !KINDS.some((p) => p.key === k)).map((k) => ({ key: k, label: k, color: neutral() }))];
  const repos = Object.entries(tally(rows.map((e) => e.repo))).sort((a, b) => b[1] - a[1]);
  return (
    <div className="split even" id="recur-summary">
      <div><h3>By kind</h3><StackBar parts={parts} counts={kinds} legend /></div>
      <div><h3>By repo</h3><Bars rows={repos.map(([k, n]) => ({ key: k, label: k, value: n, token: neutral(), amount: int(n) }))} /></div>
    </div>
  );
}

export function Recurrences({ of: d, error, offset, go }: { of: Activity; error: string; offset: number; go: (o: number) => void }) {
  // sorted and filtered across the whole list, then cut into pages
  // a new sort or word starts at the first page again, where its first rows are
  const { shown, head, tools, none } = useTable(COLUMNS, d.recurrences, { label: "Packs that came back", changed: () => { if (offset) go(0); } });
  const at = offset < shown.length ? offset : 0; // an offset past the end (an old link, a shorter list): the first page
  const rows = shown.slice(at, at + LIMIT);
  return (
    <Card title="Packs that came back" term="recurrence" hint={<>
      Resolved packs whose issue came back. Matching is by file and title wording, so some pairs are two different issues in one file.
      {d.recurrences_total > d.recurrences.length && ` Listed: ${int(d.recurrences.length)} of ${int(d.recurrences_total)}.`}
    </>}>
      <StaleNote error={error} />
      {!!d.recurrences.length && d.recurrences.length >= d.recurrences_total && <Summary rows={d.recurrences} />}
      {tools}
      <div className="table-wrap" id="recur">
        <table>
          <thead><tr>
            <Th sort={head(KIND)} info="Regressed: a fix that didn't hold. Reverted: the fix was itself reverted, and the issue was reported again after that. Disputed: the pack was closed without a patch as already handled and the scanner still reports it, or the re-report was itself closed wontfix.">Kind</Th>
            <Th sort={head(REPO)}>Repo</Th><Th sort={head(PACK)}>Resolved pack</Th><Th term="came_back" sort={head(BACK)}>Came back as</Th><Th sort={head(RESOLVED)}>Resolved</Th>
          </tr></thead>
          <tbody>
            {rows.map((e, i) => (
              <tr key={i}>
                <td><Tag tone={e.kind === "regressed" ? "warn" : ""}>{e.kind}</Tag></td>
                <td>{e.repo}</td>
                <td><div className="long"><a href={packUrl(e.pack_id)}>{e.title}</a><div className="muted mono source">{e.path}</div>{e.resolve_note && <div className="muted">{e.resolve_note}</div>}</div></td>
                <td><div className="long"><CameBack evidence={e.evidence} /></div></td>
                <td><span className="nowrap" title={e.resolved_at}>{ago(e.resolved_at)}</span></td>
              </tr>
            ))}
            {!rows.length && <tr><td colSpan={5} className="muted">{none ?? "No resolved pack has come back."}</td></tr>}
          </tbody>
        </table>
      </div>
      <Pager offset={at} limit={LIMIT} total={shown.length} go={go} />
    </Card>
  );
}
