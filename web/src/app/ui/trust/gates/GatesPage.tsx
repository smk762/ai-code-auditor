"use client";
import type { ChartConfiguration } from "chart.js";
import { useCallback } from "react";
import { Chart, token } from "@/components/Chart";
import { Card, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural, when, words } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { gateNumber, pct, pct1 } from "../fmt";
import { Code, Issue, NotYet, Source, Table, Tag, Verdict } from "../parts";
import { ACTIVITY_SECTIONS, useMovedSections, useSection } from "../sections";
import { Evidence } from "./Evidence";
import { Recurrences } from "./Recurrences";

type Gates = Json<"/audit/trust/gates.json">;
type Headline = Json<"/audit/trust/headline.json">;
type Point = Json<"/audit/trust/history.json">["history"][number];

// A line keeps its colour whatever the others do; the dashes tell them apart without colour.
const SERIES = [
  { key: "false_resolve_rate", label: "resolved on lint alone", color: "--series-1", dash: [], css: "solid" },
  { key: "recurrence_rate", label: "regressed after a fix", color: "--series-3", dash: [6, 4], css: "dashed" },
  { key: "dispute_rate", label: "disputed", color: "--series-5", dash: [2, 3], css: "dotted" },
  { key: "revert_rate", label: "agent PRs reverted", color: "--series-7", dash: [10, 3], css: "dashed" },
] as const;

function Tile({ label, value, goal, children }: { label: string; value: string; goal: string; children: React.ReactNode }) {
  return (
    <div className="card kpi span-3">
      <div className="label">{label}</div><div className="value">{value}</div><div className="goal">{goal}</div><div className="note">{children}</div>
    </div>
  );
}

function Headlines({ of: h }: { of: Headline }) {
  const { false_resolve: fr, recurrence: rc, agent_prs: prs, scan_persistence: sp, gc } = h;
  return (
    <Grid label="Headline numbers">
      <Tile label="Resolved on lint alone" value={pct(fr.window.rate)} goal="goal ≤ 5% (#58)">
        {int(fr.window.lint_only)} of {int(fr.window.resolutions)} resolutions in the last {fr.window.days} days ran no tests · waived {pct(fr.window.waiver_rate)}
        {" "}· since the bar {pct(fr.rate_since_bar)} · all-time {pct(fr.rate)} ({int(fr.lint_only)} of {int(fr.validator)}) · {int(h.unverified_packs)} unverified now
      </Tile>
      <Tile label="Regressed after a fix" value={pct(rc.rate)} goal="goal ≤ 5%">
        {int(rc.regressed)} of {int(rc.observed)} resolved packs came back · {int(rc.disputed)} disputed
        {!!rc.disputed_rereports && ` (${int(rc.disputed_rereports)} by closing the re-report wontfix)`} · {int(rc.pending)} awaiting a rescan
        {!!rc.unlanded && ` · ${int(rc.unlanded)} fixes not yet on the scanned dev`}
      </Tile>
      <Tile label="Agent PRs reverted" value={pct(prs?.rate)} goal="goal ≤ 2%">
        {prs ? `${int(prs.reverted)} of ${int(prs.observed)} merged fix PRs · ${int(prs.fixed_forward)} fixed forward · ${int(prs.mature)} past ${int(prs.mature_days)} days`
          : <>No PR list yet: run <code>ai-audit trust --github</code></>}
      </Tile>
      <Tile label="Scan persistence" value={pct(sp.rate)} goal="the scanner's stability: read recurrence against it">
        {int(sp.refound)} of {int(sp.findings)} findings re-reported by the next scan · reopened packs {pct(h.reopen_rate)}
        {!!gc.closed && ` · pack GC closed ${int(gc.closed)}, ${pct(gc.rate)} came back`}
        {!!gc.not_gc.closed && ` · closed as obsolete by hand ${int(gc.not_gc.closed)}, ${int(gc.not_gc.reopened)} reported again (not GC's record)`}
      </Tile>
    </Grid>
  );
}

const Met = ({ met }: { met: boolean }) => met ? <span className="status ok">yes</span> : <span className="muted">not yet</span>;

