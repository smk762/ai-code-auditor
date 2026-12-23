"use client";
// Every shared piece of the UI kit on one page, over invented numbers: what each looks like, light and dark, and
// the code to copy. The how-to is "Patterns to reuse" in web/README.md; e2e/kit.spec.ts draws them all.
import { ChartCard, ChartRows } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { Axis, Bars, Dot, IntervalMark, Meter, MeterRow, Sparkline } from "@/components/marks";
import { Card, FoldCard, Grid, InfoTip, Kpi, PageHead, Severity } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { divergingBars, dotInterval, rankedBars, stackedBars, timeSeries } from "@/lib/charts";
import { compact, int, money, pct, SEVERITIES } from "@/lib/format";
import { css, DIVERGING, diverging, neutral, packStatus, SEQUENTIAL, series, severity, status, type Token } from "@/lib/palette";
import type { Column } from "@/lib/table";

type Week = { week: string; found: number; fixed: number; gone: number; spend: number; critical: number; high: number; medium: number };
const WEEKS: Week[] = [
  { week: "2 Nov", found: 41, fixed: 22, gone: 9, spend: 18.4, critical: 2, high: 9, medium: 30 },
  { week: "9 Nov", found: 37, fixed: 29, gone: 14, spend: 22.15, critical: 1, high: 11, medium: 25 },
  { week: "16 Nov", found: 52, fixed: 31, gone: 12, spend: 31.9, critical: 4, high: 14, medium: 34 },
  { week: "23 Nov", found: 33, fixed: 35, gone: 21, spend: 27.02, critical: 0, high: 8, medium: 25 },
  { week: "30 Nov", found: 28, fixed: 30, gone: 25, spend: 19.75, critical: 1, high: 6, medium: 21 },
  { week: "7 Dec", found: 24, fixed: 27, gone: 19, spend: 16.3, critical: 0, high: 5, medium: 19 },
];
const WEEK: Column<Week>[] = [
  { key: "week", label: "Week of" },
  { key: "found", label: "Found", num: true, term: "finding" },
  { key: "fixed", label: "Fixed", num: true },
  { key: "gone", label: "Gone", num: true, info: "Findings the next scan no longer reported." },
  { key: "critical", label: "Critical", num: true }, { key: "high", label: "High", num: true }, { key: "medium", label: "Medium", num: true },
  { key: "spend", label: "Spend", num: true, render: (w) => money(w.spend) },
];

type Repo = { repo: string; packs: number; rate: number | null; lower: number | null; upper: number | null; n: number; note: string };
const REPOS: Repo[] = [
  { repo: "forge", packs: 48, rate: 0.82, lower: 0.71, upper: 0.9, n: 61, note: "steady" },
  { repo: "lantern", packs: 31, rate: 0.64, lower: 0.47, upper: 0.78, n: 33, note: "=SUM(A1:A9) is text in a download, never a formula" },
  { repo: "harbour", packs: 22, rate: 0.91, lower: 0.72, upper: 0.98, n: 22, note: "a \"quoted\" note, with a comma" },
  { repo: "orchard", packs: 9, rate: null, lower: null, upper: null, n: 0, note: "" },
  { repo: "tideway-with-a-long-name", packs: 6, rate: 0.5, lower: 0.19, upper: 0.81, n: 6, note: "few packs: a wide interval" },
];
const REPO: Column<Repo>[] = [
  { key: "repo", label: "Repo" },
  { key: "packs", label: "Open packs", num: true, term: "pack" },
  { key: "rate", label: "Resolved", num: true, info: "The share of worked packs that resolved with evidence.", render: (r) => pct(r.rate) },
  { key: "lower", label: "Lower", num: true, render: (r) => pct(r.lower) },
  { key: "upper", label: "Upper", num: true, render: (r) => pct(r.upper) },
  { key: "n", label: "Packs worked", num: true },
  { key: "note", label: "Note", wide: true },
];

const Swatches = ({ name, tokens }: { name: string; tokens: readonly (Token | undefined)[] }) => (
  <p className="kit-swatches"><span>{name}</span>{tokens.map((t, i) => <i key={i} title={t ?? "none"} style={{ background: t && css(t) }} />)}</p>
);

