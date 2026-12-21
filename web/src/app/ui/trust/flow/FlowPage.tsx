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
import { BAR, type Bar, byModel, fold, harnessOf, type Hot, layout, lit, modelOf, OTHER, type Provider, providerOf, TIERS, WIDTH, X } from "./layout-flow";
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

/** Simplified marks for who makes a model, drawn here (not the companies' own artwork): in the text colour, so the
 *  tiers keep the only hues on the chart. */
function Logo({ of, x, y, size = 17 }: { of: Provider; x: number; y: number; size?: number }) {
  return (
    <svg x={x} y={y} width={size} height={size} viewBox="0 0 24 24" className="logo" aria-hidden="true">
      {of === "anthropic" && [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((i) => {
        const a = (i * Math.PI) / 6, r = i % 2 ? 7.5 : 10.5;
        return <line key={i} x1={12 + Math.cos(a) * 2.5} y1={12 + Math.sin(a) * 2.5} x2={12 + Math.cos(a) * r} y2={12 + Math.sin(a) * r} />;
      })}
      {of === "google" && <path d="M12 2C12.8 7.6 16.4 11.2 22 12C16.4 12.8 12.8 16.4 12 22C11.2 16.4 7.6 12.8 2 12C7.6 11.2 11.2 7.6 12 2Z" className="solid" />}
      {of === "xai" && <path d="M4 4L20 20M20 4L13.2 10.8M4 20L9.2 14.8" />}
      {of === "other" && <><rect x="5" y="5" width="14" height="14" rx="3" /><rect x="9.5" y="9.5" width="5" height="5" rx="1" /></>}
    </svg>
  );
}

type Tip = { x: number; y: number; title: string; lines: string[] };

function Graph({ d, at, usual, panel }: { d: Data; at: Map<string, Standing>; usual: string; panel: ListPanel }) {
  const box = useRef<HTMLDivElement>(null);
  const [hot, setHot] = useState<Hot | null>(null);
  const [tip, setTip] = useState<Tip | null>(null);
  const { flows, folded } = useMemo(() => fold(byModel(d.flows)), [d]);
  const g = useMemo(() => layout(flows, d.grants.map((x) => `grant:${x.id}`)), [flows, d]);

  const point = (to: Hot, title: string, lines: string[]) => ({
    onMouseMove: (e: MouseEvent) => {
      const r = box.current?.getBoundingClientRect();
      setHot(to);
      if (r) setTip({ x: Math.min(e.clientX - r.left + 14, Math.max(0, r.width - 300)), y: e.clientY - r.top + 16, title, lines });
    },
    onMouseLeave: () => { setHot(null); setTip(null); },
  });
  /** The agents running a model, here and in the table: one model in two harnesses is drawn as one. */
  const running = (model: string) => [...new Set(d.flows.filter((f) => modelOf(f.agent) === model).map((f) => f.agent))];
  const ended = (model: string) => TIERS.flatMap((t) => {
    const mine = d.results.filter((x) => modelOf(x.agent) === model && x.tier === t);
    const sum = Object.fromEntries(KEYS.map((k) => [k, mine.reduce((n, r) => n + r[k], 0)])) as Record<(typeof KEYS)[number], number>;
    return mine.length ? [`${t}: ${resultWords({ agent: model, tier: t, ...sum })}`] : [];
  });
  const dim = (b: Bar) => !!hot && !flows.some((f) => f[b.column] === b.id && lit(f, hot));
  /** The unit a model's name opens: its busiest agent's busiest tier. */
  const busiest = (model: string) => {
    const units = running(model).flatMap((a) => TIERS.map((t) => ({ unit: unitOf(a, t),
      n: d.flows.filter((f) => f.agent === a && f.tier === t).reduce((n, f) => n + f.packs, 0) })));
    return units.sort((a, b) => b.n - a.n)[0]!.unit;
  };
  /** What sets a model apart in a tier, once for the agents that share it; the harnesses are named when not all do. */
  const marked = (model: string) => {
    const members = running(model), found = new Map<string, { t: string; x: string; who: string[] }>();
    for (const a of members) for (const t of TIERS) for (const x of exceptions(at.get(unitOf(a, t)), usual)) {
      const one = found.get(`${t} ${x}`) ?? { t, x, who: [] };
      one.who.push(harnessOf(a));
      found.set(`${t} ${x}`, one);
    }
    return [...found.values()].sort((a, b) => TIERS.indexOf(a.t as never) - TIERS.indexOf(b.t as never))
      .map((m) => `${SHORT[m.t]} ${m.x}${m.who.length < members.length ? ` (${m.who.join(", ")})` : ""}`);
  };

  return (
    <div className="flow-graph" ref={box}>
      <div className="table-wrap">
        <svg viewBox={`0 -30 ${WIDTH} ${g.height + 40}`} role="group" aria-label="Packs by tier, to the agents that claimed them, to who would merge their fixes. The table below has the same numbers.">
          <g className="heads">
            <text x={X.tier + BAR} y={-14} textAnchor="end">Risk tier</text>
            <text x={X.agent} y={-14}>Model</text>
            <text x={X.merger} y={-14}>Who would merge it now</text>
          </g>
          <g className="ribbons">
            {g.ribbons.map((r) => (
              <path key={r.key} d={r.d} strokeWidth={r.width} className={`ribbon tier-${r.tier}${hot ? lit(r.hot, hot) ? " lit" : " dim" : ""}`}
                {...point(r.hot, `${plural(r.packs, "pack")} · ${share(r.packs, g.total)}`, [`${r.tier} → ${r.hot.agent === OTHER ? "other models" : r.hot.agent}`, `→ ${mergerWords(d, r.hot.merger).name}`])} />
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
              <g key={b.id} {...on} {...point({ agent: OTHER }, plural(folded.length, "other model"), folded.map((f) => `${f.agent}: ${int(f.packs)}`))}>
                {bar}
                <Logo of="other" x={b.x + BAR + 8} y={mid - 27} />
                <text x={b.x + BAR + 8} y={mid + 1} className="name halo">{plural(folded.length, "other model")}</text>
                <text x={b.x + BAR + 8} y={mid + 16} className="halo">{int(b.packs)} · {share(b.packs, g.total)} · listed in the table</text>
              </g>
            );
            return (
              <g key={b.id} {...on} {...point({ agent: b.id }, b.id, [...running(b.id).map((a) => `run as ${a}`), ...ended(b.id)])}>
                {bar}
                <Logo of={providerOf(b.id)} x={b.x + BAR + 8} y={mid - 27} />
                <RowLink panel={panel} id={busiest(b.id)} className="name-link">
                  <text x={b.x + BAR + 8} y={mid + 1} className="name mono halo">{clip(b.id, 34)}</text>
                </RowLink>
                <text x={b.x + BAR + 8} y={mid + 16} className="halo">
                  {int(b.packs)} · {share(b.packs, g.total)}
                  {marked(b.id).map((m) => <tspan key={m} className={`mark ${/merge|grant|report|suspended|pinned/.exec(m)?.[0] ?? ""}`}>{`   ·  ${m}`}</tspan>)}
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
        <Card title="Which packs go to which agents, and who merges" hint="A ribbon is as thick as its packs, in its tier&apos;s colour all the way across. Point at anything to follow it; a model&apos;s name opens its busiest agent&apos;s rank. A pack two agents claimed counts for each.">
          {d && <StaleNote error={error} />}
          {units.error && <p className="err" role="alert">Could not load the ranks: {units.error}</p>}
          {!d ? <NotYet error={error} /> : !d.flows.length ? <Empty>No agent claimed a pack{d.repo ? ` in ${d.repo}` : ""} in this window.</Empty> : (
            <>
              <Graph d={d} at={at} usual={usual} panel={panel} />
              <p className="hint flow-key">
                {TIERS.map((t) => <span key={t}><i className={`tier-${t}`} />{t}</span>)}
                <span>One model run by two harnesses (say Claude Code and the fix loop) is drawn once; the table splits them.</span>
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
