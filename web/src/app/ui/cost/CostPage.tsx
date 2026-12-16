"use client";
import "./cost.css";
import { Fragment, type ReactNode } from "react";
import { AppLink } from "@/components/AppLink";
import { Card, FoldCard, Grid, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, money } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { olderThan } from "../night/age";
import { DataTable } from "./DataTable";

type Report = Json<"/audit/cost/efficiency.json">;
type Interval = (number | null)[] | null;

const WORK: Record<string, string> = { session: "Pack-loop session", ci_fix: "CI fix session", interactive: "Interactive (estimated)" };
const BUCKET: Record<string, string> = { resolved: "resolved", correct_verdict: "correct verdict", nothing: "nothing" };
const pct = (x: number | null | undefined) => (x == null ? "—" : `${(x * 100).toFixed(0)}%`);
const dash = <span className="muted">—</span>;
const usd = (x: number | null | undefined) => (x == null ? dash : money(x));
/** An estimate always says so: it is never money spent. */
const est = (x: number | null | undefined) => (x == null ? dash : <>{money(x)} <span className="muted">est.</span></>);
const Mono = ({ children }: { children: ReactNode }) => <span className="mono">{children}</span>;

function Range({ of, as }: { of: Interval; as: (x: number | null) => string }) {
  if (of?.length !== 2) return null;
  const [lo, hi] = of;
  return <span className="muted"> [{as(lo ?? null)}–{hi == null ? "∞" : as(hi)}]</span>;
}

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
      <Kpi label="Pack-loop sessions" value={int(n)} note={`${pct(n ? ok / n : null)} ended resolved or with a verdict that stood`} />
      <Kpi label="Backed session spend" value={priced ? money(r.waste.session_usd) : "—"} note={priced ? `${money(r.waste.wasted_usd)} (${pct(r.waste.wasted_share)}) achieved nothing` : "no session has a backed cost"} />
      <Kpi label="Cheaper-model cells" value={`${verdicts} of ${r.cheaper_model.length}`} note="with enough data for a verdict" />
      <Kpi label="Interactive work, estimated" value={r.estimates.units_estimated ? money(interactive) : "—"} note={`${int(r.estimates.units_estimated)} of ${int(r.estimates.units)} units, at API prices; not money spent`} />
    </Grid>
  );
}

const EfficiencyCard = ({ r }: { r: Report }) => (
  <Card title="Cost per successful outcome" hint={
    <>Per kind of work, model and risk tier. <b>Success</b> is resolved plus correct verdict; only <b>nothing</b> is waste. <b>$ / success</b> uses backed money only (API-billed sessions), with the success share&apos;s 90% interval carried through and the mean cost per action held fixed. <b>Estimated $</b> is never added to backed $: for plan-billed sessions it is Claude Code&apos;s own figure at API prices, for interactive work the method below. Server jobs (scan, wiki, evals) have no outcome here: they are under <a href="#lanes">lanes with no outcome measure</a>.</>}>
    <DataTable cols={["Work", "Model, tier", ["n", "num"], ["Resolved", "num"], ["Correct verdict", "num"], ["Nothing", "num"], ["Success (90%)", "num"], ["$ / success (90%)", "num"], ["Priced", "num"], ["Backed $", "num"], ["Mean $", "num"], ["Tokens / success", "num"], ["Estimated $", "num"]]}
      rows={r.efficiency.map((x) => [
        WORK[x.action_type] ?? x.action_type, <Fragment key="m">{x.model ? <Mono>{x.model}</Mono> : dash}<div className="muted">{x.tier || "no tier"}</div></Fragment>,
        int(x.n), int(x.resolved), int(x.correct_verdict), int(x.nothing),
        <Fragment key="s">{pct(x.success_share)}<Range of={x.success_interval} as={pct} /></Fragment>,
        <Fragment key="c">{usd(x.usd_per_success)}<Range of={x.usd_per_success_interval} as={money} /></Fragment>,
        <Fragment key="p">{int(x.priced)} <span className="muted">({pct(x.priced_share)})</span></Fragment>, usd(x.usd), usd(x.mean_usd),
        x.tokens_per_success ? int(x.tokens_per_success) : dash, est(x.usd_estimate),
      ])} />
    <details><summary>What counts as success</summary>
      <DataTable cols={["Work", ["Definition", "text"]]} rows={Object.entries(r.definitions).map(([k, v]) => [WORK[k] ?? k, v])} />
    </details>
  </Card>
);

