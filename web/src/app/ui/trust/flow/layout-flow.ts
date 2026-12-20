// Where each box and ribbon of the trust flow goes. No React here, so the tests can hold the picture to the numbers.
import type { Json } from "@/lib/api";

type Data = Json<"/audit/trust/flow.json">;
export type Flow = Data["flows"][number];
export type Column = "tier" | "agent" | "merger";
/** What is pointed at: every flow that matches each part given stays lit. */
export type Hot = Partial<Record<Column, string>>;
export type Box = { column: Column; id: string; packs: number; x: number; y: number; w: number; h: number };
export type Ribbon = { key: string; hot: Hot; tier: string; packs: number; d: string; width: number };

export const TIERS = ["HIGH", "MEDIUM", "LOW"] as const;
export const WIDTH = 1080;
const COLUMN: Record<Column, { x: number; w: number; min: number }> = {
  tier: { x: 0, w: 150, min: 58 }, agent: { x: 340, w: 320, min: 50 }, merger: { x: 850, w: 230, min: 64 },
};
const GAP = 12;
const INK = 400; // px of ribbon for all packs together
const THINNEST = 1.5;

export const lit = (f: Pick<Flow, "tier" | "agent" | "merger">, hot: Hot | null) =>
  !hot || (Object.keys(hot) as Column[]).every((c) => hot[c] === f[c]);

const sum = (of: readonly Flow[]) => of.reduce((n, f) => n + f.packs, 0);
/** Server first, then a person, then no PR; grants in the order of their ids. */
const MERGERS = ["earned", "grant:", "person", "no_pr"];
const place = (m: string) => MERGERS.findIndex((k) => m.startsWith(k));

/** `mergers` are shown even with no packs, so a live grant nothing uses is still on the page. */
export function layout(flows: readonly Flow[], mergers: readonly string[] = []) {
  const total = sum(flows);
  const thick = (n: number) => Math.max(THINNEST, (n / (total || 1)) * INK);
  const ids: Record<Column, string[]> = {
    tier: [...TIERS],
    agent: [...new Set(flows.map((f) => f.agent))].sort((a, b) =>
      sum(flows.filter((f) => f.agent === b)) - sum(flows.filter((f) => f.agent === a)) || a.localeCompare(b)),
    merger: [...new Set([...flows.map((f) => f.merger), ...mergers])].sort((a, b) => place(a) - place(b) || a.localeCompare(b)),
  };
  const order = (f: Flow) => TIERS.indexOf(f.tier) * 1e6 + ids.agent.indexOf(f.agent) * 1e3 + ids.merger.indexOf(f.merger);
  const sorted = [...flows].sort((a, b) => order(a) - order(b));

  const columns = (Object.keys(ids) as Column[]).map((column) => {
    const { x, w, min } = COLUMN[column];
    let y = 0;
    const boxes = ids[column].map((id): Box => {
      const mine = flows.filter((f) => f[column] === id);
      const h = Math.max(min, mine.reduce((n, f) => n + thick(f.packs), 0) + 8);
      const box = { column, id, packs: sum(mine), x, y, w, h };
      y += h + GAP;
      return box;
    });
    return { boxes, height: Math.max(0, y - GAP) };
  });
  const height = Math.max(...columns.map((c) => c.height));
  const boxes = columns.flatMap((c) => c.boxes.map((b) => ({ ...b, y: b.y + (height - c.height) / 2 })));
  const boxOf = new Map(boxes.map((b) => [`${b.column} ${b.id}`, b]));

  /** The middle of each flow where it meets a box's side: stacked in `by` order, centred on the box. */
  const ends = (column: Column, by: (a: Flow, b: Flow) => number) => {
    const at = new Map<Flow, number>();
    for (const id of ids[column]) {
      const b = boxOf.get(`${column} ${id}`)!;
      const mine = sorted.filter((f) => f[column] === id).sort(by);
      let y = b.y + (b.h - mine.reduce((n, f) => n + thick(f.packs), 0)) / 2;
      for (const f of mine) { at.set(f, y + thick(f.packs) / 2); y += thick(f.packs); }
    }
    return at;
  };
  const agentAt = (f: Flow) => ids.agent.indexOf(f.agent);
  const fromTier = ends("tier", (a, b) => order(a) - order(b));
  const atAgent = ends("agent", (a, b) => order(a) - order(b));
  const outOfAgent = ends("agent", (a, b) => ids.merger.indexOf(a.merger) - ids.merger.indexOf(b.merger) || order(a) - order(b));
  const intoMerger = ends("merger", (a, b) => agentAt(a) - agentAt(b) || order(a) - order(b));

  const curve = (from: Column, y1: number, to: Column, y2: number) => {
    const x1 = COLUMN[from].x + COLUMN[from].w, x2 = COLUMN[to].x, mid = (x1 + x2) / 2;
    return `M${x1},${y1.toFixed(1)}C${mid},${y1.toFixed(1)} ${mid},${y2.toFixed(1)} ${x2},${y2.toFixed(1)}`;
  };
  const ribbons = sorted.flatMap((f): Ribbon[] => {
    const one = { tier: f.tier, packs: f.packs, width: thick(f.packs), hot: { tier: f.tier, agent: f.agent, merger: f.merger } };
    const key = `${f.tier} ${f.agent} ${f.merger}`;
    return [
      { ...one, key: `in ${key}`, d: curve("tier", fromTier.get(f)!, "agent", atAgent.get(f)!) },
      { ...one, key: `out ${key}`, d: curve("agent", outOfAgent.get(f)!, "merger", intoMerger.get(f)!) },
    ];
  });
  return { total, height, boxes, ribbons };
}