export function KitPage() {
  return (
    <div className="kit">
      <PageHead title="UI kit" sub="The shared pieces, over invented numbers. How to use each: “Patterns to reuse” in web/README.md." />
      <Grid label="Tiles">
        <Kpi label="Open packs" value={int(116)} note="12 in flight" term="pack" />
        <Kpi label="Findings" value={compact(12_940)} note="newest run" term="finding" />
        <Kpi label="Resolved with evidence" value={pct(0.78)} note="of packs worked" info="The share of worked packs whose fix showed its evidence." />
        <Kpi label="Spend" value={money(135.52)} note="this budget month" />
      </Grid>
      <Grid>
        <Card span={6} title="Info tips" term="evidence" hint="An info icon explains a word: point at it, tab to it, or tap it. Escape or a click elsewhere closes it.">
          <p>A pack<InfoTip term="pack" /> is made from a finding<InfoTip term="finding" />, and one that passed without proof stays
            unverified<InfoTip term="unverified" />. A tip can also hold words of the page&apos;s own<InfoTip label="About this example">Like this one: a sentence or two that only this page needs.</InfoTip>.</p>
          <DataTable columns={REPO.slice(0, 3)} rows={REPOS.slice(0, 3)} keyOf={(r) => r.repo} label="Repos, a short table" />
        </Card>
        <FoldCard span={6} panel="kit-marks" title="Small marks" term="severity" hint="For a cell, a line or a card, where a chart would be too much.">
          <Bars rows={REPOS.slice(0, 3).map((r, i) => ({ key: r.repo, label: r.repo, value: r.packs, token: series(i), amount: <>{int(r.packs)} packs</> }))} />
          <p>Trend <Sparkline values={WEEKS.map((w) => w.found)} /> · level <Meter value={3} of={4} steps label="Level 3 of 4" /> 3 of 4
            · share <Meter value={62} of={100} label="62% of the cap" /> 62% · over <Meter value={96} of={100} tone="critical" label="96% of the cap" /> 96%</p>
          <p>{SEVERITIES.map((s) => <span key={s} style={{ marginRight: 12 }}><Severity value={s} /></span>)} <Dot token={neutral()} />other</p>
          <Swatches name="series" tokens={Array.from({ length: 9 }, (_, i) => series(i))} />
          <Swatches name="severity" tokens={SEVERITIES.map(severity)} />
          <Swatches name="status" tokens={[status("ok"), status("warn"), status("critical")]} />
          <Swatches name="sequential" tokens={SEQUENTIAL} />
          <Swatches name="diverging" tokens={[-1, -0.5, -0.2, 0, 0.2, 0.5, 1].map(diverging)} />
        </FoldCard>
        <ChartCard span={6} title="Lines over time" hint="timeSeries: a few measures over time." label="Findings found and fixed per week"
          chart={timeSeries({ labels: WEEKS.map((w) => w.week), series: [{ label: "Found", values: WEEKS.map((w) => w.found) }, { label: "Fixed", values: WEEKS.map((w) => w.fixed) }] })}
          data={{ id: "weeks", columns: WEEK, rows: WEEKS, keyOf: (w) => w.week }} />
        <ChartCard span={6} title="One line, washed" hint="timeSeries with area: one measure." label="Spend per week"
          chart={timeSeries({ labels: WEEKS.map((w) => w.week), series: [{ label: "Spend", values: WEEKS.map((w) => w.spend) }], format: money, area: true })}
          data={{ id: "spend", columns: [WEEK[0]!, WEEK[7]!], rows: WEEKS, keyOf: (w) => w.week }} />
        <ChartCard span={6} title="Stacked bars" hint="stackedBars: parts of a total, here by severity." label="Findings per week, stacked by severity"
          chart={stackedBars({ labels: WEEKS.map((w) => w.week), series: (["critical", "high", "medium"] as const).map((s) => ({ label: s, colour: severity(s), values: WEEKS.map((w) => w[s]) })) })}
          data={{ id: "severity", columns: WEEK, rows: WEEKS, keyOf: (w) => w.week }} />
        <ChartCard span={6} title="Stacked bars, lying down" hint="stackedBars with horizontal: long names get a row each." label="Findings per week, stacked by severity, one row a week"
          chart={stackedBars({ horizontal: true, labels: WEEKS.map((w) => `Week of ${w.week}`), series: (["critical", "high", "medium"] as const).map((s) => ({ label: s, colour: severity(s), values: WEEKS.map((w) => w[s]) })) })}
          data={{ id: "severity-rows", columns: WEEK, rows: WEEKS, keyOf: (w) => w.week }} />
        <ChartCard span={6} title="Ranked bars" hint="rankedBars: one measure, largest first; top folds the tail into Other." label="Open packs per repo, most first"
          chart={rankedBars({ rows: REPOS.map((r) => ({ label: r.repo, value: r.packs })), top: 4 })}
          data={{ id: "repos", columns: REPO, rows: REPOS, keyOf: (r) => r.repo, note: "Invented repos" }} />
        <ChartCard span={6} title="Diverging bars" hint="divergingBars: two opposite amounts around zero." label="Findings new and gone per week"
          chart={divergingBars({ labels: WEEKS.map((w) => w.week), positive: { label: "New", values: WEEKS.map((w) => w.found) }, negative: { label: "Gone", values: WEEKS.map((w) => w.gone) } })}
          data={{ id: "flow", columns: WEEK, rows: WEEKS, keyOf: (w) => w.week }}>
          <p><Dot token={DIVERGING.positive} />more is not worse here, only more</p>
        </ChartCard>
        <ChartCard title="A rate with its interval" hint="dotInterval: the dot is the rate, the bar its interval, n the sample; a dashed line is a value the API names."
          label="Resolved share per repo with its interval" chart={dotInterval({ rows: REPOS.map((r) => ({ label: r.repo, rate: r.rate, lower: r.lower, upper: r.upper, n: r.n })), max: 1, reference: { value: 0.7, label: "Target" } })}
          data={{ id: "rates", columns: REPO, rows: REPOS, keyOf: (r) => r.repo }} />
        <Card span={6} title="Charts in rows" hint="ChartRows: two measures over the same weeks, each on its own axis, one table behind both.">
          <ChartRows
            rows={[
              { title: "Found, by severity", height: 150, label: "Findings per week, stacked by severity",
                chart: stackedBars({ labels: WEEKS.map((w) => w.week), format: int, series: [{ label: "Critical", colour: severity("CRITICAL"), values: WEEKS.map((w) => w.critical) }, { label: "High", colour: severity("HIGH"), values: WEEKS.map((w) => w.high) }, { label: "Medium", colour: severity("MEDIUM"), values: WEEKS.map((w) => w.medium) }] }) },
              { title: <>Spend<InfoTip label="About spend in rows">A second measure gets a second chart, never a second axis.</InfoTip></>, height: 100, label: "Spend per week",
                chart: stackedBars({ labels: WEEKS.map((w) => w.week), format: money, series: [{ label: "Spend", colour: neutral(), values: WEEKS.map((w) => w.spend) }] }) },
            ]}
            data={{ id: "rows", title: "Found and spent per week", columns: WEEK, rows: WEEKS, keyOf: (w) => w.week }}>
            <p>Six weeks, the oldest on the left.</p>
          </ChartRows>
        </Card>
        <Card span={6} title="Marks in a list" hint="IntervalMark under an Axis, a MeterRow (hatched when nothing was read), and a key with a tip in it.">
          <div className="kit-intervals">
            <span /><Axis ticks={[0, 0.5, 1]} max={1} format={(n) => pct(n)} />
            {REPOS.filter((r) => r.rate != null).map((r) => [
              <span key={r.repo}>{r.repo}</span>,
              <IntervalMark key={`${r.repo}:m`} value={r.rate} lower={r.lower} upper={r.upper} max={1} label={`${r.repo}: ${pct(r.rate)} resolved, ${pct(r.lower)} to ${pct(r.upper)}`} />,
            ])}
          </div>
          <MeterRow name="Requests today" value={640} of={1000} said="640 of 1,000" label="640 of 1,000 requests used" more="Resets at midnight." />
          <MeterRow name="Tokens today" value={null} of={null} said="not read yet" label="Token use was not read" />
          <div className="legend" id="kit-key">
            <span><i style={{ background: css(packStatus("todo")) }} />To do</span>
            <span><i style={{ background: css(packStatus("in_flight")) }} />In flight<InfoTip term="in_flight" /></span>
          </div>
        </Card>
        <Card title="A table with its downloads" hint="DataTable on the page: a heading sorts, the box filters. The same columns are behind a link.">
          <DataTable columns={REPO} rows={REPOS} keyOf={(r) => r.repo} label="Repos" filter />
          <div className="chart-foot"><div /><ViewData id="table" title="Repos" columns={REPO} rows={REPOS} keyOf={(r) => r.repo} label="Open as a window, with CSV and JSON" /></div>
        </Card>
      </Grid>
    </div>
  );
}