function Exit({ of: d }: { of: Gates }) {
  if (!d.summary || !d.exit) return <p className="facts" id="exit">Not evaluated yet: <Code>ai-audit eval trust</Code> takes the first reading.</p>;
  const { summary: s, exit: { gates_two_weeks: two, metrics_four_weeks: four, met } } = d;
  return (
    <div className="facts" id="exit">
      <span>{int(s.pass)} pass · {int(s.fail)} fail · {int(s.insufficient)} need data · {int(s.pending)} not built{!!s.informational && ` · ${int(s.informational)} informational`}</span>
      <span>Gates green two weeks running: <Met met={two.met} /></span>
      <span>Metrics not worse over 4 weeks: <Met met={four.met} />{four.note && <span className="muted"> ({four.note})</span>}</span>
      <span>Epic done: <Met met={met} /></span>
      {four.worse?.map((w) => <span key={w.metric} className="status critical">{words(w.metric)} got worse: {pct1(w.from)} to {pct1(w.to)}</span>)}
    </div>
  );
}

function GatesCard({ of: d, error }: { of: Gates; error: string }) {
  return (
    <Card title="Reliability gates" hint={<>
      What &quot;provably reliable&quot; means for epic <Issue n={64}>#64</Issue>, as code (<Code>ai-audit eval trust</Code>). A gate below its minimum
      sample needs data rather than passing; a component not built yet is listed but never counts. Under each value is the range the true rate
      lies in given the sample (exact bounds, each one-sided at 95%); a gate still passes on its value. The epic is done when every gate has passed
      two weeks running and the headline numbers haven&apos;t got worse over four weekly snapshots.
    </>}>
      <StaleNote error={error} />
      <Exit of={d} />
      <Table id="gates" heads={["Gate", "Status", { num: "Value" }, { num: "Needs" }, { num: "Sample" }, "On fail", "Component"]} rows={d.gates} keyOf={(g) => g.id} empty="No gate is defined."
        cells={(g) => [
          <>{g.description}<div className="muted mono">{g.id}</div>{g.note && <div className="muted">{g.note}</div>}{g.bound_note && <div className="muted">{g.bound_note}</div>}</>,
          <span key="" className="nowrap">{g.status ? <Verdict state={g.status} /> : <span className="muted">not evaluated</span>}{g.informational && <span className="muted"> info only</span>}</span>,
          <>{gateNumber(g.value, g.threshold)}{g.interval && g.threshold <= 1 && <div className="muted nowrap" title="Exact (Clopper-Pearson) bounds, each one-sided at 95%">{pct1(g.interval[0])}–{pct1(g.interval[1])}</div>}</>,
          <span key="" className="nowrap">{g.op === "<=" ? "≤" : "≥"} {gateNumber(g.threshold, g.threshold)}</span>,
          <>{g.n == null ? "—" : int(g.n)}<div className="muted nowrap">min {int(g.min_n)}</div></>,
          g.suspends_on_fail ? <Tag key="" tone="warn">suspends all</Tag> : <span key="" className="muted">reported</span>,
          <Issue key="" n={g.issue}>{g.component} #{g.issue}</Issue>]} />
      <p className="hint">{d.rule} <Source>{d.source}</Source></p>
    </Card>
  );
}

const point = (iso: string) => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

function Trend({ rows }: { rows: Point[] }) {
  const make = useCallback((): ChartConfiguration => ({
    type: "line",
    data: {
      labels: rows.map((h) => point(h.at)),
      datasets: SERIES.map((s) => ({
        label: s.label, data: rows.map((h) => h[s.key] ?? null), borderColor: token(s.color), backgroundColor: token(s.color),
        borderDash: [...s.dash], borderWidth: 2, pointRadius: rows.length < 20 ? 4 : 0, pointHoverRadius: 5,
        pointBorderColor: token("--surface-1"), pointBorderWidth: 2, tension: 0, spanGaps: true,
      })),
    },
    options: {
      interaction: { mode: "index", intersect: false },
      scales: {
        x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
        y: { min: 0, max: 1, border: { display: false }, ticks: { callback: (v) => `${Number(v) * 100}%`, stepSize: 0.25 } },
      },
      plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c) => ` ${c.dataset.label}: ${pct(c.parsed.y)}` } } },
    },
  }), [rows]);
  const last = rows.at(-1);
  return (
    <>
      <Chart make={make} height={240} label={`Agent trust rates over time. Latest: ${SERIES.map((s) => `${s.label} ${pct(last?.[s.key])}`).join(", ")}`} />
      <div className="legend">{SERIES.map((s) => <span key={s.key}><i style={{ borderTopStyle: s.css, borderColor: `var(${s.color})` }} />{s.label} {pct(last?.[s.key])}</span>)}</div>
    </>
  );
}

