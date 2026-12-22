// Where each node of the map goes. No drawing here, so it can be tested without a browser.
import { forceCollide, forceSimulation, forceX, forceY, type SimulationNodeDatum } from "d3";
import type { Json } from "@/lib/api";

export type MapData = Json<"/audit/topology/map.json">;
export type MapNode = MapData["nodes"][number];
export type RepoNode = Extract<MapNode, { kind: "repo" }>;
export type Edge = MapData["edges"][number];
export type Kind = Edge["kind"];
export type Point = { x: number; y: number };
/** A node's place and outline: a circle of radius `r` for a repo, a `w` by `h` box for a service. */
export type Spot = Point & { r: number; w: number; h: number };

export const WIDTH = 900;
export const HEIGHT = 700;
const COLUMN = 0.47; // the service columns sit this fraction of the width from the centre

export const SIDES = [
  { label: "AI & moderation", x: -COLUMN * WIDTH, y: -0.36 * HEIGHT },
  { label: "Data & chain", x: COLUMN * WIDTH, y: -0.36 * HEIGHT },
  { label: "ML & geo tooling", x: 0, y: -0.56 * HEIGHT },
];

const THIN: Partial<Record<Kind, number>> = { imports: 1.3, uses: 1 };
const WIDEST = 4.2;
/** How thick a link is drawn, by `weight` (the files it was read from): each doubling adds the same, up to a limit,
 *  so one heavy link can't swamp the map. Only links read from the code have a weight worth drawing; a documented
 *  flow or a violation keeps the width its kind has in the stylesheet (undefined here). */
export function edgeWidth(e: Pick<Edge, "kind" | "weight">): number | undefined {
  const thin = THIN[e.kind];
  if (thin === undefined || !(e.weight > 1)) return undefined;
  return Math.min(WIDEST, Math.round((thin + 0.8 * Math.log2(e.weight)) * 10) / 10);
}

export const iconId = (n: MapNode) => n.id.replace(/^svc:/, "");

export function degrees(edges: readonly Edge[]): Map<string, number> {
  const n = new Map<string, number>();
  for (const e of edges) for (const id of [e.source, e.target]) n.set(id, (n.get(id) ?? 0) + 1);
  return n;
}

/** Repos in the documented flow stand in columns by how far along it they are. A repo nothing flows into sits just
 *  before the first one it feeds, not at the far left. */
function flowRanks(edges: readonly Edge[]): Map<string, number> {
  const into = new Map<string, string[]>(), from = new Map<string, string[]>();
  for (const e of edges) {
    if (e.kind !== "flow") continue;
    into.set(e.target, [...(into.get(e.target) ?? []), e.source]);
    from.set(e.source, [...(from.get(e.source) ?? []), e.target]);
  }
  const rank = new Map<string, number>();
  const rankOf = (id: string, seen: Set<string>): number => {
    const known = rank.get(id);
    if (known !== undefined) return known;
    if (seen.has(id)) return 0; // a loop in the flow
    seen.add(id);
    const r = Math.max(0, ...(into.get(id) ?? []).map((p) => rankOf(p, seen) + 1));
    rank.set(id, r);
    return r;
  };
  for (const id of new Set([...from.keys(), ...into.keys()])) rankOf(id, new Set());
  for (const [id, next] of from) if (!into.has(id)) rank.set(id, Math.max(0, Math.min(...next.map((s) => rank.get(s) ?? 0)) - 1));
  return rank;
}

/** The place each node is pulled to: the flow in columns, cortex under it as the foundation, the other repos in rows
 *  below by group, and services in the left column, the right column or the top row. */
export function targets(data: Pick<MapData, "nodes" | "edges">): Map<string, Point> {
  const at = new Map<string, Point>();
  const ids = new Set(data.nodes.map((n) => n.id));
  const rank = flowRanks(data.edges.filter((e) => ids.has(e.source) && ids.has(e.target)));
  const last = Math.max(1, ...rank.values());
  const columns = new Map<number, string[]>();
  for (const id of [...rank.keys()].sort()) columns.set(rank.get(id) ?? 0, [...(columns.get(rank.get(id) ?? 0) ?? []), id]);
  for (const [r, col] of columns) col.forEach((id, i) => at.set(id, {
    x: (r / last - 0.5) * 0.62 * WIDTH, y: (i - (col.length - 1) / 2) * 0.13 * HEIGHT - 0.08 * HEIGHT,
  }));

  const rest = data.nodes.filter((n): n is RepoNode => n.kind === "repo" && !rank.has(n.id) && n.id !== "argus-cortex");
  if (!rank.has("argus-cortex")) at.set("argus-cortex", { x: 0, y: 0.24 * HEIGHT });
  const row = (list: MapNode[], y: number, step: number) => list.forEach((n, i) => at.set(n.id, { x: (i - (list.length - 1) / 2) * step, y }));
  const repoRow = (list: MapNode[], y: number) => row(list, y, Math.min(0.12 * WIDTH, (0.74 * WIDTH) / Math.max(1, list.length - 1)));
  const order = ["apps", "data", "training", "external"];
  const place = (n: RepoNode) => { const i = order.indexOf(n.group); return i < 0 ? order.length : i; };
  repoRow(rest.filter((n) => n.group !== "foundation").sort((a, b) => place(a) - place(b) || a.id.localeCompare(b.id)), 0.4 * HEIGHT);
  repoRow(rest.filter((n) => n.group === "foundation"), 0.54 * HEIGHT);

  const services = (side: string) => data.nodes.filter((n) => n.kind === "service").filter((n) => n.side === side)
    .sort((a, b) => a.category.localeCompare(b.category) || a.label.localeCompare(b.label));
  for (const [side, sign] of [["left", -1], ["right", 1]] as const) {
    const list = services(side);
    list.forEach((n, i) => at.set(n.id, { x: sign * COLUMN * WIDTH, y: (i - (list.length - 1) / 2) * 0.1 * HEIGHT }));
  }
  row(services("top"), -0.5 * HEIGHT, 0.17 * WIDTH);
  return at;
}

