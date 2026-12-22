"use client";
import "./usage.css";
import type { ChartConfiguration } from "chart.js";
import { AppLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { Bars, Dot } from "@/components/marks";
import { Badge, Card, Empty, FoldCard, Grid, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { type ChartSpec, cut } from "@/lib/charts";
import { int, money } from "@/lib/format";
import { token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { day, laneLabel, modelLabel, modelToken, ofCap, RANGES, share } from "./format";
import { MeterRow } from "@/components/marks";
import { RangeHead, useRange } from "./parts";

type Models = Json<"/audit/usage/models.json">;
type Panel = Models["providers"][number];
type Spend = Models["spend_by_provider"];
type Counts = Spend["providers"][number]["this"];
/** One model's two months, with its provider: a row of the chart and of the table behind it. */
type Row = { provider: string; model: string; now: Counts; last: Counts };

const months = (sp: Spend): Row[] => sp.providers.flatMap((p) => p.models.map((m) => ({ provider: p.label, model: m.model, now: m.this, last: m.last })));
const counts = (key: string, label: string, of: (r: Row) => Counts): Column<Row>[] => [
  { key: `${key}_cost`, label: `Spend, ${label}`, num: true, value: (r) => of(r).cost, render: (r) => money(of(r).cost) },
  { key: `${key}_calls`, label: `Calls, ${label}`, num: true, value: (r) => of(r).calls },
  { key: `${key}_input_tokens`, label: `Input tokens, ${label}`, num: true, value: (r) => of(r).input_tokens },
  { key: `${key}_output_tokens`, label: `Output tokens, ${label}`, num: true, value: (r) => of(r).output_tokens },
];
const MONTHS: Column<Row>[] = [
  { key: "provider", label: "Provider" },
  { key: "model", label: "Model", render: (r) => <><Dot token={modelToken(r.model)} />{r.model}</> },
  ...counts("this", "this month", (r) => r.now), ...counts("last", "last month", (r) => r.last),
];

const ROW = 40;
/** This budget month against the last, per model: two bars a model, both in the model's colour, last month's faded. */
function monthsChart(rows: Row[]): ChartSpec {
  const make = (): ChartConfiguration => {
    const colours = rows.map((r) => token(modelToken(r.model)));
    return {
      type: "bar",
      data: {
        labels: rows.map((r) => modelLabel(r.model)),
        datasets: [
          { label: "This month", data: rows.map((r) => r.now.cost), backgroundColor: colours, borderRadius: 4, barPercentage: 0.9, categoryPercentage: 0.75 },
          { label: "Last month", data: rows.map((r) => r.last.cost), backgroundColor: colours.map((c) => `${c}59`), borderRadius: 4, barPercentage: 0.9, categoryPercentage: 0.75 },
        ],
      },
      options: {
        indexAxis: "y",
        interaction: { mode: "index", axis: "y", intersect: false },
        scales: {
          x: { beginAtZero: true, border: { display: false }, ticks: { maxTicksLimit: 6, callback: (v) => `$${Number(v).toLocaleString()}` } },
          y: { grid: { display: false }, ticks: { autoSkip: false, callback(v) { return cut(this.getLabelForValue(Number(v)), this.chart.width < 480 ? 18 : 40); } } },
        },
        plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c) => ` ${c.dataset.label}: ${money(c.parsed.x)}` } } },
      },
    };
  };
  return { key: `months:${JSON.stringify(rows)}`, make, height: rows.length * ROW + 40 };
}

function Months({ sp }: { sp: Spend }) {
  const rows = months(sp).filter((r) => r.now.cost > 0 || r.last.cost > 0 || r.now.calls > 0 || r.last.calls > 0).sort((a, b) => b.now.cost - a.now.cost || b.last.cost - a.last.cost);
  const now = sp.months["this"], last = sp.months["last"];
  const totals = { now: sp.totals["this"]?.cost ?? 0, last: sp.totals["last"]?.cost ?? 0 };
  return (
    <ChartCard span={8} title="This month against last, per model" term="budget_month" empty="No model has been called in either month."
      hint={<>Every profile, whatever the range above{now && last && <>: from {day(now.start)}, against {day(last.start)} to {day(now.start)}</>}. Which agent spent it: <AppLink href="/ui/usage/agents">by agent</AppLink>.</>}
      label={`Spend per model, this budget month against the last: ${money(totals.now)} so far against ${money(totals.last)}`}
      chart={monthsChart(rows)}
      data={{ id: "months", columns: MONTHS, rows, keyOf: (r) => `${r.provider}:${r.model}`, note: "US dollars, calls and tokens per model, both budget months" }}>
      <span className="legend inline">
        <span><i className="solid" />This month, <b>{money(totals.now)}</b> so far</span>
        <span><i className="faded" />Last month, <b>{money(totals.last)}</b></span>
      </span>
    </ChartCard>
  );
}