function OverTime({ data, error }: { data: Json<"/audit/trust/history.json"> | undefined; error: string }) {
  return (
    <Card title="Over time" hint="Lower is better for every line. Each point is one measurement, taken after every nightly repo audit. Scan persistence isn't plotted: it describes the scanner, not the agents.">
      <div id="trend" />
      {!data ? <Waiting error={error} /> : !data.history.length ? <p className="muted">No history yet.</p> : (
        <>
          <StaleNote error={error} />
          <Trend rows={data.history} />
          <details id="history"><summary>Show as table ({plural(data.history.length, "measurement")})</summary>
            <Table heads={["Measured", { num: "Lint-only" }, { num: "Regressed" }, { num: "Disputed" }, { num: "Reopened" }, { num: "Reverted" }, { num: "Persistence" }, { num: "Open packs" }]}
              rows={[...data.history].reverse()} keyOf={(h) => h.at} empty="" cells={(h) => [
                when(h.at), pct(h.false_resolve_rate), pct(h.recurrence_rate), pct(h.dispute_rate), pct(h.reopen_rate), pct(h.revert_rate), pct(h.scan_persistence),
                h.open_finding_packs == null ? "—" : int(h.open_finding_packs)]} />
          </details>
        </>
      )}
    </Card>
  );
}

const START = { back: "0" }; // the came-back list's offset

export function GatesPage() {
  useMovedSections(ACTIVITY_SECTIONS); // the Activity page's parts that went elsewhere
  const { state, set } = useUrlState(START);
  const head = useApi("/audit/trust/headline.json");
  const gates = useApi("/audit/trust/gates.json");
  const past = useApi("/audit/trust/history.json");
  const activity = useApi("/audit/trust/activity.json");
  const evidence = useApi("/audit/trust/evidence.json");
  useSection([head, gates, past, activity, evidence].every((x) => x.data || x.error));
  const inp = head.data?.inputs;
  return (
    <div className="trust">
      <PageHead title="Reliability gates" sub={<>
        {head.data && inp && <>Measured {ago(head.data.generated_at)} · {int(inp.finding_packs)} finding packs ({int(inp.open_finding_packs)} open) · {plural(inp.runs, "scan run")} since {inp.first_scan ? new Date(inp.first_scan).toLocaleDateString() : "—"} · <a href="/audit/trust.json">JSON</a></>}
        {gates.data?.evaluated_at && <> · gates evaluated {ago(gates.data.evaluated_at)} · <a href="/audit/trust/gates.json">JSON</a></>}
      </>} />
      <div className="grid">
        <div className="span-12" id="kpis">{head.data ? <><StaleNote error={head.error} /><Headlines of={head.data} /></> : <NotYet error={head.error} />}</div>
        {gates.data ? <GatesCard of={gates.data} error={gates.error} /> : <Card title="Reliability gates"><Waiting error={gates.error} /></Card>}
        <OverTime data={past.data} error={past.error} />
        {activity.data ? <Recurrences of={activity.data} error={activity.error} offset={Math.max(0, Number(state.back) || 0)} go={(o) => set({ back: String(o) })} />
          : <Card title="Packs that came back"><NotYet error={activity.error} /></Card>}
        <Evidence data={evidence.data} error={evidence.error} />
      </div>
    </div>
  );
}
