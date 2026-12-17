"use client";
import { ExtLink } from "@/components/AppLink";
import { CopyLine } from "@/components/Handoff";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Card, Empty, Grid, Kpi, PageHead, Severity, StaleNote, Waiting } from "@/components/ui";
import { apiUrl, type Json, useApi } from "@/lib/api";
import { ago, int, money, plural, when, words } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { PackPanel, PackStatus, PrLink } from "../packs";
import { RepoPick, useRepo } from "../repo";
import { useTyped } from "../typed";
import { ProviderErrors } from "./ProviderErrors";
import "../work.css";

type Loop = Json<"/audit/pack-loop.json">;
type Run = NonNullable<Loop["last"]>;

export function PackLoopPage() {
  const { data, error } = useApi("/audit/pack-loop.json", undefined, { poll: 60_000 });
  const last = data?.last;
  const ids = last ? [...new Set([...last.outcomes, ...last.preflight].map((o) => o.id).filter((id) => id !== null))] : undefined;
  const panel = useListPanel("pack-loop", ids, packUrl);
  return (
    <div className="work-page">
      <PageHead title="Pack loop" sub={<>The unattended loop that works packs most severe first, one paid session each · <a href="/ui/timers">when it runs</a> · <a href="/audit/pack-loop.json">JSON</a></>} />
      {data && <StaleNote error={error} />}
      {!data ? <section className="card"><Waiting error={error} /></section> : !last ? <section className="card"><Empty>No run report yet.</Empty></section> : <LastRun run={last} panel={panel} />}
      <Grid>
        <ClearPacks />
        {data && <Nights days={data.days} />}
        <ProviderErrors />
      </Grid>
      <Grid>
        <Unblock />
      </Grid>
      <SidePanel panel={panel} label="Pack">{(id) => <PackPanel id={id} />}</SidePanel>
    </div>
  );
}

