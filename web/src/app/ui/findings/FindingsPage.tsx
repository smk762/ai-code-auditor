"use client";
import "./findings.css";
import { AppLink } from "@/components/AppLink";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { SearchBox } from "@/components/SearchBox";
import { Empty, FoldCard, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, int, plural, SEVERITIES, words } from "@/lib/format";
import { useKept } from "@/lib/kept";
import { findingUrl, packUrl, runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { PackStatus, STATUSES } from "../packs/parts";
import { FindingDetail } from "./FindingDetail";
import { type List, Matrix } from "./Matrix";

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

function RunLine({ data }: { data: List }) {
  const { run, previous, delta } = data;
  if (!run) return <>No finished run has findings stored yet.</>;
  return (
    <>
      <a href={runUrl(run.run_id)}>{run.pipeline} <span className="mono">{run.run_id}</span></a> · {ago(run.started_at)} ·{" "}
      {delta && previous ? (
        <>
          {int(delta.new)} new{!!delta.first_scan_repos.length && ` (${int(delta.first_scan_new)} of them in ${plural(delta.first_scan_repos.length, "repo")} scanned for the first time)`}, {int(delta.fixed)} fixed
          {!!delta.not_reviewed && `, ${int(delta.not_reviewed)} in files this run didn't review all of`}
          {!!delta.reworded && ` (${int(delta.reworded)} reworded findings count as unchanged)`} vs <a className="mono" href={runUrl(previous.run_id)}>{previous.run_id}</a>
        </>
      ) : "no earlier run to compare"}
    </>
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
      <FoldCard panel="matrix" title="Severity by repo" hint={<>
        The whole run. Press a number to filter the list below to that repo and severity; press it again to clear.
        {data.matrix_prev && " The small + and − are the change since the previous run, in raw counts, so a reworded finding nets out. A repo the previous run didn't scan is marked “first scan” and left out of the totals' change."}
      </>}>
        <Matrix data={data} repo={f.repo} severity={severity} pick={(repo, s) => filter({ repo, severity: s })} />
      </FoldCard>

      <section className="card" aria-label="List">
        <div className="toolbar" role="group" aria-label="Filters">
          <div className="filters" role="group" aria-label="Change since the previous run">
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

        <div className="hand">
          <button type="button" className="primary" disabled={!packs.open_total || answer.loading || handoff.busy} onClick={() => void handOff(packs.open_ids)}>
            {packs.open_total ? `Copy agent instruction (${plural(packs.open_total, "open pack")}${scope ? ` · ${scope}` : ""})`
              : data.pack_matrix && !openInRun ? "All packs in this run are handled: nothing open" : "No open packs match these filters"}
          </button>
          {pairs.length > 1 && <button type="button" className="secondary" title="Narrow the list to one repo and severity with open packs" onClick={() => filter(oneBatch(pairs) ?? {})}>Pick one batch</button>}
          <span className="muted">
            {PACK_STATUSES.filter((s) => packs.by_status[s]).map((s) => `${int(packs.by_status[s])} ${s === "none" ? "without a pack" : words(s)}`).join(" · ")}
            {packs.open_total > packs.open_ids.length && ` · only the first ${int(packs.open_ids.length)} open packs can go in one copy: narrow the filters to reach the rest`}
          </span>
        </div>
        {handoff.open && <p className="hint">At most 25 packs per repo go in one hand-off, most severe first. The agent claims each pack and closes it with <span className="mono">validate_patch</span>; this page shows the progress.</p>}
        <HandoffBox state={handoff} close={closeHandoff} />

        {!data.findings.length ? <Empty>No findings match these filters.</Empty> : (
          <div className="table-wrap" aria-busy={answer.loading}>
            <table className="rows">
              <thead><tr><th>Severity</th><th>Finding</th><th className="wide">Location</th><th className="wide">Type</th><th className="wide">Source</th><th>Pack</th></tr></thead>
              <tbody>
                {data.findings.map((x) => (
                  <tr key={x.id} {...rowProps(panel, String(x.id))}>
                    <td><Severity value={x.severity} /></td>
                    <td><RowLink panel={panel} id={String(x.id)}>{x.title}</RowLink>{x.is_new && change === "all" && <span className="new">new</span>}<div className="muted">{x.repo}</div></td>
                    <td className="wide mono path" title={x.file_path}>{x.path}{x.line ? `:${x.line}` : ""}</td>
                    <td className="wide">{words(x.type)}</td><td className="wide">{x.source}</td>
                    <td className="pack">
                      {x.pack ? <a href={packUrl(x.pack.id)} title={`${x.pack.id} (${x.pack.kind})`}><PackStatus value={x.pack.status} /></a> : <span className="muted">none</span>}
                      {x.pack?.status === "open" && (
                        <button type="button" className="secondary" disabled={handoff.busy} aria-label={`Copy an agent instruction for ${x.title}`}
                          onClick={() => void handOff([x.pack?.id ?? ""])}>
                          {handoff.copied && handoff.got?.ids.length === 1 && handoff.got.ids[0] === x.pack.id ? "copied" : "copy"}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <Pager offset={offset} limit={LIMIT} total={data.filtered_total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />
        {f.run_id && <p className="hint">This is one run&apos;s list. <AppLink href="/ui/findings">Show the newest run</AppLink></p>}
      </section>
      <SidePanel panel={panel} label="Finding">{(id) => <FindingDetail id={id} compact />}</SidePanel>
    </div>
  );
}
