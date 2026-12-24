"use client";
import { useState } from "react";
import "./cost.css";
import { AppLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { Bars } from "@/components/marks";
import { type Part, StackBar } from "@/components/StackBar";
import { Card, FoldCard, Grid, InfoTip, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { useApi } from "@/lib/api";
import { dotInterval, rankedBars } from "@/lib/charts";
import { ago, int, money, pct, plural, tierLevel, words } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { neutral, packStatus, series, status } from "@/lib/palette";
import { type Column, type Direction, sortRows } from "@/lib/table";
import { olderThan } from "../night/age";
import { modelLabel } from "../usage/format";
import { Axis, ceilNice, IntervalMark, MeterRow } from "@/components/marks";
import { Estimates } from "./Estimates";
import { SizeCards } from "./Sizes";
import { dash, est, high, type Interval, low, Mono, type Report, usd, work, WORKS } from "./parts";

const dollars = (n: number) => `$${n.toLocaleString()}`;
/** "$1.27 ($1.20 to $1.40)"; an interval with no upper bound says so. */
const ranged = (x: number | null | undefined, i: Interval, as: (n: number) => string) =>
  (x == null ? "not measured" : `${as(x)}${low(i) == null ? "" : ` (${as(low(i) ?? 0)} to ${high(i) == null ? "no upper bound" : as(high(i) ?? 0)})`}`);

/** Whether any session has a backed cost: with none, what they cost is unknown, never $0. */
const anyPriced = (r: Report) => r.efficiency.some((x) => x.action_type !== "interactive" && x.priced > 0);

function Headline({ r }: { r: Report }) {
  const sessions = r.efficiency.filter((x) => x.action_type === "session");
  const n = sessions.reduce((a, x) => a + x.n, 0);
  const ok = sessions.reduce((a, x) => a + x.resolved + x.correct_verdict, 0);
  const interactive = r.estimates.by_agent_week.reduce((a, g) => a + g.interactive_estimate_usd, 0);
  const priced = anyPriced(r);
  const verdicts = r.cheaper_model.filter((c) => !c.verdict.startsWith("insufficient")).length;
  return (
    <Grid label="Headline numbers">
      <Kpi label="Pack-loop sessions" term="pack_loop" value={int(n)} note={`${pct(n ? ok / n : null)} ended in a fix or a verdict that stood`} />
      <Kpi label="Session spend on record" term="backed_cost" value={priced ? money(r.waste.session_usd) : "—"}
        note={priced ? `${money(r.waste.wasted_usd)} (${pct(r.waste.wasted_share)}) achieved nothing` : "no session has a backed cost"} />
      <Kpi label="Model pairs with a verdict" term="cheaper_model" value={`${verdicts} of ${r.cheaper_model.length}`} note="the rest have too few sessions to tell" />
      <Kpi label="Interactive work, estimated" term="interactive_unit" value={r.estimates.units_estimated ? money(interactive) : "—"}
        note={`${int(r.estimates.units_estimated)} of ${int(r.estimates.units)} units, at API prices; not money spent`} />
    </Grid>
  );
}

// ── cost per successful outcome ─────────────────────────────────────────

type Cell = Report["efficiency"][number];
// resolved is the pack state's green, as on every page; only "nothing" is waste, and takes the warning colour wherever
// it is drawn
const NOTHING = status("warn");
const OUTCOMES: Part[] = [
  { key: "resolved", label: "Resolved", color: packStatus("resolved") },
  { key: "correct_verdict", label: "Correct verdict", color: series(6) },
  { key: "nothing", label: "Nothing", color: NOTHING },
];

const EFFICIENCY: Column<Cell>[] = [
  { key: "action_type", label: "Work", render: (x) => work(x.action_type) },
  { key: "model", label: "Model", render: (x) => (x.model ? <Mono>{x.model}</Mono> : dash) },
  { key: "tier", label: "Tier", term: "tier", first: "desc", sort: (x) => tierLevel(x.tier) },
  { key: "n", label: "n", num: true, info: "How many sessions, or units of interactive work, ended in the window." },
  { key: "resolved", label: "Resolved", num: true, term: "resolved" },
  { key: "correct_verdict", label: "Correct verdict", num: true, term: "correct_verdict" },
  { key: "nothing", label: "Nothing", num: true, term: "outcome_nothing" },
  { key: "success_share", label: "Success", num: true, term: "success_share", render: (x) => pct(x.success_share) },
  { key: "success_low", label: "Success, low", num: true, term: "interval", value: (x) => low(x.success_interval), render: (x) => pct(low(x.success_interval)) },
  { key: "success_high", label: "Success, high", num: true, value: (x) => high(x.success_interval), render: (x) => pct(high(x.success_interval)) },
  { key: "usd_per_success", label: "$ / success", num: true, term: "cost_per_success", render: (x) => usd(x.usd_per_success) },
  { key: "usd_per_success_low", label: "$ / success, low", num: true, value: (x) => low(x.usd_per_success_interval), render: (x) => usd(low(x.usd_per_success_interval)) },
  { key: "usd_per_success_high", label: "$ / success, high", num: true, value: (x) => high(x.usd_per_success_interval),
    render: (x) => (low(x.usd_per_success_interval) != null && high(x.usd_per_success_interval) == null ? "no upper bound" : usd(high(x.usd_per_success_interval))) },
  { key: "priced", label: "Priced", num: true, term: "priced" },
  { key: "priced_share", label: "Priced share", num: true, render: (x) => pct(x.priced_share) },
  { key: "usd", label: "Backed $", num: true, term: "backed_cost", render: (x) => usd(x.usd) },
  { key: "mean_usd", label: "Mean $", num: true, info: "Backed cost divided by the priced sessions.", render: (x) => usd(x.mean_usd) },
  { key: "tokens_in", label: "Tokens in", num: true },
  { key: "tokens_out", label: "Tokens out", num: true },
  { key: "tokens_per_success", label: "Tokens / success", num: true },
  { key: "usd_estimate", label: "Estimated $", num: true, term: "estimated_cost", render: (x) => est(x.usd_estimate) },
  { key: "estimate_per_success", label: "Estimated $ / success", num: true, render: (x) => est(x.estimate_per_success) },
];

const FILTER = { work: "" };
// The orders the lines can take: each is one of EFFICIENCY's columns, sorted as a table would sort it.
const ORDERS: { key: string; dir: Direction; label: string }[] = [
  { key: "model", dir: "asc", label: "model" }, { key: "n", dir: "desc", label: "n, most first" },
  { key: "success_share", dir: "desc", label: "success, highest first" }, { key: "usd_per_success", dir: "asc", label: "$ per success, cheapest first" },
];

function EfficiencyRow({ x, top }: { x: Cell; top: number }) {
  const model = x.model ? modelLabel(x.model) : "no model", tier = x.tier ? `${x.tier.toLowerCase()} tier` : "no tier";
  return (
    <div className="row" role="listitem">
      <div className="who"><Mono>{model}</Mono> <span className="muted">{tier} · n {int(x.n)}</span></div>
      <div className="cell" data-cap="Outcomes"><StackBar parts={OUTCOMES} counts={{ resolved: x.resolved, correct_verdict: x.correct_verdict, nothing: x.nothing }} /></div>
      <div className="cell measure" data-cap="Success">
        <IntervalMark value={x.success_share} lower={low(x.success_interval)} upper={high(x.success_interval)} max={1}
          label={`${model}, ${tier}: success ${ranged(x.success_share, x.success_interval, (n) => pct(n))}, n ${int(x.n)}`} />
        <span className="figure">{pct(x.success_share)}</span>
      </div>
      <div className="cell measure" data-cap="$ per success">
        {x.usd_per_success != null ? (
          <>
            <IntervalMark value={x.usd_per_success} lower={low(x.usd_per_success_interval)} upper={high(x.usd_per_success_interval)} max={top}
              label={`${model}, ${tier}: ${ranged(x.usd_per_success, x.usd_per_success_interval, money)} of backed cost per success`} />
            <span className="figure">{money(x.usd_per_success)}</span>
          </>
        ) : (
          // no backed cost is unknown, never $0; an estimate stays in words, off the axis of backed money
          <span className="muted why">{x.priced ? "no success to divide by" : "not priced"}{x.estimate_per_success != null && <> · about {money(x.estimate_per_success)} est.</>}</span>
        )}
      </div>
    </div>
  );
}

function EfficiencyCard({ r }: { r: Report }) {
  const { state, set } = useUrlState(FILTER);
  const kinds = [...new Set(r.efficiency.map((x) => x.action_type))];
  const kind = kinds.includes(state.work) ? state.work : kinds[0] ?? "";
  const rows = r.efficiency.filter((x) => x.action_type === kind);
  const [order, setOrder] = useState("");
  // the scale ends just past the dearest success: an interval from a handful of successes can reach many times
  // further, and would press every dot against zero. Such an interval fades off the scale's end.
  const most = Math.max(0, ...r.efficiency.map((x) => x.usd_per_success ?? 0));
  const top = ceilNice(most);
  return (
    <Card title="Cost per successful outcome" term="cost_per_success"
      hint={<>One line per model and risk tier: how its work ended, the share that succeeded, and what a success cost in backed money. Server jobs (scan, wiki, evals) have no outcome here: see <a href="#lanes">lanes with no outcome measure</a>.</>}>
      {!r.efficiency.length ? <p className="muted">no work ended in this window</p> : (
        <>
          <div className="toolbar">
            <div role="group" aria-label="Kind of work" className="filters">
              {kinds.map((k) => (
                <button key={k} type="button" aria-pressed={k === kind} onClick={() => set({ work: k === kinds[0] ? "" : k })}>
                  {WORKS[k] ?? words(k)} ({int(r.efficiency.filter((x) => x.action_type === k).length)})
                </button>
              ))}
            </div>
            <label className="sort-by">Sort by{" "}
              <select value={order} onChange={(e) => setOrder(e.target.value)}>
                <option value="">the order given</option>
                {ORDERS.map((o) => <option key={o.key} value={o.key}>{o.label}</option>)}
              </select>
            </label>
            {r.definitions[kind] && <span className="muted counts-as">Success: {r.definitions[kind]}</span>}
          </div>
          <div className="legend" aria-hidden="true">{OUTCOMES.map((p) => <span key={p.key}><i style={{ background: `var(${p.color})` }} />{p.label}</span>)}</div>
          <div className="eff" role="list" aria-label={`Cost per successful outcome, ${WORKS[kind] ?? words(kind)}`}>
            <div className="row head" aria-hidden="true">
              <div>Model, tier</div>
              <div>Outcomes</div>
              <div>Success, with its interval<Axis ticks={[0, 0.5, 1]} max={1} format={(n) => pct(n)} /></div>
              {/* with nothing priced there is no scale to draw: no figure, not even a $0 */}
              <div>$ per success, backed{most > 0 && <Axis ticks={[0, top / 2, top]} max={top} format={dollars} />}</div>
            </div>
            {sortRows(EFFICIENCY, rows, ORDERS.find((o) => o.key === order) ?? null).map((x) => <EfficiencyRow key={`${x.model}:${x.tier}`} x={x} top={top} />)}
          </div>
        </>
      )}
      <div className="chart-foot">
        <p className="terms">
          <span>Correct verdict<InfoTip term="correct_verdict" label="About correct verdict" /></span>
          <span>Nothing<InfoTip term="outcome_nothing" label="About nothing" /></span>
          <span>Intervals<InfoTip label="About the intervals">{r.method.intervals}</InfoTip></span>
        </p>
        <ViewData id="efficiency" title="Cost per successful outcome" columns={EFFICIENCY} rows={r.efficiency} keyOf={(x) => `${x.action_type}:${x.model}:${x.tier}`}
          note="Every kind of work; estimates are never added to backed dollars" />
      </div>
    </Card>
  );
}

// ── waste ───────────────────────────────────────────────────────────────

type Waste = Report["waste"];
type Cause = Waste["by_cause"][number];
const CAUSE: Column<Cause>[] = [
  { key: "cause", label: "Cause", wide: true, info: "The session's own error, the blocking feedback it left, or the patch check's outcome and its cause." },
  { key: "sessions", label: "Sessions", num: true },
  { key: "usd", label: "Backed $", num: true, term: "backed_cost", render: (g) => usd(g.usd) },
  { key: "priced", label: "Priced", num: true, term: "priced" },
  { key: "units", label: "Interactive units", num: true, term: "interactive_unit" },
  { key: "usd_estimate", label: "Estimated $", num: true, term: "estimated_cost", render: (g) => est(g.usd_estimate) },
];

function WasteCard({ w, priced }: { w: Waste; priced: boolean }) {
  return (
    <Card span={5} title="Waste: spend that achieved nothing" term="outcome_nothing" hint="A wontfix that stood is a correct outcome and is not counted here.">
      <div className="stack">
        <MeterRow name="Backed session spend" value={priced ? w.wasted_usd : null} of={w.session_usd} tone="warn"
          said={priced ? <><b>{money(w.wasted_usd)}</b> of {money(w.session_usd)} · {pct(w.wasted_share)}</> : "none has a backed cost"}
          label={priced ? `${pct(w.wasted_share)} of backed session spend achieved nothing` : "No session has a backed cost: the wasted share is unknown"} />
        <MeterRow name="Sessions" value={w.wasted_sessions} of={w.sessions} tone="warn" said={<><b>{int(w.wasted_sessions)}</b> of {int(w.sessions)} ended in nothing</>}
          label={`${int(w.wasted_sessions)} of ${int(w.sessions)} sessions ended in nothing`} />
      </div>
      <h3>Skipped before any spend<InfoTip term="preflight" label="About the pre-flight" /></h3>
      {!w.preflight_skips.length ? <p className="muted">the pre-flight skipped nothing in this window</p>
        : <Bars rows={w.preflight_skips.map((g) => ({ key: g.reason, label: words(g.reason), value: g.skipped, token: neutral(), amount: plural(g.skipped, "pick") }))} />}
    </Card>
  );
}

function CausesCard({ w }: { w: Waste }) {
  const title = "What the wasted work ended in", hint = "Sessions that ended in nothing, by cause, most often first. Their cost is behind “View data”.";
  const info = "Grouped by the session's own error, the blocking feedback it left, or the patch check's outcome. Interactive units are estimates and are counted apart from sessions.";
  const data = { id: "causes", columns: CAUSE, rows: w.by_cause, keyOf: (g: Cause) => g.cause };
  const drawn = w.by_cause.filter((g) => g.sessions > 0);
  // every cause is interactive work's: there is no session to draw, and a chart with no bars says nothing
  if (w.by_cause.length && !drawn.length) {
    return (
      <Card span={7} title={title} hint={hint} info={info}>
        <p className="muted">no session ended in nothing; the interactive units that did are in the data</p>
        <div className="chart-foot"><div /><ViewData title={title} {...data} /></div>
      </Card>
    );
  }
  return (
    <ChartCard span={7} title={title} hint={hint} info={info} label="Sessions that ended in nothing, by cause" empty="no work ended in nothing"
      chart={rankedBars({ rows: drawn.map((g) => ({ label: g.cause, value: g.sessions, colour: NOTHING })), top: 10, format: int })} data={data} />
  );
}

type Rule = Waste["rule_outcomes"][number];
const RULE: Column<Rule>[] = [
  { key: "rule", label: "Rule", render: (g) => <Mono>{g.rule}</Mono> },
  { key: "wontfix_share", label: "Wontfix share", num: true, term: "wontfix_share", render: (g) => pct(g.wontfix_share) },
  { key: "low", label: "Low", num: true, term: "interval", value: (g) => low(g.wontfix_interval), render: (g) => pct(low(g.wontfix_interval)) },
  { key: "high", label: "High", num: true, value: (g) => high(g.wontfix_interval), render: (g) => pct(high(g.wontfix_interval)) },
  { key: "open", label: "Open now", num: true, info: "Packs of this rule still open: the sessions it has yet to cost." },
  { key: "closed", label: "Closed", num: true },
  { key: "wontfix", label: "Wontfix", num: true, term: "wontfix" },
  { key: "resolved", label: "Resolved", num: true, term: "resolved" },
];
const RULES_SHOWN = 12;

const RulesCard = ({ rows }: { rows: Rule[] }) => (
  <ChartCard span={6} title="Scanner rules judged wrong most often" term="wontfix_share"
    hint="All time, every repo: the share of each rule's closed packs that were closed wontfix. Rules still in the scans, the surest first; n is its closed packs."
    label="Wontfix share per scanner rule, with its interval" empty="no rule has enough closed packs"
    chart={dotInterval({ rows: rows.slice(0, RULES_SHOWN).map((g) => ({ label: g.rule, rate: g.wontfix_share, lower: low(g.wontfix_interval), upper: high(g.wontfix_interval), n: g.closed })), max: 1, colour: NOTHING })}
    data={{ id: "rules", columns: RULE, rows, keyOf: (g) => g.rule, note: "Ordered by the interval's lower bound: an accuracy measure, not a cost" }}>
    {rows.length > RULES_SHOWN && <p>{RULES_SHOWN} of {int(rows.length)} rules drawn; the rest are in the data.</p>}
  </ChartCard>
);

type Repeat = Waste["repeat_offenders"][number];
const REPEAT: Column<Repeat>[] = [
  { key: "rule", label: "Rule", render: (g) => <Mono>{g.rule}</Mono> },
  { key: "repo", label: "Repo" },
  { key: "excluded_now", label: "Excluded now", term: "excluded_rule", render: (g) => (g.excluded_now ? "yes" : <b>no</b>) },
  { key: "sessions", label: "Sessions", num: true },
  { key: "units", label: "Units", num: true, term: "interactive_unit" },
  { key: "wontfix", label: "Wontfix", num: true, term: "wontfix" },
  { key: "resolved", label: "Resolved", num: true, info: "A rule whose repeats also resolved packs is not a safe one to skip." },
  { key: "nothing", label: "Nothing", num: true, term: "outcome_nothing" },
  { key: "usd", label: "Backed $", num: true, term: "backed_cost", render: (g) => usd(g.usd) },
  { key: "usd_estimate", label: "Estimated $", num: true, term: "estimated_cost", render: (g) => est(g.usd_estimate) },
  { key: "packs_wontfix", label: "Packs wontfix", num: true },
  { key: "packs", label: "Packs", num: true },
];
const REPEATS_SHOWN = 8;

function RepeatsCard({ rows }: { rows: Repeat[] }) {
  return (
    <Card span={6} title="Rules worked again after a wontfix" term="repeat_offender"
      hint="Sessions and units of interactive work spent on a scanner rule after a sibling pack in the same repo was already closed wontfix, most often first.">
      {!rows.length ? <p className="muted">no rule was worked again after a wontfix</p> : (
        <Bars rows={rows.slice(0, REPEATS_SHOWN).map((g) => ({
          key: `${g.rule}:${g.repo}`, value: g.sessions + g.units, token: g.excluded_now ? neutral() : NOTHING,
          label: <><Mono>{g.rule}</Mono>{g.repo && <> · {g.repo}</>} {g.excluded_now ? <span className="muted">excluded now</span> : <span className="status warn">still scanned</span>}</>,
          amount: <>{[g.sessions ? plural(g.sessions, "session") : "", g.units ? plural(g.units, "unit") : ""].filter(Boolean).join(" · ") || "none"}{g.usd != null && <> · {money(g.usd)}</>}</>,
        }))} />
      )}
      <div className="chart-foot">
        <p>{rows.length > REPEATS_SHOWN && <>{REPEATS_SHOWN} of {int(rows.length)} shown. </>}Curate in <Mono>config/semgrep_exclude.yaml</Mono>.</p>
        <ViewData id="repeats" title="Rules worked again after a wontfix" columns={REPEAT} rows={rows} keyOf={(g) => `${g.rule}:${g.repo}`} />
      </div>
    </Card>
  );
}

// ── cheaper model ───────────────────────────────────────────────────────

type Pair = Report["cheaper_model"][number];
const tone = (v: string) => (v.startsWith("cheaper model holds") ? "ok" : v.startsWith("cheaper model loses") ? "critical" : "warn");
/** The observed difference in success share, cheaper minus dearer: where the interval's dot sits. */
const diff = (c: Pair) => (c.cheaper_side.success_share == null || c.dearer_side.success_share == null ? null : c.cheaper_side.success_share - c.dearer_side.success_share);
const points = (x: number) => `${x > 0 ? "+" : x < 0 ? "−" : ""}${Math.abs(x * 100).toFixed(0)} pts`;
const pointsOr = (x: number | null) => (x == null ? dash : points(x));

const PAIR: Column<Pair>[] = [
  { key: "action_type", label: "Work", render: (c) => work(c.action_type) },
  { key: "tier", label: "Tier", term: "tier", first: "desc", sort: (x) => tierLevel(x.tier) },
  { key: "cheaper", label: "Cheaper", render: (c) => <Mono>{c.cheaper}</Mono> },
  { key: "dearer", label: "Dearer", render: (c) => <Mono>{c.dearer}</Mono> },
  { key: "price_ratio", label: "Price ratio", num: true, info: "The cheaper model's list input price divided by the dearer one's: below 1, and the smaller it is, the more the cheaper model saves." },
  { key: "design", label: "Design", term: "comparison_design" },
  { key: "verdict", label: "Verdict", wide: true, term: "cheaper_model" },
  { key: "n_needed", label: "n needed per model", num: true, info: "The sessions each model needs before a difference the size of the margin could be told from chance." },
  { key: "diff_low", label: "Success difference, low", num: true, term: "interval", value: (c) => low(c.success_diff_interval), render: (c) => pointsOr(low(c.success_diff_interval)) },
  { key: "diff_high", label: "Success difference, high", num: true, value: (c) => high(c.success_diff_interval), render: (c) => pointsOr(high(c.success_diff_interval)) },
  { key: "cheaper_n", label: "n, cheaper", num: true, value: (c) => c.cheaper_side.n },
  { key: "dearer_n", label: "n, dearer", num: true, value: (c) => c.dearer_side.n },
  { key: "cheaper_success", label: "Success, cheaper", num: true, term: "success_share", value: (c) => c.cheaper_side.success_share, render: (c) => pct(c.cheaper_side.success_share) },
  { key: "dearer_success", label: "Success, dearer", num: true, value: (c) => c.dearer_side.success_share, render: (c) => pct(c.dearer_side.success_share) },
  { key: "cheaper_resolved", label: "Resolved, cheaper", num: true, value: (c) => c.cheaper_side.resolved_share, render: (c) => pct(c.cheaper_side.resolved_share) },
  { key: "dearer_resolved", label: "Resolved, dearer", num: true, value: (c) => c.dearer_side.resolved_share, render: (c) => pct(c.dearer_side.resolved_share) },
  { key: "cheaper_usd", label: "$ / success, cheaper", num: true, term: "cost_per_success", value: (c) => c.cheaper_side.usd_per_success, render: (c) => usd(c.cheaper_side.usd_per_success) },
  { key: "dearer_usd", label: "$ / success, dearer", num: true, value: (c) => c.dearer_side.usd_per_success, render: (c) => usd(c.dearer_side.usd_per_success) },
];

function CheaperCard({ r }: { r: Report }) {
  const rows = r.cheaper_model;
  // the scale reaches the widest interval, both ways alike, so no difference is in the middle
  const widest = Math.max(0, ...rows.flatMap((c) => [low(c.success_diff_interval), high(c.success_diff_interval), diff(c)].map((x) => Math.abs(x ?? 0))));
  const reach = Math.min(1, Math.max(0.2, Math.ceil(widest * 10 - 1e-9) / 10));
  return (
    <Card title="Cheaper-model candidates" term="cheaper_model"
      hint={<>The cheaper model&apos;s success share minus the dearer one&apos;s, with its interval around the line of no difference. The verdict is the server&apos;s<InfoTip label="About the verdict">{r.method.verdict}</InfoTip>. Interactive work and estimates are never compared. The trials themselves: <AppLink href="/ui/trust/comparisons">comparisons</AppLink>.</>}>
      {!rows.length ? <p className="muted">no model pair has worked comparable actions</p> : (
        <div className="forest" role="list" aria-label="Cheaper against dearer model, difference in success share">
          <div className="row head" aria-hidden="true">
            <div>Cheaper vs dearer</div>
            <div><span className="sides"><span>← cheaper does worse</span><span>cheaper does better →</span></span><Axis ticks={[-reach, 0, reach]} min={-reach} max={reach} format={(n) => (n ? points(n) : "0")} /></div>
            <div>Verdict</div>
          </div>
          {rows.map((c) => {
            const d = diff(c), lo = low(c.success_diff_interval), hi = high(c.success_diff_interval);
            return (
              <div className="row" role="listitem" key={`${c.action_type}:${c.tier}:${c.cheaper}:${c.dearer}`}>
                <div className="who">
                  <Mono>{modelLabel(c.cheaper)}</Mono> vs <Mono>{modelLabel(c.dearer)}</Mono>
                  <div className="muted">{work(c.action_type)} · {c.tier ? `${c.tier.toLowerCase()} tier` : "no tier"} · price ×{c.price_ratio} · {c.design}</div>
                </div>
                <div className="cell">
                  {lo == null || hi == null ? <span className="muted why">no interval: too few sessions{d != null && <> (observed {points(d)})</>}</span> : (
                    <IntervalMark value={d} lower={lo} upper={hi} min={-reach} max={reach} zero colour={neutral()}
                      label={`${c.cheaper} against ${c.dearer}: ${d == null ? "" : `${points(d)} observed, `}interval ${points(lo)} to ${points(hi)}`} />
                  )}
                </div>
                <div className="verdict">
                  <span className={`status ${tone(c.verdict)}`}>{c.verdict}</span>
                  <div className="muted">n {int(c.cheaper_side.n)} vs {int(c.dearer_side.n)} · needs {int(c.n_needed)} per model</div>
                  {/* the verdict is the worse of two measures and the plot draws one: when the other decided, say so, or
                      the verdict reads as a claim about the interval beside it */}
                  {c.verdict !== c.verdict_success && (
                    <div className="muted">decided by the resolved share{low(c.resolved_diff_interval) != null && high(c.resolved_diff_interval) != null
                      && <> ({points(low(c.resolved_diff_interval) ?? 0)} to {points(high(c.resolved_diff_interval) ?? 0)})</>}, not the success share drawn here, which alone reads: {c.verdict_success}</div>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
      <div className="chart-foot">
        <p className="terms"><span>Randomised or observational<InfoTip term="comparison_design" label="About the design" /></span></p>
        <ViewData id="cheaper" title="Cheaper-model candidates" columns={PAIR} rows={rows} keyOf={(c) => `${c.action_type}:${c.tier}:${c.cheaper}:${c.dearer}`}
          note="Differences are cheaper minus dearer, as shares" />
      </div>
    </Card>
  );
}

// ── lanes, basis ────────────────────────────────────────────────────────

type Lane = Report["lanes_without_outcome"][number];
const LANE: Column<Lane>[] = [
  { key: "action_type", label: "Work" },
  { key: "lanes", label: "Ledger lanes", term: "lane", value: (g) => g.lanes.join(", "), render: (g) => <Mono>{g.lanes.join(", ")}</Mono> },
  { key: "calls", label: "Calls", num: true },
  { key: "usd", label: "Backed $", num: true, term: "backed_cost", render: (g) => usd(g.usd) },
  { key: "by_model", label: "By model", value: (g) => Object.entries(g.by_model).map(([m, v]) => `${m} ${money(v)}`).join("; "),
    render: (g) => Object.entries(g.by_model).map(([m, v]) => <div key={m}><Mono>{m}</Mono> {money(v)}</div>) },
  { key: "measure", label: "Measure", info: "The outcome measure joined to this spend today.", render: (g) => <b>{g.measure}</b> },
  { key: "could_serve", label: "What could serve", wide: true, info: "An existing measure that could become this work's accuracy side. None is invented here." },
];

const LanesCard = ({ rows, readable }: { rows: Lane[]; readable: boolean }) => (
  <Card title={<span id="lanes">Lanes with cost but no outcome measure</span>} term="lane" hint="Spend in the window with nothing to set it against: until a measure is joined, these lanes can't be judged for efficiency.">
    <DataTable columns={LANE} rows={rows} keyOf={(g) => g.action_type} empty={readable ? "no lane spent in this window" : "unknown: the spend ledger could not be read"} />
  </Card>
);

type Corrected = Report["cost_basis"]["sessions"][number];
const CORRECTED: Column<Corrected>[] = [
  { key: "session_id", label: "Session", render: (s) => <Mono>{(s.session_id ?? "").slice(0, 8)}</Mono> },
  { key: "pack_id", label: "Pack", term: "pack", render: (s) => (s.pack_id ? <AppLink href={packUrl(s.pack_id)}>{s.pack_id}</AppLink> : dash) },
  { key: "at", label: "Started", render: (s) => s.at.slice(0, 16).replace("T", " ") },
  { key: "ledger_usd", label: "Ledger $", num: true, info: "What the spend ledger recorded for the session.", render: (s) => money(s.ledger_usd) },
  { key: "run_log_usd", label: "Run log $ (used)", num: true, info: "The session's own total from its run log: the figure this report uses when both exist.", render: (s) => money(s.run_log_usd) },
];

function BasisCard({ b, method: m }: { b: Report["cost_basis"]; method: Report["method"] }) {
  return (
    <FoldCard panel="basis" title="Cost basis and caveats" term="backed_cost" startClosed hint={
      <>{b.rule} {int(b.corrected_sessions)} sessions were costed that way: the ledger said {money(b.ledger_usd)}, the run log {money(b.run_log_usd)}{b.ledger_low_by != null && ` (the ledger ${pct(b.ledger_low_by)} low)`}.</>}>
      <DataTable columns={CORRECTED} rows={b.sessions} keyOf={(s) => `${s.session_id}:${s.at}`} empty="no session needed a correction" />
      <ul className="notes">{[m.intervals, m.verdict, m.estimate, `Weakness of the estimate: ${m.estimate_weakness}`].map((t) => <li key={t}>{t}</li>)}</ul>
    </FoldCard>
  );
}

export function CostPage() {
  const { data: r, error } = useApi("/audit/cost/efficiency.json");
  return (
    <div className="cost">
      <PageHead title="Cost efficiency" sub={r && (
        <>{r.since.slice(0, 10)} to {r.until.slice(0, 10)} UTC · built {ago(r.generated_at)} ({r.generated_at.slice(0, 16).replace("T", " ")} UTC) · <a href="/audit/cost/efficiency.json">JSON</a> · epic <a href="https://github.com/smk762/ai-code-auditor/issues/546">#546</a></>)} />
      <p className="sub">Where token use could be cut without losing accuracy: every cost sits beside an outcome. <b>Cost never moves a trust rank</b>
        <InfoTip label="About cost and trust">No trust or autonomy code reads this page&apos;s data, and nothing here is ranked on cost alone.</InfoTip>.
        {" "}Spend by provider and lane: <AppLink href="/ui/usage">Usage</AppLink>. What each agent may do: <AppLink href="/ui/trust">Trust</AppLink>.</p>
      {!r ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!r.ledger_readable && <p className="err" role="alert">Spend ledger unreadable: only run-log figures are priced.</p>}
          {olderThan(r.generated_at, 36) && <p className="status warn" role="status">⚠ This report was built {ago(r.generated_at)}: the nightly audit should rebuild it every night.</p>}
          <Headline r={r} />
          <Grid>
            <EfficiencyCard r={r} />
            <SizeCards r={r} />
            <WasteCard w={r.waste} priced={anyPriced(r)} />
            <CausesCard w={r.waste} />
            <RulesCard rows={r.waste.rule_outcomes} />
            <RepeatsCard rows={r.waste.repeat_offenders} />
            <CheaperCard r={r} />
            <Estimates r={r} />
            <LanesCard rows={r.lanes_without_outcome} readable={r.ledger_readable} />
            <BasisCard b={r.cost_basis} method={r.method} />
          </Grid>
          <p className="sub">The last {r.window_days} days, as built after the nightly audit (or <Mono>POST /audit/cost/refresh</Mono>). For another window run <Mono>ai-audit cost-efficiency --since &lt;date&gt; --until &lt;date&gt;</Mono> on the host.</p>
        </>
      )}
    </div>
  );
}
