"use client";
import "./night.css";
import { Fragment, type MouseEvent } from "react";
import { AppLink, ExtLink } from "@/components/AppLink";
import { Card, Empty, Grid, Kpi, PageHead, Severity, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, int, money, plural } from "@/lib/format";
import { findingsUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { olderThan } from "./age";
import { byTrouble, countParts, type Night, type Session, statusLabel, statusTone, topFindings } from "./night";
import { ClassCoverage } from "./ClassCoverage";
import { ProviderErrors } from "./ProviderErrors";

const when = (iso: string | null) =>
  iso ? new Date(iso).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "—";
const cut = (s: string, n: number) => (s.length > n ? `${s.slice(0, n)}…` : s);

function Counts({ of }: { of: Record<string, number> }) {
  const parts = countParts(of);
  return !parts.length ? "none" : parts.map((p, i) => <Fragment key={p.status}>{i > 0 && " · "}<span className={`status ${statusTone(p.status)}`}>{p.text}</span></Fragment>);
}

function Headline({ s }: { s: Session }) {
  const ok = s.mission_counts.COMPLETED ?? 0;
  return (
    <Grid label="Headline numbers">
      <Kpi label="Missions completed" value={<>{int(ok)}<span className="muted"> / {int(s.missions_total)}</span></>} note={<Counts of={s.mission_counts} />} />
      <Kpi label="Findings" value={int(s.confirmed ?? s.findings_reported)} note={
        <>{s.confirmed != null ? `confirmed · ${int(s.dismissed)} dismissed · ${int(s.manual_review)} for manual review` : "reported by missions"}
          {!!s.scanner_errors.length && <> · <span className="status warn">{plural(s.scanner_errors.length, "scanner error")}: static scan incomplete</span></>}
          {!!s.scanner_repeated.length && <> · <span className="status warn">{s.scanner_repeated.join(", ")} failed two nights running</span></>}</>} />
      <Kpi label="Draft PRs" value={int(s.draft_prs.length)} note={
        <>{s.decisions_needed ? <span className="status warn">{plural(s.decisions_needed, "decision")} needed</span> : "no decisions needed"}
          {!!s.autonomy_held.length && ` · ${int(s.autonomy_held.length)} held at rank report`}
          {!!s.unverified_held.length && ` · ${int(s.unverified_held.length)} unverified (pack only)`}</>} />
      <Kpi label="Spend" value={s.spend ? money(s.spend.usd) : "—"}
        note={s.spend ? `${int(s.spend.calls)} conductor calls · ${int(s.spend.input_tokens)} in / ${int(s.spend.output_tokens)} out` : "ledger unavailable"} />
    </Grid>
  );
}

function ProblemItem({ p }: { p: Session["problems"][number] }) {
  if (p.kind === "mission") {
    const ids = p.missions ?? [];
    return <li className="failed">{p.text}<div className="ids">{plural(ids.length, "mission")}: {ids.join(", ")}</div></li>;
  }
  const again = p.repeated?.length ? ` · ${p.repeated.join(", ")} failed two nights running` : "";
  const what = p.kind === "decision" ? `Decision${p.repo ? ` · ${p.repo}` : ""}` : p.kind === "scanner" ? `Static scan incomplete${again}` : `Pack loop skipped ${p.repo ?? ""}`;
  return <li className={p.kind === "decision" ? "decision" : undefined}><b>{what}:</b> {p.text}{p.id && <div className="ids">{p.id}</div>}</li>;
}

function Top({ s }: { s: Session }) {
  const top = topFindings(s);
  if (!top.length) return <Empty>No findings this night.</Empty>;
  return (
    <div className="table-wrap"><table><tbody>
      {top.map((f, i) => (
        <tr key={i}><td><Severity value={f.severity} /></td>
          <td><ExtLink href={f.pr_url}>{f.title}</ExtLink>{f.repo && <div className="muted"><AppLink href={findingsUrl({ repo: f.repo })}>{f.repo}</AppLink></div>}</td></tr>
      ))}
    </tbody></table></div>
  );
}

/** What became of the confirmed fixes: the draft PRs, and why the others have none. */
function Outcomes({ s }: { s: Session }) {
  const rows = [
    ...s.draft_prs.map((p) => ({ repo: p.repo, title: <ExtLink href={p.url}>{p.title}</ExtLink>, state: `draft PR: ${p.action}`,
      why: [p.autonomy, p.code_review && `code review (${p.code_review.intensity}): ${p.code_review.status}, ${plural(p.code_review.findings_count, "finding")}`].filter(Boolean).join(" · ") })),
    ...s.autonomy_held.map((h) => ({ repo: h.repo, title: h.title, state: "held at rank report", why: `${h.scope}: ${h.reason}` })),
    ...s.unverified_held.map((h) => ({ repo: h.repo, title: h.title, state: "unverified: pack only", why: h.reason })),
  ];
  if (!rows.length) return null;
  return (
    <Card title="Draft PRs and fixes held back" hint="A confirmed finding is always a pack. It gets a draft PR only when its worker finished checking it and the agent's rank allows one.">
      <div className="table-wrap"><table>
        <thead><tr><th>Repo</th><th>Fix</th><th>Outcome</th><th>Why</th></tr></thead>
        <tbody>{rows.map((r, i) => <tr key={i}><td>{r.repo}</td><td className="fix">{r.title}</td><td>{r.state}</td><td className="why">{r.why ? cut(r.why, 400) : "—"}</td></tr>)}</tbody>
      </table></div>
    </Card>
  );
}

function Missions({ s }: { s: Session }) {
  if (!s.missions.length) return <Empty>No mission files in this session.</Empty>;
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Repo</th><th>Mission</th><th>Status</th><th className="num">Findings</th><th>Summary / reason</th></tr></thead>
      <tbody>
        {[...s.missions].sort(byTrouble).map((m) => {
          const why = m.escalate_reason || m.summary;
          return (
            <tr key={m.id}>
              <td><AppLink href={findingsUrl({ repo: m.repo })}>{m.repo}</AppLink></td><td>{m.mission}</td>
              <td><span className={`status ${statusTone(m.status)}`}>{statusLabel(m.status)}</span></td><td className="num">{int(m.findings.length)}</td>
              <td className="why">{why ? cut(why, 400) : <span className="muted">no summary</span>}
                {!!m.findings.length && (
                  <details><summary>{plural(m.findings.length, "finding")}</summary>
                    <ul>{m.findings.map((f, i) => <li key={i}><Severity value={f.severity} /> {f.title}{f.recommendation && <div className="muted">{cut(f.recommendation, 300)}</div>}</li>)}</ul>
                  </details>
                )}</td>
            </tr>
          );
        })}
      </tbody>
    </table></div>
  );
}

