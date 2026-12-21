// Where each bar, label and ribbon of the trust flow goes: a Sankey diagram (thin bars sized by packs, labels beside
// them, ribbons coloured by their tier all the way across). No React here, so the tests can hold the picture to the
// numbers.
import type { Json } from "@/lib/api";

type Data = Json<"/audit/trust/flow.json">;
export type Flow = Data["flows"][number];
export type Column = "tier" | "agent" | "merger";
/** What is pointed at: every flow that matches each part given stays lit. */
export type Hot = Partial<Record<Column, string>>;
export type Bar = { column: Column; id: string; packs: number; x: number; y: number; h: number; slot: number };
export type Ribbon = { key: string; hot: Pick<Flow, "tier" | "agent" | "merger">; tier: string; packs: number; d: string; width: number };

export const TIERS = ["HIGH", "MEDIUM", "LOW"] as const;
export const OTHER = "other";
export const WIDTH = 1000;
export const BAR = 10;
/** Each column's bar, and how much room a label beside it needs. */
export const X: Record<Column, number> = { tier: 150, agent: 455, merger: 770 };
const ROOM: Record<Column, number> = { tier: 44, agent: 50, merger: 52 };
const GAP: Record<Column, number> = { tier: 22, agent: 8, merger: 22 };
const INK = 380; // px of bar for all packs together
const THINNEST = 1.5;
/** At most this many agents are drawn; past it the smallest fold into one "other" bar (the table lists them all). */
export const MOST_AGENTS = 9;

/** "antigravity:gemini-4-neon" → "gemini-4-neon": the model, whatever harness ran it. */
export const modelOf = (agent: string) => agent.slice(agent.indexOf(":") + 1);
export const harnessOf = (agent: string) => (agent.includes(":") ? agent.slice(0, agent.indexOf(":")) : "");

export type Provider = "anthropic" | "xai" | "google" | "other";
/** Who makes a model, from its name. */
export const providerOf = (model: string): Provider =>
  /claude|opus|sonnet|haiku|fable/i.test(model) ? "anthropic" : /grok/i.test(model) ? "xai" : /gemini/i.test(model) ? "google" : "other";

/** The flows with each agent named by its model: one model run by two harnesses is one. */
export function byModel(flows: readonly Flow[]): Flow[] {
  const merged = new Map<string, Flow>();
  for (const f of flows) {
    const g = { ...f, agent: modelOf(f.agent) };
    const k = `${g.tier} ${g.agent} ${g.merger}`;
    const was = merged.get(k);
    merged.set(k, was ? { ...was, packs: was.packs + g.packs } : g);
  }
  return [...merged.values()];
}

export const lit = (f: Pick<Flow, "tier" | "agent" | "merger">, hot: Hot | null) =>
  !hot || (Object.keys(hot) as Column[]).every((c) => hot[c] === f[c]);

const sum = (of: readonly Flow[]) => of.reduce((n, f) => n + f.packs, 0);

/** The flows with the smallest agents as one `other`, and who those are (largest first). */
export function fold(flows: readonly Flow[], most = MOST_AGENTS): { flows: Flow[]; folded: { agent: string; packs: number }[] } {
  const by = new Map<string, number>();
  for (const f of flows) by.set(f.agent, (by.get(f.agent) ?? 0) + f.packs);
  const ranked = [...by].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  if (ranked.length <= most) return { flows: [...flows], folded: [] };
  const out = new Set(ranked.slice(most - 1).map(([a]) => a));
  const merged = new Map<string, Flow>();
  for (const f of flows) {
    const g = out.has(f.agent) ? { ...f, agent: OTHER } : { ...f };
    const k = `${g.tier} ${g.agent} ${g.merger}`;
    const was = merged.get(k);
    merged.set(k, was ? { ...was, packs: was.packs + g.packs } : g);
  }
  return { flows: [...merged.values()], folded: ranked.slice(most - 1).map(([agent, packs]) => ({ agent, packs })) };
}

/** Server first, then a person, then no PR; grants in the order of their ids. */
const MERGERS = ["earned", "grant:", "person", "no_pr"];
const place = (m: string) => MERGERS.findIndex((k) => m.startsWith(k));

