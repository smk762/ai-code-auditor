"use client";
import { useState } from "react";
import { AppLink } from "@/components/AppLink";
import { Chart } from "@/components/Chart";
import { CopyLine } from "@/components/Handoff";
import { Bars } from "@/components/marks";
import { Card, InfoTip, PageHead, StaleNote } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { dotInterval, stackedBars } from "@/lib/charts";
import { ago, int } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { neutral, packStatus, series } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { pct, sq, usd } from "../fmt";
import { Code, Issue, NotYet, Source, Tag } from "../parts";

type Report = Json<"/audit/trust/comparisons.json">["comparisons"][number];
type Arm = Report["arms"][number];
const STATE: Record<string, string> = { not_enough_data: "not enough data", no_gap_shown: "no gap shows", gap_shown: "a gap shows" };

function Lookup() {
  const { state, set } = useUrlState({ pack: "" });
  const [typed, setTyped] = useState(state.pack);
  const { data: a, error } = useApi("/audit/trust/comparisons/assign", { query: { pack: state.pack } }, { skip: !state.pack });
  return (
    <Card title="Where does a pack fall?">
      <form className="toolbar" onSubmit={(e) => { e.preventDefault(); set({ pack: typed.trim() }); }}>
        <label>Pack id <input type="text" name="pack" required value={typed} onChange={(e) => setTyped(e.target.value)} placeholder="pack-forge-0123456789" /></label>
        <button className="secondary">Look it up</button>
      </form>
      <div role="status" className="detail">
        {error && <p className="err">{error}</p>}
        {a && (
          <>
            <a className="mono" href={packUrl(a.pack_id)}>{a.pack_id}</a> ({a.repo}, {a.severity}, {a.status}), tier <Code>{a.tier}</Code>:{" "}
            {a.task_routing ? <>{a.agent ? <Code>{a.agent}</Code> : "no model"} ({a.loop_route.why}).{a.excluded && <> Never split: {a.excluded}.</>}</>
              : a.excluded ? <>never split: {a.excluded}.</> : <><Code>{a.agent}</Code>{a.comparison ? <> by <Code>{a.comparison}</Code></> : ", the tier's model"}.</>}
            <ul>{a.steps.map((s, i) => <li key={i}>{s.comparison || "-"}: {s.outcome}{s.why && ` (${s.why})`}</li>)}</ul>
            <p>{!a.task_routing && <>The pack loop now: <Code>{a.loop_route.agent}</Code> ({a.loop_route.why}). </>}{a.deterministic}.</p>
          </>
        )}
      </div>
      <details><summary>The same answer for an agent or a script (read-only, no token)</summary>
        <CopyLine label="Line for an agent" text={`curl -sG "$AI_AUDIT_PUBLIC_BASE_URL/audit/trust/comparisons/assign" --data-urlencode ${sq(`pack=${typed.trim() || "<pack id>"}`)}`} />
        <p className="hint">
          The whole report: <Code>ai-audit compare report</Code>, or <Code>curl -s &quot;$AI_AUDIT_PUBLIC_BASE_URL/audit/trust/comparisons.json&quot;</Code>. A priced, fixed
          sample to run (spends nothing): <Code>ai-audit compare sample &lt;comparison&gt; --per-arm 40 --dry-run</Code>.
        </p>
      </details>
    </Card>
  );
}

function Counts({ of }: { of: Record<string, number | { packs: number }> }) {
  const all = Object.entries(of);
  if (!all.length) return <span className="muted">none</span>;
  return <>{all.map(([k, v]) => <div key={k}>{k} {int(typeof v === "object" ? v.packs : v)}</div>)}</>;
}
const counted = (of: Record<string, number | { packs: number }>) => Object.entries(of).map(([k, v]) => `${k} ${typeof v === "object" ? v.packs : v}`).join("; ");

const later = (l: Arm["later"]) => (!l.known ? l.why || "not known" : !l.prs ? "no merged PR yet"
  : `${int(l.prs)} PRs (${int(l.mature)} mature): ${int(l.reverted)} reverted, ${int(l.harm_labelled)} harmful, ${int(l.harm_pending_label)} awaiting a label, ${int(l.came_back)} came back`);