function WasteCard({ w, priced }: { w: Report["waste"]; priced: boolean }) {
  return (
    <Card title="Waste: spend that achieved nothing" hint={
      <>{int(w.wasted_sessions)} of {int(w.sessions)} sessions ended in <b>nothing</b>: {priced ? `${money(w.wasted_usd)} of ${money(w.session_usd)} backed` : "none has a backed cost"}. A wontfix that stood is a correct outcome and is not counted here. Grouped by cause (the session&apos;s own error, the blocking feedback it left, or the validate_patch outcome and its cause), ordered by how often. Interactive units are estimates, in their own column.</>}>
      <DataTable cols={[["Cause", "text"], ["Sessions", "num"], ["Backed $", "num"], ["Interactive units", "num"], ["Estimated $", "num"]]} empty="no work ended in nothing"
        rows={w.by_cause.map((g) => [g.cause, int(g.sessions), usd(g.usd), int(g.units), est(g.usd_estimate)])} />

      <h3>Scanner rules worked again after a sibling was closed wontfix</h3>
      <p className="hint">A pack on a scanner rule worked after another pack of the same rule in the same repo had already been closed <Mono>wontfix</Mono>. Most of this ends as a correct verdict, so it isn&apos;t waste above, but it is avoidable spend: the lever is scanner curation (<Mono>config/semgrep_exclude.yaml</Mono>), not the agent. <b>Excluded now</b> says whether the rule is already cut from the scans. A rule whose repeats also resolved packs is not a safe skip. Ordered by how often.</p>
      <DataTable cols={["Rule", "Repo", "Excluded now", ["Sessions", "num"], ["Units", "num"], ["Wontfix", "num"], ["Resolved", "num"], ["Nothing", "num"], ["Backed $", "num"], ["Estimated $", "num"], ["Packs wontfix", "num"]]} empty="no rule was worked again after a wontfix"
        rows={w.repeat_offenders.map((g) => [<Mono key="r">{g.rule}</Mono>, g.repo || "—", g.excluded_now ? "yes" : <b key="x">no</b>, int(g.sessions), int(g.units), int(g.wontfix), int(g.resolved), int(g.nothing), usd(g.usd), est(g.usd_estimate), `${int(g.packs_wontfix)} of ${int(g.packs)}`])} />

      <h3>Scanner rules still in the scans, by how often their packs were judged wrong</h3>
      <p className="hint">All time, every repo: packs of each rule closed <Mono>wontfix</Mono> against resolved, with a 90% interval, for rules with at least 5 closed. A rule whose packs are almost always judged wrong costs an agent session per pack and gains nothing; its <b>open now</b> packs are that spend to come. Ordered by the interval&apos;s lower bound (an accuracy measure, not cost). Curate in <Mono>config/semgrep_exclude.yaml</Mono>, or for bandit in <Mono>static_tools.DEFAULT_BANDIT_TESTS</Mono>.</p>
      <DataTable cols={["Rule", ["Wontfix share (90%)", "num"], ["Open now", "num"], ["Closed", "num"], ["Wontfix", "num"], ["Resolved", "num"]]} empty="no rule has 5 closed packs"
        rows={w.rule_outcomes.map((g) => [<Mono key="r">{g.rule}</Mono>, <Fragment key="s">{pct(g.wontfix_share)}<Range of={g.wontfix_interval} as={pct} /></Fragment>, int(g.open), int(g.closed), int(g.wontfix), int(g.resolved)])} />

      <h3>Skipped by the pre-flight ($0)</h3>
      <DataTable cols={[["Reason", "text"], ["Picks skipped", "num"]]} empty="the pre-flight skipped nothing in this window"
        rows={w.preflight_skips.map((g) => [g.reason, int(g.skipped)])} />
    </Card>
  );
}

