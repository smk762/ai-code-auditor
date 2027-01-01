"use client";
import "./usage.css";
import type { ChartConfiguration } from "chart.js";
import { type FormEvent, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { Meter } from "@/components/marks";
import { Card, Empty, FoldCard, Grid, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { int, money } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { builtAt, day, laneLabel, left, ofCap } from "./format";
import { Unread } from "@/components/marks";
import { PlanWindows } from "./PlanWindows";

type Budget = Json<"/audit/usage/budget.json">;
type Burn = Json<"/audit/usage/burn.json">;
type Run = Json<"/audit/usage/forecast.json">["runs"][number];
const NEAR = 0.85;

function Headline({ m }: { m: Budget["month"] }) {
  // a cap of $0 is a cap: only null means none
  const tone = m.cap == null ? null : m.projected >= m.cap ? ["critical", m.cap === 0 ? "cap $0" : "Over cap at this rate"]
    : m.projected >= NEAR * m.cap ? ["warn", "Close to cap"] : null;
  return (
    <Grid label="This budget month">
      <Kpi label="Claude spent this budget month" term="budget_month" value={money(m.spent)}
        note={`${m.cap ? `${ofCap(m.spent, m.cap)} of ${money(m.cap)} cap` : m.cap === 0 ? "cap $0: every capped call is refused" : "no total cap"}${m.other_profiles ? ` · ${money(m.other_profiles)} by other profiles` : ""}`} />
      <Kpi label="Left this month" term="budget_left" value={m.cap == null ? "—" : left(m.cap - m.spent)} note={`resets ${day(m.resets)} · ${m.days_left} days`} />
      <Kpi label="Burn rate" term="burn_rate" value={`${money(m.burn_per_day)}/day`} note={`recurring, last 7 days · ${money(m.one_off)} one-off excluded`} />
      <Kpi label="Projected at reset" info="What is spent so far, plus the burn rate for each day left until the budget month resets." value={money(m.projected)} note={
        <>{tone ? <span className={`status ${tone[0]}`}>⚠ {tone[1]}</span> : m.cap == null ? "no total cap" : `${ofCap(m.projected, m.cap)} of cap`}</>} />
    </Grid>
  );
}

type Account = Budget["accounts"][number];
const ACCOUNT: Column<Account>[] = [
  { key: "label", label: "Provider" },
  // each bar is the share used up: of the cap, and of the reading since it was taken
  { key: "budget", label: "Budget left", num: true, term: "budget_left", value: ({ budget: b }) => (b.cap == null ? null : b.left),
    render: ({ label, budget: b }) => (b.cap == null ? <>no cap <span className="muted">({money(b.spent)} spent)</span></>
      : <><span className={(b.left ?? 0) < 0 ? "status critical" : undefined}>{left(b.left)}</span> <span className="muted">of {money(b.cap)}</span>
        {b.cap > 0 && <Meter value={b.spent} of={b.cap} tone={(b.left ?? 0) <= 0 ? "critical" : undefined} label={`${label}: ${ofCap(b.spent, b.cap)} of the ${money(b.cap)} budget spent`} />}</>) },
  // no reading is "unknown" and a hatched bar, never $0 or an empty one
  { key: "credit_left", label: "Credit left", num: true, term: "credit_left", value: ({ credit: c, credit_left }) => (c ? credit_left : null),
    render: ({ label, credit: c, credit_left }) => (credit_left == null || !c ? <><span className="status warn">unknown</span><Unread label={`${label}: no credit reading, so the credit left is unknown`} /></>
      : <><span className={credit_left < 0 ? "status critical" : undefined}>{left(credit_left, "overdrawn")}</span>
        {c.reading > 0 && <Meter value={c.spent_since} of={c.reading} tone={credit_left <= 0 ? "critical" : undefined} label={`${label}: ${money(c.spent_since)} of the ${money(c.reading)} reading spent since it was taken`} />}</>) },
  { key: "reading", label: "Reading", term: "credit_reading", className: "text", value: ({ credit: c }) => (c ? `${money(c.reading)} · ${c.age_days} d ago${c.note ? ` · ${c.note}` : ""}` : null), sort: ({ credit: c }) => c?.read_at,
    render: ({ credit: c }) => (c ? <span title={`${c.read_at.replace("T", " ").slice(0, 16)} UTC`}>{money(c.reading)} · <b>{c.age_days} d ago</b>{c.note ? <span className="muted"> · {c.note}</span> : ""}</span> : "no reading") },
  { key: "burn_per_day", label: "Burn/day", num: true, term: "burn_rate", render: (a) => money(a.burn_per_day) },
  { key: "run_out", label: "Runs out", term: "run_out", value: (a) => a.run_out?.date,
    render: ({ run_out, resets }) => (!run_out ? "—" : run_out.warn ? <span className="status critical">⚠ ~{day(run_out.date)}, before the {day(resets)} reset</span> : `~${day(run_out.date)}`) },
];

function Accounts({ rows }: { rows: Budget["accounts"] }) {
  if (!rows.length) return <Empty>No providers.</Empty>;
  return <DataTable label="Providers" columns={ACCOUNT} rows={rows} keyOf={(a) => a.id} />;
}

const PROVIDERS = { anthropic: "Anthropic", xai: "xAI", gemini: "Gemini", openai: "OpenAI" };

/** Only a person may record a reading: the API refuses every agent token. */
function CreditForm({ done }: { done: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<{ text: string; bad: boolean } | null>(null);
  const submit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (busy) return;
    const form = e.currentTarget;
    const f = new FormData(form);
    setBusy(true);
    setSaid(null);
    try {
      const a = await send("post", "/audit/usage/credit", undefined,
        { provider: String(f.get("provider")) as keyof typeof PROVIDERS, usd: Number(f.get("usd")), note: String(f.get("note") ?? "") });
      setSaid({ text: `Recorded: ${a.label} credit, ${left(a.credit_left, "overdrawn")}${(a.credit_left ?? 0) < 0 ? "" : " left"}.`, bad: false });
      form.reset();
      void done();
    } catch (err) {
      setSaid({ text: `Not recorded: ${err instanceof Error ? err.message : String(err)}`, bad: true });
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <form className="credit" aria-label="Record a credit reading" onSubmit={submit}>
        <label>Provider<select name="provider" required>{Object.entries(PROVIDERS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
        <label>Balance (USD)<input name="usd" type="number" min="0" step="0.01" required /></label>
        <label>Note<input name="note" type="text" maxLength={200} placeholder="console, after top-up" /></label>
        <button type="submit" className="primary" disabled={busy}>{busy ? "Recording…" : "Record reading"}</button>
        <span role="status" className={said?.bad ? "err" : undefined}>{said?.text}</span>
      </form>
      <p className="hint">Needs a person&apos;s credential (the API token; no agent token). Same as <code>ai-audit credit set &lt;provider&gt; &lt;usd&gt;</code> or <code>POST /audit/usage/credit</code>.</p>
    </>
  );
}

type Lane = Budget["lanes"][number];
const used = (l: Lane) => (l.cap ? l.month_spent / l.cap : 0);

function LaneCaps({ lanes }: { lanes: Lane[] }) {
  return (
    <div className="bars">
      {[...lanes].sort((a, b) => used(b) - used(a) || b.month_spent - a.month_spent).map((l) => {
        const tone = !l.cap ? "" : used(l) >= 1 ? "critical" : used(l) >= NEAR ? "warn" : "";
        const pct = Math.min(used(l), 1) * 100;
        return (
          <div key={l.lane}>
            <div className="top">
              <span className="name">{laneLabel(l.lane)}{tone && <> <span className={`status ${tone}`}>{tone === "critical" ? "⛔ capped" : "⚠ near cap"}</span></>}</span>
              <span className="amount">{money(l.month_spent)}{l.cap == null ? " · no cap" : l.cap === 0 ? " · switched off (cap $0)" : ` of ${money(l.cap)}`}</span>
            </div>
            {!!l.cap && (
              <div className="track of-cap" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(pct)} aria-label={`${laneLabel(l.lane)}, share of its cap`}>
                <div className={`fill ${tone}`} style={{ width: `${pct}%` }} />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

type BurnDay = Burn["cumulative"][number];
const BURN: Column<BurnDay>[] = [
  { key: "date", label: "Day", render: (d) => day(d.date, true) },
  { key: "actual", label: "Spent so far", num: true, render: (d) => money(d.actual) },
  { key: "projected", label: "Projected", num: true, term: "burn_rate", render: (d) => money(d.projected) },
];

/** The month's cumulative spend and its projection: its own read, so a failure here leaves the rest of the page. */
function Burn() {
  const { data, error } = useApi("/audit/usage/burn.json", undefined, { poll: 60_000 });
  const title = "Month burn against the cap";
  if (!data) return <Card title={title} term="burn_rate"><Waiting error={error} /></Card>;
  const { month: m, cumulative: days } = data;
  const make = () => {
    const line = token("--series-1"), ink = token("--text-secondary");
    const base = { borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, borderColor: line, backgroundColor: line };
    return {
      type: "line" as const,
      data: {
        labels: days.map((d) => day(d.date)),
        datasets: [
          { ...base, label: "Spent", data: days.map((d) => d.actual) },
          { ...base, label: "Projected", data: days.map((d) => d.projected), borderDash: [5, 4] },
          ...(m.cap == null ? [] : [{ ...base, label: "Cap", data: days.map(() => m.cap), borderColor: ink, backgroundColor: ink, borderWidth: 1.5, borderDash: [6, 4], pointHoverRadius: 0 }]),
        ],
      },
      options: {
        interaction: { mode: "index" as const, intersect: false },
        scales: {
          x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
          y: { beginAtZero: true, border: { display: false }, ticks: { callback: (v: string | number) => `$${v}` } },
        },
        plugins: {
          legend: { display: false },
          tooltip: { callbacks: { label: (c: { dataset: { label?: string }; parsed: { y: number | null } }) => (c.parsed.y == null ? "" : ` ${c.dataset.label}: ${money(c.parsed.y)}`) } },
        },
      },
    };
  };
  const over = m.cap != null && m.projected >= m.cap;
  return (
    <ChartCard title={title} term="burn_rate" height={260} empty="No day of this budget month has been counted yet."
      hint={<>
        <b>{money(m.spent)}</b> spent since {day(m.start)}. At {money(m.burn_per_day)} a day it reaches <b>{money(m.projected)}</b> by the {day(m.resets)} reset
        {m.cap == null ? ", with no total cap." : over ? <>, <span className="status critical">⚠ over the {money(m.cap)} cap</span>.</> : `, under the ${money(m.cap)} cap.`}
      </>}
      label={`Cumulative spend this budget month: ${money(m.spent)} so far, ${money(m.projected)} projected at the reset${m.cap == null ? "" : `, cap ${money(m.cap)}`}`}
      chart={{ key: `burn:${JSON.stringify([days, m.cap])}`, make: make as () => ChartConfiguration }}
      data={{ id: "burn", columns: BURN, rows: days, keyOf: (d) => d.date, note: "Cumulative US dollars; projected at the recurring burn, evals and baseline sweeps left out" }}>
      <StaleNote error={error} />
      <span className="legend inline">
        <span><i className="line-key" style={{ borderColor: "var(--series-1)" }} />Spent</span>
        <span><i className="line-key dashed" style={{ borderColor: "var(--series-1)" }} />Projected</span>
        {m.cap != null && <span><i className="line-key dashed" style={{ borderColor: "var(--text-secondary)" }} />Cap {money(m.cap)}</span>}
      </span>
    </ChartCard>
  );
}

/** The scheduled runs' columns. "Short of" sorts by what the tightest cap has left, so the run furthest short comes first. */
const RUN: Column<Run>[] = [
  { key: "when", label: "When", className: "when", sort: (r) => r.at },
  { key: "job", label: "Job" },
  { key: "stages", label: "Expected (basis)", term: "expected_cost", className: "text",
    value: (r) => r.stages.map((s) => (s.expected_usd == null ? `${s.stage}: no history` : `${s.stage} ${money(s.expected_usd)} (${s.basis})`)).join("; "),
    sort: (r) => (r.stages.some((s) => s.expected_usd != null) ? r.stages.reduce((a, s) => a + (s.expected_usd ?? 0), 0) : null),
    render: (r) => r.stages.map((s) => (
      <div key={s.lane}>{s.stage}{s.expected_usd == null ? <>: <span className="muted">no history</span></> : <> {money(s.expected_usd)} <span className="muted">({s.basis})</span></>}</div>
    )) },
  { key: "hits", label: "Short of", term: "short_of",
    value: (r) => (r.hits.length ? r.hits.map((h) => h.key).join(", ") : r.no_history.length ? `unknown: no history for ${r.no_history.map(laneLabel).join(", ")}` : "fits"),
    sort: (r) => (r.hits.length ? Math.min(...r.hits.map((h) => h.left)) : null),
    render: (r) => (!r.hits.length ? (r.no_history.length ? <span className="status warn">unknown: no history for {r.no_history.map(laneLabel).join(", ")}</span> : <span className="muted">fits</span>) : r.hits.map((h) => (
      <div key={h.cap}><span className={`status ${r.warn ? "critical" : "warn"}`} title={h.label}>{h.key}</span> {left(h.left, h.cap.startsWith("credit:") ? "overdrawn" : "over")}{h.left < 0 ? "" : " left"}, needs {money(h.need + h.before)}</div>
    ))) },
];

const FILTER = { show: "" };

function Scheduled() {
  const { data, error } = useApi("/audit/usage/forecast.json", undefined, { poll: 600_000 });
  const { state, set } = useUrlState(FILTER);
  const short = data?.runs.filter((r) => r.hits.length) ?? [];
  const rows = state.show === "short" ? short : data?.runs ?? [];
  // a long list at the page's end, so it starts folded. It opens, even when folded before, when something in it needs
  // reading (a failed read, a problem) or a link asked for its runs short of a cap.
  const trouble = !!error || !!data?.problems.length;
  return (
    <FoldCard panel="scheduled" startClosed openWhen={trouble || state.show === "short"}
      title={<>Scheduled runs against the caps, next 7 days{data && !trouble && <span className="muted"> · {int(short.length)} of {int(data.runs.length)} short of a cap</span>}</>}
      hint={<>Each scheduled paid run, what it is expected to cost (the most its recent runs spent, plus {data ? `${data.margin_pct}%` : "a margin"}) and the caps that won&apos;t cover it. The hourly watchdog sends a notice once per run and cap for those due within {data ? `${data.warn_hours_before} hours` : "the warning window"}. When they run: <AppLink href="/ui/timers">timers</AppLink>. Same data: <a href="/audit/usage/forecast.json">JSON</a>.</>}>
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!!data.problems.length && <p className="status warn" role="alert">⚠ {data.problems.join("; ")}</p>}
          {!!data.unmapped_lanes.length && <p className="status warn">⚠ Spent in the last 30 days by no scheduled job listed here: {data.unmapped_lanes.map(laneLabel).join(", ")}</p>}
          {!data.runs.length ? <Empty>{data.caps ? "No scheduled paid run in the next 7 days." : "Unknown: the forecast can't be made until the problem above is fixed."}</Empty> : (
            <>
              <div className="toolbar" role="group" aria-label="Runs shown">
                <label><input type="checkbox" checked={state.show === "short"} onChange={(e) => set({ show: e.target.checked ? "short" : "" })} /> Only runs short of a cap</label>
                <span className="muted">{int(short.length)} of {int(data.runs.length)} runs are short of a cap</span>
              </div>
              {!rows.length ? <Empty>No scheduled run is known to be short of a cap.</Empty> : (
                <DataTable label="Scheduled runs" columns={RUN} rows={rows} keyOf={(r) => `${r.unit}:${r.at}`} />
              )}
            </>
          )}
        </>
      )}
    </FoldCard>
  );
}


export function BudgetPage() {
  const { data, error, reload } = useApi("/audit/usage/budget.json", undefined, { poll: 60_000 });
  return (
    <div className="usage">
      <PageHead title="Budget" sub={data ? <>Model API spend since {day(data.month.start)} · updated {builtAt(data.generated_at)} · what it achieved: <AppLink href="/ui/cost">cost efficiency</AppLink></> : undefined} />
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <Headline m={data.month} />
          <Grid>
            <Card title="Budget and credit left, per provider" term="cap"
              hint="Each bar is the share used: of this month's cap (the host's own limits file), and of the last credit reading. A reading only sees this auditor's spend, so record a fresh one now and then.">
              <Accounts rows={data.accounts} />
              <CreditForm done={reload} />
            </Card>
          </Grid>
        </>
      )}
      <Grid><PlanWindows /></Grid>
      <Grid>
        {data && (
          <Card title="Lane budgets this month" term="lane" hint="Spend against each lane's monthly cap, fullest first. A lane at its cap refuses calls until the reset.">
            <LaneCaps lanes={data.lanes} />
          </Card>
        )}
        <Burn />
        <Scheduled />
      </Grid>
    </div>
  );
}