/** `mergers` are drawn even with no packs, so a live grant nothing uses is still on the page. */
export function layout(flows: readonly Flow[], mergers: readonly string[] = []) {
  const total = sum(flows);
  const thick = (n: number) => Math.max(THINNEST, (n / (total || 1)) * INK);
  const mean = (agent: string) => { // the agent's weighted tier position: ordering by it crosses fewest ribbons
    const mine = flows.filter((f) => f.agent === agent);
    return mine.reduce((n, f) => n + TIERS.indexOf(f.tier) * f.packs, 0) / (sum(mine) || 1);
  };
  const agents = [...new Set(flows.map((f) => f.agent))];
  const ids: Record<Column, string[]> = {
    tier: TIERS.filter((t) => flows.some((f) => f.tier === t)),
    agent: agents.filter((a) => a !== OTHER).sort((a, b) => mean(a) - mean(b) || a.localeCompare(b))
      .concat(agents.includes(OTHER) ? [OTHER] : []),
    merger: [...new Set([...flows.map((f) => f.merger), ...mergers])].sort((a, b) => place(a) - place(b) || a.localeCompare(b)),
  };

  const columns = (Object.keys(ids) as Column[]).map((column) => {
    let y = 0;
    const bars = ids[column].map((id): Bar => {
      const mine = flows.filter((f) => f[column] === id);
      const h = mine.length ? mine.reduce((n, f) => n + thick(f.packs), 0) : THINNEST;
      const slot = Math.max(h, ROOM[column]);
      const bar = { column, id, packs: sum(mine), x: X[column], y: y + (slot - h) / 2, h, slot };
      y += slot + GAP[column];
      return bar;
    });
    return { bars, height: Math.max(0, y - GAP[column]) };
  });
  const height = Math.max(...columns.map((c) => c.height));
  const bars = columns.flatMap((c) => c.bars.map((b) => ({ ...b, y: b.y + (height - c.height) / 2 })));
  const barOf = new Map(bars.map((b) => [`${b.column} ${b.id}`, b]));
  const yOf = (c: Column, f: Flow) => { const b = barOf.get(`${c} ${f[c]}`)!; return b.y + b.h / 2; };

  /** Where each flow meets a bar's side: stacked by where its other end is, so ribbons leave a bar without crossing. */
  const ends = (column: Column, other: Column) => {
    const at = new Map<Flow, number>();
    for (const id of ids[column]) {
      const b = barOf.get(`${column} ${id}`)!;
      const mine = flows.filter((f) => f[column] === id)
        .sort((p, q) => yOf(other, p) - yOf(other, q) || TIERS.indexOf(p.tier) - TIERS.indexOf(q.tier));
      let y = b.y;
      for (const f of mine) { at.set(f, y + thick(f.packs) / 2); y += thick(f.packs); }
    }
    return at;
  };
  const fromTier = ends("tier", "agent"), intoAgent = ends("agent", "tier");
  const outOfAgent = ends("agent", "merger"), intoMerger = ends("merger", "agent");

  const curve = (x1: number, y1: number, x2: number, y2: number) => {
    const mid = (x1 + x2) / 2;
    return `M${x1},${y1.toFixed(1)}C${mid},${y1.toFixed(1)} ${mid},${y2.toFixed(1)} ${x2},${y2.toFixed(1)}`;
  };
  const ribbons = flows.flatMap((f): Ribbon[] => {
    const one = { tier: f.tier, packs: f.packs, width: thick(f.packs), hot: { tier: f.tier, agent: f.agent, merger: f.merger } };
    const key = `${f.tier} ${f.agent} ${f.merger}`;
    return [
      { ...one, key: `in ${key}`, d: curve(X.tier + BAR, fromTier.get(f)!, X.agent, intoAgent.get(f)!) },
      { ...one, key: `out ${key}`, d: curve(X.agent + BAR, outOfAgent.get(f)!, X.merger, intoMerger.get(f)!) },
    ];
  }).sort((a, b) => b.width - a.width); // the thin ones last, so a wide one never hides them
  return { total, height, bars, ribbons };
}
