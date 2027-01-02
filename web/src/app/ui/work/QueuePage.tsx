"use client";
import "../packs/packs.css";
import { useEffect, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { type Column, useTable } from "@/components/DataTable";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Chart } from "@/components/Chart";
import { Meter } from "@/components/marks";
import { Empty, FoldCard, Grid, InfoTip, PageHead, Pick, Severity, StaleNote, Th, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, send, useApi } from "@/lib/api";
import { ago, int, plural, severityLevel, when, words } from "@/lib/format";
import { packsUrl } from "@/lib/links";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { updatePref, usePref } from "@/lib/prefs";
import { PackDetail } from "../packs/PackDetail";
import { ClearFirst } from "./ClearFirst";
import { BlockedBadge, type Status, STATUSES } from "../packs/parts";
import { canHandOver, handoffLimit, PackPanel, PackStatus, place, PrLink } from "./packs";
import { RepoPick } from "./repo";
import { Pipeline, repoWork } from "./marks";
import { GROUPS, groupsOfStatus, shownGroups, toggled } from "./show";
import { useTyped } from "./typed";
import "./work.css";

type Queue = Json<"/audit/work/queue.json">;
type Row = Queue["rows"][number];
// `status` and `cols` are the packs list's names for `show`, and `priority` and `moved` its sorts: its links still work.
const FILTERS = { repo: "", show: "", q: "", kind: "", severity: "", cls: "", layer: "", sort: "", status: "", cols: "", offset: "0" };
const LIMIT = 100;
const TOP_REPOS = 6; // drawn in the chart; the table behind it has every repo
const SEVERITY = [["", "all"], ["CRITICAL,HIGH", "high+"], ["CRITICAL", "critical"], ["HIGH", "high"], ["MEDIUM", "medium"], ["LOW", "low"], ["INFO", "info"]] as const;
const SORTS = { severity: "most severe", updated: "last moved", found: "newest found" };
type Sort = keyof typeof SORTS;
const OLD_SORTS: Record<string, Sort> = { priority: "severity", moved: "updated" };
export const isSort = (s: string): s is Sort => Object.hasOwn(SORTS, s); // `in` would take toString, constructor, __proto__: keys every object has
/** The order a page asks for: the names the packs list this page replaced used still work, anything else is the default. */
export function sortOf(s: string): Sort {
  if (isSort(s)) return s;
  return Object.hasOwn(OLD_SORTS, s) ? OLD_SORTS[s] ?? "severity" : "severity";
}
const LAYERS = { world_model: null };
const LAYER_NAMES = { world_model: "world model" }; // reference for agents, not work
const none = (keys: readonly string[]) => Object.fromEntries(keys.map((k) => [k, null]));

