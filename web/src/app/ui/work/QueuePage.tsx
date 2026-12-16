"use client";
import { useState } from "react";
import { AppLink } from "@/components/AppLink";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Empty, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural, when } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { usePref } from "@/lib/prefs";
import { canHandOver, handoffLimit, PackPanel, PackStatus, place, PrLink } from "./packs";
import { RepoPick, RepoTable, useRepo } from "./repo";
import { GROUPS, shownGroups, toggled } from "./show";
import { useTyped } from "./typed";
import "./work.css";

type Queue = Json<"/audit/work/queue.json">;
const FILTERS = { show: "", q: "", kind: "", severity: "", offset: "0" };
const LIMIT = 100;
const SEVERITY = [["", "all"], ["CRITICAL,HIGH", "high+"], ["CRITICAL", "critical"], ["HIGH", "high"], ["MEDIUM", "medium"], ["LOW", "low"], ["INFO", "info"]] as const;

export function QueuePage() {
  const [repo, choose] = useRepo();
  const { state: f, set } = useUrlState(FILTERS);
  const [keptShow, keepShow] = usePref("work-show-v2");
  const show = shownGroups(f.show, keptShow);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/work/queue.json", {
    query: repo ? { repo, show: show.join(","), q: f.q, kind: f.kind, severity: f.severity, limit: LIMIT, offset } : {},
  });

  // While another filter's answer is on its way the rows shown stay, dimmed. Another repo's never do.
  const [last, setLast] = useState<Queue>();
  if (data && data !== last) setLast(data);
  const shown = data ?? (!error && last?.repo === repo ? last : undefined);
  const repos = (data ?? last)?.repos ?? [];

  // The ticks belong to one repo, and stay while filters and pages change.
  const [ticks, setTicks] = useState<{ repo: string; ids: ReadonlySet<string> }>({ repo: "", ids: new Set() });
  // One that has been claimed or closed since it was ticked can't be handed over, nor its box unticked: it is dropped.
  const gone = new Set(shown?.rows.filter((r) => !canHandOver(r.status)).map((r) => r.id));
  const selected = new Set(ticks.repo === repo ? [...ticks.ids].filter((id) => !gone.has(id)) : []);
  const tick = (ids: string[], on: boolean) => {
    const next = new Set(selected);
    for (const id of ids) if (on) next.add(id); else next.delete(id);
    setTicks({ repo, ids: next });
  };

  const { state: hand, handOff, close } = useHandoff();
  const panel = useListPanel("work", shown && repo ? shown.rows.map((r) => r.id) : undefined, packUrl);
  const filter = (patch: Partial<typeof FILTERS>) => set({ ...patch, offset: "" });
  const pickRepo = (r: string) => {
    panel.close();
    close();
    setTicks({ repo: r, ids: new Set() });
    filter({ kind: "" });
    choose(r);
  };
  const toggle = (group: string) => {
    const next = toggled(show, group).join(",");
    keepShow(next);
    filter({ show: next });
  };
  const here = shown?.rows.filter((r) => canHandOver(r.status)).map((r) => r.id) ?? [];
  const allHere = here.length > 0 && here.every((id) => selected.has(id));
  const max = shown?.handoff_max ?? 25;

  return (
    <div className="work-page">
      <PageHead title="Work" sub={repo ? (shown ? <>{plural(shown.total, "pack")} in <b>{repo}</b> match, most severe first</> : repo)
        : "Pick a repo to see everything it needs done."} />
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <RepoPick repos={repos} value={repo} onChange={pickRepo} />
          {repo && (
            <>
              <Search value={f.q} onChange={(q) => filter({ q })} />
              <Pick label="Kind" value={f.kind} onChange={(kind) => filter({ kind })} options={shown?.kinds ?? {}} />
              <label>Severity{" "}
                <select value={f.severity} onChange={(e) => filter({ severity: e.target.value })}>
                  {SEVERITY.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                </select>
              </label>
            </>
          )}
        </div>
        {repo && (
          <div className="filters show" role="group" aria-label="Statuses to show">
            <span className="muted">Show</span>
            {GROUPS.map(([g, label, note]) => (
              <button key={g} type="button" title={note} aria-pressed={show.includes(g)} onClick={() => toggle(g)}>
                {label}{shown && <span className="n"> {int(shown.counts[g])}</span>}
              </button>
            ))}
          </div>
        )}

        {repo && shown && (
          <div className="actions" role="group" aria-label="Hand over">
            <button type="button" className="primary" disabled={!selected.size || hand.busy} onClick={() => void handOff([...selected], repo)}>
              Copy agent instruction{selected.size ? ` (${int(Math.min(selected.size, max))})` : ""}
            </button>
            <button type="button" className="secondary" disabled={!data || !shown.next_up.length} onClick={() => tick(shown.next_up, true)}>
              {shown.open > shown.next_up.length ? `Select the ${int(shown.next_up.length)} most severe of ${int(shown.open)} open` : `Select all ${int(shown.open)} open`}
            </button>
            <button type="button" className="secondary" disabled={!selected.size} onClick={() => setTicks({ repo, ids: new Set() })}>Clear</button>
            <span className="muted" role="status">
              {selected.size > max ? handoffLimit(selected.size, max) : selected.size ? `${plural(selected.size, "pack")} selected`
                : <>Select open or unverified packs to hand to an agent, or let one <AppLink href="/ui/work/pack-loop">clear them one at a time</AppLink>.</>}
            </span>
          </div>
        )}
        {hand.got?.repo === repo || !hand.got ? <HandoffBox state={hand} close={close} /> : null}

        {data && <StaleNote error={error} />}
        {!shown ? <Waiting error={error} /> : !repo ? (
          shown.repos.length ? <RepoTable repos={shown.repos} onChange={pickRepo} /> : <Empty>No packs yet: the nightly audit writes them.</Empty>
        ) : !shown.rows.length ? (
          <Empty>Nothing matches.{show.length < GROUPS.length && " Some statuses are hidden: turn them on above."}</Empty>
        ) : (
          <div className="table-wrap" aria-busy={!data}>
            <table className="rows">
              <thead><tr>
                <th className="pick"><input type="checkbox" aria-label="Select every open pack on this page" checked={allHere} disabled={!here.length}
                  onChange={(e) => tick(here, e.target.checked)} /></th>
                <th>Severity</th><th>Pack</th><th>Kind</th><th>Location</th><th>Status</th><th>Updated</th>
              </tr></thead>
              <tbody>
                {shown.rows.map((r) => (
                  <tr key={r.id} {...rowProps(panel, r.id)}>
                    <td className="pick"><input type="checkbox" aria-label={`Select ${r.id}`} checked={selected.has(r.id)} disabled={!canHandOver(r.status)}
                      title={canHandOver(r.status) ? undefined : "Only open or unverified packs can be handed over"} onChange={(e) => tick([r.id], e.target.checked)} /></td>
                    <td>{r.severity ? <Severity value={r.severity} /> : <span className="muted">—</span>}</td>
                    <td className="title"><RowLink panel={panel} id={r.id}>{r.title}</RowLink>
                      <div className="muted mono">{r.id}{r.finding_class && ` · ${r.finding_class}`}</div></td>
                    <td>{r.kind_label}</td>
                    <td className="mono loc">{place(r)}</td>
                    <td className="nowrap"><PackStatus value={r.status} /><PrLink url={r.draft_pr_url} /></td>
                    <td className="muted nowrap" title={when(r.status_updated_at)}>{ago(r.status_updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {repo && shown && <Pager offset={offset} limit={LIMIT} total={shown.total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </section>
      {repo && <SidePanel panel={panel} label="Pack">{(id) => <PackPanel id={id} />}</SidePanel>}
    </div>
  );
}

function Search({ value, onChange }: { value: string; onChange: (q: string) => void }) {
  const [text, setText] = useTyped(value, onChange);
  return <input type="search" maxLength={200} placeholder="Search title, id or file…" aria-label="Search packs" value={text} onChange={(e) => setText(e.target.value)} />;
}
