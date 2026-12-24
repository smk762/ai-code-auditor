"use client";
// The estimated cost of work no ledger row backs, per agent and week, beside the backed spend of the same agent.
// Backed money is a filled bar in the agent's colour; an estimate is grey (plan sessions) or hollow with its range as
// a whisker (interactive work). They stand side by side on one dollar axis and are never stacked or added.
import type { Chart as ChartJs, ChartConfiguration, Plugin } from "chart.js";
import { Chart } from "@/components/Chart";
import { Dot } from "@/components/marks";
import { Card, InfoTip } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { int, money, tierLevel } from "@/lib/format";
import { css, neutral, series, token, type Token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { modelToken } from "../usage/format";
import { ceilNice } from "@/components/marks";
import { BUCKET, dash, est, Mono, type Report } from "./parts";

type Week = Report["estimates"]["by_agent_week"][number];
type Comparable = Report["estimates"]["comparables"][number];
const SHOWN = 6;
/** An agent's colour is its model's, as on the usage pages: `claude-code:claude-opus-5.5` → claude-opus-5.5. One whose
 *  model has no colour takes the first series colour, never grey: grey is what an estimate is drawn in. */
const tokenOf = (agent: string): Token => {
  const own = modelToken(agent.split(":").at(-1) ?? agent);
  return own === neutral() ? series(0) : own;
};
const weekName = (w: string) => w.replace(/^\d+-/, "");
const figures = (g: Week) => g.usd + g.plan_estimate_usd + g.interactive_estimate_usd;

const WEEK: Column<Week>[] = [
  { key: "week", label: "Week" },
  { key: "agent", label: "Agent", render: (g) => <Mono>{g.agent}</Mono> },
  { key: "usd", label: "Backed $", num: true, term: "backed_cost", render: (g) => money(g.usd) },
  { key: "plan_sessions", label: "Plan sessions", num: true, term: "plan_session" },
  { key: "plan_estimate_usd", label: "Estimated $, plan sessions", num: true, term: "estimated_cost", value: (g) => (g.plan_sessions ? g.plan_estimate_usd : null), render: (g) => (g.plan_sessions ? est(g.plan_estimate_usd) : dash) },
  { key: "interactive_estimate_usd", label: "Estimated $, interactive", num: true, value: (g) => (g.units_estimated ? g.interactive_estimate_usd : null), render: (g) => (g.units_estimated ? est(g.interactive_estimate_usd) : dash) },
  { key: "interactive_low", label: "Interactive, low", num: true, value: (g) => (g.units_estimated ? g.interactive_low : null), render: (g) => (g.units_estimated ? money(g.interactive_low) : dash) },
  { key: "interactive_high", label: "Interactive, high", num: true, value: (g) => (g.units_estimated ? g.interactive_high : null), render: (g) => (g.units_estimated ? money(g.interactive_high) : dash) },
  { key: "interactive_interval_partial", label: "Range is partial", info: "Some of the units had no interval, so the range covers only part of the estimate." },
  { key: "units_estimated", label: "Units estimated", num: true, term: "interactive_unit" },
  { key: "units", label: "Units", num: true },
];

/** The range of an estimate, drawn over its bar as a whisker with caps. */
const whiskers = (rows: readonly (Week | undefined)[], index: number): Plugin => ({
  id: "whiskers",
  afterDatasetsDraw(chart: ChartJs) {
    const meta = chart.getDatasetMeta(index), y = chart.scales.y;
    if (!y || meta.hidden) return;
    const { ctx } = chart;
    ctx.save();
    ctx.strokeStyle = token("--text-secondary"); ctx.lineWidth = 1.5;
    meta.data.forEach((bar, i) => {
      const g = rows[i];
      if (!g?.units_estimated || g.interactive_high <= g.interactive_low) return;
      const top = y.getPixelForValue(g.interactive_high), bottom = y.getPixelForValue(g.interactive_low);
      ctx.beginPath();
      ctx.moveTo(bar.x, top); ctx.lineTo(bar.x, bottom);
      ctx.moveTo(bar.x - 4, top); ctx.lineTo(bar.x + 4, top);
      ctx.moveTo(bar.x - 4, bottom); ctx.lineTo(bar.x + 4, bottom);
      ctx.stroke();
    });
    ctx.restore();
  },
});

function Panel({ agent, rows, weeks }: { agent: string; rows: Week[]; weeks: string[] }) {
  // each agent has its own dollar scale, said in the key: one agent's month can be a hundred times another's
  const max = ceilNice(Math.max(0, ...rows.flatMap((g) => [g.usd, g.plan_estimate_usd, g.interactive_estimate_usd, g.interactive_high])));
  const byWeek = weeks.map((w) => rows.find((g) => g.week === w));
  const backed = rows.reduce((a, g) => a + g.usd, 0), plan = rows.reduce((a, g) => a + g.plan_estimate_usd, 0), inter = rows.reduce((a, g) => a + g.interactive_estimate_usd, 0);
  const make = (): ChartConfiguration => {
    const grey = token(neutral());
    return {
      type: "bar",
      data: {
        labels: weeks.map(weekName),
        datasets: [
          { label: "Backed", data: byWeek.map((g) => g?.usd || null), backgroundColor: token(tokenOf(agent)), borderRadius: 3, maxBarThickness: 18 },
          { label: "Estimated, plan sessions", data: byWeek.map((g) => (g?.plan_sessions ? g.plan_estimate_usd : null)), backgroundColor: grey, borderRadius: 3, maxBarThickness: 18 },
          { label: "Estimated, interactive", data: byWeek.map((g) => (g?.units_estimated ? g.interactive_estimate_usd : null)), backgroundColor: `${grey}33`, borderColor: grey, borderWidth: 1.5, borderRadius: 3, maxBarThickness: 18 },
        ],
      },
      options: {
        interaction: { mode: "index", intersect: false },
        scales: {
          x: { grid: { display: false }, ticks: { maxRotation: 0 } },
          y: { beginAtZero: true, max, border: { display: false }, ticks: { maxTicksLimit: 4, callback: (v) => `$${Number(v).toLocaleString()}` } },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            filter: (c) => c.parsed.y != null,
            callbacks: {
              label(c) {
                const g = byWeek[c.dataIndex];
                if (!g) return "";
                if (c.datasetIndex === 0) return ` Backed: ${money(g.usd)}`;
                if (c.datasetIndex === 1) return ` Estimated, ${int(g.plan_sessions)} plan sessions: ${money(g.plan_estimate_usd)}`;
                return ` Estimated, ${int(g.units_estimated)} of ${int(g.units)} interactive units: ${money(g.interactive_estimate_usd)} (${money(g.interactive_low)} to ${money(g.interactive_high)}${g.interactive_interval_partial ? ", part without a range" : ""})`;
              },
            },
          },
        },
      },
      plugins: [whiskers(byWeek, 2)],
    };
  };
  return (
    <figure>
      <figcaption><Dot token={tokenOf(agent)} /><Mono>{agent}</Mono>
        <span className="muted">{backed ? `${money(backed)} backed` : "nothing backed"}{plan > 0 && ` · ${money(plan)} est. plan`}{inter > 0 && ` · ${money(inter)} est. interactive`}</span></figcaption>
      {/* table on the page: one “View data” link under these small charts holds every agent's weeks */}
      <Chart spec={{ key: `estimates:${agent}:${max}:${JSON.stringify(byWeek)}`, make }} height={150}
        label={`${agent}, per week: backed ${money(backed)}; estimated and never added to it, ${money(plan)} for plan sessions and ${money(inter)} for interactive work. The same numbers are in the table behind “View data”.`} />
    </figure>
  );
}