const tone = (v: string) => (v.startsWith("cheaper model holds") ? "ok" : v.startsWith("cheaper model loses") ? "critical" : "warn");
const CheaperCard = ({ r }: { r: Report }) => (
  <Card title="Cheaper-model candidates" hint={
    <>{r.method.verdict} The LOW trial&apos;s two arms (split by a hash of the pack id) are the randomised comparison; every other pair is observational: the same tier and kind of work, but not the same packs, and at different times. Interactive work and estimates are never compared. The trials themselves: <AppLink href="/ui/trust/comparisons">comparisons</AppLink>.</>}>
    <DataTable cols={["Work", "Tier", "Cheaper vs dearer", ["Verdict", "text"], ["Difference (90%)", "num"], ["Success, cheaper", "num"], ["Success, dearer", "num"], ["Resolved, cheaper / dearer", "num"], ["$ / success, cheaper / dearer", "num"], "Design"]} empty="no model pair has worked comparable actions"
      rows={r.cheaper_model.map((c) => [
        WORK[c.action_type] ?? c.action_type, c.tier,
        <Fragment key="m"><Mono>{c.cheaper}</Mono> vs <Mono>{c.dearer}</Mono> <span className="muted">(price ×{c.price_ratio})</span></Fragment>,
        <Fragment key="v"><span className={`status ${tone(c.verdict)}`}>{c.verdict}</span><div className="muted">needs {int(c.n_needed)} per model to detect 10 points</div></Fragment>,
        c.success_diff_interval ? `${c.success_diff_interval.map((x) => ((x ?? 0) * 100).toFixed(0)).join(" to ")} pts` : dash,
        ...[c.cheaper_side, c.dearer_side].map((s, i) => <Fragment key={i}>{pct(s.success_share)} <span className="muted">n={int(s.n)}</span></Fragment>),
        `${pct(c.cheaper_side.resolved_share)} / ${pct(c.dearer_side.resolved_share)}`,
        <Fragment key="u">{usd(c.cheaper_side.usd_per_success)} / {usd(c.dearer_side.usd_per_success)}</Fragment>, c.design,
      ])} />
  </Card>
);

const LanesCard = ({ rows, readable }: { rows: Report["lanes_without_outcome"]; readable: boolean }) => (
  <Card title={<span id="lanes">Lanes with cost but no outcome measure</span>} hint="Spend in the window with nothing here to set it against. The last column says which existing measure could serve as its accuracy side; none is invented here. Until one is joined, these lanes can't be judged for efficiency.">
    <DataTable cols={["Work", "Ledger lanes", ["Calls", "num"], ["Backed $", "num"], "By model", "Measure", ["What could serve", "text"]]} empty={readable ? "no lane spent in this window" : "unknown: the spend ledger could not be read"}
      rows={rows.map((g) => [
        g.action_type, <Mono key="l">{g.lanes.join(", ")}</Mono>, int(g.calls), usd(g.usd),
        Object.entries(g.by_model).map(([m, v]) => <div key={m}><Mono>{m}</Mono> {money(v)}</div>), <b key="b">{g.measure}</b>, g.could_serve,
      ])} />
  </Card>
);

