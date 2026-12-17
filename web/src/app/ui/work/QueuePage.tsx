"use client";
import "../packs/packs.css";
import { useEffect, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Empty, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { ago, int, plural, when, words } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { usePref } from "@/lib/prefs";
import { PackDetail } from "../packs/PackDetail";
import { type Status, STATUSES } from "../packs/parts";
import { canHandOver, handoffLimit, PackPanel, PackStatus, place, PrLink } from "./packs";
import { RepoPick } from "./repo";
import { GROUPS, groupsOfStatus, shownGroups, toggled } from "./show";
import { useTyped } from "./typed";
import "./work.css";

type Queue = Json<"/audit/work/queue.json">;
type Row = Queue["rows"][number];
// `status` and `cols` are the packs list's names for `show`, and `priority` and `moved` its sorts: its links still work.
const FILTERS = { repo: "", show: "", q: "", kind: "", severity: "", cls: "", layer: "", sort: "", status: "", cols: "", offset: "0" };
const LIMIT = 100;
const SEVERITY = [["", "all"], ["CRITICAL,HIGH", "high+"], ["CRITICAL", "critical"], ["HIGH", "high"], ["MEDIUM", "medium"], ["LOW", "low"], ["INFO", "info"]] as const;
const SORTS = { severity: "most severe", updated: "last moved", found: "newest found" };
type Sort = keyof typeof SORTS;
const OLD_SORTS: Record<string, Sort> = { priority: "severity", moved: "updated" };
const isSort = (s: string): s is Sort => s in SORTS;
const LAYERS = { world_model: null };
const LAYER_NAMES = { world_model: "world model" }; // reference for agents, not work
const none = (keys: readonly string[]) => Object.fromEntries(keys.map((k) => [k, null]));

/** Every pack to do, in one repo or all of them: select some and hand them to an agent, or move one by hand. */
export function QueuePage() {
  const { state: f, set } = useUrlState(FILTERS);
  const repo = f.repo;
  const [kept, keepRepo] = usePref("work-repo"); // History and Pack loop open on the repo this list shows
  useEffect(() => { if (repo && repo !== kept) keepRepo(repo); }, [repo, kept, keepRepo]);
  const [keptShow, keepShow] = usePref("work-show-v2");
  const legacyShow = !f.show ? groupsOfStatus(f.status || f.cols) : "";
  const show = shownGroups(f.show || legacyShow, keptShow);
  const sort: Sort = isSort(f.sort) ? f.sort : OLD_SORTS[f.sort] ?? "severity";
  const severity = f.severity.toUpperCase();
  const layer = f.layer === "specialist" ? "" : f.layer; // the work: the old links named it
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error, reload } = useApi("/audit/work/queue.json", {
    query: { repo, show: show.join(","), q: f.q, kind: f.kind, severity, cls: f.cls, layer, sort, limit: LIMIT, offset },
  });

  // While another filter's answer is on its way the rows shown stay, dimmed. Another repo's never do.
  const [last, setLast] = useState<Queue>();
  if (data && data !== last) setLast(data);
  const shown = data ?? (!error && last?.repo === repo ? last : undefined);
  const repos = (data ?? last)?.repos ?? [];

  // Statuses saved from this page. The rows stay put until the panel closes or the list is read again, so stepping on
  // to the next pack still works after one leaves the filter. They belong to the list they were saved over: a list read
  // since (another filter's, or this one again) says for itself, and one not read again (a filter click that changes
  // nothing) keeps them.
  const [savedOver, setSavedOver] = useState<{ list?: Queue; ids: Record<string, string> }>({ ids: {} });
  const moved = savedOver.list === shown ? savedOver.ids : {};
  const setMoved = (f: (m: Record<string, string>) => Record<string, string>) =>
    setSavedOver((was) => ({ list: shown, ids: f(was.list === shown ? was.ids : {}) }));
  const [moves, setMoves] = useState(0); // moves made in the rows: the open panel reads its pack again after one
  const [busy, setBusy] = useState("");
  const [said, setSaid] = useState<{ ok: boolean; text: string } | null>(null);
  const refresh = reload; // the list read again says for itself, so what was saved over the old one goes

  // The ticks stay while filters and pages change, and belong to the repo (or every repo) they were made in: however
  // the address changes repo (the picker, Back, a link), another repo's ticks are never handed over under its name.
  // Each tick keeps its pack's repo, for the per-repo cap of a hand-off across repos.
  const [ticks, setTicks] = useState<{ repo: string; ids: ReadonlyMap<string, string> }>({ repo: "", ids: new Map() });
  // One that has been claimed or closed since it was ticked can't be handed over, nor its box unticked: it is dropped.
  const rowStatus = (r: Row) => moved[r.id] ?? r.status;
  const gone = new Set(shown?.rows.filter((r) => !canHandOver(rowStatus(r), r.kind)).map((r) => r.id));
  const selected = new Map([...(ticks.repo === repo ? ticks.ids : [])].filter(([id]) => !gone.has(id)));
  const repoOf = (id: string) => shown?.rows.find((r) => r.id === id)?.repo ?? shown?.next_up_repos[id] ?? repo;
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
  const panel = useListPanel("work", shown?.rows.map((r) => r.id), packUrl);
  const closePanel = () => { panel.close(); if (Object.keys(moved).length) void refresh(); };
  // before the address changes: the new list is read anyway, so the old one isn't read again first
  const leave = () => panel.close();
  const filter = (patch: Partial<typeof FILTERS>) => {
    leave();
    setSaid(null);
    const preserveShow = patch.show === undefined && legacyShow ? { show: show.join(",") } : {};
    set({ ...preserveShow, ...patch, status: "", cols: "", offset: "" });
  };
  const pickRepo = (r: string) => {
    closeHand();
    setTicks({ repo: r, ids: new Map() }); // a repo picked starts afresh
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
        { status: to, note: "set from the work list", force: false, override_reason: "" });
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

  const here = shown?.rows.filter((r) => canHandOver(rowStatus(r), r.kind)).map((r) => r.id) ?? [];
  const allHere = here.length > 0 && here.every((id) => selected.has(id));
  const max = shown?.handoff_max ?? 25;
  const over = [...perRepo.values()].some((n) => n > max); // the server takes the most severe `max` of each repo
  const handed = [...perRepo.values()].reduce((a, n) => a + Math.min(n, max), 0);
  const where = repo ? <b>{repo}</b> : "every repo";

  return (
    <div className="work-page packs-list">
      <PageHead title="Work" sub={shown ? <>{plural(shown.total, "pack")} in {where} match, {SORTS[sort]} first</> : "Every pack to hand to a coding agent."} />
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <RepoPick repos={repos} value={repo} onChange={pickRepo} every />
          <Search value={f.q} onChange={(q) => filter({ q })} />
          <Pick label="Kind" value={f.kind} onChange={(kind) => filter({ kind })} options={shown?.kinds ?? {}} />
          <label>Severity{" "}
            <select value={severity} onChange={(e) => filter({ severity: e.target.value })}>
              {severity && !SEVERITY.some(([v]) => v === severity) && <option value={severity}>{words(severity.toLowerCase())}</option>}
              {SEVERITY.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
            </select>
          </label>
          <Pick label="Class" value={f.cls} onChange={(cls) => filter({ cls })} options={none(shown?.classes ?? [])} />
          <Pick label="Layer" value={layer} onChange={(v) => filter({ layer: v })} options={LAYERS} names={LAYER_NAMES} all="work" />
          <Pick label="Order" value={sort} onChange={(v) => filter({ sort: v })} options={none(Object.keys(SORTS))} names={SORTS} all={null} />
        </div>
        <div className="filters show" role="group" aria-label="Statuses to show">
          <span className="muted">Show</span>
          {GROUPS.map(([g, label, note]) => (
            <button key={g} type="button" title={note} aria-pressed={show.includes(g)} onClick={() => toggle(g)}>
              {label}{shown && <span className="n"> {int(shown.counts[g] ?? 0)}</span>}
            </button>
          ))}
        </div>

        {shown && (
          <div className="actions" role="group" aria-label="Hand over">
            <button type="button" className="primary" disabled={!selected.size || hand.busy} onClick={() => void handOff([...selected.keys()], repo)}>
              Copy agent instruction{selected.size ? ` (${int(handed)})` : ""}
            </button>
            <button type="button" className="secondary" disabled={!data || !shown.next_up.length} onClick={() => tick(shown.next_up, true)}>
              {shown.open > shown.next_up.length ? `Select the ${int(shown.next_up.length)} most severe of ${int(shown.open)} open` : `Select all ${int(shown.open)} open`}
            </button>
            <button type="button" className="secondary" disabled={!selected.size} onClick={clearTicks}>Clear</button>
            <span className="muted" role="status">
              {over ? handoffLimit(selected.size, max, !repo) : selected.size ? `${plural(selected.size, "pack")} selected`
                : <>Select open or unverified packs to hand to an agent, or let one <AppLink href="/ui/work/pack-loop">clear them one at a time</AppLink>.</>}
            </span>
            {said && <span className={said.ok ? "status ok" : "err"} role="status">{said.text}</span>}
          </div>
        )}
        {(!hand.got || hand.got.repo === repo) && <HandoffBox state={hand} close={closeHand} />}

        {data && <StaleNote error={error} />}
        {!shown ? <Waiting error={error} /> : !shown.repos.length ? <Empty>No packs yet: the nightly audit writes them.</Empty> : !shown.rows.length ? (
          <Empty>Nothing matches.{show.length < GROUPS.length && " Some statuses are hidden: turn them on above."}</Empty>
        ) : (
          <div className="table-wrap" aria-busy={!data}>
            <table className="rows">
              <thead><tr>
                <th className="pick"><input type="checkbox" aria-label="Select every open pack on this page" checked={allHere} disabled={!here.length}
                  onChange={(e) => tick(here, e.target.checked)} /></th>
                <th>Severity</th><th>Pack</th><th className="wide">Kind</th><th className="wide">Location</th>
                <th className="wide num">Score</th><th>Status</th><th className="wide">Updated</th>
              </tr></thead>
              <tbody>
                {shown.rows.map((r) => {
                  const now = rowStatus(r);
                  const handable = canHandOver(now, r.kind);
                  return (
                    <tr key={r.id} {...rowProps(panel, r.id)}>
                      <td className="pick"><input type="checkbox" aria-label={`Select ${r.id}`} checked={selected.has(r.id)} disabled={!handable}
                        title={handable ? undefined : r.kind === "world_model" ? "World-model packs are reference context, not work to hand over" : "Only open or unverified packs can be handed over"} onChange={(e) => tick([r.id], e.target.checked)} /></td>
                      <td>{r.severity ? <Severity value={r.severity} /> : <span className="muted">—</span>}</td>
                      <td className="title"><RowLink panel={panel} id={r.id}>{r.title}</RowLink>
                        <div className="muted mono">
                          {!repo && <>{r.repo} · </>}{r.id}
                          {r.finding_class && <> · {r.class_parent ? <a href={packUrl(r.class_parent)}>{r.finding_class}</a> : r.finding_class}</>}
                          {r.class_exception && " · guard can't express it"}
                        </div></td>
                      <td className="wide">{r.kind_label}</td>
                      <td className="wide mono loc">{r.path ? place(r) : ""}</td>
                      <td className="wide num">{r.score == null ? "" : r.score.toFixed(2)}</td>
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
        {shown && <Pager offset={offset} limit={LIMIT} total={shown.total} go={(o) => { leave(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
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
