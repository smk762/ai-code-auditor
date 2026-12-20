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
import { type Box, type Hot, layout, lit, TIERS, WIDTH } from "./layout-flow";
import "./flow.css";

type Data = Json<"/audit/trust/flow.json">;
type Units = Json<"/audit/trust/units.json">;
type Grant = Data["grants"][number];
type Standing = { rank: string; badges?: Units["units"][number]["badges"] };

const unitOf = (agent: string, tier: string) => `${agent}/${tier}`;
const FILTERS = { repo: "" };

/** Each agent and tier's rank, from the same answer as the ranks page. An agent that answer doesn't know has no history:
 *  it is at the policy's default. */
const standings = (units: Units | undefined, agents: readonly string[]) => new Map<string, Standing>([
  ...(units ? agents.flatMap((a) => TIERS.map((t) => [unitOf(a, t), { rank: units.policy.default }] as const)) : []),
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

/** The marks after a rank: a grant, a hold or a pin. Each is explained in the key and in full in the panel. */
const marks = (b: Standing["badges"]) => !b ? "" : `${b.grants.length ? " ◆" : ""}${b.suspended.length ? " ‖" : ""}${b.pinned || b.repo_pins.length ? " •" : ""}`;
const clip = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

type Tip = { x: number; y: number; title: string; lines: string[] };

function Graph({ d, at, panel }: { d: Data; at: Map<string, Standing>; panel: ListPanel }) {
  const box = useRef<HTMLDivElement>(null);
  const [hot, setHot] = useState<Hot | null>(null);
  const [tip, setTip] = useState<Tip | null>(null);
  const g = useMemo(() => layout(d.flows, d.grants.map((x) => `grant:${x.id}`)), [d]);

  const point = (to: Hot, title: string, lines: string[]) => {
    const move = (e: MouseEvent) => {
      const r = box.current?.getBoundingClientRect();
      setHot(to);
      if (r) setTip({ x: Math.min(e.clientX - r.left + 14, Math.max(0, r.width - 290)), y: e.clientY - r.top + 16, title, lines });
    };
    return { onMouseMove: move, onMouseLeave: () => { setHot(null); setTip(null); } };
  };
  const tierLines = (agent: string) => TIERS.flatMap((t) => {
    const r = d.results.find((x) => x.agent === agent && x.tier === t);
    return r ? [`${t}: ${resultWords(r)}`] : [];
  });
  const dim = (b: Box) => !!hot && !d.flows.some((f) => f[b.column] === b.id && lit(f, hot));

  return (
    <div className="flow-graph" ref={box}>
      <div className="table-wrap">
        <svg viewBox={`0 -26 ${WIDTH} ${g.height + 30}`} role="group" aria-label="Packs by tier, to the agents that claimed them, to who merges their fixes. The table below has the same numbers.">
          <g className="heads">
            <text x={0} y={-10}>Packs, by risk tier</text><text x={340} y={-10}>Agent, and its rank per tier</text><text x={850} y={-10}>Who would merge the fix now</text>
          </g>
          {g.ribbons.map((r) => (
            <path key={r.key} d={r.d} strokeWidth={r.width} className={`ribbon tier-${r.tier}${hot && !lit(r.hot as Required<Hot> as Data["flows"][number], hot) ? " dim" : ""}`}
              {...point(r.hot, `${plural(r.packs, "pack")}`, [`${r.tier} → ${r.hot.agent}`, `→ ${mergerWords(d, r.hot.merger ?? "").name}`])} />
          ))}
          {g.boxes.map((b) => {
            const mid = b.y + b.h / 2;
            const on = { className: `box ${b.column}${dim(b) ? " dim" : ""}`, "data-node": `${b.column}:${b.id}` };
            if (b.column === "tier") return (
              <g key={b.id} {...on} {...point({ tier: b.id }, b.id, [`${plural(b.packs, "pack")} claimed in the window`, `${int(d.open[b.id])} open now`])}>
                <rect x={b.x} y={b.y} width={b.w} height={b.h} rx={6} /><rect className={`edge tier-${b.id}`} x={b.x + b.w - 5} y={b.y} width={5} height={b.h} />
                <text x={b.x + 12} y={mid - 8} className="name">{b.id}</text>
                <text x={b.x + 12} y={mid + 8}>{int(b.packs)} claimed</text><text x={b.x + 12} y={mid + 22} className="faint">{int(d.open[b.id])} open now</text>
              </g>
            );
            if (b.column === "merger") {
              const w = mergerWords(d, b.id), grant = grantOf(d, b.id);
              const why = Object.entries(d.reasons[b.id] ?? {}).map(([k, n]) => `${int(n)}: ${k}`);
              return (
                <g key={b.id} {...on} {...point({ merger: b.id }, w.name, grant ? [scope(grant), `given by ${grant.by ?? "—"}: ${grant.reason ?? "no reason"}`] : why)}>
                  <rect x={b.x} y={b.y} width={b.w} height={b.h} rx={6} /><rect className={`edge ${b.id.split(":")[0]}`} x={b.x} y={b.y} width={5} height={b.h} />
                  <text x={b.x + 16} y={mid - 10} className="name">{w.name}</text>
                  <text x={b.x + 16} y={mid + 6}>{clip(w.note, 34)}</text><text x={b.x + 16} y={mid + 21} className="faint">{plural(b.packs, "pack")}</text>
                </g>
              );
            }
            return (
              <g key={b.id} {...on} {...point({ agent: b.id }, b.id, tierLines(b.id))}>
                <rect x={b.x} y={b.y} width={b.w} height={b.h} rx={6} />
                <text x={b.x + 12} y={mid - 7} className="name mono">{clip(b.id, 34)}</text>
                <text x={b.x + b.w - 12} y={mid - 7} textAnchor="end">{int(b.packs)}</text>
                {TIERS.map((t, i) => {
                  const unit = unitOf(b.id, t), s = at.get(unit);
                  return (
                    <RowLink key={t} panel={panel} id={unit} className="chip">
                      <title>{`${t}: ${s ? `rank ${s.rank}` : "no rank recorded"}`}</title>
                      <rect x={b.x + 10 + i * 101} y={mid + 1} width={97} height={18} rx={9} className={s?.rank === "merge" ? "merge" : s?.rank === "report" ? "report" : ""} />
                      <text x={b.x + 58.5 + i * 101} y={mid + 13.5} textAnchor="middle">{t === "MEDIUM" ? "MED" : t} {s?.rank ?? "—"}{marks(s?.badges)}</text>
                    </RowLink>
                  );
                })}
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
  const at = useMemo(() => standings(units.data, d?.flows.map((f) => f.agent) ?? []), [units.data, d]);
  const panel = useListPanel("trust-flow", d?.results.map((r) => unitOf(r.agent, r.tier)), (u) => `/ui/trust?open=${encodeURIComponent(u)}`);
  const idle = d && units.data ? [...new Set([...units.data.units, ...units.data.no_history].map((u) => u.agent))].filter((a) => !d.flows.some((f) => f.agent === a)) : [];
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
        <Card title="Which packs go to which agents, and who merges" hint="A ribbon is as thick as its packs. Point at anything to follow it; open a rank for its reason and what is left. A pack two agents claimed counts for each.">
          {d && <StaleNote error={error} />}
          {units.error && <p className="err" role="alert">Could not load the ranks: {units.error}</p>}
          {!d ? <NotYet error={error} /> : !d.flows.length ? <Empty>No agent claimed a pack{d.repo ? ` in ${d.repo}` : ""} in this window.</Empty> : (
            <>
              <Graph d={d} at={at} panel={panel} />
              <p className="hint flow-key">
                {TIERS.map((t) => <span key={t}><i className={`tier-${t}`} />{t}</span>)}
                <span><b>pr</b> opens PRs</span><span><b>merge</b> the server merges</span><span><b>report</b> no PR</span>
                <span>◆ a live grant</span><span>‖ a suspension</span><span>• a pin</span>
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