function Share({ models }: { models: Models["models"] }) {
  const rows = models.filter((m) => m.cost > 0);
  const total = rows.reduce((a, m) => a + m.cost, 0);
  if (!rows.length) return <Empty>No spend recorded in this range yet.</Empty>;
  return (
    <>
      <Bars rows={rows.map((m) => ({ key: m.model, label: modelLabel(m.model), value: m.cost, token: modelToken(m.model), amount: <>{money(m.cost)} · {share(m.cost, total)}</> }))} />
      <p><b>{money(total)}</b> total</p>
    </>
  );
}

type Model = Panel["models"][number];
const MODEL: Column<Model>[] = [
  { key: "model", label: "Model", render: (m) => <><Dot token={modelToken(m.model)} />{m.model}</> },
  { key: "calls", label: "Calls", num: true },
  { key: "input_tokens", label: "Input tokens", num: true },
  { key: "output_tokens", label: "Output tokens", num: true },
  { key: "cost", label: "Spend", num: true, render: (m) => money(m.cost) },
];

function Provider({ p, span, range }: { p: Panel; span: 6 | 12; range: string }) {
  const lanes = Object.keys(p.lanes);
  const over = p.cap != null && p.month.cost >= p.cap;
  return (
    <FoldCard panel={`provider-${p.id}`} span={span} title={
      <span className="provider-head">{p.label}
        <span className="meta">{money(p.month.cost)}{p.cap == null ? " · no cap" : ` of ${money(p.cap)} cap`} this month · {int(p.month.calls)} calls</span>
        {p.free_tier && <Badge>free tier</Badge>}
        {!p.key_set && <span className="status warn">{p.key_env} not set</span>}
        {p.key_source === "shared" && p.own_key_env && <span className="status warn" title="Other suite services bill the same key">shared key: set {p.own_key_env}</span>}
      </span>}>
      {p.cap != null && (
        // a cap of $0 is reached by any spend, and by none: a full bar, never the empty one a share of nothing draws
        <MeterRow name="This budget month, against the cap" value={p.cap > 0 ? p.month.cost : 1} of={p.cap > 0 ? p.cap : 1} tone={over ? "critical" : undefined}
          said={<>{over && <span className="status critical">at the cap · </span>}{ofCap(p.month.cost, p.cap)} of {money(p.cap)}</>}
          label={`${p.label}: ${money(p.month.cost)} of the ${money(p.cap)} cap spent this budget month`} />
      )}
      <dl className="facts">
        <div><dt>Calls today</dt><dd>{int(p.today_calls)}</dd></div>
        <div><dt>Calls, {range}</dt><dd>{int(p.range.calls)}</dd></div>
        <div><dt>Tokens in / out</dt><dd>{int(p.range.input_tokens)} / {int(p.range.output_tokens)}</dd></div>
        <div><dt>Last used</dt><dd>{p.last_used ? `${p.last_used.replace("T", " ").slice(0, 16)} server time` : "never"}</dd></div>
      </dl>
      <div className="chart-foot">
        <p>Lanes, {range}: {lanes.map(laneLabel).join(", ") || "none"}.{p.id === "anthropic" && p.cap != null && <> The cap also counts manual entries, which are not in the spend above: what is left is on <AppLink href="/ui/usage">Budget</AppLink>.</>}</p>
        {!!p.models.length && <ViewData id={`provider-${p.id}`} title={`${p.label}: models, ${range}`} columns={MODEL} rows={p.models} keyOf={(m) => m.model} label="View models" />}
      </div>
    </FoldCard>
  );
}

export function ModelsPage() {
  const [range, setRange] = useRange();
  const { data, error } = useApi("/audit/usage/models.json", { query: { range } }, { poll: 60_000 });
  return (
    <div className="usage">
      <RangeHead title="Spend by model" data={data} range={range} setRange={setRange} />
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <Grid>
            <Months sp={data.spend_by_provider} />
            <Card span={4} title="Share by model" hint={`Of the spend in the selected range (${RANGES[range].toLowerCase()}).`}><Share models={data.models} /></Card>
            {data.providers.map((p) => <Provider key={p.id} p={p} span={data.providers.length === 1 ? 12 : 6} range={RANGES[range].toLowerCase()} />)}
          </Grid>
        </>
      )}
    </div>
  );
}
