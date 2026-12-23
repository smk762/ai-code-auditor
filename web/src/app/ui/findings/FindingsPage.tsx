"use client";
import "./findings.css";
import { AppLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { SearchBox } from "@/components/SearchBox";
import { Empty, FoldCard, Grid, Kpi, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, int, plural, SEVERITIES, words } from "@/lib/format";
import { useKept } from "@/lib/kept";
import { findingUrl, packUrl, runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { PackStatus, STATUSES } from "../packs/parts";
import { FindingDetail } from "./FindingDetail";
import { type List, SeverityByRepo } from "./Matrix";
import { PackBar } from "./parts";

const LIMIT = 100;
const FILTERS = { run_id: "", repo: "", severity: "", source: "", type: "", q: "", change: "all", pack_status: "", offset: "0" };
const CHANGES = { all: "All in run", new: "New", fixed: "Fixed" } as const;
type ChangeKey = keyof typeof CHANGES;
const WHAT: Record<ChangeKey, string> = { all: "in this run", new: "new since the previous run", fixed: "fixed since the previous run" };
const none = (keys: readonly string[]) => Object.fromEntries(keys.map((k) => [k, null]));
const PACK_STATUSES = [...STATUSES, "none"];

/** One repo and severity with open packs: the audit's own repo at high if it has some, else one at random. A batch an
 *  agent can work through, where a whole run's open packs are not. */
const batches = (matrix: List["pack_matrix"]) => Object.entries(matrix ?? {}).flatMap(([repo, c]) =>
  Object.entries(c.open_by_severity).filter(([, n]) => n).map(([severity]) => ({ repo, severity })));
function oneBatch(pairs: ReturnType<typeof batches>) {
  return pairs.find((x) => x.repo === "ai-code-auditor" && x.severity === "HIGH") ?? pairs[Math.floor(Math.random() * pairs.length)];
}

type Finding = List["findings"][number];
type Handing = { state: ReturnType<typeof useHandoff>["state"]; handOff: ReturnType<typeof useHandoff>["handOff"] };
/** A severity's level, critical highest: what its column sorts by. */
const level = (s: string) => { const i = (SEVERITIES as readonly string[]).indexOf(s.toUpperCase()); return i < 0 ? null : SEVERITIES.length - i; };
/** The list's columns. `marked` is whether a finding new in this run says so: not in a list of only the new ones. */
const findingColumns = (panel: ListPanel, marked: boolean, { state: handoff, handOff }: Handing): Column<Finding>[] => [
  { key: "severity", label: "Severity", term: "severity", sort: (x) => level(x.severity), render: (x) => <Severity value={x.severity} /> },
  { key: "title", label: "Finding", value: (x) => `${x.title} ${x.repo}`,
    render: (x) => <><RowLink panel={panel} id={String(x.id)}>{x.title}</RowLink>{x.is_new && marked && <span className="new">new</span>}<div className="muted">{x.repo}</div></> },
  { key: "path", label: "Location", className: "wide path", value: (x) => `${x.path}${x.line ? `:${x.line}` : ""}`,
    render: (x) => <span className="mono" title={x.file_path}>{x.path}{x.line ? `:${x.line}` : ""}</span> },
  { key: "type", label: "Type", className: "wide", term: "finding_type", value: (x) => words(x.type) },
  { key: "source", label: "Source", className: "wide", term: "source" },
  { key: "pack", label: "Pack", className: "pack", term: "pack", value: (x) => x.pack?.status ?? null, render: (x) => (
    <>
      {x.pack ? <a href={packUrl(x.pack.id)} title={`${x.pack.id} (${x.pack.kind})`}><PackStatus value={x.pack.status} /></a> : <span className="muted">none</span>}
      {x.pack?.status === "open" && (
        <button type="button" className="secondary" disabled={handoff.busy} aria-label={`Copy an agent instruction for ${x.title}`}
          onClick={() => void handOff([x.pack?.id ?? ""])}>
          {handoff.copied && handoff.got?.ids.length === 1 && handoff.got.ids[0] === x.pack.id ? "copied" : "copy"}
        </button>
      )}
    </>
  ) },
];

function RunLine({ data }: { data: List }) {
  const { run, previous } = data;
  if (!run) return <>No finished run has findings stored yet.</>;
  return (
    <>
      <a href={runUrl(run.run_id)}>{run.pipeline} <span className="mono">{run.run_id}</span></a> · {ago(run.started_at)} ·{" "}
      {data.delta && previous ? <>compared with <a className="mono" href={runUrl(previous.run_id)}>{previous.run_id}</a></> : "no earlier run to compare"}
    </>
  );
}

/** What changed since the previous run, a tile each. Pressing New or Fixed lists them. */
function Changes({ delta, change, show }: { delta: NonNullable<List["delta"]>; change: string; show: (change: string) => void }) {
  const list = (key: string, what: string) => (
    <button type="button" className="linkish" onClick={() => show(change === key ? "" : key)}>{change === key ? "show all" : `list the ${what}`}</button>
  );
  return (
    <Grid label="Change since the previous run">
      <Kpi label="New" value={int(delta.new)} info="Reported in this run and not in the previous one. A reworded finding is not new."
        note={<>{!!delta.first_scan_repos.length && <span title={delta.first_scan_repos.join(", ")}>{int(delta.first_scan_new)} in {plural(delta.first_scan_repos.length, "repo")} scanned for the first time · </span>}{list("new", "new")}</>} />
      <Kpi label="Fixed" value={int(delta.fixed)} info="Reported by the previous run and gone from this one, in files this run reviewed." note={list("fixed", "fixed")} />
      <Kpi label="Not reviewed" value={int(delta.not_reviewed)} term="not_reviewed" note={delta.not_reviewed ? "findings gone from files this run didn't review all of: missing, not fixed" : "no finding is gone from a file this run didn't review all of"} />
      <Kpi label="Reworded" value={int(delta.reworded)} term="reworded" note="count as unchanged" />
    </Grid>
  );
}

export function FindingsPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const offset = Math.max(0, Number(f.offset) || 0);
  const change: ChangeKey = f.change in CHANGES ? f.change as ChangeKey : "all";
  const severity = f.severity.toUpperCase();
  const answer = useApi("/audit/findings/list.json", { query: {
    run_id: f.run_id, repo: f.repo, severity, source: f.source, type: f.type, q: f.q, change, pack_status: f.pack_status, limit: LIMIT, offset,
  } });
  const data = useKept(answer);
  const panel = useListPanel("findings", answer.data?.findings.map((x) => String(x.id)), findingUrl);
  const { state: handoff, handOff, close: closeHandoff } = useHandoff();
  // The instruction on screen is for the packs the old filters matched, so it goes with them.
  const filter = (patch: Partial<typeof FILTERS>) => { panel.close(); closeHandoff(); set({ ...patch, offset: "" }); };

  if (!data) return <><PageHead title="Findings" /><Waiting error={answer.error} /></>;
  if (!data.run) return <><PageHead title="Findings" sub={<RunLine data={data} />} /><Empty>Nothing to show.</Empty></>;
  const { packs, facets } = data;
  const scope = [f.repo, severity.toLowerCase().replace(",", " + ")].filter(Boolean).join(" · ");
  const pairs = !f.repo && !severity ? batches(data.pack_matrix) : [];
  const openInRun = Object.values(data.pack_matrix ?? {}).reduce((a, c) => a + (c.by_status.open ?? 0), 0);
  const filtered = !!(f.repo || severity || f.source || f.type || f.q || f.pack_status || change !== "all");

  return (
    <div className="findings">
      <PageHead title="Findings" sub={<RunLine data={data} />} />
      {data.delta && data.previous && <Changes delta={data.delta} change={change} show={(c) => filter({ change: c })} />}
      <FoldCard panel="matrix" title="Severity by repo" term="severity">
        <SeverityByRepo data={data} repo={f.repo} severity={severity} pick={(repo, s) => filter({ repo, severity: s })} />
      </FoldCard>

      <section className="card" aria-label="List">
        <div className="toolbar" role="group" aria-label="Filters">
          <div className="filters" role="group" aria-label="Show by change since the previous run">
            {(Object.keys(CHANGES) as ChangeKey[]).map((k) => (
              <button key={k} type="button" aria-pressed={change === k} disabled={k !== "all" && !data.delta} onClick={() => filter({ change: k })}>{CHANGES[k]}</button>
            ))}
          </div>
          <SearchBox label="Search title or file" value={f.q} onChange={(q) => filter({ q })} />
          <Pick label="Repo" value={f.repo} onChange={(repo) => filter({ repo })} options={none(facets.repos)} />
          <Pick label="Severity" value={severity} onChange={(v) => filter({ severity: v })} options={none(SEVERITIES)}
            names={{ ...Object.fromEntries(SEVERITIES.map((s) => [s, s.toLowerCase()])), [severity]: severity.toLowerCase().replace(",", " + ") }} />
          <Pick label="Source" value={f.source} onChange={(source) => filter({ source })} options={none(facets.sources)} />
          <Pick label="Type" value={f.type} onChange={(type) => filter({ type })} options={none(facets.types)} />
          <Pick label="Pack" value={f.pack_status} onChange={(pack_status) => filter({ pack_status })} options={none(PACK_STATUSES)} names={{ none: "no pack" }} />
          {filtered && <button type="button" className="secondary" onClick={() => filter({ repo: "", severity: "", source: "", type: "", q: "", pack_status: "", change: "" })}>Clear filters</button>}
        </div>
        <p className="hint" role="status">{plural(data.filtered_total, "finding")} {WHAT[change]} match, most severe first.</p>
        <StaleNote error={answer.error} />

        <PackBar counts={packs.by_status} of="the findings that match" />
        <div className="hand">
          <button type="button" className="primary" disabled={!packs.open_total || answer.loading || handoff.busy} onClick={() => void handOff(packs.open_ids)}>
            {packs.open_total ? `Copy agent instruction (${plural(packs.open_total, "open pack")}${scope ? ` · ${scope}` : ""})`
              : data.pack_matrix && !openInRun ? "All packs in this run are handled: nothing open" : "No open packs match these filters"}
          </button>
          {pairs.length > 1 && <button type="button" className="secondary" title="Narrow the list to one repo and severity with open packs" onClick={() => filter(oneBatch(pairs) ?? {})}>Pick one batch</button>}
          {packs.open_total > packs.open_ids.length && <span className="muted">only the first {int(packs.open_ids.length)} open packs can go in one copy: narrow the filters to reach the rest</span>}
        </div>
        {handoff.open && <p className="hint">At most 25 packs per repo go in one hand-off, most severe first. The agent claims each pack and closes it with <span className="mono">validate_patch</span>; this page shows the progress.</p>}
        <HandoffBox state={handoff} close={closeHandoff} />

        {!data.findings.length ? <Empty>No findings match these filters.</Empty> : (
          <div aria-busy={answer.loading}>
            <DataTable tableClass="rows" label="Findings" filter={false} columns={findingColumns(panel, change === "all", { state: handoff, handOff })} rows={data.findings}
              keyOf={(x) => String(x.id)} row={(x) => rowProps(panel, String(x.id))} />
          </div>
        )}
        <Pager offset={offset} limit={LIMIT} total={data.filtered_total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />
        {f.run_id && <p className="hint">This is one run&apos;s list. <AppLink href="/ui/findings">Show the newest run</AppLink></p>}
      </section>
      <SidePanel panel={panel} label="Finding">{(id) => <FindingDetail id={id} compact />}</SidePanel>
    </div>
  );
}