function EstimatesCard({ r }: { r: Report }) {
  const e = r.estimates;
  return (
    <FoldCard panel="estimates" title="Estimated cost of unpriced work" startClosed hint={
      <>What unpriced work would have cost on the API, per agent and week, never added to backed spend. {r.method.estimate} <b>Main weakness:</b> {r.method.estimate_weakness}</>}>
      <DataTable cols={["Week", "Agent", ["Backed $", "num"], ["Plan sessions", "num"], ["Estimated $, plan sessions", "num"], ["Estimated $, interactive (interval)", "num"], ["Units estimated", "num"]]}
        rows={e.by_agent_week.filter((g) => g.usd || g.units || g.plan_sessions).map((g) => [
          g.week, <Mono key="a">{g.agent}</Mono>, money(g.usd), int(g.plan_sessions), g.plan_sessions ? est(g.plan_estimate_usd) : dash,
          g.units_estimated ? <Fragment key="i">{est(g.interactive_estimate_usd)}<Range of={[g.interactive_low, g.interactive_high]} as={money} />{g.interactive_interval_partial && <span className="muted"> (part without an interval)</span>}</Fragment> : dash,
          `${int(g.units_estimated)} of ${int(g.units)}`,
        ])} />
      {!!r.unpriced_models.length && (
        <p className="hint"><b>Unpriced models in use:</b>{" "}
          {r.unpriced_models.map((u, i) => <Fragment key={u.model}>{i > 0 && "; "}<Mono>{u.model}</Mono> ({int(u.items)} items by <Mono>{u.agents.join(", ")}</Mono>)</Fragment>)}.{" "}
          <Mono>spend_ledger.PRICES</Mono> has no rate for them, so their work has no estimate. A rate is added there by a person, never guessed here.</p>
      )}
      <h3>What the interactive estimate rests on</h3>
      <p className="hint">Mean backed cost of pack-loop sessions per model, tier and outcome, with a 95% interval on the mean. A cell is used only with at least {e.min_n} sessions.</p>
      <DataTable cols={["Model", "Tier", "Outcome", ["Sessions", "num"], ["Mean $", "num"], ["95% interval", "num"], "Used"]} empty="no backed pack-loop session to estimate from"
        rows={e.comparables.map((c) => [
          c.model ? <Mono key="m">{c.model}</Mono> : dash, c.tier || "—", BUCKET[c.bucket ?? ""] ?? c.bucket, int(c.n), money(c.mean_usd),
          c.interval ? `${money(c.interval[0])}–${money(c.interval[1])}` : dash, c.usable ? "yes" : <span key="u" className="muted">no (n &lt; {e.min_n})</span>,
        ])} />
    </FoldCard>
  );
}

function BasisCard({ b, method: m }: { b: Report["cost_basis"]; method: Report["method"] }) {
  return (
    <FoldCard panel="basis" title="Cost basis and caveats" startClosed hint={
      <>{b.rule} {int(b.corrected_sessions)} sessions were costed that way: the ledger said {money(b.ledger_usd)}, the run log {money(b.run_log_usd)}{b.ledger_low_by != null && ` (the ledger ${pct(b.ledger_low_by)} low)`}.</>}>
      <DataTable cols={["Session", "Pack", "Started", ["Ledger $", "num"], ["Run log $ (used)", "num"]]} empty="no session needed a correction"
        rows={b.sessions.map((s) => [
          <Mono key="s">{(s.session_id ?? "").slice(0, 8)}</Mono>, s.pack_id ? <AppLink key="p" href={packUrl(s.pack_id)}>{s.pack_id}</AppLink> : dash,
          s.at.slice(0, 16).replace("T", " "), money(s.ledger_usd), money(s.run_log_usd),
        ])} />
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
      <p className="sub">Where token use could be cut without losing accuracy. Every cost sits beside an outcome, and nothing here is ranked on cost alone. <b>Cost never moves a trust rank</b>: no trust or autonomy code reads this page&apos;s data.
        {" "}Spend by provider and lane is on <AppLink href="/ui/usage">Usage</AppLink>; what each agent may do is on <AppLink href="/ui/trust">Trust</AppLink>.</p>
      {!r ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!r.ledger_readable && <p className="err" role="alert">Spend ledger unreadable: only run-log figures are priced.</p>}
          {olderThan(r.generated_at, 36) && <p className="status warn" role="status">⚠ This report was built {ago(r.generated_at)}: the nightly audit should rebuild it every night.</p>}
          <Headline r={r} />
          <Grid>
            <EfficiencyCard r={r} />
            <WasteCard w={r.waste} priced={anyPriced(r)} />
            <CheaperCard r={r} />
            <LanesCard rows={r.lanes_without_outcome} readable={r.ledger_readable} />
            <EstimatesCard r={r} />
            <BasisCard b={r.cost_basis} method={r.method} />
          </Grid>
          <p className="sub">The last {r.window_days} days, as built after the nightly audit (or <Mono>POST /audit/cost/refresh</Mono>). For another window run <Mono>ai-audit cost-efficiency --since &lt;date&gt; --until &lt;date&gt;</Mono> on the host.</p>
        </>
      )}
    </div>
  );
}