// Every figure of an arm: the table behind "View data". The charts above draw the rate, the outcomes and the cost.
const ARMS: Column<Arm>[] = [
  { key: "agent", label: "Arm", term: "arm", render: (a) => <span className="mono nowrap">{a.agent}</span> },
  { key: "model", label: "Model" },
  { key: "share_pct", label: "Share %", num: true, term: "deal" },
  { key: "assigned", label: "Assigned", num: true, term: "assigned" },
  { key: "assigned_open", label: "Open", num: true, info: "Assigned packs still open." },
  { key: "attempted", label: "Attempted", num: true, term: "attempted" },
  { key: "sessions", label: "Sessions", num: true },
  { key: "forced", label: "Forced, not counted", num: true, info: "Packs a person ran by hand on this arm's model with pack-loop --model: the hash didn't pick them, so they stay out of the comparison.", value: (a) => a.forced_not_counted.packs },
  { key: "refused", label: "Refused, not counted", num: true, info: "Packs of a fixed sample whose session this arm's provider refused before any work: its key, its credit or its usage limit. They stay left for the arm.", value: (a) => a.refused_not_counted?.packs ?? 0 },
  { key: "handed_over", label: "Handed over, not counted", num: true, info: "This arm's packs another model worked while the arm's was down for the night (credit, key, or its provider failing). They count for no arm.", value: (a) => a.handed_over?.packs ?? 0 },
  { key: "after_outside_failed", label: "After an outside model failed, not in the rate", num: true, info: "Packs an outside model had already failed when this arm got them. Claude's arms get most of those (an outside one only a LOW pack's second try), and they are harder, so they are in no other figure here.",
    value: (a) => a.after_outside_failed?.packs ?? 0,
    render: (a) => (a.after_outside_failed?.packs ? `${int(a.after_outside_failed.packs)} (${int(a.after_outside_failed.resolved)} resolved)` : "0") },
  { key: "resolved", label: "Resolved", num: true, term: "resolved" },
  { key: "resolve_rate", label: "Resolve rate", num: true, term: "resolve_rate", render: (a) => pct(a.resolve_rate) },
  { key: "lower", label: "Rate from", num: true, term: "interval", value: (a) => a.resolve_interval?.[0] ?? null, render: (a) => pct(a.resolve_interval?.[0]) },
  { key: "upper", label: "Rate to", num: true, term: "interval", value: (a) => a.resolve_interval?.[1] ?? null, render: (a) => pct(a.resolve_interval?.[1]) },
  { key: "usd", label: "Cost", num: true, value: (a) => a.cost.usd, render: (a) => usd(a.cost.usd) },
  { key: "usd_per_resolved", label: "$ / resolved", num: true, value: (a) => a.cost.usd_per_resolved, render: (a) => usd(a.cost.usd_per_resolved) },
  { key: "tokens_per_resolved", label: "Tokens / resolved", num: true, value: (a) => a.cost.tokens_per_resolved },
  { key: "plan", label: "Plan sessions", num: true, term: "estimated_cost", value: (a) => a.cost.plan_sessions,
    render: (a) => (a.cost.plan_sessions ? `${int(a.cost.plan_sessions)}, est. ${usd(a.cost.plan_estimate_usd)}` : "—") },
  { key: "by_evidence", label: "By evidence", term: "by_evidence", value: (a) => counted(a.by_evidence), render: (a) => <Counts of={a.by_evidence} /> },
  { key: "wontfix", label: "Wontfix", num: true, term: "wontfix", value: (a) => a.outcomes.wontfix },
  { key: "unverified", label: "Unverified", num: true, term: "unverified", value: (a) => a.outcomes.unverified },
  { key: "error", label: "Errors", num: true, value: (a) => a.outcomes.error },
  { key: "errors", label: "Errors by cause", value: (a) => counted(a.errors), render: (a) => <Counts of={a.errors} /> },
  { key: "not_credited", label: "Resolved, not credited", num: true, term: "not_credited", value: (a) => a.outcomes.resolved_not_credited },
  { key: "held", label: "Held", term: "held", value: (a) => counted(a.held), render: (a) => <Counts of={a.held} /> },
  { key: "skipped", label: "Skipped", term: "skipped", wide: true,
    value: (a) => Object.values(a.skipped).map((s) => `${s.text}: ${s.packs} packs, ${s.runs} runs`).join("; "),
    render: (a) => (Object.keys(a.skipped).length ? <>{Object.entries(a.skipped).map(([k, s]) => <div key={k} title={s.last_why}>{s.text}: {int(s.packs)} packs, {int(s.runs)} runs</div>)}</> : <span className="muted">none</span>) },
  { key: "later", label: "Later", term: "later", wide: true, value: (a) => later(a.later) },
];