/** Every node's spot: its target, moved only as far as it takes for none to overlap. Edges don't pull, so the map
 *  stays readable and the same data always gives the same map. `textWidth` measures a service's label. */
export function arrange(data: Pick<MapData, "nodes" | "edges">, textWidth: (label: string) => number, hasIcon: (n: MapNode) => boolean): Map<string, Spot> {
  const goal = targets(data);
  const links = degrees(data.edges);
  type Sim = SimulationNodeDatum & { id: string; kind: MapNode["kind"]; r: number; w: number; h: number };
  const nodes: Sim[] = data.nodes.map((n) => ({
    id: n.id, kind: n.kind, ...(goal.get(n.id) ?? { x: 0, y: 0.4 * HEIGHT }),
    r: n.kind === "repo" ? 11 + Math.min(8, Math.sqrt(links.get(n.id) ?? 0) * 2) : 0,
    w: n.kind === "service" ? textWidth(n.label) + 16 + (hasIcon(n) ? 19 : 0) : 0, h: n.kind === "service" ? 24 : 0,
  }));
  forceSimulation(nodes)
    .force("collide", forceCollide<Sim>((n) => (n.kind === "service" ? n.w / 2 + 4 : n.r + 30)).strength(0.9))
    .force("x", forceX<Sim>((n) => goal.get(n.id)?.x ?? 0).strength(0.6))
    .force("y", forceY<Sim>((n) => goal.get(n.id)?.y ?? 0.4 * HEIGHT).strength(0.6))
    .stop().tick(400);
  return new Map(nodes.map((n) => [n.id, { x: n.x ?? 0, y: n.y ?? 0, r: n.r, w: n.w, h: n.h }]));
}

/** A straight line from one node's outline to the other's. */
export function edgePath(s: Spot, t: Spot): string {
  const dx = t.x - s.x, dy = t.y - s.y, len = Math.hypot(dx, dy) || 1;
  const ux = Math.abs(dx / len) || 1e-6, uy = Math.abs(dy / len) || 1e-6;
  const out = (n: Spot) => (n.w ? Math.min(n.w / 2 / ux, n.h / 2 / uy) : n.r);
  const a = out(s), b = out(t) + 3;
  return `M${s.x + (dx / len) * a},${s.y + (dy / len) * a}L${t.x - (dx / len) * b},${t.y - (dy / len) * b}`;
}

const TURN: Record<string, Point> = { ArrowRight: { x: 1, y: 0 }, ArrowLeft: { x: -1, y: 0 }, ArrowDown: { x: 0, y: 1 }, ArrowUp: { x: 0, y: -1 } };
/** The node an arrow key goes to from `id`: the nearest one within 45° of that way, or null. */
export function towards(spots: ReadonlyMap<string, Point>, id: string, key: string): string | null {
  const from = spots.get(id), d = TURN[key];
  if (!from || !d) return null;
  let best: string | null = null, least = Infinity;
  for (const [other, p] of spots) {
    if (other === id) continue;
    const along = (p.x - from.x) * d.x + (p.y - from.y) * d.y;
    const aside = Math.abs((p.x - from.x) * d.y) + Math.abs((p.y - from.y) * d.x);
    if (along <= 0 || aside > along) continue;
    const far = along + 2 * aside;
    if (far < least) { least = far; best = other; }
  }
  return best;
}

/** Whether a node has the searched text in its name, role, area, category or tags. */
export function matches(n: MapNode, q: string): boolean {
  const want = q.trim().toLowerCase();
  const text = n.kind === "repo" ? [n.id, n.role, n.area, ...n.badges, ...n.facets.map((f) => f.facet)] : [n.label, n.category];
  return !want || text.join(" ").toLowerCase().includes(want);
}
