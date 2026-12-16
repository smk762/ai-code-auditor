"use client";
import { type ReactNode, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { CopyLine } from "@/components/Handoff";
import { Card, PageHead, StaleNote } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { pct, sq, usd } from "../fmt";
import { Code, Issue, NotYet, Source, Table, Tag } from "../parts";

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
            {a.excluded ? <>never split: {a.excluded}.</> : <><Code>{a.agent}</Code>{a.comparison ? <> by <Code>{a.comparison}</Code></> : ", the tier's model"}.</>}
            <ul>{a.steps.map((s, i) => <li key={i}>{s.comparison || "-"}: {s.outcome}{s.why && ` (${s.why})`}</li>)}</ul>
            <p>The pack loop now: <Code>{a.loop_route.agent}</Code> ({a.loop_route.why}). {a.deterministic}.</p>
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

function Later({ of: l }: { of: Arm["later"] }) {
  if (!l.known) return <span className="muted">{l.why || "not known"}</span>;
  if (!l.prs) return <span className="muted">no merged PR yet</span>;
  return <>{int(l.prs)} PRs ({int(l.mature)} mature): {int(l.reverted)} reverted, {int(l.harm_labelled)} harmful, {int(l.harm_pending_label)} awaiting a label, {int(l.came_back)} came back</>;
}

function armCells(a: Arm): ReactNode[] {
  const { cost, outcomes: o, resolve_interval: ci } = a;
  const skipped = Object.entries(a.skipped);
  return [
    <><span className="mono nowrap">{a.agent}</span><div className="muted">{a.model}{a.share_pct != null && ` · ${a.share_pct}%`}</div></>,
    <>{int(a.assigned)}<div className="muted nowrap">{pct(a.assigned_share)} · {int(a.assigned_open)} open</div></>,
    <>
      {int(a.attempted)}<div className="muted nowrap">{int(a.sessions)} sessions</div>
      {!!a.forced_not_counted.sessions && <div className="muted" title="Run by hand with pack-loop --model: the hash didn't pick them, so they stay out of the comparison">forced on this arm&apos;s packs, not counted: {int(a.forced_not_counted.packs)}</div>}
    </>,
    <>{int(a.resolved)}<div className="muted nowrap">{pct(a.resolve_rate)}{ci && ` [${pct(ci[0])}–${pct(ci[1])}]`}</div></>,
    <>
      {usd(cost.usd)}<div className="muted nowrap">{usd(cost.usd_per_resolved)}/resolved</div>
      {!!cost.tokens_per_resolved && <div className="muted nowrap">{int(cost.tokens_per_resolved)} tok</div>}
      {!!cost.plan_sessions && <div className="muted">{int(cost.plan_sessions)} plan est. {usd(cost.plan_estimate_usd)}</div>}
    </>,
    <Counts key="" of={a.by_evidence} />, int(o.wontfix), int(o.unverified),
    <>{int(o.error)}{!!Object.keys(a.errors).length && <div className="muted"><Counts of={a.errors} /></div>}</>,
    int(o.resolved_not_credited), <div key="" className="mid"><Counts of={a.held} /></div>,
    skipped.length ? <div className="long">{skipped.map(([k, s]) => <div key={k} title={s.last_why}>{s.text}: {int(s.packs)} packs, {int(s.runs)} runs</div>)}</div> : <span className="muted">none</span>,
    <div key="" className="long"><Later of={a.later} /></div>,
  ];
}

function Comparison({ of: c }: { of: Report }) {
  return (
    <Card title={<>{c.name} <Tag>{c.tier}</Tag>{!c.started && <>{" "}<Tag>starts {c.start}</Tag></>}</>}
      hint={<>{c.rule}{c.start && `, from ${c.start}`}. {int(c.eligible_in_tier)} eligible {c.tier} packs in all. <Source>{c.source}</Source></>}>
      {c.note && <p className="hint">{c.note}</p>}
      {c.no_sessions_why && <p className="hint">{c.no_sessions_why}</p>}
      <h3>Pairs</h3>
      {!c.pairs.length ? <p className="muted">One arm: nothing to compare.</p> : <Table heads={["Arms", "State", { num: "Gap" }, { num: "Detectable" }, "In plain words"]} rows={c.pairs} keyOf={(p) => `${p.a} ${p.b}`} empty="" cells={(p) => [
        <><Code>{p.a}</Code> vs <Code>{p.b}</Code></>, <Tag key="">{STATE[p.state] ?? p.state}</Tag>,
        <span key="" className="nowrap">{p.gap_interval ? `${pct(p.gap)} [${pct(p.gap_interval[0])}..${pct(p.gap_interval[1])}]` : "—"}</span>,
        p.detectable_gap == null ? "—" : `~${pct(p.detectable_gap)}`, <div key="" className="long">{p.text}</div>]} />}
      <h3>Arms</h3>
      <Table heads={["Arm", { num: "Assigned" }, { num: "Attempted" }, { num: "Resolved" }, { num: "Cost" }, "By evidence", { num: "Wontfix" }, { num: "Unverified" }, "Errors", { num: "Resolved, not credited" }, "Held", "Skipped", "Later"]}
        rows={c.arms} keyOf={(a) => a.agent} empty="none" cells={armCells} />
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
      <p className="hint">
        The pack loop deals each LOW or MEDIUM pack to one agent by a hash of its id, so agents get comparable work. Per arm: what its packs came to,
        counted only where validate_patch credited the arm&apos;s own agent token, as ranks count. Per pair: the gap in resolve rate, its 90% interval,
        and the smallest gap the sample could show. <strong>A comparison informs a person: no rank moves on it, and no row names a winner.</strong> The
        rules: <AppLink href="/ui/trust/policy#models">Trust policy</AppLink>; the comparisons are declared in <Code>config/comparisons.yaml</Code>.
      </p>
      <div className="grid">
        {!d ? <div className="span-12"><NotYet error={error} /></div> : (
          <>
            {error && <div className="span-12"><StaleNote error={error} /></div>}
            {d.comparisons.map((c) => <Comparison key={c.name} of={c} />)}
            {!d.comparisons.length && <Card><p className="muted">No comparison is declared: every LOW and MEDIUM pack goes to its tier&apos;s model.</p></Card>}
          </>
        )}
        <Lookup />
      </div>
    </div>
  );
}