// An outcome that is a pack state takes that state's colour (lib/palette.ts), as on every page, and keeps it in every
// comparison here. The order keeps wontfix's orange away from unverified's amber and from the red of an error, which
// are too close to stand side by side: the grey of no verdict sits before the error.
const OUTCOMES = [
  { key: "resolved", label: "Resolved", colour: packStatus("resolved") }, { key: "wontfix", label: "Wontfix", colour: packStatus("wontfix") },
  { key: "resolved_not_credited", label: "Resolved, not credited", colour: series(6) }, { key: "unverified", label: "Unverified", colour: packStatus("unverified") },
  { key: "no_verdict", label: "No verdict", colour: neutral() }, { key: "error", label: "Error", colour: series(7) },
] as const;

type Pair = Report["pairs"][number];

/** The gap between two arms around a zero line: the interval as a band, the gap as a dot, and a dashed tick each
 *  side at the smallest gap the sample could show. A band that crosses zero is why no gap shows. No colour names a
 *  winner: which arm is ahead is the side of the line. */
function Gap({ of: p }: { of: Pair }) {
  if (p.gap == null || !p.gap_interval) return <span className="muted">—</span>;
  const [lo = 0, hi = 0] = p.gap_interval;
  const far = Math.max(Math.abs(lo), Math.abs(hi), Math.abs(p.gap), p.detectable_gap ?? 0) * 1.15 || 1;
  const at = (x: number) => `${50 + Math.max(-1, Math.min(1, x / far)) * 50}%`;
  return (
    <div className="gap-mark">
      <div className="plot" role="img" aria-label={`Gap ${pct(p.gap)}, interval ${pct(lo)} to ${pct(hi)}${p.detectable_gap == null ? "" : `; the sample could show a gap of about ${pct(p.detectable_gap)}`}`}>
        <i className="band" style={{ left: at(lo), width: `calc(${at(hi)} - ${at(lo)})` }} />
        <i className="zero" />
        {p.detectable_gap != null && <><i className="detectable" style={{ left: at(-p.detectable_gap) }} /><i className="detectable" style={{ left: at(p.detectable_gap) }} /></>}
        <i className="dot" style={{ left: at(p.gap) }} />
      </div>
      <div className="ends" aria-hidden="true"><span>{p.b} ahead</span><span>0</span><span>{p.a} ahead</span></div>
    </div>
  );
}

function Pairs({ of: c }: { of: Report }) {
  if (!c.pairs.length) return <p className="muted">One arm: nothing to compare.</p>;
  return (
    <div className="pairs">
      {c.pairs.map((p) => (
        <div key={`${p.a} ${p.b}`} className="pair">
          <div><Code>{p.a}</Code> vs <Code>{p.b}</Code> <Tag>{STATE[p.state] ?? p.state}</Tag></div>
          <Gap of={p} />
          <div>
            <span className="nowrap">{p.gap_interval ? `${pct(p.gap)} [${pct(p.gap_interval[0])}..${pct(p.gap_interval[1])}]` : "—"}</span>
            {p.detectable_gap != null && <span className="muted nowrap"> · detectable ~{pct(p.detectable_gap)}</span>}
            <div className="muted">{p.text}</div>
          </div>
        </div>
      ))}
      <div className="bullet-key">
        <span><i className="k-value" />gap<InfoTip term="gap" /></span>
        <span><i className="k-band" />its interval<InfoTip term="interval" /></span>
        <span><i className="k-detectable" />smallest gap the sample could show<InfoTip term="detectable_gap" /></span>
      </div>
    </div>
  );
}

function CostPerResolved({ arms }: { arms: readonly Arm[] }) {
  const priced = arms.flatMap((a) => (a.cost.usd_per_resolved == null ? [] : [{
    key: a.agent, label: <span className="mono">{a.agent}</span>, value: a.cost.usd_per_resolved, token: neutral(),
    amount: <>{usd(a.cost.usd_per_resolved)} · {usd(a.cost.usd)} in all</>,
  }]));
  const unpriced = arms.filter((a) => a.cost.usd_per_resolved == null);
  return (
    <>
      {!!priced.length && <Bars rows={priced} />}
      {unpriced.map((a) => (
        <p key={a.agent} className="muted">
          <span className="mono">{a.agent}</span>: {a.resolved ? (a.cost.priced_packs ? "no priced resolved packs" : "not priced") : "no resolved packs"}
          {a.cost.usd != null && <> · {usd(a.cost.usd)} in all</>}
        </p>
      ))}
    </>
  );
}