function History({ nights, shown, open }: { nights: Night["history"]; shown: string; open: (id: string) => void }) {
  const go = (id: string) => (e: MouseEvent) => {
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    open(id);
  };
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Started</th><th>Missions</th><th className="num">Findings</th><th className="num">Scanner errors</th><th className="num">Draft PRs</th><th className="num">Decisions</th><th className="num">Spend</th><th>Session</th></tr></thead>
      <tbody>
        {nights.map((h) => (
          <tr key={h.run_id} data-open={h.run_id === shown || undefined}>
            <td>{when(h.started_at)}</td><td><Counts of={h.mission_counts} /></td><td className="num">{int(h.confirmed ?? h.findings_reported)}</td>
            <td className="num">{h.scanner_errors.length ? <span className="status warn">{int(h.scanner_errors.length)}</span> : "0"}</td>
            <td className="num">{int(h.draft_prs.length)}</td>
            <td className="num">{h.decisions_needed ? <span className="status warn">{int(h.decisions_needed)}</span> : "0"}</td>
            <td className="num">{h.spend ? money(h.spend.usd) : "—"}</td>
            <td><a className="mono" href={`/ui/night?run=${encodeURIComponent(h.run_id)}`} aria-current={h.run_id === shown ? "true" : undefined} onClick={go(h.run_id)}>{h.run_id}</a></td>
          </tr>
        ))}
      </tbody>
    </table></div>
  );
}

const RUN = { run: "" };

export function NightPage() {
  const { state, push } = useUrlState(RUN);
  const { data, error, loading } = useApi("/audit/night.json", { query: { run: state.run } }, { poll: 300_000 });
  const s = data?.session;
  const newest = data?.history[0];
  const open = (run: string) => { push({ run }); window.scrollTo(0, 0); };
  return (
    <div className="night">
      <PageHead title="Night summary" sub={s && (
        <>{when(s.started_at)} ({ago(s.started_at)}) · <span className="mono">{s.run_id}</span>
          {s.window && ` · window ${s.window.start}–${s.window.end} ${s.window.timezone}`}{s.ended_reason && ` · ended: ${s.ended_reason.replace(/_/g, " ")}`}
          {s.headline && <span className="muted headline">Reported as: “{s.headline}”</span>}</>)} />
      {!data ? (loading ? <div className="empty" role="status">Reading the night&apos;s reports and its spend. This can take a few seconds…</div> : <Waiting error={error} />)
        : !s ? <Empty>No rest sessions recorded yet (reports/conductor/ is empty).</Empty> : (
          <>
            <StaleNote error={error} />
            {newest && s.run_id !== newest.run_id
              ? <p role="status">An earlier night. <a href="/ui/night">Open the latest</a> ({when(newest.started_at)}).</p>
              : olderThan(s.started_at, 36) && <p className="status warn" role="status">⚠ The latest night on record started {ago(s.started_at)}: no session has run since. See <AppLink href="/ui/timers?open=ai-audit-rest">its timer</AppLink>.</p>}
            <Headline s={s} />
            <Grid>
              <Card span={6} title="Needs attention" hint="Mission failures grouped by reason, scanners that didn't run, repos the pack loop skipped, and decisions the session left for you.">
                {s.problems.length ? <ul className="problems">{s.problems.map((p, i) => <ProblemItem key={i} p={p} />)}</ul>
                  : <p className="muted">Nothing: every mission completed, every scanner ran and no decisions are pending.</p>}
              </Card>
              <Card span={6} title="Top findings" hint="Confirmed by the session, most severe first."><Top s={s} /></Card>
              <Outcomes s={s} />
              <Card title="Missions" hint="One row per mission, from its own result file, what went wrong first."><Missions s={s} /></Card>
              <ClassCoverage />
              <ProviderErrors />
              <Card title="Recent nights" hint="Open a night to see it above. Spend is the conductor lane of the spend ledger between one session's start and the next.">
                <History nights={data.history} shown={s.run_id} open={open} />
              </Card>
            </Grid>
          </>
        )}
    </div>
  );
}
