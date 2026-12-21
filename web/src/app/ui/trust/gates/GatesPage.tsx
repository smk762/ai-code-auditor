"use client";
import type { ReactNode } from "react";
import { ChartCard } from "@/components/ChartCard";
import { Sparkline } from "@/components/marks";
import { StackBar } from "@/components/StackBar";
import { Card, Grid, InfoTip, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { timeSeries } from "@/lib/charts";
import { ago, int, plural, when, words } from "@/lib/format";
import { define, type Term } from "@/lib/glossary";
import { useUrlState } from "@/lib/location";
import { neutral, sequential, series, status } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { pct, pct1 } from "../fmt";
import { Code, Issue, NotYet, Source } from "../parts";
import { ACTIVITY_SECTIONS, useMovedSections, useSection } from "../sections";
import { Evidence } from "./Evidence";
import { GateRows } from "./GateRows";
import { Recurrences } from "./Recurrences";

type Gates = Json<"/audit/trust/gates.json">;
type Headline = Json<"/audit/trust/headline.json">;
type Point = Json<"/audit/trust/history.json">["history"][number];
type Rate = "false_resolve_rate" | "recurrence_rate" | "dispute_rate" | "revert_rate" | "scan_persistence";

// A line keeps its colour on this page whatever the others do.
const SERIES = [
  { key: "false_resolve_rate", label: "Resolved on lint alone", colour: series(0) },
  { key: "recurrence_rate", label: "Regressed after a fix", colour: series(1) },
  { key: "dispute_rate", label: "Disputed", colour: series(2) },
  { key: "revert_rate", label: "Agent PRs reverted", colour: series(6) },
] as const;

/** The rate's last measurements as a small line, said in words for a screen reader. Percent points, so a rate's
 *  wobble isn't flattened. */
function Trend({ rows, of, name, lead = "" }: { rows: readonly Point[] | undefined; of: Rate; name: string; lead?: string }) {
  const values = (rows ?? []).flatMap((h) => (h[of] == null ? [] : [Number(h[of]) * 100]));
  if (values.length < 2) return null;
  return (
    <span className="kpi-trend">
      <Sparkline values={values} label={`${name} over the last ${values.length} measurements: ${pct(values[0]! / 100)} to ${pct(values.at(-1)! / 100)}`} />
      <span className="muted"> {lead}{pct(values[0]! / 100)} → {pct(values.at(-1)! / 100)}</span>
    </span>
  );
}

/** A headline number: the figure, one line of what it counts, its trend, and the rest of the report behind the tip. */
function Tile({ label, value, term, note, more, trend }: { label: string; value: string; term: Term; note: ReactNode; more: ReactNode; trend: ReactNode }) {
  return <Kpi label={label} value={value} info={<>{define(term)} <span className="more">{more}</span></>} note={<>{note}{trend}</>} />;
}

function Headlines({ of: h, past }: { of: Headline; past: readonly Point[] | undefined }) {
  const { false_resolve: fr, recurrence: rc, agent_prs: prs, scan_persistence: sp, gc } = h;
  return (
    <Grid label="Headline numbers">
      <Tile label="Resolved on lint alone" value={pct(fr.window.rate)} term="lint_only"
        note={<>{int(fr.window.lint_only)} of {int(fr.window.resolutions)} resolutions in the last {fr.window.days} days ran no tests</>}
        more={<>Waived {pct(fr.window.waiver_rate)} in the same window · since the bar {pct(fr.rate_since_bar)} · all-time {pct(fr.rate)} ({int(fr.lint_only)} of {int(fr.validator)}) · {int(h.unverified_packs)} unverified now. The small line is the all-time rate.</>}
        trend={<Trend rows={past} of="false_resolve_rate" name="All-time rate" lead="all-time " />} />
      <Tile label="Regressed after a fix" value={pct(rc.rate)} term="regressed"
        note={<>{int(rc.regressed)} of {int(rc.observed)} resolved packs came back</>}
        more={<>
          {int(rc.disputed)} disputed{!!rc.disputed_rereports && ` (${int(rc.disputed_rereports)} by closing the re-report wontfix)`} · {int(rc.pending)} awaiting a rescan
          {!!rc.unlanded && ` · ${int(rc.unlanded)} fixes not yet on the scanned dev`}.
        </>}
        trend={<Trend rows={past} of="recurrence_rate" name="Regressed after a fix" />} />
      <Tile label="Agent PRs reverted" value={pct(prs?.rate)} term="revert_rate"
        note={prs ? <>{int(prs.reverted)} of {int(prs.observed)} merged fix PRs</> : <>No PR list yet: run <code>ai-audit trust --github</code></>}
        more={prs ? <>{int(prs.fixed_forward)} fixed forward · {int(prs.mature)} past {int(prs.mature_days)} days.</> : null}
        trend={<Trend rows={past} of="revert_rate" name="Agent PRs reverted" />} />
      <Tile label="Scan persistence" value={pct(sp.rate)} term="scan_persistence"
        note={<>{int(sp.refound)} of {int(sp.findings)} findings re-reported by the next scan</>}
        more={<>
          Reopened packs {pct(h.reopen_rate)}{!!gc.closed && ` · pack GC closed ${int(gc.closed)}, ${pct(gc.rate)} came back`}
          {!!gc.not_gc.closed && ` · closed as obsolete by hand ${int(gc.not_gc.closed)}, ${int(gc.not_gc.reopened)} reported again (not GC's record)`}.
        </>}
        trend={<Trend rows={past} of="scan_persistence" name="Scan persistence" />} />
    </Grid>
  );
}

const Met = ({ met }: { met: boolean }) => met ? <span className="status ok">yes</span> : <span className="muted">not yet</span>;

// the server's count of each status among the gates that count; an informational gate is in none of the four
// (trust_eval's summary leaves it out of them), so those are said beside the bar as gates of their own
const STATUSES = [
  { key: "pass", label: "pass", color: status("ok") }, { key: "fail", label: "fail", color: status("critical") },
  { key: "insufficient", label: "need data", color: neutral() }, { key: "pending", label: "not built", color: sequential(0.2) ?? neutral() },
];

function Exit({ of: d }: { of: Gates }) {
  if (!d.summary || !d.exit) return <p className="facts" id="exit">Not evaluated yet: <Code>ai-audit eval trust</Code> takes the first reading.</p>;
  const { summary: s, exit: { gates_two_weeks: two, metrics_four_weeks: four, met } } = d;
  return (
    <div id="exit">
      <div className="summary-bar">
        <StackBar parts={STATUSES} counts={s} legend />
        {!!s.informational && <span className="muted">and {int(s.informational)} informational, not counted in the bar</span>}
      </div>
      <div className="facts">
        <span>Gates green two weeks running: <Met met={two.met} /></span>
        <span>Metrics not worse over 4 weeks: <Met met={four.met} />{four.note && <span className="muted"> ({four.note})</span>}</span>
        <span>Epic done: <Met met={met} /><InfoTip term="exit_criteria" /></span>
        {four.worse?.map((w) => <span key={w.metric} className="status critical">{words(w.metric)} got worse: {pct1(w.from)} to {pct1(w.to)}</span>)}
      </div>
    </div>
  );
}

function GatesCard({ of: d, error }: { of: Gates; error: string }) {
  return (
    <Card title="Reliability gates" term="gate" hint={<>
      What &quot;provably reliable&quot; means for epic <Issue n={64}>#64</Issue>, as code (<Code>ai-audit eval trust</Code>): each gate&apos;s value against what it needs.
    </>}>
      <StaleNote error={error} />
      <Exit of={d} />
      <GateRows gates={d.gates} />
      <p className="hint">{d.rule} <Source>{d.source}</Source></p>
    </Card>
  );
}

const point = (iso: string) => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

const HISTORY: Column<Point>[] = [
  { key: "at", label: "Measured", render: (h) => when(h.at) },
  { key: "false_resolve_rate", label: "Lint-only", num: true, term: "lint_only", render: (h) => pct(h.false_resolve_rate) },
  { key: "recurrence_rate", label: "Regressed", num: true, term: "regressed", render: (h) => pct(h.recurrence_rate) },
  { key: "dispute_rate", label: "Disputed", num: true, term: "disputed", render: (h) => pct(h.dispute_rate) },
  { key: "reopen_rate", label: "Reopened", num: true, term: "reopen_rate", render: (h) => pct(h.reopen_rate) },
  { key: "revert_rate", label: "Reverted", num: true, term: "revert_rate", render: (h) => pct(h.revert_rate) },
  { key: "scan_persistence", label: "Persistence", num: true, term: "scan_persistence", render: (h) => pct(h.scan_persistence) },
  { key: "open_finding_packs", label: "Open packs", num: true, info: "Finding packs still open when the measurement was taken." },
];

function OverTime({ data, error }: { data: Json<"/audit/trust/history.json"> | undefined; error: string }) {
  if (!data) return <Card title="Over time"><div id="trend" /><Waiting error={error} /></Card>;
  const rows = data.history;
  const last = rows.at(-1);
  const open = rows.filter((h) => h.open_finding_packs != null);
  const newest = [...rows].reverse();
  return (
    <>
      <ChartCard span={open.length > 1 ? 8 : 12} title="Over time" empty="No history yet." height={260}
        info="One point per measurement, taken after every nightly repo audit. Scan persistence isn't drawn here: it describes the scanner, not the agents. It is in the table behind “View data”, with the share of packs reopened."
        hint={<span id="trend">Lower is better for every line.</span>}
        label={`Agent trust rates over time. Latest: ${SERIES.map((s) => `${s.label} ${pct(last?.[s.key])}`).join(", ")}`}
        chart={timeSeries({ labels: rows.map((h) => point(h.at)), series: SERIES.map((s) => ({ label: s.label, colour: s.colour, values: rows.map((h) => h[s.key] ?? null) })), format: pct, tick: pct })}
        data={{ id: "history", columns: HISTORY, rows: newest, keyOf: (h) => h.at, note: "Each measurement, the newest first" }}>
        <StaleNote error={error} />
        <span id="history">{plural(rows.length, "measurement")}</span>
      </ChartCard>
      {open.length > 1 && (
        <ChartCard span={4} title="Open finding packs" height={260} term="pack"
          hint="The backlog the rates are measured over. The axis starts near the data, so read the change, not the height."
          label={`Open finding packs over time, ${int(open[0]?.open_finding_packs)} to ${int(open.at(-1)?.open_finding_packs)}`}
          chart={timeSeries({ labels: open.map((h) => point(h.at)), series: [{ label: "Open finding packs", values: open.map((h) => h.open_finding_packs ?? null) }], area: true, zero: false, format: int })}
          data={{ id: "backlog", columns: HISTORY.filter((c) => c.key === "at" || c.key === "open_finding_packs"), rows: [...open].reverse(), keyOf: (h) => h.at, note: "Open finding packs at each measurement, the newest first" }} />
      )}
    </>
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
        <div className="span-12" id="kpis">{head.data ? <><StaleNote error={head.error} /><Headlines of={head.data} past={past.data?.history} /></> : <NotYet error={head.error} />}</div>
        {gates.data ? <GatesCard of={gates.data} error={gates.error} /> : <Card title="Reliability gates"><Waiting error={gates.error} /></Card>}
        <OverTime data={past.data} error={past.error} />
        {activity.data ? <Recurrences of={activity.data} error={activity.error} offset={Math.max(0, Number(state.back) || 0)} go={(o) => set({ back: String(o) })} />
          : <Card title="Packs that came back"><NotYet error={activity.error} /></Card>}
        <Evidence data={evidence.data} error={evidence.error} />
      </div>
    </div>
  );
}
