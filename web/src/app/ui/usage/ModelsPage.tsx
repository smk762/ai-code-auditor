"use client";
import "./usage.css";
import { AppLink } from "@/components/AppLink";
import { Bars, Dot } from "@/components/marks";
import { Badge, Card, Empty, FoldCard, Grid, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, money } from "@/lib/format";
import { day, laneLabel, modelLabel, modelToken, RANGES, share } from "./format";
import { RangeHead, useRange } from "./parts";

type Models = Json<"/audit/usage/models.json">;
type Counts = Models["range_totals"];
type Panel = Models["providers"][number];

const Cells = ({ of: b }: { of: Counts }) => (
  <><td className="num split">{money(b.cost)}</td><td className="num">{int(b.calls)}</td><td className="num">{int(b.input_tokens)}</td><td className="num">{int(b.output_tokens)}</td></>
);
const CountHeads = () => <><th className="num split">Spend</th><th className="num">Calls</th><th className="num">Input tokens</th><th className="num">Output tokens</th></>;
const NOTHING: Counts = { calls: 0, cost: 0, input_tokens: 0, output_tokens: 0 };

function Months({ of: sp }: { of: Models["spend_by_provider"] }) {
  const now = sp.months["this"], last = sp.months["last"];
  return (
    <div className="table-wrap"><table>
      <thead>
        <tr><th rowSpan={2}>Provider / model</th>
          <th colSpan={4} className="split">This month{now && ` (from ${day(now.start)})`}</th>
          <th colSpan={4} className="split">Last month{now && last && ` (${day(last.start)} to ${day(now.start)})`}</th></tr>
        <tr><CountHeads /><CountHeads /></tr>
      </thead>
      <tbody>
        {sp.providers.flatMap((p) => [
          <tr key={p.id} className="group"><td>{p.label}</td><Cells of={p.this} /><Cells of={p.last} /></tr>,
          ...p.models.map((m) => <tr key={`${p.id}:${m.model}`}><td className="model">{m.model}</td><Cells of={m.this} /><Cells of={m.last} /></tr>),
        ])}
        <tr className="group"><td>All providers</td><Cells of={sp.totals["this"] ?? NOTHING} /><Cells of={sp.totals["last"] ?? NOTHING} /></tr>
      </tbody>
    </table></div>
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

function Provider({ p, span, range }: { p: Panel; span: 6 | 12; range: string }) {
  const lanes = Object.keys(p.lanes);
  return (
    <FoldCard panel={`provider-${p.id}`} span={span} title={
      <span className="provider-head">{p.label}
        <span className="meta">{money(p.month.cost)}{p.cap == null ? " · no cap" : ` of ${money(p.cap)} cap`} this month · {int(p.month.calls)} calls</span>
        {p.free_tier && <Badge>free tier</Badge>}
        {!p.key_set && <span className="status warn">{p.key_env} not set</span>}
        {p.key_source === "shared" && p.own_key_env && <span className="status warn" title="Other suite services bill the same key">shared key: set {p.own_key_env}</span>}
      </span>}>
      <dl className="facts">
        <div><dt>Calls today</dt><dd>{int(p.today_calls)}</dd></div>
        <div><dt>Calls in range</dt><dd>{int(p.range.calls)}</dd></div>
        <div><dt>Tokens in / out</dt><dd>{int(p.range.input_tokens)} / {int(p.range.output_tokens)}</dd></div>
        <div><dt>Last used</dt><dd>{p.last_used ? `${p.last_used.replace("T", " ").slice(0, 16)} server time` : "never"}</dd></div>
      </dl>
      <p className="hint">Lanes in range: {lanes.map(laneLabel).join(", ") || "none"}.{p.id === "anthropic" && p.cap != null && <> The cap also counts manual entries, which are not in the spend above: what is left is on <AppLink href="/ui/usage">Budget</AppLink>.</>}</p>
      {!p.models.length ? <Empty>No calls in this range.</Empty> : (
        <div className="table-wrap"><table>
          <thead><tr><th>Model, {range}</th><th className="num">Calls</th><th className="num">Input tokens</th><th className="num">Output tokens</th><th className="num">Spend</th></tr></thead>
          <tbody>{p.models.map((m) => (
            <tr key={m.model}><td><Dot token={modelToken(m.model)} />{m.model}</td><td className="num">{int(m.calls)}</td><td className="num">{int(m.input_tokens)}</td><td className="num">{int(m.output_tokens)}</td><td className="num">{money(m.cost)}</td></tr>
          ))}</tbody>
        </table></div>
      )}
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
            <Card title="Spend by provider and model"
              hint={<>This budget month and the one before, every profile, whatever the range above. Anthropic, xAI and Gemini are always listed; OpenAI and other rows (manual entries, local models) only when they have calls. Which agent spent it: <AppLink href="/ui/usage/agents">by agent</AppLink>.</>}>
              <Months of={data.spend_by_provider} />
            </Card>
            <Card title="Share by model" hint={`Of the spend in the selected range (${RANGES[range].toLowerCase()}).`}><Share models={data.models} /></Card>
            {data.providers.map((p) => <Provider key={p.id} p={p} span={data.providers.length === 1 ? 12 : 6} range={RANGES[range].toLowerCase()} />)}
          </Grid>
        </>
      )}
    </div>
  );
}
