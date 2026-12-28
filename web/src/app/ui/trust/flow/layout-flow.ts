// Where each bar, box and ribbon of the trust flow goes: risk tiers as thin bars sized by packs, each running into the
// boxes of the models that claimed them, a ribbon in its tier's colour all the way. No React here, so the tests can
// hold the picture to the numbers.
import type { Json } from "@/lib/api";

type Data = Json<"/audit/trust/flow.json">;
type Flow = Data["flows"][number];
/** Packs of one tier that one model claimed. */
export type Link = { tier: Flow["tier"]; agent: string; packs: number };
export type Column = "tier" | "agent";
/** What is pointed at: every link that matches each part given stays lit. */
export type Hot = Partial<Record<Column, string>>;
/** A tier's bar, or a model's box: `h` is its height, `slot` the room it takes (a tier's label may need more). */
export type Bar = { column: Column; id: string; packs: number; x: number; y: number; h: number; slot: number };
export type Ribbon = { key: string; hot: Pick<Link, "tier" | "agent">; tier: string; packs: number; d: string; width: number };

export const TIERS = ["HIGH", "MEDIUM", "LOW"] as const;
/** The folded box. Not a model name (those are `[a-z0-9][a-z0-9._-]*`), so a model named "other" is not merged into it. */
export const OTHER = "*folded";
export const WIDTH = 860;
export const BAR = 10;
export const BOX = 380; // a model's box is this wide
/** Each column's left edge. */
export const X: Record<Column, number> = { tier: 150, agent: 470 };
const TIER_ROOM = 44;
const GAP: Record<Column, number> = { tier: 22, agent: 10 };
const INK = 360; // px of ribbon for all packs together
const THINNEST = 1.5;
/** At most this many models are drawn; past it the smallest fold into one "other" (the table lists them all). */
export const MOST_AGENTS = 9;

/** "antigravity:gemini-4-neon" → "gemini-4-neon": the model, whatever harness ran it. */
export const modelOf = (agent: string) => agent.slice(agent.indexOf(":") + 1);
export const harnessOf = (agent: string) => (agent.includes(":") ? agent.slice(0, agent.indexOf(":")) : "");

export type Provider = "anthropic" | "xai" | "google" | "other";
/** Who makes a model, from its name. */
export const providerOf = (model: string): Provider =>
  /claude|opus|sonnet|haiku|fable/i.test(model) ? "anthropic" : /grok/i.test(model) ? "xai" : /gemini/i.test(model) ? "google" : "other";

/** The packs by tier and model: one model run by two harnesses is one, and who merges is left out. */
export function byModel(flows: readonly Pick<Flow, "tier" | "agent" | "packs">[]): Link[] {
  const merged = new Map<string, Link>();
  for (const f of flows) {
    const k = `${f.tier} ${modelOf(f.agent)}`;
    const was = merged.get(k);
    merged.set(k, was ? { ...was, packs: was.packs + f.packs } : { tier: f.tier, agent: modelOf(f.agent), packs: f.packs });
  }
  return [...merged.values()];
}

export const lit = (f: Pick<Link, "tier" | "agent">, hot: Hot | null) =>
  !hot || (Object.keys(hot) as Column[]).every((c) => hot[c] === f[c]);

const sum = (of: readonly Link[]) => of.reduce((n, f) => n + f.packs, 0);

/** The links with the smallest models as one `other`, and who those are (largest first). */
export function fold(links: readonly Link[], most = MOST_AGENTS): { links: Link[]; folded: { agent: string; packs: number }[] } {
  const by = new Map<string, number>();
  for (const f of links) by.set(f.agent, (by.get(f.agent) ?? 0) + f.packs);
  const ranked = [...by].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  if (ranked.length <= most) return { links: [...links], folded: [] };
  const out = new Set(ranked.slice(most - 1).map(([a]) => a));
  const merged = new Map<string, Link>();
  for (const f of links) {
    const g = out.has(f.agent) ? { ...f, agent: OTHER } : { ...f };
    const k = `${g.tier} ${g.agent}`;
    const was = merged.get(k);
    merged.set(k, was ? { ...was, packs: was.packs + g.packs } : g);
  }
  return { links: [...merged.values()], folded: ranked.slice(most - 1).map(([agent, packs]) => ({ agent, packs })) };
}

