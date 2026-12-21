"use client";
import { type MouseEvent, useMemo, useRef, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Card, Empty, PageHead, Pick, StaleNote } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural, until } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { Code, NotYet, RankBadges } from "../parts";
import { UnitDetail } from "../UnitDetail";
import { BAR, type Bar, fold, type Hot, layout, lit, OTHER, TIERS, WIDTH, X } from "./layout-flow";
import "./flow.css";

type Data = Json<"/audit/trust/flow.json">;
type Units = Json<"/audit/trust/units.json">;
type Grant = Data["grants"][number];
type Standing = { rank: string; badges?: Units["units"][number]["badges"] };

const unitOf = (agent: string, tier: string) => `${agent}/${tier}`;
const FILTERS = { repo: "" };

/** Each agent and tier's rank, from the same answer as the ranks page. An agent that answer doesn't know has no history:
 *  its rank is the flow's own (`ranks`, the server's decision for it). */
const standings = (units: Units | undefined, ranks: Data["ranks"]) => new Map<string, Standing>([
  ...(units ? ranks.map((r) => [unitOf(r.agent, r.tier), { rank: r.rank }] as const) : []),
  ...(units?.no_history ?? []).map((u) => [unitOf(u.agent, u.tier), { rank: u.rank }] as const),
  ...(units?.units ?? []).map((u) => [u.unit, { rank: u.rank, badges: u.badges }] as const),
]);

const grantOf = (d: Data, merger: string) => d.grants.find((g) => `grant:${g.id}` === merger);
const scope = (g: Grant) =>
  `${g.agent === "*" ? "any agent" : g.agent}, ${g.tier_ceiling ? `up to ${g.tier_ceiling}` : "any tier"}, ${g.repos.length > 2 ? plural(g.repos.length, "repo") : g.repos.join(", ")}`;

/** "expires in 6 d", or "expired" on a page left open past it. */
const expiry = (iso: string) => { const u = until(iso); return u === "expired" ? u : `expires ${u}`; };

function mergerWords(d: Data, merger: string): { name: string; note: string } {
  if (merger === "earned") return { name: "Server merges", note: "on the agent's own rank" };
  if (merger === "no_pr") return { name: "No PR", note: "suspended or pinned at report" };
  if (merger === "person") return { name: "A person merges", note: "the agent opens the PR" };
  const g = grantOf(d, merger);
  return { name: "Server merges, by grant", note: g ? `${g.id}, ${expiry(g.expires)}` : merger.slice("grant:".length) };
}

const clip = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);
const share = (n: number, of: number) => `${Math.round((n / (of || 1)) * 100)}%`;
const SHORT: Record<string, string> = { HIGH: "HIGH", MEDIUM: "MED", LOW: "LOW" };

/** What sets an agent's tier apart from the rest: a rank other than the default, a grant, a suspension or a pin. */
function exceptions(s: Standing | undefined, usual: string): string[] {
  if (!s) return [];
  const b = s.badges;
  return [
    ...(s.rank !== usual ? [s.rank] : []),
    ...(b?.grants.length ? ["◆ grant"] : []),
    ...(b?.suspended.length ? ["‖ suspended"] : []),
    ...(b && (b.pinned || b.repo_pins.length) ? ["• pinned"] : []),
  ];
}

type Tip = { x: number; y: number; title: string; lines: string[] };