function LastRun({ run, panel }: { run: Run; panel: ReturnType<typeof useListPanel> }) {
  const resolved = run.outcomes.filter((o) => o.status_after === "resolved").length;
  const prs = run.outcomes.filter((o) => o.pr_url).length;
  const name = (id: string | null, text: string) => (id ? <RowLink panel={panel} id={id}>{text}</RowLink> : text);
  return (
    <>
      <Grid label="Last run">
        <Kpi label="Last run" value={ago(run.started_at)} note={`stopped: ${run.stopped || "not recorded"}`} />
        <Kpi label="Packs worked" value={int(run.outcomes.length)} note={`of ${int(run.eligible)} it could take`} />
        <Kpi label="Resolved" value={int(resolved)} note={`${plural(prs, "PR")} opened`} />
        <Kpi label="Spent" value={money(run.spent)} note={run.ci.length ? `${plural(run.ci.length, "CI fix session")} included` : "no CI fix sessions"} />
      </Grid>
      <Grid>
        <Card title="What the last run did" hint={`Started ${when(run.started_at)}.`}>
          {!run.outcomes.length ? <Empty>No session ran.</Empty> : (
            <div className="table-wrap"><table className="rows">
              <thead><tr><th>Pack</th><th>Severity</th><th>After</th><th className="num">Cost</th><th className="num">Min</th><th>Result</th></tr></thead>
              <tbody>
                {run.outcomes.map((o, i) => (
                  <tr key={`${o.id}:${i}`} {...(o.id ? rowProps(panel, o.id) : {})}>
                    <td className="title">{name(o.id, o.title || o.id || "—")}<div className="muted mono">{[o.repo, o.model].filter(Boolean).join(" · ")}</div></td>
                    <td>{o.severity ? <Severity value={o.severity} /> : "—"}</td>
                    <td className="nowrap"><PackStatus value={o.status_after} /><PrLink url={o.pr_url} /></td>
                    <td className="num">{money(o.cost_usd)}</td><td className="num">{o.minutes}</td>
                    <td className="muted why">{o.result}{!!o.breaches.length && <div className="status warn">{o.breaches.join("; ")}</div>}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
          {!!run.preflight.length && (
            <details className="tbl"><summary>{plural(run.preflight.length, "pack")} skipped before a session, at no cost</summary>
              <div className="table-wrap"><table><thead><tr><th>Pack</th><th>Why</th></tr></thead><tbody>
                {run.preflight.map((s, i) => <tr key={`${s.id}:${i}`}><td className="mono">{name(s.id, s.id ?? "—")}</td><td className="muted why">{s.why}</td></tr>)}
              </tbody></table></div>
            </details>
          )}
          {!!run.ci.length && (
            <details className="tbl"><summary>{plural(run.ci.length, "CI fix session")}</summary>
              <div className="table-wrap"><table><thead><tr><th>PR</th><th>CI was</th><th>Did</th><th className="num">Cost</th></tr></thead><tbody>
                {run.ci.map((c, i) => <tr key={`${c.url}:${i}`}><td className="mono"><ExtLink href={c.url}>{c.url ?? "—"}</ExtLink></td><td>{words(c.state)}</td><td>{words(c.action)}</td><td className="num">{money(c.cost_usd)}</td></tr>)}
              </tbody></table></div>
            </details>
          )}
        </Card>
      </Grid>
    </>
  );
}

const CLEAR = { severity: "all", count: "", named: "1" };

/** The hand-off for a person's own agent: both lines come from GET /audit/work/clear-packs. */
function ClearPacks() {
  const [repo, choose] = useRepo();
  const { state: f, set } = useUrlState(CLEAR);
  const [count, setCount] = useTyped(f.count, (text) => set({ count: text }));
  const named = f.named === "1" && !!repo;
  const repos = useApi("/audit/work/history.json");
  const query = { severity: f.severity, count: f.count.trim(), repo: named ? repo : "" };
  const { data, error } = useApi("/audit/work/clear-packs", { query });
  return (
    <Card span={7} title="Clear packs from your own agent"
      hint="An interactive agent (Claude Code, Cursor) works the repo's packs one at a time, in the loop's order, until the count or nothing is left. Each pack it clears is one the paid loop doesn't work.">
      <div className="toolbar" role="group" aria-label="Clear packs">
        <RepoPick repos={repos.data?.repos ?? []} value={repo} onChange={choose} />
        <label>Severity{" "}
          <select value={f.severity} onChange={(e) => set({ severity: e.target.value })}>
            <option value="all">all</option><option value="critical">critical</option><option value="high">high (critical and high)</option>
            <option value="medium">medium</option><option value="low">low (low and info)</option>
          </select>
        </label>
        <label>Count <input type="text" inputMode="numeric" placeholder="all" size={5} maxLength={10} aria-label="Packs to take, or all" value={count} onChange={(e) => setCount(e.target.value)} /></label>
        <label><input type="checkbox" checked={named} disabled={!repo} onChange={(e) => set({ named: e.target.checked ? "1" : "0" })} /> name the repo (else the agent takes its checkout&apos;s)</label>
      </div>
      {repos.error && <p className="err" role="alert">Could not load the repos: {repos.error}</p>}
      {error && <p className="err usage" role="alert">{error}</p>}
      {!data ? !error && <Waiting /> : (
        <>
          <p className="label-line">In any agent, paste this line:</p>
          <CopyLine text={data.instruction} label="Agent instruction" />
          <p className="label-line">In Claude Code with the <a href="/ui/mcp">ai-audit MCP server</a> connected, type this in the repo&apos;s checkout:</p>
          <CopyLine text={data.slash} label="Slash command" rows={1} />
          <details className="tbl"><summary>What the agent will read</summary>
            <p className="hint">Served by <a href={apiUrl("/audit/work/clear-packs", { query: { ...query, format: "text" } })}>GET /audit/work/clear-packs</a>.</p>
            <div className="handoff"><textarea readOnly rows={14} value={data.prompt} aria-label="Full clear-packs instructions" /></div>
          </details>
        </>
      )}
    </Card>
  );
}

/** Blocked agent PRs and the hand-off that unblocks them: both come from GET /audit/work/unblock. */
function Unblock() {
  const { data, error } = useApi("/audit/work/unblock", undefined, { poll: 60_000 });
  return (
    <Card span={12} title="Unblock agent PRs"
      hint="Agent PRs that are red, conflict with dev, or wait only on the pre-merge review. Like works on like: only the agent that opened a PR fixes or reviews it, so an agent's list holds its own PRs alone.">
      {error && <p className="err" role="alert">{error}</p>}
      {!data ? !error && <Waiting /> : (
        <>
          <p className="label-line">In the agent that opened them, paste this line:</p>
          <CopyLine text={data.instruction} label="Unblock instruction" />
          {!data.items.length ? <Empty>No agent PR is blocked.</Empty> : (
            <div className="table-wrap"><table>
              <thead><tr><th>PR</th><th>Waits on</th><th>Opened by</th><th>Lease</th></tr></thead>
              <tbody>
                {data.items.map((i) => (
                  <tr key={i.url}>
                    <td className="mono"><ExtLink href={i.url}>{`${i.repo}#${i.number}`}</ExtLink></td>
                    <td>{words(i.state)}</td>
                    <td className="mono">{i.author}</td>
                    <td className="muted">{i.lease ? `${i.lease.agent} until ${when(i.lease.until)}` : "free"}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
          <details className="tbl"><summary>What the agent will read</summary>
            <p className="hint">Served by <a href={apiUrl("/audit/work/unblock", { query: { format: "text" } })}>GET /audit/work/unblock</a>.</p>
            <div className="handoff"><textarea readOnly rows={14} value={data.prompt} aria-label="Full unblock instructions" /></div>
          </details>
        </>
      )}
    </Card>
  );
}

function Nights({ days }: { days: Loop["days"] }) {
  return (
    <Card span={5} title="Recent nights" hint="The last 14 days. A night that never ran is missing, not zero.">
      {!days.length ? <Empty>No sessions in the last 14 days.</Empty> : (
        <div className="table-wrap"><table>
          <thead><tr><th>Night</th><th className="num">Sessions</th><th className="num">Resolved</th><th className="num">PRs</th><th className="num">Spent</th></tr></thead>
          <tbody>
            {days.map((d) => (
              <tr key={d.date}>
                <td className="nowrap">{d.date}
                  {Object.keys(d.by_model).length > 1 && <div className="muted models">{Object.entries(d.by_model).map(([m, t]) => `${m.split("/").at(-1)} ${t.resolved}/${t.sessions}`).join(" · ")}</div>}
                </td>
                <td className="num">{int(d.sessions)}</td><td className="num">{int(d.resolved)}</td><td className="num">{int(d.prs)}</td><td className="num">{money(d.spent)}</td>
              </tr>
            ))}
          </tbody>
        </table></div>
      )}
    </Card>
  );
}
