"use client";
import "./packs.css";
import { useState } from "react";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { ExtLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { SearchBox } from "@/components/SearchBox";
import { Empty, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { ago, int, plural, words } from "@/lib/format";
import { useKept } from "@/lib/kept";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { PackDetail } from "./PackDetail";
import { ACTIVE, PackStatus, type Status, STATUSES } from "./parts";

type Row = Json<"/audit/packs/list.json">["packs"][number];
const LIMIT = 100;
// `status` empty is the work still to do. `cols` is what the board this page replaced called it, so its links still work.
const FILTERS = { repo: "", severity: "", layer: "", kind: "", cls: "", q: "", status: "", cols: "", sort: "priority", offset: "0" };
const SORTS = { priority: "most severe", found: "newest found", moved: "last moved" };
const isSort = (s: string): s is keyof typeof SORTS => s in SORTS;
const none = (keys: readonly string[]) => Object.fromEntries(keys.map((k) => [k, null]));

const LEVELS = { "CRITICAL,HIGH": null, CRITICAL: null, HIGH: null, MEDIUM: null, LOW: null, INFO: null };
const LEVEL_NAMES = { "CRITICAL,HIGH": "high and up", CRITICAL: "critical", HIGH: "high", MEDIUM: "medium", LOW: "low", INFO: "info" };

export function PacksPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const offset = Math.max(0, Number(f.offset) || 0);
  const tab = f.status || f.cols;
  const status = tab === "all" ? "" : tab || ACTIVE.join(",");
  const sort = isSort(f.sort) ? f.sort : "priority";
  const severity = f.severity.toUpperCase();
  const answer = useApi("/audit/packs/list.json", { query: {
    repo: f.repo, severity, layer: f.layer, kind: f.kind, cls: f.cls, q: f.q, status, sort, limit: LIMIT, offset,
  } });
  const { error, loading, reload } = answer;
  const data = useKept(answer);
  const panel = useListPanel("packs", answer.data?.packs.map((p) => p.id), packUrl);
  // Statuses saved from this page. The rows stay put until the panel closes or the list is read again, so stepping on
  // to the next pack still works after one leaves the filter.
  const [moved, setMoved] = useState<Record<string, string>>({});
  const [moves, setMoves] = useState(0); // moves made in the rows: the open panel reads its pack again after one
  const [busy, setBusy] = useState("");
  const [said, setSaid] = useState<{ ok: boolean; text: string } | null>(null);
  const refresh = async () => { await reload(); setMoved({}); };
  const close = () => { panel.close(); if (Object.keys(moved).length) void refresh(); };
  const filter = (patch: Partial<typeof FILTERS>) => { close(); setSaid(null); set({ ...patch, offset: "" }); };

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
        { status: to, note: "set from the packs list", force: false, override_reason: "" });
      setSaid({ ok: true, text: `Moved ${out.id} to ${words(out.status)}` });
      setMoves((n) => n + 1);
      await refresh();
    } catch (e) {
      setSaid({ ok: false, text: `Not moved: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setBusy("");
    }
  };

  const count = (s: string) => data?.statuses[s] ?? 0;
  const known = data ? Object.keys(data.statuses) : [...STATUSES];
  const tabs = [
    { key: "", label: "to do", n: ACTIVE.reduce((a, s) => a + count(s), 0) },
    ...known.map((s) => ({ key: s, label: words(s), n: count(s) })),
    { key: "all", label: "all", n: known.reduce((a, s) => a + count(s), 0) },
  ];
  const several = tab && !tabs.some((t) => t.key === tab);

  return (
    <div className="packs-list">
      <PageHead title="Packs" sub="Each is one fix to hand to a coding agent. The world-model layer is reference material, not work." />
      <div className="filters pack-tabs" role="group" aria-label="Status">
        {tabs.map((t) => (
          <button key={t.key} type="button" aria-pressed={tab === t.key} onClick={() => filter({ status: t.key, cols: "" })}>
            {t.label}<span>{data ? int(t.n) : ""}</span>
          </button>
        ))}
        {several && <button type="button" aria-pressed="true">{words(tab).replace(/,/g, " + ")}</button>}
      </div>
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <SearchBox label="Search title, id or file" value={f.q} onChange={(q) => filter({ q })} />
          <Pick label="Repo" value={f.repo} onChange={(repo) => filter({ repo })} options={none(data?.facets.repos ?? [])} />
          <Pick label="Severity" value={severity} onChange={(v) => filter({ severity: v })} options={LEVELS} names={LEVEL_NAMES} />
          <Pick label="Kind" value={f.kind} onChange={(kind) => filter({ kind })} options={none(data?.facets.kinds ?? [])} />
          <Pick label="Class" value={f.cls} onChange={(cls) => filter({ cls })} options={none(data?.facets.classes ?? [])} />
          <Pick label="Layer" value={f.layer} onChange={(layer) => filter({ layer })} options={none(data?.facets.layers ?? [])} />
          <Pick label="Order" value={sort} onChange={(v) => filter({ sort: v })} options={none(Object.keys(SORTS))} names={SORTS} all={null} />
        </div>
        <p className="hint"><span role="status">{data && `${plural(data.total, "pack")} match`}</span>{" "}
          <span role="status" className={said ? (said.ok ? "status ok" : "err") : ""}>{said && `· ${said.text}`}</span></p>
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.packs.length ? <Empty>No packs match these filters.</Empty> : (
          <div className="table-wrap" aria-busy={loading}>
            <table className="rows">
              <thead><tr><th>Severity</th><th>Pack</th><th className="wide">Kind</th><th className="wide num">Score</th><th className="wide">When</th><th>Status</th></tr></thead>
              <tbody>
                {data.packs.map((p) => {
                  const now = moved[p.id] ?? p.status;
                  return (
                    <tr key={p.id} {...rowProps(panel, p.id)}>
                      <td><Severity value={p.severity} /></td>
                      <td>
                        <RowLink panel={panel} id={p.id}>{p.title || p.id}</RowLink>
                        <div className="muted">
                          {p.repo}{p.path && ` · ${p.path}`}
                          {p.finding_class && <> · class {p.class_parent ? <a href={packUrl(p.class_parent)}>{words(p.finding_class)}</a> : words(p.finding_class)}{p.class_exception && " · guard can't express it"}</>}
                          {p.draft_pr_url && <> · <ExtLink href={p.draft_pr_url}>draft PR</ExtLink></>}
                        </div>
                      </td>
                      <td className="wide">{words(p.kind)}</td>
                      <td className="wide num">{p.score.toFixed(2)}</td>
                      <td className="wide" title={p.status_updated_at || p.detected_at}>{p.status_updated_at ? `moved ${ago(p.status_updated_at)}` : `found ${ago(p.detected_at)}`}</td>
                      <td className="status-col">
                        {(STATUSES as readonly string[]).includes(now) ? (
                          <select aria-label={`Move ${p.title || p.id}`} value={now} disabled={!!busy} onChange={(e) => void move(p, e.target.value as Status)}>
                            {STATUSES.map((s) => <option key={s} value={s}>{words(s)}</option>)}
                          </select>
                        ) : <PackStatus value={now} />}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {data && <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </section>
      <SidePanel panel={{ ...panel, close }} label="Pack">
        {(id) => <PackDetail key={moves} id={id} compact onSaved={(pid, s) => setMoved((m) => ({ ...m, [pid]: s }))} />}
      </SidePanel>
    </div>
  );
}