function Comparison({ of: c }: { of: Report }) {
  const measured = c.arms.filter((a) => a.attempted);
  // Pair rates carry the denominator used to compute the comparison. It can differ from
  // the arm's outcome count when packs are excluded from the outcome breakdown (for
  // example, a priced or fixed sample). Keep the chart's "of N" tied to that rate.
  const rateSample = (agent: string, fallback: number) => {
    const pair = c.pairs.find((p) => p.a === agent || p.b === agent);
    return pair ? (pair.a === agent ? pair.n_a : pair.n_b) : fallback;
  };
  return (
    <Card title={<>{c.name} <Tag>{c.tier}</Tag>{c.in_use === false ? <>{" "}<Tag>not in use since task routing</Tag></> : !c.started && <>{" "}<Tag>starts {c.start}</Tag></>}</>} term="comparison"
      hint={<>{c.rule}{c.start && `, from ${c.start}`}. {int(c.eligible_in_tier)} eligible {c.tier} packs in all. <Source>{c.source}</Source></>}>
      {c.note && <p className="hint">{c.note}</p>}
      {c.no_sessions_why && <p className="hint">{c.no_sessions_why}</p>}
      {!!measured.length && (
        <div className="split even">
          <div>
            <h3>Resolve rate per arm<InfoTip term="resolve_rate" /></h3>
            <Chart label={`Resolve rate per arm with its interval: ${c.arms.map((a) => `${a.agent} ${pct(a.resolve_rate)} of ${int(rateSample(a.agent, a.attempted))}`).join(", ")}. Every figure is in the table behind “View data”.`}
              spec={dotInterval({ max: 1, format: pct, rows: c.arms.map((a) => ({ label: a.agent, rate: a.resolve_rate ?? null, lower: a.resolve_interval?.[0] ?? null, upper: a.resolve_interval?.[1] ?? null, n: rateSample(a.agent, a.attempted) })) })} />
          </div>
          <div>
            <h3>How the attempted packs ended</h3>
            <Chart label={`Attempted packs by outcome: ${c.arms.map((a) => `${a.agent} ${OUTCOMES.map((o) => `${int(a.outcomes[o.key] ?? 0)} ${o.label.toLowerCase()}`).join(", ")}`).join("; ")}`}
              spec={stackedBars({ horizontal: true, format: int, labels: c.arms.map((a) => a.agent), series: OUTCOMES.map((o) => ({ label: o.label, colour: o.colour, values: c.arms.map((a) => a.outcomes[o.key] ?? 0) })) })} />
          </div>
        </div>
      )}
      <div className="split even">
        <div>
          <h3>Gap between arms</h3>
          <Pairs of={c} />
        </div>
        <div>
          <h3>Cost per resolved pack</h3>
          <CostPerResolved arms={c.arms} />
        </div>
      </div>
      <div className="chart-foot">
        <div>Assigned, held, skipped and what came later are in the table.</div>
        <ViewData id={`arms-${c.name}`} title={`${c.name}: arms`} columns={ARMS} rows={c.arms} keyOf={(a) => a.agent} note="Every figure per arm" />
      </div>
    </Card>
  );
}

export function ComparisonsPage() {
  const { data: d, error } = useApi("/audit/trust/comparisons.json");
  return (
    <div className="trust" id="comparisons">
      <PageHead title="Comparisons" sub={d && (
        <>Built {ago(d.generated_at)} from <Code>{d.config}</Code> · <a href="/audit/trust/comparisons.json">JSON</a> · eligible now: {Object.entries(d.eligible).map(([t, n]) => `${t} ${int(n)}`).join(", ") || "none"} · epic <Issue n={546}>#546</Issue></>
      )} />
      {d?.task_routing && (
        <p className="hint">
          Task routing is on: the pack loop deals from <Code>config/routing.yaml</Code>, and only the fixed samples here still run. The
          other comparisons deal no pack now; they show what their sessions came to while they did.
        </p>
      )}
      <p className="hint">
        The pack loop deals each pack of a split tier to one agent by a hash of its id<InfoTip term="deal" />, so agents get comparable work. Per arm<InfoTip term="arm" />: the
        share of its packs resolved under its own token, with its interval. Per pair: the gap, and the smallest gap the sample could
        show. <strong>A comparison informs a person: no rank moves on it, and no row names a winner.</strong> The
        rules: <AppLink href="/ui/trust/policy#models">Trust policy</AppLink>; the comparisons are declared in <Code>config/comparisons.yaml</Code>.
      </p>
      <div className="grid">
        {!d ? <div className="span-12"><NotYet error={error} /></div> : (
          <>
            {error && <div className="span-12"><StaleNote error={error} /></div>}
            {d.comparisons.map((c) => <Comparison key={c.name} of={c} />)}
            {!d.comparisons.length && <Card><p className="muted">No comparison is declared{d.task_routing ? "" : <>: every LOW and MEDIUM pack goes to its tier&apos;s model</>}.</p></Card>}
          </>
        )}
        <Lookup />
      </div>
    </div>
  );
}
