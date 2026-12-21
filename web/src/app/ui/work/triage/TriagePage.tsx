"use client";
// The tasks worth a daytime session (GET /audit/work/triage, MCP triage_list), each picked up through the hand-off.
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { Pager } from "@/components/Pager";
import { Empty, PageHead, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, plural } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import "../work.css";

type Triage = Json<"/audit/work/triage">;
type Task = Triage["tasks"][number];
type Kind = Task["kind"];

const LIMIT = 50;
const KINDS: readonly (readonly [Kind, string, string])[] = [
  ["urgent", "Urgent", "one critical or high pack"],
  ["file", "One file, many packs", "several packs that one PR could clear"],
  ["person", "Needs a person", "the nightly loop may not change these, so they wait for you"],
];
const NAME = Object.fromEntries(KINDS.map(([k, label]) => [k, label])) as Record<Kind, string>;
// what agents reported on a pack that keeps the nightly loop off it (pack_feedback.CATEGORY_HINTS)
const REPORTED: Record<string, string> = {
  false_positive: "the finding is wrong", too_big: "too big for one pull request", blocked_by_env: "can't be tested here",
};
export const isKind = (k: string): k is Kind => KINDS.some(([key]) => key === k);

export function TriagePage() {
  const { state: f, set } = useUrlState({ repo: "", kind: "", offset: "0" });
  const kind = isKind(f.kind) ? f.kind : "";
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/work/triage", { query: { repo: f.repo, kind, limit: LIMIT, offset } });
  const { state: hand, handOff, close } = useHandoff();
  const go = (patch: { repo?: string; kind?: string; offset?: string }) => { close(); set({ offset: "", ...patch }); };
  const repos = data?.repos ?? [];

  return (
    <div className="work-page">
      <PageHead title="Triage" sub="The tasks most worth a daytime session, so the nightly loop has less to do." />
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <label>Repo{" "}
            <select value={f.repo} onChange={(e) => go({ repo: e.target.value })}>
              <option value="">all repos</option>
              {f.repo && !repos.some((r) => r.repo === f.repo) && <option value={f.repo}>{f.repo}</option>}
              {repos.map((r) => <option key={r.repo} value={r.repo}>{r.repo} ({plural(r.urgent + r.file + r.person, "task")})</option>)}
            </select>
          </label>
        </div>
        <div className="filters show" role="group" aria-label="Kinds of task">
          <span className="muted">Show</span>
          {KINDS.map(([k, label, note]) => (
            <button key={k} type="button" title={note} aria-pressed={kind === k} onClick={() => go({ kind: kind === k ? "" : k })}>
              {label}{data && <span className="n"> {int(data.counts[k] ?? 0)}</span>}
            </button>
          ))}
        </div>
        <HandoffBox state={hand} close={close} />
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.tasks.length ? (
          <Empty>Nothing to triage here. <a href={`/ui/work${f.repo ? `?repo=${encodeURIComponent(f.repo)}` : ""}`}>The pack list</a> has any smaller packs.</Empty>
        ) : (
          <div className="table-wrap"><table className="rows">
            <thead><tr><th>Severity</th><th>Task</th><th className="wide">Kind</th><th className="num">Packs</th><th aria-label="Pick up" /></tr></thead>
            <tbody>
              {data.tasks.map((t) => (
                <tr key={`${t.kind}:${t.ids[0]}`}>
                  <td>{t.severity ? <Severity value={t.severity} /> : "—"}</td>
                  <td className="title"><TaskName task={t} />
                    <div className="muted mono">{t.repo}{t.path && t.packs === 1 && <> · {t.path}</>}</div>
                    {t.why && <div className="muted">{t.why}</div>}
                    {Object.entries(t.reported).map(([c, n]) => (
                      <div key={c} className="muted">An agent reported: {REPORTED[c] ?? c}{t.packs > 1 && ` (${plural(n, "pack")})`}</div>
                    ))}</td>
                  <td className="wide">{NAME[t.kind]}</td>
                  <td className="num" title={Object.entries(t.by_severity).map(([s, n]) => `${n} ${s.toLowerCase()}`).join(", ")}>{int(t.packs)}</td>
                  <td className="nowrap"><button type="button" className="secondary" disabled={hand.busy}
                    aria-label={`Hand over ${t.packs === 1 ? t.ids[0] : t.path}`}
                    onClick={() => { void handOff(t.ids, t.repo); window.scrollTo(0, 0); }}>
                    {t.packs > t.ids.length ? `Hand over the first ${int(t.ids.length)}` : "Hand over"}</button></td>
                </tr>
              ))}
            </tbody>
          </table></div>
        )}
        {data && <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </section>
    </div>
  );
}

/** One pack by its title; several by the file they share, linking to them in the pack list. */
function TaskName({ task: t }: { task: Task }) {
  if (t.packs === 1) return <a href={packUrl(t.ids[0] ?? "")}>{t.title}</a>;
  return <a className="mono" href={`/ui/work?repo=${encodeURIComponent(t.repo)}&q=${encodeURIComponent(t.path)}`}>{t.path}</a>;
}
