"use client";
import { type MouseEvent, useMemo, useRef, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { StackBar } from "@/components/StackBar";
import { Card, Empty, PageHead, Pick, StaleNote } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { css, neutral, packStatus } from "@/lib/palette";
import { Code, NotYet, RankBadges } from "../parts";
import { UnitDetail } from "../UnitDetail";
import { BAR, type Bar, BOX, byModel, fold, harnessOf, type Hot, layout, lit, modelOf, OTHER, type Provider, providerOf, TIERS, WIDTH, X } from "./layout-flow";
import "./flow.css";

type Data = Json<"/audit/trust/flow.json">;
type Units = Json<"/audit/trust/units.json">;
type Standing = { rank: string; badges?: Units["units"][number]["badges"] };

const unitOf = (agent: string, tier: string) => `${agent}/${tier}`;
const FILTERS = { repo: "", range: "week" };
const RANGES = [["day", "Last day"], ["week", "Last week"]] as const;
/** Month and all time need a longer record than the 7 days the server keeps for claims. */
const SOON = ["Last month", "All time"];

/** Each agent and tier's rank, from the same answer as the ranks page. An agent that answer doesn't know has no history:
 *  its rank is the flow's own (`ranks`, the server's decision for it). */
const standings = (units: Units | undefined, ranks: Data["ranks"]) => new Map<string, Standing>([
  ...ranks.map((r) => [unitOf(r.agent, r.tier), { rank: r.rank }] as const),
  ...(units?.no_history ?? []).map((u) => [unitOf(u.agent, u.tier), { rank: u.rank }] as const),
  ...(units?.units ?? []).map((u) => [u.unit, { rank: u.rank, badges: u.badges }] as const),
]);

function mergerWords(merger: string): string {
  return merger === "earned" ? "Server merges" : merger === "no_pr" ? "No PR" : merger === "person" ? "A person merges" : "Server merges, by grant";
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

/** Marks for who makes a model, drawn here (simplified, not the companies' own artwork) in their brand colours. */
export function Logo({ of, x, y, size = 28 }: { of: Provider; x: number; y: number; size?: number }) {
  return (
    <svg x={x} y={y} width={size} height={size} viewBox="0 0 24 24" className={`logo ${of}`} aria-hidden="true">
      {of === "anthropic" && [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((i) => {
        const a = (i * Math.PI) / 6, r = i % 2 ? 8 : 11;
        return <line key={i} x1={12 + Math.cos(a) * 2.5} y1={12 + Math.sin(a) * 2.5} x2={12 + Math.cos(a) * r} y2={12 + Math.sin(a) * r} />;
      })}
      {of === "google" && <path d="M12 1.5C12.9 7.6 16.4 11.1 22.5 12C16.4 12.9 12.9 16.4 12 22.5C11.1 16.4 7.6 12.9 1.5 12C7.6 11.1 11.1 7.6 12 1.5Z" />}
      {of === "xai" && <path d="M4 4L20 20M20 4L13.2 10.8M4 20L9.2 14.8" />}
      {of === "other" && <><rect x="5" y="5" width="14" height="14" rx="3" /><rect x="9.5" y="9.5" width="5" height="5" rx="1" /></>}
    </svg>
  );
}

type Tip = { x: number; y: number; title: string; lines: string[] };
const LINE = 15;
const BOX_TEXT = 54; // a box's logo, and the text beside it

function Graph({ d, at, usual, panel }: { d: Data; at: Map<string, Standing>; usual: string; panel: ListPanel }) {
  const box = useRef<HTMLDivElement>(null);
  const [hot, setHot] = useState<Hot | null>(null);
  const [tip, setTip] = useState<Tip | null>(null);
  const { links, folded } = useMemo(() => fold(byModel(d.flows)), [d]);

  /** The agents running a model: one model in two harnesses is drawn as one. */
  const running = (model: string) => [...new Set(d.flows.filter((f) => modelOf(f.agent) === model).map((f) => f.agent))];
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
  const lines = (model: string) => (model !== OTHER && marked(model).length ? 3 : 2);
  const g = useMemo(() => layout(links, (m) => lines(m) * LINE + 24), [links, at, usual]); // eslint-disable-line react-hooks/exhaustive-deps

  const point = (to: Hot, title: string, text: string[]) => ({
    onMouseMove: (e: MouseEvent) => {
      const r = box.current?.getBoundingClientRect();
      setHot(to);
      if (r) setTip({ x: Math.min(e.clientX - r.left + 14, Math.max(0, r.width - 300)), y: e.clientY - r.top + 16, title, lines: text });
    },
    onMouseLeave: () => { setHot(null); setTip(null); },
  });
  const ended = (model: string) => TIERS.flatMap((t) => {
    const mine = d.results.filter((x) => modelOf(x.agent) === model && x.tier === t);
    const sum = Object.fromEntries(KEYS.map((k) => [k, mine.reduce((n, r) => n + r[k], 0)])) as Record<(typeof KEYS)[number], number>;
    return mine.length ? [`${t}: ${resultWords({ agent: model, tier: t, ...sum })}`] : [];
  });
  /** The unit a model's name opens: its busiest agent's busiest tier. */
  const busiest = (model: string) => {
    const units = running(model).flatMap((a) => TIERS.map((t) => ({ unit: unitOf(a, t),
      n: d.flows.filter((f) => f.agent === a && f.tier === t).reduce((n, f) => n + f.packs, 0) })));
    return units.sort((a, b) => b.n - a.n)[0]!.unit;
  };
  const dim = (b: Bar) => !!hot && !links.some((f) => f[b.column] === b.id && lit(f, hot));

  return (
    <div className="flow-graph" ref={box}>
      <div className="table-wrap">
        <svg viewBox={`0 -30 ${WIDTH} ${g.height + 40}`} role="group" aria-label="Packs by risk tier, to the models that claimed them. The table below has the same numbers.">
          <defs>
            <linearGradient id="gemini-mark" x1="0" y1="1" x2="1" y2="0"><stop offset="0" stopColor="#1a73e8" /><stop offset=".55" stopColor="#8e6bd8" /><stop offset="1" stopColor="#d9658b" /></linearGradient>
          </defs>
          <g className="heads">
            <text x={X.tier + BAR} y={-14} textAnchor="end">Risk tier</text>
            <text x={X.agent} y={-14}>Model</text>
          </g>
          <g className="ribbons">
            {g.ribbons.map((r) => (
              <g key={r.key} className={hot ? lit(r.hot, hot) ? "lit" : "dim" : undefined}>
                <path d={r.d} strokeWidth={r.width + 2} className="ring" />
                <path d={r.d} strokeWidth={r.width} className={`ribbon tier-${r.tier}`} {...point(r.hot, `${plural(r.packs, "pack")} · ${share(r.packs, g.total)}`, [`${r.tier} → ${r.hot.agent === OTHER ? "other models" : r.hot.agent}`])} />
              </g>
            ))}
          </g>
          {g.bars.map((b) => {
            const mid = b.y + b.h / 2;
            const on = { className: `node ${b.column}${dim(b) ? " dim" : ""}`, "data-node": `${b.column}:${b.id}` };
            if (b.column === "tier") return (
              <g key={b.id} {...on} {...point({ tier: b.id }, b.id, [`${plural(b.packs, "pack")} claimed in the window`, `${int(d.open[b.id])} open now`])}>
                <rect x={b.x} y={b.y} width={BAR} height={b.h} rx={2} className={`bar tier-${b.id}`} />
                <text x={b.x - 10} y={mid - 4} textAnchor="end" className="name">{b.id}</text>
                <text x={b.x - 10} y={mid + 12} textAnchor="end">{int(b.packs)} · {share(b.packs, g.total)}</text>
                <text x={b.x - 10} y={mid + 26} textAnchor="end" className="faint">{int(d.open[b.id])} open now</text>
              </g>
            );
            const other = b.id === OTHER, n = lines(b.id), first = mid - (n * LINE) / 2 + 11, tx = b.x + BOX_TEXT;
            const name = other ? plural(folded.length, "other model") : b.id;
            const marks = other ? [] : marked(b.id);
            return (
              <g key={b.id} {...on} {...point({ agent: b.id }, name, other ? folded.map((f) => `${f.agent}: ${int(f.packs)}`)
                : [...running(b.id).map((a) => `run as ${a}`), ...ended(b.id)])}>
                <rect x={b.x} y={b.y} width={BOX} height={b.h} rx={8} className="card-box" />
                <Logo of={other ? "other" : providerOf(b.id)} x={b.x + 14} y={mid - 14} />
                {other ? <text x={tx} y={first} className="name">{name}</text> : (
                  <RowLink panel={panel} id={busiest(b.id)} className="name-link"><text x={tx} y={first} className="name mono">{clip(b.id, 30)}</text></RowLink>
                )}
                <text x={tx} y={first + LINE}>{int(b.packs)} packs · {share(b.packs, g.total)}{other && " · listed in the table"}</text>
                {!!marks.length && (
                  <text x={tx} y={first + 2 * LINE} className="marks">
                    {clip(marks.join("  ·  "), 54).split(/(merge|grant|report|suspended|pinned)/).map((part, i) =>
                      /^(merge|grant|report|suspended|pinned)$/.test(part) ? <tspan key={i} className={`mark m-${part}`}>{part}</tspan> : part)}
                  </text>
                )}
              </g>
            );
          })}
        </svg>
      </div>
      {tip && <div className="flow-tip" style={{ left: tip.x, top: tip.y }}><b>{tip.title}</b>{tip.lines.map((l) => <div key={l}>{l}</div>)}</div>}
    </div>
  );
}

// How a claimed pack ended, in the one order the key, the bars, their labels and the hover text all use. An end that is
// a pack state takes that state's colour (lib/palette.ts), as on every page. A pack given back is to do again, so it
// takes that blue; it also sits between unverified and wontfix, whose amber and orange are too close to stand side by side.
const ENDS = [
  { key: "resolved", label: "resolved", color: packStatus("resolved") }, { key: "unverified", label: "unverified", color: packStatus("unverified") },
  { key: "returned", label: "given back", color: packStatus("todo") }, { key: "wontfix", label: "closed without a fix", color: packStatus("wontfix") },
  { key: "none", label: "no result yet", color: neutral() },
] as const;
const KEYS = ENDS.map((e) => e.key);
const resultWords = (r: Data["results"][number]) => ENDS.filter((e) => r[e.key]).map((e) => `${int(r[e.key])} ${e.label}`).join(", ") || "nothing";

type Result = Data["results"][number];
const ended = (r: Result) => KEYS.reduce((n, k) => n + r[k], 0);
const RANKS: string[] = ["report", "pr", "merge"];
const LEVELS: string[] = ["LOW", "MEDIUM", "HIGH"];

/** The table's columns. A tier and a rank sort by their level, and the bar by the share of its packs that resolved. */
function resultColumns(d: Data, at: Map<string, Standing>, panel: ListPanel): Column<Result>[] {
  const most = Math.max(1, ...d.results.map(ended));
  const to = (r: Result) => d.flows.filter((f) => f.agent === r.agent && f.tier === r.tier);
  const rank = (r: Result) => at.get(unitOf(r.agent, r.tier))?.rank;
  return [
    { key: "agent", label: "Agent", render: (r) => <RowLink panel={panel} id={unitOf(r.agent, r.tier)} className="mono nowrap">{r.agent}</RowLink> },
    { key: "tier", label: "Tier", term: "tier", sort: (r) => LEVELS.indexOf(r.tier) },
    { key: "rank", label: "Rank", term: "rank", value: rank, sort: (r) => { const i = RANKS.indexOf(rank(r) ?? ""); return i < 0 ? null : i; },
      render: (r) => { const s = at.get(unitOf(r.agent, r.tier)); return <><Code>{s?.rank ?? "—"}</Code>{s?.badges && <RankBadges of={s.badges} />}</>; } },
    { key: "packs", label: "Packs", num: true, info: "Packs the agent claimed in the range, in this tier. A pack two agents claimed counts for each.",
      value: (r) => to(r).reduce((n, f) => n + f.packs, 0), render: (r) => int(to(r).reduce((n, f) => n + f.packs, 0)) },
    { key: "ended", label: "How they ended", value: resultWords, sort: (r) => (ended(r) ? r.resolved / ended(r) : null),
      info: "Each claimed pack by its result so far, as one bar: its length is the row's packs against the busiest row's. The counts are in the bar's label and on hover. Given back: claimed, then released without a result, so another agent can take the pack.",
      render: (r) => {
        const total = ended(r);
        return (
          <div className="packs-ended" title={resultWords(r)}>
            <div className="room"><div style={{ width: `${(total / most) * 100}%` }}><StackBar parts={ENDS} counts={Object.fromEntries(KEYS.map((k) => [k, r[k]]))} /></div></div>
            <span className="muted nowrap">{total ? `${int(r.resolved)} of ${int(total)} resolved` : "nothing"}</span>
          </div>
        );
      } },
    { key: "merger", label: "Who would merge now", term: "who_merges", value: (r) => to(r).map((f) => `${f.packs}: ${mergerWords(f.merger)}${f.merger.startsWith("grant:") ? ` ${f.merger.slice(6)}` : ""}`).join("\n"),
      sort: (r) => to(r).map((f) => mergerWords(f.merger)).join(", "),
      render: (r) => to(r).map((f) => <div key={f.merger}>{int(f.packs)}: {mergerWords(f.merger)}{f.merger.startsWith("grant:") && <> <Code>{f.merger.slice(6)}</Code></>}</div>) },
  ];
}

function Numbers({ d, at, panel }: { d: Data; at: Map<string, Standing>; panel: ListPanel }) {
  return (
    <>
      <div className="legend ends-key">{ENDS.map((p) => <span key={p.key}><i style={{ background: css(p.color) }} />{p.label}</span>)}</div>
      <DataTable id="flow-rows" tableClass="rows" label="Agents by tier" columns={resultColumns(d, at, panel)} rows={d.results}
        keyOf={(r) => unitOf(r.agent, r.tier)} row={(r) => rowProps(panel, unitOf(r.agent, r.tier))} />
    </>
  );
}

export function FlowPage() {
  const { state, set } = useUrlState(FILTERS);
  const { data: d, error } = useApi("/audit/trust/flow.json", { query: { repo: state.repo, range: state.range === "day" ? "day" : "week" } });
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
          {" "}· <a href={`/audit/trust/flow.json?${new URLSearchParams({ range: d.range, ...(state.repo ? { repo: state.repo } : {}) })}`}>JSON</a>
        </>
      )}>
        <label>Range{" "}
          <select value={state.range === "day" ? "day" : "week"} onChange={(e) => set({ range: e.target.value })}>
            {RANGES.map(([k, name]) => <option key={k} value={k}>{name}</option>)}
            {SOON.map((name) => <option key={name} disabled>{name} (needs a longer record)</option>)}
          </select>
        </label>
        {d && <Pick label="Repo" value={state.repo} onChange={(repo) => set({ repo })} options={d.repos} names={Object.fromEntries(Object.keys(d.repos).map((r) => [r, r]))} />}
      </PageHead>
      <div className="grid">
        <Card title={`Packs claimed in the last ${state.range === "day" ? "day" : "week"}, by model`} hint="A ribbon is as thick as its packs, in its tier&apos;s colour all the way across. Point at anything to follow it; a model&apos;s name opens its busiest agent&apos;s rank. A pack two agents claimed counts for each.">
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
            </>
          )}
          {d && <p className="hint">This is a short window of work <b>claimed</b>, not trust <b>earned</b> over a model&apos;s whole record: a model that leads here may hold a short clean run of merged PRs. Rank follows <AppLink href="/ui/trust/flow/earned">what each model has earned</AppLink>.</p>}
          {d && !!d.shared_token_packs && <p className="hint">Not drawn: {plural(d.shared_token_packs, "pack")} claimed with the shared token (people and the CLI).</p>}
          {!!idle.length && <p className="hint">Claimed nothing here in this window: {idle.map((a, i) => <span key={a}>{i > 0 && ", "}<Code>{a}</Code></span>)}.</p>}
        </Card>
        {d && !!d.flows.length && (
          <Card title="The same numbers, and who would merge" hint={<>{d.note} Grants are given and revoked on <AppLink href="/ui/trust/policy/merge-grants">Merge grants</AppLink>; the rules are <AppLink href="/ui/trust/policy">the trust policy</AppLink>.</>}>
            <Numbers d={d} at={at} panel={panel} />
          </Card>
        )}
      </div>
      <SidePanel panel={panel} label="Agent in a tier" full={null}>{(unit) => <UnitDetail unit={unit} />}</SidePanel>
    </div>
  );
}