/** `room(model)` is the height a model's box needs for its text; the ribbons need no more than their own thickness. */
export function layout(links: readonly Link[], room: (agent: string) => number = () => 54) {
  // Only a tier with a bar of its own has anywhere to come from: `ids.tier` is built from TIERS, and `fromTier` is
  // filled per bar. The API sends one of TIERS, but a stored record or an older/newer severity map can hold another
  // value, and such a link would reach `y1.toFixed(1)` on undefined. One odd row is left out, not thrown on.
  const drawn = links.filter((f) => (TIERS as readonly string[]).includes(f.tier));
  const total = sum(drawn);
  const thick = (n: number) => Math.max(THINNEST, (n / (total || 1)) * INK);
  const mean = (agent: string) => { // the model's weighted tier position: ordering by it crosses fewest ribbons
    const mine = drawn.filter((f) => f.agent === agent);
    return mine.reduce((n, f) => n + TIERS.indexOf(f.tier) * f.packs, 0) / (sum(mine) || 1);
  };
  const agents = [...new Set(drawn.map((f) => f.agent))];
  const ids: Record<Column, string[]> = {
    tier: TIERS.filter((t) => drawn.some((f) => f.tier === t)),
    agent: agents.filter((a) => a !== OTHER).sort((a, b) => mean(a) - mean(b) || a.localeCompare(b))
      .concat(agents.includes(OTHER) ? [OTHER] : []),
  };

  const columns = (Object.keys(ids) as Column[]).map((column) => {
    let y = 0;
    const bars = ids[column].map((id): Bar => {
      const mine = drawn.filter((f) => f[column] === id);
      const ink = mine.reduce((n, f) => n + thick(f.packs), 0);
      const slot = Math.max(ink, column === "tier" ? TIER_ROOM : room(id));
      const bar = { column, id, packs: sum(mine), x: X[column], y, h: column === "agent" ? slot : ink, slot };
      y += slot + GAP[column];
      return bar;
    });
    return { bars, height: Math.max(0, y - GAP[column]) };
  });
  const height = Math.max(...columns.map((c) => c.height));
  const bars = columns.flatMap((c) => c.bars.map((b) => ({
    ...b, y: b.y + (height - c.height) / 2 + (b.column === "tier" ? (b.slot - b.h) / 2 : 0),
  })));
  const barOf = new Map(bars.map((b) => [`${b.column} ${b.id}`, b]));
  const yOf = (c: Column, f: Link) => { const b = barOf.get(`${c} ${f[c]}`)!; return b.y + b.h / 2; };

  /** Where each link meets a bar or box: stacked by where its other end is, so ribbons leave without crossing, and
   *  centred on a box that is taller than they are. */
  const ends = (column: Column, other: Column) => {
    const at = new Map<Link, number>();
    for (const id of ids[column]) {
      const b = barOf.get(`${column} ${id}`)!;
      const mine = drawn.filter((f) => f[column] === id)
        .sort((p, q) => yOf(other, p) - yOf(other, q) || TIERS.indexOf(p.tier) - TIERS.indexOf(q.tier));
      let y = b.y + (b.h - mine.reduce((n, f) => n + thick(f.packs), 0)) / 2;
      for (const f of mine) { at.set(f, y + thick(f.packs) / 2); y += thick(f.packs); }
    }
    return at;
  };
  const fromTier = ends("tier", "agent"), intoBox = ends("agent", "tier");

  const x1 = X.tier + BAR, x2 = X.agent, mid = (x1 + x2) / 2;
  const ribbons = drawn.map((f): Ribbon => {
    const y1 = fromTier.get(f)!, y2 = intoBox.get(f)!;
    return {
      key: `${f.tier} ${f.agent}`, hot: { tier: f.tier, agent: f.agent }, tier: f.tier, packs: f.packs, width: thick(f.packs),
      d: `M${x1},${y1.toFixed(1)}C${mid},${y1.toFixed(1)} ${mid},${y2.toFixed(1)} ${x2},${y2.toFixed(1)}`,
    };
  }).sort((a, b) => b.width - a.width); // the thin ones last, so a wide one never hides them
  return { total, height, bars, ribbons };
}
