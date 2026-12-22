"use client";
import type { ReactNode } from "react";
import { AppLink } from "@/components/AppLink";
import { Card, InfoTip, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { pct1 } from "../fmt";
import { Code, Issue, List, Source, Table, Tag } from "../parts";
import { POLICY_SECTIONS, useMovedSections, useSection } from "../sections";

type Rules = Json<"/audit/trust/policy/rules.json">;

const src = (r: { source: string }) => <Source>{r.source}</Source>;

/** A setting's value: a list, a map or one thing, as the config has it. */
function Value({ of: v }: { of: Rules["defines"]["settings"][number]["value"] }) {
  if (Array.isArray(v)) return <List of={v.map((x) => (typeof x === "string" ? x : JSON.stringify(x)))} />;
  if (v !== null && typeof v === "object") return <List of={Object.entries(v).map(([k, x]) => `${k}: ${String(x)}`)} />;
  return <Code>{String(v)}</Code>;
}

const RuleTable = ({ rows }: { rows: readonly { rule: string; source: string }[] }) =>
  <Table heads={["Rule", "Source"]} rows={rows} empty="none" cells={(r) => [r.rule, src(r)]} />;
const InForce = ({ rows }: { rows: Rules["defines"]["harm"] }) =>
  <Table heads={["Rule", "In force", "Source"]} rows={rows} empty="none" cells={(r) => [r.rule, r.applies ? "yes" : <span className="muted">no</span>, src(r)]} />;

function Part({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return <div className="span-12" id={id}><Card title={title}>{children}</Card></div>;
}

function Defines({ of: d }: { of: Rules["defines"] }) {
  return (
    <Part id="defines" title="What defines trust">
      <p className="hint">{d.unit.text} {src(d.unit)}</p>
      <h3>Risk tiers and N</h3>
      <p className="hint">A PR counts toward the harm run in the highest tier among the packs it resolved; each pack counts toward effectiveness in its own tier. N is the harm run that merge needs in the tier; T is the effectiveness tolerance.</p>
      <Table heads={[{ label: "Tier", term: "tier" }, { label: "Pack severities", term: "severity" }, { label: "N", num: true, term: "run_asked" }, { label: "T", num: true, term: "tolerance" }, "What it shows", "Source"]} rows={d.tiers} empty="none"
        cells={(r) => [<Code key="">{r.tier}</Code>, <List key="" of={r.severities} />, int(r.n), pct1(r.tolerance), r.meaning, src(r)]} />
      <h3>Harm: a run, broken by one event<InfoTip term="harm_run" /></h3>
      <InForce rows={d.harm} />
      <h3>Effectiveness: a rate, with hysteresis<InfoTip term="hysteresis" /></h3>
      <InForce rows={d.effectiveness} />
      <h3>Evidence<InfoTip term="evidence" /></h3>
      <p className="hint">What validate_patch must show before a pack counts as resolved. A waiver resolves a pack but never earns toward a rank.</p>
      <Table heads={["Kind", "Needs", "Source"]} rows={d.evidence_kinds} empty="none" cells={(r) => [<Code key="">{r.kind}</Code>, r.needs, src(r)]} />
      <h3>Who the agent is</h3>
      <Table heads={["Where", "How the agent is identified", "Source"]} rows={d.identity} empty="none" cells={(r) => [r.where, r.how, src(r)]} />
      <details><summary>Every autonomy setting ({int(d.settings.length)})</summary>
        <Table id="settings" heads={["Setting", "Value", "Decides", "Source"]} rows={d.settings} empty="none" cells={(r) => [<Code key="">{r.key}</Code>, <Value key="" of={r.value} />, r.meaning, src(r)]} />
      </details>
    </Part>
  );
}

function Earned({ of: e }: { of: Rules["earned"] }) {
  return (
    <Part id="earned" title="How it is earned">
      <p className="hint">Every agent starts at <Code>{e.start.rank}</Code> in every tier {src(e.start)}. {e.schedule} {e.cost}</p>
      <h3>Earning merge</h3><RuleTable rows={e.earn} />
      <h3>Demotion</h3><RuleTable rows={e.demote} />
      <h3>Model upgrades</h3>
      <p className="hint">{e.predecessor_rule.rule} {src(e.predecessor_rule)}</p>
      <Table heads={["New agent", "Replaces", "Rule", "Source"]} rows={e.predecessors} empty="no predecessor is listed"
        cells={(r) => [<Code key="">{r.new}</Code>, <Code key="">{r.replaces}</Code>, r.rule, src(r)]} />
    </Part>
  );
}

function UnlocksPart({ of: u }: { of: Rules["unlocks"] }) {
  const t = u.tokens;
  return (
    <Part id="unlocks" title="What it unlocks">
      <p className="hint">The conditions a merge must meet are on <AppLink href="/ui/trust/policy/merge-grants#merge-conditions">Merge grants</AppLink>, a tag&apos;s on <AppLink href="/ui/trust/policy/tag-grants#tag-conditions">Tagging</AppLink>.</p>
      <h3>Ranks</h3>
      <Table heads={[{ label: "Rank", term: "rank" }, { label: "Old level", term: "old_level" }, "Permits", "Reached", "Source"]} rows={u.ranks} empty="none"
        cells={(r) => [<><Code>{r.rank}</Code>{r.marks.map((m) => <span key={m}>{" "}<Tag>{m}</Tag></span>)}</>, <Code key="">{r.level}</Code>, r.permits, r.reached, src(r)]} />
      <h3>Agent token scopes</h3>
      <Table heads={["Scope", "Permits", "Source"]} rows={t.scopes} empty="none" cells={(r) => [<Code key="">{r.scope}</Code>, r.permits, src(r)]} />
      <details><summary>The routes a work token may write ({int(t.work_routes.length)})</summary>
        <Table heads={["Method", "Route", "Source"]} rows={t.work_routes} empty="none" cells={(r) => [<Code key="">{r.method}</Code>, <Code key="">{r.route}</Code>, src(r)]} />
      </details>
      <p className="hint">The highest scope a model&apos;s agent token may hold. {t.unlisted_model}</p>
      <Table heads={["Model", "Highest scope", "Source"]} rows={t.max_scope_by_model} empty="no model is capped" cells={(r) => [<Code key="">{r.model}</Code>, <Code key="">{r.max_scope}</Code>, src(r)]} />
    </Part>
  );
}

function Models({ of: m }: { of: Rules["unlocks"]["model_tiers"] }) {
  return (
    <Part id="models" title="Which model works a pack">
      <p className="hint">{m.note}</p>
      <Table id="tiers" heads={["When", "Tier", "Model (agent)", "Max token scope", "Source"]} rows={m.rules} empty="none" cells={(r) => [r.when, <Code key="">{r.tier}</Code>,
        <>{r.models.map((x, i) => <div key={x}><Code>{x}</Code> <span className="muted">({r.agents[i]})</span></div>)}</>,
        <>{r.max_token_scope.map((x, i) => <div key={i}><Code>{x}</Code></div>)}</>, src(r)]} />
      <h3>Hash-split comparisons</h3>
      <p className="hint">Every split the pack loop makes, in the order it tries them, from <Code>{m.comparisons_source}</Code>. What each arm has done with its packs, and the paired gaps: <AppLink href={m.comparisons_page}>Comparisons</AppLink>. A comparison informs a person; it moves no rank.</p>
      <Table heads={[{ label: "Comparison", term: "comparison" }, { label: "Tier", term: "tier" }, { label: "Deal", term: "deal" }, { label: "Arms (agent, model, share)", term: "arm" }, "From", "Source"]} rows={m.comparisons} empty="no comparison: every LOW and MEDIUM pack goes to its tier's model" cells={(c) => [
        <Code key="">{c.name}</Code>, <Code key="">{c.tier}</Code>, c.rule,
        <>{c.arms.map((a) => (
          <div key={a.agent}><Code>{a.agent}</Code> <span className="muted">({a.model}{a.share_pct != null && `, ${a.share_pct}%`}{a.outside && `, night budget ${a.night_budget_usd == null ? "none" : `$${a.night_budget_usd}`}`})</span></div>
        ))}</>,
        c.start ?? <span key="" className="muted">always</span>, src(c)]} />
    </Part>
  );
}

function Overrides({ of: o }: { of: Rules["overrides"] }) {
  const s = o.sensitive, p = o.policy_paths;
  const caps = [
    { when: <>Sensitive: class <List of={s.classes} />; security class <List of={s.security_classes} />; path <List of={s.paths} />; PR or pack title <List of={s.title_patterns} />; a resolved pack&apos;s title matching <Code>{s.security_title_pattern}</Code>. {s.rule}</>, cap: s.cap, source: s.source },
    { when: <>The merge policy itself: <List of={p.paths} />. {p.rule}</>, cap: p.cap, source: p.source },
    ...o.merge_caps,
  ];
  return (
    <Part id="overrides" title="What overrides it">
      <h3>Suspensions<InfoTip term="suspension" /></h3>
      <p className="hint">{o.suspensions.rule} {src(o.suspensions)}</p>
      <Table id="suspensions" heads={["Id", "Scope", "Reason", "By", "Since"]} rows={o.suspensions.active} empty="none active"
        cells={(x) => [<Code key="">{x.id}</Code>, <Code key="">{x.repo}/{x.finding_class}/{x.agent}</Code>, x.reason, x.by, <span key="" title={x.at}>{ago(x.at)}</span>]} />
      <h3>Pinned ranks<InfoTip term="pinned" /></h3>
      <p className="hint">{o.config_overrides.rule} {src(o.config_overrides)}</p>
      <Table id="pins" heads={["Agent", "Tier", "Repo", "Rank", "Reason"]} rows={o.config_overrides.entries} empty="no rank is pinned"
        cells={(r) => [<Code key="">{r.agent}</Code>, <Code key="">{r.tier}</Code>, <Code key="">{r.repo}</Code>, <Code key="">{r.rank}</Code>, r.reason]} />
      <h3>Grants</h3>
      <p className="hint">A person can let the server merge or tag before a rank is earned: <AppLink href="/ui/trust/policy/merge-grants">Merge grants</AppLink> and <AppLink href="/ui/trust/policy/tag-grants">Tagging</AppLink>.</p>
      <h3>Caps on a change</h3>
      <Table id="caps" heads={["When", { label: "Never above", term: "never_above" }, "Source"]} rows={caps} empty="none" cells={(r) => [r.when, <Code key="">{r.cap}</Code>, src(r)]} />
    </Part>
  );
}

export function PolicyPage() {
  useMovedSections(POLICY_SECTIONS);
  const { data: p, error } = useApi("/audit/trust/policy/rules.json");
  useSection(!!p);
  return (
    <div className="trust">
      <PageHead title="Trust policy" sub={p && <>Built {ago(p.generated_at)}{p.profile && <> · profile <Code>{p.profile}</Code></>} · <a href="/audit/trust/policy.json">JSON</a> · epic <Issue n={546}>#546</Issue></>} />
      <p className="hint">
        What an agent may do and why, built when the page loads from the config and code that enforce it, so it can&apos;t drift from them. Every row names
        its source: where to change it. Where each agent stands: <AppLink href="/ui/trust">Agent trust</AppLink>; whether the gates pass:
        {" "}<AppLink href="/ui/trust/gates">Gates</AppLink>. Waiting for a person&apos;s label: fix-forwards on <a href="/ui/harm-labels">Harm review</a>,
        {" "}introduced findings on <a href="/ui/introduced-labels">Introduced findings</a>.
      </p>
      {!p ? <Waiting error={error} /> : (
        <div className="grid">
          {error && <div className="span-12"><StaleNote error={error} /></div>}
          <Defines of={p.defines} />
          <Earned of={p.earned} />
          <UnlocksPart of={p.unlocks} />
          <Models of={p.unlocks.model_tiers} />
          <Overrides of={p.overrides} />
        </div>
      )}
    </div>
  );
}