const comparables = (min: number): Column<Comparable>[] => [
  { key: "model", label: "Model", render: (c) => (c.model ? <Mono>{c.model}</Mono> : dash) },
  { key: "tier", label: "Tier", term: "tier", first: "desc", sort: (x) => tierLevel(x.tier) },
  { key: "bucket", label: "Outcome", render: (c) => BUCKET[c.bucket ?? ""] ?? c.bucket },
  { key: "n", label: "Sessions", num: true },
  { key: "mean_usd", label: "Mean $", num: true, term: "backed_cost", render: (c) => money(c.mean_usd) },
  { key: "low", label: "Mean, low", num: true, info: "The interval on the mean cost.", value: (c) => c.interval?.[0] ?? null, render: (c) => (c.interval ? money(c.interval[0]) : dash) },
  { key: "high", label: "Mean, high", num: true, value: (c) => c.interval?.[1] ?? null, render: (c) => (c.interval ? money(c.interval[1]) : dash) },
  { key: "usable", label: "Used", info: `A cell prices interactive work only with at least ${min} sessions behind it.`, render: (c) => (c.usable ? "yes" : <span className="muted">no (n &lt; {min})</span>) },
];

export function Estimates({ r }: { r: Report }) {
  const e = r.estimates;
  const rows = e.by_agent_week.filter((g) => g.usd || g.units || g.plan_sessions);
  const weeks = [...new Set(rows.map((g) => g.week))].sort();
  const agents = [...new Set(rows.map((g) => g.agent))]
    .map((agent) => ({ agent, rows: rows.filter((g) => g.agent === agent) }))
    .map((a) => ({ ...a, total: a.rows.reduce((s, g) => s + figures(g), 0) }))
    .filter((a) => a.total > 0).sort((a, b) => b.total - a.total);
  const shown = agents.slice(0, SHOWN);
  return (
    <Card title="Estimated cost of unpriced work" term="estimated_cost"
      hint="What plan-billed and interactive work would have cost at API prices, per agent and week, beside the same agent's backed spend. An estimate is never added to backed money.">
      {!shown.length ? <p className="muted">no agent has backed spend or an estimate in this window</p> : (
        <>
          <div className="legend est-key">
            <span><i className="backed" />Backed: money on record, in the agent&apos;s colour</span>
            <span><i style={{ background: css(neutral()) }} />Estimated, plan sessions</span>
            <span><i className="hollow" />Estimated, interactive work, with its range</span>
            <span>Each agent on its own dollar scale</span>
          </div>
          <div className="multiples">{shown.map((a) => <Panel key={a.agent} agent={a.agent} rows={a.rows} weeks={weeks} />)}</div>
        </>
      )}
      {!!r.unpriced_models.length && (
        <p className="hint"><b>No price, so no estimate:</b>{" "}
          {r.unpriced_models.map((u, i) => <span key={u.model}>{i > 0 && "; "}<Mono>{u.model}</Mono> ({int(u.items)} items by <Mono>{u.agents.join(", ")}</Mono>)</span>)}.{" "}
          A rate is added to <Mono>config/models.yaml</Mono> by a person, never guessed here.</p>
      )}
      <div className="chart-foot">
        <p className="terms">
          {agents.length > shown.length && <span>{shown.length} of {int(agents.length)} agents drawn, the largest first.</span>}
          <span>How it is estimated<InfoTip label="About the estimate">{r.method.estimate} Its main weakness: {r.method.estimate_weakness}</InfoTip></span>
        </p>
        <span className="links">
          <ViewData id="comparables" title="What the interactive estimate rests on" columns={comparables(e.min_n)} rows={e.comparables} keyOf={(c) => `${c.model}:${c.tier}:${c.bucket}`}
            note="Mean backed cost of pack-loop sessions per model, tier and outcome" label="What it rests on" />
          <ViewData id="estimates" title="Estimated cost of unpriced work" columns={WEEK} rows={rows} keyOf={(g) => `${g.week}:${g.agent}`} note="Per agent and week; estimates are never added to backed dollars" />
        </span>
      </div>
    </Card>
  );
}