function Graph({ d, at, usual, panel }: { d: Data; at: Map<string, Standing>; usual: string; panel: ListPanel }) {
  const box = useRef<HTMLDivElement>(null);
  const [hot, setHot] = useState<Hot | null>(null);
  const [tip, setTip] = useState<Tip | null>(null);
  const { flows, folded } = useMemo(() => fold(d.flows), [d]);
  const g = useMemo(() => layout(flows, d.grants.map((x) => `grant:${x.id}`)), [flows, d]);

  const point = (to: Hot, title: string, lines: string[]) => ({
    onMouseMove: (e: MouseEvent) => {
      const r = box.current?.getBoundingClientRect();
      setHot(to);
      if (r) setTip({ x: Math.min(e.clientX - r.left + 14, Math.max(0, r.width - 300)), y: e.clientY - r.top + 16, title, lines });
    },
    onMouseLeave: () => { setHot(null); setTip(null); },
  });
  const ended = (agent: string) => TIERS.flatMap((t) => {
    const r = d.results.find((x) => x.agent === agent && x.tier === t);
    return r ? [`${t}: ${resultWords(r)}`] : [];
  });
  const dim = (b: Bar) => !!hot && !flows.some((f) => f[b.column] === b.id && lit(f, hot));
  const biggest = (agent: string) => TIERS.map((t) => ({ t, n: d.flows.filter((f) => f.agent === agent && f.tier === t).reduce((n, f) => n + f.packs, 0) }))
    .sort((a, b) => b.n - a.n)[0]!.t;

  return (
    <div className="flow-graph" ref={box}>
      <div className="table-wrap">
        <svg viewBox={`0 -30 ${WIDTH} ${g.height + 40}`} role="group" aria-label="Packs by tier, to the agents that claimed them, to who would merge their fixes. The table below has the same numbers.">
          <g className="heads">
            <text x={X.tier + BAR} y={-14} textAnchor="end">Risk tier</text>
            <text x={X.agent} y={-14}>Agent</text>
            <text x={X.merger} y={-14}>Who would merge it now</text>
          </g>
          <g className="ribbons">
            {g.ribbons.map((r) => (
              <path key={r.key} d={r.d} strokeWidth={r.width} className={`ribbon tier-${r.tier}${hot ? lit(r.hot, hot) ? " lit" : " dim" : ""}`}
                {...point(r.hot, `${plural(r.packs, "pack")} · ${share(r.packs, g.total)}`, [`${r.tier} → ${r.hot.agent === OTHER ? "other agents" : r.hot.agent}`, `→ ${mergerWords(d, r.hot.merger).name}`])} />
            ))}
          </g>
          {g.bars.map((b) => {
            const mid = b.y + b.h / 2;
            const on = { className: `node ${b.column}${dim(b) ? " dim" : ""}`, "data-node": `${b.column}:${b.id}` };
            const bar = <rect x={b.x} y={b.y} width={BAR} height={b.h} rx={2} className={b.column === "tier" ? `bar tier-${b.id}` : `bar ${b.id.split(":")[0]}`} />;
            if (b.column === "tier") return (
              <g key={b.id} {...on} {...point({ tier: b.id }, b.id, [`${plural(b.packs, "pack")} claimed in the window`, `${int(d.open[b.id])} open now`])}>
                {bar}
                <text x={b.x - 10} y={mid - 4} textAnchor="end" className="name">{b.id}</text>
                <text x={b.x - 10} y={mid + 12} textAnchor="end">{int(b.packs)} · {share(b.packs, g.total)}</text>
                <text x={b.x - 10} y={mid + 26} textAnchor="end" className="faint">{int(d.open[b.id])} open now</text>
              </g>
            );
            if (b.column === "merger") {
              const w = mergerWords(d, b.id), grant = grantOf(d, b.id);
              const why = Object.entries(d.reasons[b.id] ?? {}).map(([k, n]) => `${int(n)}: ${k}`);
              return (
                <g key={b.id} {...on} {...point({ merger: b.id }, w.name, grant ? [scope(grant), `given by ${grant.by ?? "—"}: ${grant.reason ?? "no reason"}`] : why)}>
                  {bar}
                  <text x={b.x + BAR + 10} y={mid - 10} className="name">{w.name}</text>
                  <text x={b.x + BAR + 10} y={mid + 6}>{plural(b.packs, "pack")} · {share(b.packs, g.total)}</text>
                  <text x={b.x + BAR + 10} y={mid + 21} className="faint">{clip(w.note, 36)}</text>
                </g>
              );
            }
            if (b.id === OTHER) return (
              <g key={b.id} {...on} {...point({ agent: OTHER }, `${plural(folded.length, "other agent")}`, folded.map((f) => `${f.agent}: ${int(f.packs)}`))}>
                {bar}
                <text x={b.x + BAR + 8} y={mid - 3} className="name halo">{plural(folded.length, "other agent")}</text>
                <text x={b.x + BAR + 8} y={mid + 12} className="halo">{int(b.packs)} · {share(b.packs, g.total)} · listed in the table</text>
              </g>
            );
            const marked = TIERS.flatMap((t) => exceptions(at.get(unitOf(b.id, t)), usual).map((x) => ({ t, x })));
            return (
              <g key={b.id} {...on} {...point({ agent: b.id }, b.id, ended(b.id))}>
                {bar}
                <RowLink panel={panel} id={unitOf(b.id, biggest(b.id))} className="name-link">
                  <text x={b.x + BAR + 8} y={mid - 3} className="name mono halo">{clip(b.id, 34)}</text>
                </RowLink>
                <text x={b.x + BAR + 8} y={mid + 12} className="halo">
                  {int(b.packs)} · {share(b.packs, g.total)}
                  {marked.map(({ t, x }) => <tspan key={t + x} className={`mark ${x.split(" ").at(-1)}`}>{`   ·  ${SHORT[t]} ${x}`}</tspan>)}
                </text>
              </g>
            );
          })}
        </svg>
      </div>
      {tip && <div className="flow-tip" style={{ left: tip.x, top: tip.y }}><b>{tip.title}</b>{tip.lines.map((l) => <div key={l}>{l}</div>)}</div>}
    </div>
  );
}

const RESULT = { resolved: "resolved", unverified: "unverified", wontfix: "closed without a fix", returned: "given back", none: "no result yet" } as const;
const KEYS = Object.keys(RESULT) as (keyof typeof RESULT)[];
const resultWords = (r: Data["results"][number]) => KEYS.filter((k) => r[k]).map((k) => `${int(r[k])} ${RESULT[k]}`).join(", ") || "nothing";

