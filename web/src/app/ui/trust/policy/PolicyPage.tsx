"use client";
import type { ReactNode } from "react";
import { AppLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { Card, InfoTip, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { pct1 } from "../fmt";
import { Code, Issue, List, Source, Tag } from "../parts";
import { POLICY_SECTIONS, useMovedSections, useSection } from "../sections";

type Rules = Json<"/audit/trust/policy/rules.json">;

const src = (r: { source: string }) => <Source>{r.source}</Source>;

/** A setting's value: a list, a map or one thing, as the config has it. */
function Value({ of: v }: { of: Rules["defines"]["settings"][number]["value"] }) {
  if (Array.isArray(v)) return <List of={v.map((x) => (typeof x === "string" ? x : JSON.stringify(x)))} />;
  if (v !== null && typeof v === "object") return <List of={Object.entries(v).map(([k, x]) => `${k}: ${String(x)}`)} />;
  return <Code>{String(v)}</Code>;
}

type Sourced = { source: string };
type D = Rules["defines"];
type U = Rules["unlocks"];
type O = Rules["overrides"];
type Setting = D["settings"][number];

const TIERS: string[] = ["LOW", "MEDIUM", "HIGH"];
const RANKS: string[] = ["report", "pr", "merge"];
const tierLevel = (r: { tier: string }) => TIERS.indexOf(r.tier);
const rankLevel = (rank: string) => RANKS.indexOf(rank);
const source = <T extends Sourced>(): Column<T> => ({ key: "source", label: "Source", render: src });
const code = <T,>(key: string, label: string, of: (row: T) => string, more: Partial<Column<T>> = {}): Column<T> =>
  ({ key, label, value: of, render: (r) => <Code>{of(r)}</Code>, ...more });

/** A setting's value as words, for the sort and the filter: what `Value` shows. */
function valueText(v: Setting["value"]): string {
  if (Array.isArray(v)) return v.map((x) => (typeof x === "string" ? x : JSON.stringify(x))).join(", ");
  if (v !== null && typeof v === "object") return Object.entries(v).map(([k, x]) => `${k}: ${String(x)}`).join(", ");
  return String(v);
}

type Rule = { rule: string; source: string };
const ruleColumns: Column<Rule>[] = [{ key: "rule", label: "Rule" }, source()];
const RuleTable = ({ rows, label }: { rows: readonly Rule[]; label: string }) =>
  <DataTable label={label} columns={ruleColumns} rows={rows} />;

const inForceColumns: Column<D["harm"][number]>[] = [
  { key: "rule", label: "Rule" },
  { key: "applies", label: "In force", render: (r) => (r.applies ? "yes" : <span className="muted">no</span>) },
  source(),
];
const InForce = ({ rows, label }: { rows: D["harm"]; label: string }) => <DataTable label={label} columns={inForceColumns} rows={rows} />;

const tierColumns: Column<D["tiers"][number]>[] = [
  code("tier", "Tier", (r) => r.tier, { term: "tier", sort: tierLevel }),
  { key: "severities", label: "Pack severities", term: "severity", value: (r) => r.severities.join(", "), render: (r) => <List of={r.severities} /> },
  { key: "n", label: "N", num: true, term: "run_asked", render: (r) => int(r.n) },
  { key: "tolerance", label: "T", num: true, term: "tolerance", render: (r) => pct1(r.tolerance) },
  { key: "meaning", label: "What it shows" },
  source(),
];
const evidenceColumns: Column<D["evidence_kinds"][number]>[] = [code("kind", "Kind", (r) => r.kind), { key: "needs", label: "Needs" }, source()];
const identityColumns: Column<D["identity"][number]>[] = [{ key: "where", label: "Where" }, { key: "how", label: "How the agent is identified" }, source()];
const settingColumns: Column<Setting>[] = [
  code("key", "Setting", (r) => r.key),
  { key: "value", label: "Value", value: (r) => valueText(r.value), render: (r) => <Value of={r.value} /> },
  { key: "meaning", label: "Decides" },
  source(),
];

function Part({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return <div className="span-12" id={id}><Card title={title}>{children}</Card></div>;
}

function Defines({ of: d }: { of: D }) {
  return (
    <Part id="defines" title="What defines trust">
      <p className="hint">{d.unit.text} {src(d.unit)}</p>
      <h3>Risk tiers and N</h3>
      <p className="hint">A PR counts toward the harm run in the highest tier among the packs it resolved; each pack counts toward effectiveness in its own tier. N is the harm run that merge needs in the tier; T is the effectiveness tolerance.</p>
      <DataTable label="Risk tiers" columns={tierColumns} rows={d.tiers} />
      <h3>Harm: a run, broken by one event<InfoTip term="harm_run" /></h3>
      <InForce label="Harm rules" rows={d.harm} />
      <h3>Effectiveness: a rate, with hysteresis<InfoTip term="hysteresis" /></h3>
      <InForce label="Effectiveness rules" rows={d.effectiveness} />
      <h3>Evidence<InfoTip term="evidence" /></h3>
      <p className="hint">What validate_patch must show before a pack counts as resolved. A waiver resolves a pack but never earns toward a rank.</p>
      <DataTable label="Evidence kinds" columns={evidenceColumns} rows={d.evidence_kinds} />
      <h3>Who the agent is</h3>
      <DataTable label="Agent identities" columns={identityColumns} rows={d.identity} />
      <details><summary>Every autonomy setting ({int(d.settings.length)})</summary>
        <DataTable id="settings" label="Autonomy settings" columns={settingColumns} rows={d.settings} />
      </details>
    </Part>
  );
}

const predecessorColumns: Column<Rules["earned"]["predecessors"][number]>[] = [
  code("new", "New agent", (r) => r.new), code("replaces", "Replaces", (r) => r.replaces), { key: "rule", label: "Rule" }, source(),
];

function Earned({ of: e }: { of: Rules["earned"] }) {
  return (
    <Part id="earned" title="How it is earned">
      <p className="hint">Every agent starts at <Code>{e.start.rank}</Code> in every tier {src(e.start)}. {e.schedule} {e.cost}</p>
      <h3>Earning merge</h3><RuleTable label="Earning rules" rows={e.earn} />
      <h3>Demotion</h3><RuleTable label="Demotion rules" rows={e.demote} />
      <h3>Model upgrades</h3>
      <p className="hint">{e.predecessor_rule.rule} {src(e.predecessor_rule)}</p>
      <DataTable label="Model upgrades" columns={predecessorColumns} rows={e.predecessors} empty="no predecessor is listed" />
    </Part>
  );
}

const rankColumns: Column<U["ranks"][number]>[] = [
  { key: "rank", label: "Rank", term: "rank", value: (r) => [r.rank, ...r.marks].join(" "), sort: (r) => r.order,
    render: (r) => <><Code>{r.rank}</Code>{r.marks.map((m) => <span key={m}>{" "}<Tag>{m}</Tag></span>)}</> },
  code("level", "Old level", (r) => r.level, { term: "old_level" }),
  { key: "permits", label: "Permits" },
  { key: "reached", label: "Reached" },
  source(),
];
const scopeColumns: Column<U["tokens"]["scopes"][number]>[] = [code("scope", "Scope", (r) => r.scope), { key: "permits", label: "Permits" }, source()];
const routeColumns: Column<U["tokens"]["work_routes"][number]>[] = [code("method", "Method", (r) => r.method), code("route", "Route", (r) => r.route), source()];
const maxScopeColumns: Column<U["tokens"]["max_scope_by_model"][number]>[] = [
  code("model", "Model", (r) => r.model), code("max_scope", "Highest scope", (r) => r.max_scope), source(),
];

function UnlocksPart({ of: u }: { of: U }) {
  const t = u.tokens;
  return (
    <Part id="unlocks" title="What it unlocks">
      <p className="hint">The conditions a merge must meet are on <AppLink href="/ui/trust/policy/merge-grants#merge-conditions">Merge grants</AppLink>, a tag&apos;s on <AppLink href="/ui/trust/policy/tag-grants#tag-conditions">Tagging</AppLink>.</p>
      <h3>Ranks</h3>
      <DataTable label="Ranks" columns={rankColumns} rows={u.ranks} />
      <h3>Agent token scopes</h3>
      <DataTable label="Token scopes" columns={scopeColumns} rows={t.scopes} />
      <details><summary>The routes a work token may write ({int(t.work_routes.length)})</summary>
        <DataTable label="Work token routes" columns={routeColumns} rows={t.work_routes} />
      </details>
      <p className="hint">The highest scope a model&apos;s agent token may hold. {t.unlisted_model}</p>
      <DataTable label="Model scope caps" columns={maxScopeColumns} rows={t.max_scope_by_model} empty="no model is capped" />
    </Part>
  );
}

type ModelTiers = U["model_tiers"];
const modelRuleColumns: Column<ModelTiers["rules"][number]>[] = [
  { key: "when", label: "When" },
  code("tier", "Tier", (r) => r.tier, { sort: tierLevel }),
  { key: "models", label: "Model (agent)", value: (r) => r.models.map((x, i) => `${x} (${r.agents[i]})`).join(", "),
    render: (r) => <>{r.models.map((x, i) => <div key={x}><Code>{x}</Code> <span className="muted">({r.agents[i]})</span></div>)}</> },
  { key: "max_token_scope", label: "Max token scope", value: (r) => r.max_token_scope.join(", "),
    render: (r) => <>{r.max_token_scope.map((x, i) => <div key={i}><Code>{x}</Code></div>)}</> },
  source(),
];
const comparisonColumns: Column<ModelTiers["comparisons"][number]>[] = [
  code("name", "Comparison", (c) => c.name, { term: "comparison" }),
  code("tier", "Tier", (c) => c.tier, { term: "tier", sort: tierLevel }),
  { key: "rule", label: "Deal", term: "deal" },
  { key: "arms", label: "Arms (agent, model, share)", term: "arm", value: (c) => c.arms.map((a) => `${a.agent} (${a.model})`).join(", "), render: (c) => (
    <>{c.arms.map((a) => (
      <div key={a.agent}><Code>{a.agent}</Code> <span className="muted">({a.model}{a.share_pct != null && `, ${a.share_pct}%`}{a.outside && `, night budget ${a.night_budget_usd == null ? "none" : `$${a.night_budget_usd}`}`})</span></div>
    ))}</>
  ) },
  { key: "start", label: "From", render: (c) => c.start ?? <span className="muted">always</span> },
  { key: "in_use", label: "Deals packs now", value: (c) => (c.in_use ? "yes" : "no: not in use since task routing") },
  source(),
];

function Models({ of: m }: { of: ModelTiers }) {
  return (
    <Part id="models" title="Which model works a pack">
      <p className="hint">{m.note}</p>
      <DataTable id="tiers" label="Model tiers" columns={modelRuleColumns} rows={m.rules} />
      <h3>Hash-split comparisons</h3>
      <p className="hint">{m.task_routing ? "Declared in" : "Every split the pack loop makes, in the order it tries them, from"} <Code>{m.comparisons_source}</Code>{m.task_routing && ": with task routing on, only the fixed samples still deal packs"}. What each arm has done with its packs, and the paired gaps: <AppLink href={m.comparisons_page}>Comparisons</AppLink>. A comparison informs a person; it moves no rank.</p>
      <DataTable label="Comparisons" columns={comparisonColumns} rows={m.comparisons} empty={m.task_routing ? "no comparison is declared" : "no comparison: every LOW and MEDIUM pack goes to its tier's model"} />
    </Part>
  );
}

const suspensionColumns: Column<O["suspensions"]["active"][number]>[] = [
  code("id", "Id", (x) => x.id),
  code("scope", "Scope", (x) => `${x.repo}/${x.finding_class}/${x.agent}`),
  { key: "reason", label: "Reason" },
  { key: "by", label: "By" },
  { key: "at", label: "Since", render: (x) => <span title={x.at}>{ago(x.at)}</span> },
];
const pinColumns: Column<O["config_overrides"]["entries"][number]>[] = [
  code("agent", "Agent", (r) => r.agent), code("tier", "Tier", (r) => r.tier, { sort: tierLevel }), code("repo", "Repo", (r) => r.repo),
  code("rank", "Rank", (r) => r.rank, { sort: (r) => rankLevel(r.rank) }), { key: "reason", label: "Reason" },
];
/** A cap on a change: `text` is what `when` says, as words for the sort and the filter. */
type Cap = { when: ReactNode; text: string; cap: string; source: string };
const capColumns: Column<Cap>[] = [
  { key: "when", label: "When", value: (r) => r.text, render: (r) => r.when },
  code("cap", "Never above", (r) => r.cap, { term: "never_above", sort: (r) => rankLevel(r.cap) }),
  source(),
];

function Overrides({ of: o }: { of: O }) {
  const s = o.sensitive, p = o.policy_paths;
  const caps: Cap[] = [
    { when: <>Sensitive: class <List of={s.classes} />; security class <List of={s.security_classes} />; path <List of={s.paths} />; PR or pack title <List of={s.title_patterns} />; a resolved pack&apos;s title matching <Code>{s.security_title_pattern}</Code>. {s.rule}</>,
      text: `Sensitive: ${[...s.classes, ...s.security_classes, ...s.paths, ...s.title_patterns, s.security_title_pattern].join(" ")}. ${s.rule}`, cap: s.cap, source: s.source },
    { when: <>The merge policy itself: <List of={p.paths} />. {p.rule}</>, text: `The merge policy itself: ${p.paths.join(", ")}. ${p.rule}`, cap: p.cap, source: p.source },
    ...o.merge_caps.map((c) => ({ ...c, text: c.when })),
  ];
  return (
    <Part id="overrides" title="What overrides it">
      <h3>Suspensions<InfoTip term="suspension" /></h3>
      <p className="hint">{o.suspensions.rule} {src(o.suspensions)}</p>
      <DataTable id="suspensions" label="Suspensions" columns={suspensionColumns} rows={o.suspensions.active} keyOf={(x) => x.id} empty="none active" />
      <h3>Pinned ranks<InfoTip term="pinned" /></h3>
      <p className="hint">{o.config_overrides.rule} {src(o.config_overrides)}</p>
      <DataTable id="pins" label="Pinned ranks" columns={pinColumns} rows={o.config_overrides.entries} empty="no rank is pinned" />
      <h3>Grants</h3>
      <p className="hint">A person can let the server merge or tag before a rank is earned: <AppLink href="/ui/trust/policy/merge-grants">Merge grants</AppLink> and <AppLink href="/ui/trust/policy/tag-grants">Tagging</AppLink>.</p>
      <h3>Caps on a change</h3>
      <DataTable id="caps" label="Caps on a change" columns={capColumns} rows={caps} />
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