/** Every pack to do, in one repo or all of them: select some and hand them to an agent, or move one by hand. */
export function QueuePage() {
  const { state: f, set } = useUrlState(FILTERS);
  const repo = f.repo;
  // History and Pack loop open on the repo this list shows. Kept only when this tab's address changes, never in answer to
  // the kept value: two tabs on different repos would each put theirs back for ever, and freeze the browser.
  useEffect(() => { if (repo) updatePref("work-repo", () => repo); }, [repo]);
  const [keptShow, keepShow] = usePref("work-show-v2");
  const legacyShow = !f.show ? groupsOfStatus(f.status || f.cols) : "";
  const show = shownGroups(f.show || legacyShow, keptShow);
  const sort = sortOf(f.sort);
  const severity = f.severity.toUpperCase();
  const layer = f.layer === "specialist" ? "" : f.layer; // the work: the old links named it
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error, reload } = useApi("/audit/work/queue.json", {
    query: { repo, show: show.join(","), q: f.q, kind: f.kind, severity, cls: f.cls, layer, sort, limit: LIMIT, offset },
  });

  // While another filter's answer is on its way the rows shown stay, dimmed. Another repo's never do.
  const [last, setLast] = useState<Queue>();
  const shown = data ?? (!error && last?.repo === repo ? last : undefined);
  const repos = (data ?? last)?.repos ?? [];

  // Statuses saved from this page. The rows stay put until the panel closes or the list is read again, so stepping on
  // to the next pack still works after one leaves the filter.
  const [moved, setMoved] = useState<Record<string, string>>({});
  const [moves, setMoves] = useState(0); // moves made in the rows: the open panel reads its pack again after one
  const [busy, setBusy] = useState("");
  const [said, setSaid] = useState<{ ok: boolean; text: string } | null>(null);
  const refresh = async () => { await reload(); setMoved({}); };
  // A list read again shows the saved statuses itself. Not before: a filter that leaves the query as it was reads
  // nothing, so the rows keep their moves until an answer comes.
  if (data && data !== last) { setLast(data); setMoved({}); }

  // The ticks stay while filters and pages change, and belong to the repo (or every repo) they were made in: however
  // the address changes repo (the picker, Back, a link), another repo's ticks are never handed over under its name.
  // Each tick keeps its pack's repo, for the per-repo cap of a hand-off across repos.
  const [ticks, setTicks] = useState<{ repo: string; ids: ReadonlyMap<string, string> }>({ repo: "", ids: new Map() });
  // One that has been claimed or closed since it was ticked can't be handed over, nor its box unticked: it is dropped.
  const rowStatus = (r: Row) => moved[r.id] ?? r.status;
  // The headings sort the page in view; Order, above, sorts the whole list on the server.
  const columns = {
    severity: { key: "severity", label: "Severity", first: "desc", sort: (r) => severityLevel(r.severity) },
    title: { key: "title", label: "Pack" },
    kind: { key: "kind_label", label: "Kind" },
    location: { key: "location", label: "Location", value: (r) => (r.path ? place(r) : null) },
    score: { key: "score", label: "Score", num: true },
    status: { key: "status", label: "Status", value: rowStatus, sort: (r) => r.status }, // as read: a row doesn't jump when its status is changed here
    updated: { key: "updated", label: "Updated", value: (r) => r.status_updated_at || r.detected_at },
  } satisfies Record<string, Column<Row>>;
  const { shown: drawn, head } = useTable<Row>(Object.values(columns), shown?.rows ?? [], { filter: false });
  const gone = new Set(shown?.rows.filter((r) => !canHandOver(rowStatus(r), r.kind, !!r.blocked)).map((r) => r.id));
  const selected = new Map([...(ticks.repo === repo ? ticks.ids : [])].filter(([id]) => !gone.has(id)));
  // next_up's may be off this page; an id can't be read for its repo (`pack-<finding id>`, a slugged repo name)
  const repoOf = (id: string) => shown?.rows.find((r) => r.id === id)?.repo ?? shown?.next_up_repos[id] ?? (repo || id);
  const tick = (ids: string[], on: boolean) => {
    const next = new Map(selected);
    for (const id of ids) if (on) next.set(id, repoOf(id)); else next.delete(id);
    setTicks({ repo, ids: next });
  };
  const clearTicks = () => setTicks({ repo, ids: new Map() });
  const dropTick = (id: string) => setTicks((prev) => {
    if (!prev.ids.has(id)) return prev;
    const next = new Map(prev.ids);
    next.delete(id);
    return { ...prev, ids: next };
  });
  const perRepo = [...selected.values()].reduce((m, r) => m.set(r, (m.get(r) ?? 0) + 1), new Map<string, number>());

  const { state: hand, handOff, close: closeHand } = useHandoff();
  // These packs go first, whatever open PRs the repo has. Said of one repo, as the ticks are, however the address changes.
  const [namedIn, setNamedIn] = useState("");
  const named = !!repo && namedIn === repo;
  const panel = useListPanel("work", shown && drawn.map((r) => r.id), packUrl);
  const closePanel = () => { panel.close(); if (Object.keys(moved).length) void refresh(); };
  const filter = (patch: Partial<typeof FILTERS>) => {
    panel.close(); // not closePanel: the old list is not read again first, and a query left as it was keeps its moves
    setSaid(null);
    const preserveShow = patch.show === undefined && legacyShow ? { show: show.join(",") } : {};
    set({ ...preserveShow, ...patch, status: "", cols: "", offset: "" });
  };
  const pickRepo = (r: string) => {
    closeHand();
    setTicks({ repo: r, ids: new Map() }); // a repo picked starts afresh
    setNamedIn("");
    filter({ repo: r, kind: "", cls: "" });
  };
  const toggle = (group: string) => {
    const next = toggled(show, group).join(",");
    keepShow(next);
    filter({ show: next });
  };

  const move = async (p: Row, to: Status) => {
    if (busy) return;
    if (to === "resolved") { // an override needs a reason: the pack's own form asks for one
      panel.show(p.id);
      setSaid({ ok: false, text: "A pack resolves through validate_patch. To override, give a reason in the pack's status form." });
      return;
    }
    setBusy(p.id);
    setSaid(null);
    try {
      const out = await send("post", "/audit/packs/{pack_id}/status", { path: { pack_id: p.id } },
        { status: to, note: "set from the work list", force: false, take_reserved: false, take_past_cap: false, fixes_dev: false, override_reason: "" });
      setSaid({ ok: true, text: `Moved ${out.id} to ${words(out.status)}` });
      if (!canHandOver(out.status, p.kind)) dropTick(p.id);
      setMoves((n) => n + 1);
      await refresh();
    } catch (e) {
      setSaid({ ok: false, text: `Not moved: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setBusy("");
    }
  };

  const here = shown?.rows.filter((r) => canHandOver(rowStatus(r), r.kind, !!r.blocked)).map((r) => r.id) ?? [];
  const allHere = here.length > 0 && here.every((id) => selected.has(id));
  const max = shown?.handoff_max ?? 25;
  // One button hands over: the ticked packs, or with none ticked the next set (the most severe open packs nobody holds)
  const nextUp = shown?.next_up ?? [];
  const blocked = shown?.blocked ?? 0; // on another repo: open, but no hand-off takes them
  const giving = selected.size ? perRepo : nextUp.reduce((m, id) => { const r = repoOf(id); return m.set(r, (m.get(r) ?? 0) + 1); }, new Map<string, number>());
  const over = [...perRepo.values()].some((n) => n > max); // the server takes the most severe `max` of each repo
  const handed = [...giving.values()].reduce((a, n) => a + Math.min(n, max), 0);
  const where = repo ? <b>{repo}</b> : "every repo";
  const byRepo = !repo && repos.length > 1 ? repoWork(repos, { top: TOP_REPOS, href: (r) => packsUrl({ repo: r }) }) : null;

  return (
    <div className="work-page packs-list">
      <PageHead title="Work" sub={shown ? <>{plural(shown.total, "pack")} in {where} match, {SORTS[sort]} first</> : "Every pack to hand to a coding agent."} />
      {byRepo && (
        <Grid><FoldCard panel="by-repo" title="Open work by repo" info="Packs still to close in each repo: to do, in flight and unverified. Closed packs are left out. Pick a repo in the filters to see its packs alone.">
          <Chart spec={byRepo.chart} label={`${byRepo.label}. The same numbers are in the table behind “View data”.`} />
          <div className="chart-foot">
            <div>{repos.length > TOP_REPOS && `The ${TOP_REPOS} repos with the most open work; the rest are added up.`}</div>
            <ViewData id="repos" title="Open work by repo" columns={byRepo.columns} rows={byRepo.rows} keyOf={(r) => r.repo} note="Open packs, the repo with the most first" />
          </div>
        </FoldCard></Grid>
      )}
      <section className="card">
        <Pipeline counts={shown?.counts} show={show} toggle={toggle} />
        <div className="toolbar" role="group" aria-label="Filters">
          <RepoPick repos={repos} value={repo} onChange={pickRepo} every />
          <Search value={f.q} onChange={(q) => filter({ q })} />
          <span className="tipped"><Pick label="Kind" value={f.kind} onChange={(kind) => filter({ kind })} options={shown?.kinds ?? {}} /><InfoTip term="kind" /></span>
          <label>Severity{" "}
            <select value={severity} onChange={(e) => filter({ severity: e.target.value })}>
              {severity && !SEVERITY.some(([v]) => v === severity) && <option value={severity}>{words(severity.toLowerCase())}</option>}
              {SEVERITY.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
            </select>
          </label>
          <span className="tipped"><Pick label="Class" value={f.cls} onChange={(cls) => filter({ cls })} options={none(shown?.classes ?? [])} /><InfoTip term="finding_class" label="About class" /></span>
          <span className="tipped"><Pick label="Layer" value={layer} onChange={(v) => filter({ layer: v })} options={LAYERS} names={LAYER_NAMES} all="work" /><InfoTip term="world_model" label="About the world model layer" /></span>
          <Pick label="Order" value={sort} onChange={(v) => filter({ sort: v })} options={none(Object.keys(SORTS))} names={SORTS} all={null} />
        </div>

        {repo && <ClearFirst key={repo} repo={repo} named={named} onNamed={(on) => { closeHand(); setNamedIn(on ? repo : ""); }} />}
        {shown && (
          <div className="actions" role="group" aria-label="Hand over">
            <button type="button" className="primary" disabled={!handed || hand.busy}
              onClick={() => void handOff(selected.size ? [...selected.keys()] : nextUp, repo, named)}>
              {selected.size ? `Hand over ${int(handed)} selected` : `Hand over the next ${int(handed)}`}
            </button>
            <InfoTip term="work_handoff" label="About handing over" />
            {!!selected.size && <button type="button" className="secondary" onClick={clearTicks}>Clear</button>}
            <span className="muted" role="status">
              {over ? handoffLimit(selected.size, max, !repo) : selected.size ? `${plural(selected.size, "pack")} selected`
                : nextUp.length ? <>{int(shown.open - blocked)} ready{!!blocked && <>, {int(blocked)} blocked on another repo<InfoTip term="blocked_on_repo" label="About blocked packs" /></>}. The button copies the {int(handed)} most severe ready as one instruction. Tick packs to choose others, or let an agent <AppLink href="/ui/work/pack-loop">clear them one at a time</AppLink>.</>
                : <>No open pack is free to hand over{!!blocked && <>: {int(blocked)} blocked on another repo<InfoTip term="blocked_on_repo" label="About blocked packs" /></>}.</>}
            </span>
            {said && <span className={said.ok ? "status ok" : "err"} role="status">{said.text}</span>}
          </div>
        )}
        {hand.repo === repo && <HandoffBox state={hand} close={closeHand} />}

        {data && <StaleNote error={error} />}
        {!shown ? <Waiting error={error} /> : !shown.repos.length ? <Empty>No packs yet: the nightly audit writes them.</Empty> : !shown.rows.length ? (
          <Empty>Nothing matches.{show.length < GROUPS.length && " Some statuses are hidden: turn them on above."}</Empty>
        ) : (
          <div className="table-wrap" aria-busy={!data}>
            <table className="rows">
              <thead><tr>
                <th className="pick"><input type="checkbox" aria-label="Select every open pack on this page" checked={allHere} disabled={!here.length}
                  onChange={(e) => tick(here, e.target.checked)} /></th>
                <Th term="severity" sort={head(columns.severity)}>Severity</Th><Th term="pack" sort={head(columns.title)}>Pack</Th>
                <Th className="wide" term="kind" sort={head(columns.kind)}>Kind</Th><Th className="wide" sort={head(columns.location)}>Location</Th>
                <Th className="wide" num term="score" sort={head(columns.score)}>Score</Th>
                <Th info="Where the pack stands. Choosing another status here moves it; resolving asks for a reason in the pack's own form." sort={head(columns.status)}>Status</Th>
                <Th className="wide" info="When the pack's status last changed, or for one never touched, when it was found." sort={head(columns.updated)}>Updated</Th>
              </tr></thead>
              <tbody>
                {drawn.map((r) => {
                  const now = rowStatus(r);
                  const handable = canHandOver(now, r.kind, !!r.blocked);
                  const isBlocked = canHandOver(now, r.kind) && r.blocked;
                  return (
                    <tr key={r.id} {...rowProps(panel, r.id)}>
                      <td className="pick"><input type="checkbox" aria-label={`Select ${r.id}`} checked={selected.has(r.id)} disabled={!handable}
                        title={handable ? undefined : r.kind === "world_model" ? "World-model packs are reference context, not work to hand over" : isBlocked ? "Blocked on another repo: no hand-off takes it" : "Only open or unverified packs can be handed over"} onChange={(e) => tick([r.id], e.target.checked)} /></td>
                      <td>{r.severity ? <Severity value={r.severity} /> : <span className="muted">—</span>}</td>
                      <td className="title"><RowLink panel={panel} id={r.id}>{r.title}</RowLink>{isBlocked && <> <BlockedBadge id={r.id} blocked={isBlocked} /></>}
                        <div className="muted mono">
                          {!repo && <>{r.repo} · </>}{r.id}
                          {r.finding_class && <> · {r.class_parent ? <a href={packUrl(r.class_parent)}>{r.finding_class}</a> : r.finding_class}</>}
                          {r.class_exception && <> · guard can&apos;t express it<InfoTip term="class_exception" label="About guard can't express it" /></>}
                        </div></td>
                      <td className="wide">{r.kind_label}</td>
                      <td className="wide mono loc">{r.path ? place(r) : ""}</td>
                      <td className="wide num score">{r.score != null && <><Meter value={r.score} of={1} label={`Score ${r.score.toFixed(2)}`} /> {r.score.toFixed(2)}</>}</td>
                      <td className="nowrap status-col">
                        {(STATUSES as readonly string[]).includes(now) ? (
                          <select aria-label={`Move ${r.id}`} value={now} disabled={!!busy} onChange={(e) => void move(r, e.target.value as Status)}>
                            {STATUSES.map((s) => <option key={s} value={s}>{words(s)}</option>)}
                          </select>
                        ) : <PackStatus value={now} />}
                        {r.group === "duplicate" && <span className="muted"> duplicate</span>}
                        <PrLink url={r.draft_pr_url} />
                      </td>
                      <td className="wide muted nowrap" title={when(r.status_updated_at || r.detected_at)}>
                        {r.status_updated_at ? ago(r.status_updated_at) : r.detected_at ? `found ${ago(r.detected_at)}` : "—"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {shown && <Pager offset={offset} limit={LIMIT} total={shown.total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </section>
      <SidePanel panel={{ ...panel, close: closePanel }} label="Pack">
        {(id) => <PackDetail key={moves} id={id} compact gone={<PackPanel id={id} />} onSaved={(pid, s) => {
          setMoved((m) => ({ ...m, [pid]: s }));
          if (!canHandOver(s)) dropTick(pid);
        }} />}
      </SidePanel>
    </div>
  );
}

function Search({ value, onChange }: { value: string; onChange: (q: string) => void }) {
  const [text, setText] = useTyped(value, onChange);
  return <input type="search" maxLength={200} placeholder="Search title, id, file or repo…" aria-label="Search packs" value={text} onChange={(e) => setText(e.target.value)} />;
}