function Numbers({ d, at, panel }: { d: Data; at: Map<string, Standing>; panel: ListPanel }) {
  return (
    <div className="table-wrap">
      <table className="rows" id="flow-rows">
        <thead><tr><th>Agent</th><th>Tier</th><th>Rank</th><th className="num">Packs</th><th>How they ended</th><th>Who would merge now</th></tr></thead>
        <tbody>
          {d.results.map((r) => {
            const unit = unitOf(r.agent, r.tier), s = at.get(unit);
            const to = d.flows.filter((f) => f.agent === r.agent && f.tier === r.tier);
            return (
              <tr key={unit} {...rowProps(panel, unit)}>
                <td><RowLink panel={panel} id={unit} className="mono nowrap">{r.agent}</RowLink></td>
                <td>{r.tier}</td>
                <td><Code>{s?.rank ?? "—"}</Code>{s?.badges && <RankBadges of={s.badges} />}</td>
                <td className="num">{int(to.reduce((n, f) => n + f.packs, 0))}</td>
                <td>{resultWords(r)}</td>
                <td>{to.map((f) => <div key={f.merger}>{int(f.packs)}: {mergerWords(d, f.merger).name}{f.merger.startsWith("grant:") && <> <Code>{f.merger.slice(6)}</Code></>}</div>)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function FlowPage() {
  const { state, set } = useUrlState(FILTERS);
  const { data: d, error } = useApi("/audit/trust/flow.json", { query: { repo: state.repo } });
  const units = useApi("/audit/trust/units.json");
  const usual = units.data?.policy.default ?? "pr";
  const at = useMemo(() => standings(units.data, d?.ranks ?? []), [units.data, d]);
  const panel = useListPanel("trust-flow", d?.results.map((r) => unitOf(r.agent, r.tier)), (u) => `/ui/trust?open=${encodeURIComponent(u)}`);
  const idle = d && units.data ? [...new Set([...units.data.units, ...units.data.no_history].map((u) => u.agent))].filter((a) => a !== "unknown" && !d.flows.some((f) => f.agent === a)) : [];
  return (
    <div className="trust">
      <PageHead title="Trust flow" sub={d && (
        <>
          Packs claimed {String(d.record.since).slice(0, 10)} to {String(d.record.until).slice(0, 10)}, counted {ago(d.record.generated_at)}; ranks and grants as of now
          {" "}· <a href={`/audit/trust/flow.json${state.repo ? `?repo=${encodeURIComponent(state.repo)}` : ""}`}>JSON</a>
        </>
      )}>
        {d && <Pick label="Repo" value={state.repo} onChange={(repo) => set({ repo })} options={d.repos} names={Object.fromEntries(Object.keys(d.repos).map((r) => [r, r]))} />}
      </PageHead>
      <div className="grid">
        <Card title="Which packs go to which agents, and who merges" hint="A ribbon is as thick as its packs, in its tier&apos;s colour all the way across. Point at anything to follow it; an agent&apos;s name opens its rank. A pack two agents claimed counts for each.">
          {d && <StaleNote error={error} />}
          {units.error && <p className="err" role="alert">Could not load the ranks: {units.error}</p>}
          {!d ? <NotYet error={error} /> : !d.flows.length ? <Empty>No agent claimed a pack{d.repo ? ` in ${d.repo}` : ""} in this window.</Empty> : (
            <>
              <Graph d={d} at={at} usual={usual} panel={panel} />
              <p className="hint flow-key">
                {TIERS.map((t) => <span key={t}><i className={`tier-${t}`} />{t}</span>)}
                <span>Every agent is at <Code>{usual}</Code> in every tier unless marked: <b>merge</b> the server merges its PRs,
                  {" "}<b>report</b> it opens none, ◆ a live grant, ‖ a suspension, • a pin</span>
              </p>
              <p className="hint">{d.note}</p>
            </>
          )}
          {d && !!d.shared_token_packs && <p className="hint">Not drawn: {plural(d.shared_token_packs, "pack")} claimed with the shared token (people and the CLI).</p>}
          {!!idle.length && <p className="hint">Claimed nothing here in this window: {idle.map((a, i) => <span key={a}>{i > 0 && ", "}<Code>{a}</Code></span>)}.</p>}
        </Card>
        {d && !!d.flows.length && (
          <Card title="The same numbers" hint={<>Grants are given and revoked on <AppLink href="/ui/trust/policy/merge-grants">Merge grants</AppLink>; the rules are <AppLink href="/ui/trust/policy">the trust policy</AppLink>.</>}>
            <Numbers d={d} at={at} panel={panel} />
          </Card>
        )}
      </div>
      <SidePanel panel={panel} label="Agent in a tier" full={null}>{(unit) => <UnitDetail unit={unit} />}</SidePanel>
    </div>
  );
}
