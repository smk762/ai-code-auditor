// A cycle as a drawing: its modules on a ring, each import an arrow. The ring is the honest layout for a circle of
// imports, since no module comes first. What an arrow is shows in its line as well as its colour: an import the
// hint would cut is thick with a bar across it, one inside a function is dashed, one Python makes by itself is
// dotted. The same imports are listed under the drawing, and behind "View data".
import { useId } from "react";
import { InfoTip } from "@/components/ui";

export type GraphEdge = { from: string; to: string; names: readonly string[]; lazy: boolean; implicit: boolean };
type Point = { x: number; y: number };

const W = 380, PAD_X = 134, PAD_Y = 34, NODE = 7; // PAD_X: room beside the oval for a name of `short`'s full length
const FEW = 4; // up to this many modules, a name sits above or below its dot; past it, beside the dot, where names can't collide
export const MOST = 24; // past this many modules no drawing: arrows across so tall an oval can't all keep clear of the dots
const STEP = 28; // the least height between two neighbours down one side: a line for each name, and room for an arrow between the dots

/** The last two parts of a module's path, which is what tells two modules of one repo apart; cut when still long. */
export function short(path: string, max = 18): string {
  const tail = path.split("/").slice(-2).join("/");
  return tail.length > max ? `…${tail.slice(tail.length - max + 1)}` : tail;
}

/** Where each module sits: evenly round a ring, the first at the top. Two modules face each other across it. */
export function ring(members: readonly string[], cx: number, cy: number, rx: number, ry: number): Map<string, Point> {
  const n = members.length;
  return new Map(members.map((m, i) => {
    const a = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(n, 1);
    return [m, { x: cx + rx * Math.cos(a), y: cy + ry * Math.sin(a) }];
  }));
}

/** Half the height of the drawing's ring for `n` modules: it grows with them, and past a point by a step for every
 *  two, so the names down each side of the oval always have a line each. */
export const rise = (n: number) => (n <= 2 ? 0 : Math.max(Math.min(150, 48 + n * 12), (n * STEP) / 4));

/** Where each of many modules sits: round an oval, the first at the top, down the right side and back up the left in
 *  even steps of height. Their names sit beside the dots, and even steps keep two names a line apart however many
 *  there are; placed by angle, as `ring` does, the ones near the top and the bottom would print over each other. */
export function oval(members: readonly string[], cx: number, cy: number, rx: number, ry: number): Map<string, Point> {
  const n = members.length;
  return new Map(members.map((m, i) => {
    const t = i / Math.max(n, 1); // 0 at the top, a half at the bottom
    const down = t <= 0.5 ? 4 * t - 1 : 3 - 4 * t; // −1 at the top, 1 at the bottom
    const out = Math.sqrt(Math.max(0, 1 - down * down));
    return [m, { x: cx + (t <= 0.5 ? rx : -rx) * out, y: cy + ry * down }];
  }));
}

type Curve = { d: string; mid: Point; angle: number; a: Point; c: Point; b: Point };

/** The line itself: from `a` round `c` to `b`, with its middle and its direction there. */
function curve(a: Point, c: Point, b: Point): Curve {
  const mid = { x: (a.x + 2 * c.x + b.x) / 4, y: (a.y + 2 * c.y + b.y) / 4 };
  return { d: `M${a.x.toFixed(1)},${a.y.toFixed(1)}Q${c.x.toFixed(1)},${c.y.toFixed(1)} ${b.x.toFixed(1)},${b.y.toFixed(1)}`, mid, angle: (Math.atan2(b.y - a.y, b.x - a.x) * 180) / Math.PI, a, c, b };
}

/** An arrow from one module to another, bowed to its right so that a → b and b → a are two lines, not one. It stops
 *  short of both dots. `mid` is where a mark on it goes, and `angle` its direction there, in degrees. Between two
 *  dots that sit close, the gaps and the bow shrink with the distance, so the line still runs from the one to the
 *  other: with fixed gaps it would start past its own end and its head would point the wrong way. */
export function arrow(s: Point, t: Point, bow = 16): Curve {
  const dx = t.x - s.x, dy = t.y - s.y, len = Math.hypot(dx, dy) || 1;
  const ux = dx / len, uy = dy / len;
  const lead = Math.min(NODE + 2, len * 0.3), tail = Math.min(NODE + 5, len * 0.4);
  const bend = Math.min(bow, (len - lead - tail) / 4); // a short line bows little, or its head would point across it
  const a = { x: s.x + ux * lead, y: s.y + uy * lead };
  const b = { x: t.x - ux * tail, y: t.y - uy * tail };
  return curve(a, { x: (a.x + b.x) / 2 - uy * bend, y: (a.y + b.y) / 2 + ux * bend }, b);
}

/** An arc from one module to another whose middle stands `bend` to the right of the straight line (to the left when
 *  negative). It leaves and arrives along the arc, not along the straight line, so a deep arc still meets its dots. */
function arc(s: Point, t: Point, bend: number): Curve {
  const dx = t.x - s.x, dy = t.y - s.y, len = Math.hypot(dx, dy) || 1;
  const c = { x: (s.x + t.x) / 2 - (dy / len) * 2 * bend, y: (s.y + t.y) / 2 + (dx / len) * 2 * bend };
  const out = Math.hypot(c.x - s.x, c.y - s.y) || 1, back = Math.hypot(t.x - c.x, t.y - c.y) || 1;
  const lead = Math.min(NODE + 2, len * 0.3), tail = Math.min(NODE + 5, len * 0.4);
  return curve({ x: s.x + ((c.x - s.x) / out) * lead, y: s.y + ((c.y - s.y) / out) * lead }, c, { x: t.x - ((t.x - c.x) / back) * tail, y: t.y - ((t.y - c.y) / back) * tail });
}

export const CLEAR = NODE + 3; // the nearest an arrow may come to the middle of a dot that is not one of its ends

/** The least distance from a line to any of the points, taken along the whole line. */
export function nearest(line: Curve, points: readonly Point[]): number {
  let least = Infinity;
  for (let k = 0; k <= 48; k++) {
    const u = k / 48, v = 1 - u;
    const x = v * v * line.a.x + 2 * v * u * line.c.x + u * u * line.b.x, y = v * v * line.a.y + 2 * v * u * line.c.y + u * u * line.b.y;
    for (const p of points) least = Math.min(least, Math.hypot(p.x - x, p.y - y));
  }
  return least;
}

const BAR = 6; // half the length of the bar across an import in the fewest cuts
const DEEPER = 12; // how much further in the second arrow of a pair runs, so that a → b and b → a stay two lines

/** The arrow between two of the modules in `at`, kept clear of every other one. Most arrows are `arrow`'s own. Round
 *  a tall oval the dots down one side stand nearly in a line, and an arrow between two of them would run through the
 *  dots between: that one arcs into the oval instead, as deep as it takes. Of a pair, the one that runs against the
 *  order of the dots arcs deeper than the other, so the two never share a line. */
export function route(at: ReadonlyMap<string, Point>, from: string, to: string, centre: Point, bow = 16): Curve | null {
  const s = at.get(from), t = at.get(to);
  if (!s || !t) return null;
  const others = [...at].filter(([m]) => m !== from && m !== to).map(([, p]) => p);
  const dots = [...at.values()];
  // how much room a line has to spare: from the other dots along it, and from every dot at the two ends of a cut's bar
  const spare = (line: Curve) => {
    const turn = ((line.angle + 90) * Math.PI) / 180, x = BAR * Math.cos(turn), y = BAR * Math.sin(turn);
    const bar = nearest({ ...line, a: { x: line.mid.x - x, y: line.mid.y - y }, c: line.mid, b: { x: line.mid.x + x, y: line.mid.y + y } }, dots);
    return Math.min(nearest(line, others) - CLEAR, bar - NODE - 2);
  };
  const plain = arrow(s, t, bow);
  if (spare(plain) >= 0) return plain;
  // which side of the straight line the middle of the drawing is on: 1 to its right, −1 to its left
  const inward = (t.x - s.x) * (centre.y - s.y) - (t.y - s.y) * (centre.x - s.x) >= 0 ? 1 : -1;
  const least = (start: number) => {
    let best = arc(s, t, inward * start), room = spare(best);
    for (let bend = start; room < 0 && bend <= start + 120; bend += 2) {
      const next = arc(s, t, inward * bend), r = spare(next);
      if (r > room) [best, room] = [next, r];
    }
    return best;
  };
  if (inward > 0) return least(8);
  // against the order: start deeper than the arrow that comes back, wherever that one ended up
  const back = route(at, to, from, centre, bow);
  const depth = back ? Math.abs((back.mid.x - (s.x + t.x) / 2) * (t.y - s.y) - (back.mid.y - (s.y + t.y) / 2) * (t.x - s.x)) / (Math.hypot(t.x - s.x, t.y - s.y) || 1) : 0;
  return least(depth + DEEPER);
}

/** Where everything in the drawing goes for these modules: two face each other, a few sit on a ring, many on an oval. */
export function layout(members: readonly string[]): { at: Map<string, Point>; h: number; cx: number; cy: number; few: boolean } {
  const n = members.length;
  const few = n <= FEW;
  const ry = rise(n);
  const h = 2 * ry + 2 * PAD_Y + (n <= 2 ? 44 : 0);
  const cx = W / 2, cy = h / 2;
  const rx = few ? 118 : W / 2 - PAD_X;
  const at = n === 2 ? new Map([[members[0] ?? "", { x: cx - rx, y: cy }], [members[1] ?? "", { x: cx + rx, y: cy }]])
    : few ? ring(members, cx, cy, rx, ry) : oval(members, cx, cy, rx, ry);
  return { at, h, cx, cy, few };
}

const key = (e: { from: string; to: string }) => `${e.from}>${e.to}`;
const kindOf = (e: GraphEdge, cut: boolean) => [cut ? "cut" : "", e.implicit ? "implicit" : e.lazy ? "lazy" : ""].filter(Boolean).join(" ");
const said = (e: GraphEdge, cut: boolean) =>
  `${e.from} imports ${e.to}${e.names.length ? ` (${e.names.join(", ")})` : ""}${e.lazy ? ", inside a function" : ""}${e.implicit ? ", implicit" : ""}${cut ? ", in the fewest cuts" : ""}`;

/** The drawing and its key. `cuts` are the imports the hint would remove. */
export function CycleGraph({ members, edges, cuts }: { members: readonly string[]; edges: readonly GraphEdge[]; cuts: readonly { from: string; to: string }[] }) {
  const n = members.length;
  const { at, h, cx, cy, few } = layout(members);
  // React's id is unique per drawing on the page; its punctuation is dropped so url(#…) can name it
  const uid = useId().replace(/[^A-Za-z0-9_-]/g, "");
  const cut = new Set(cuts.map(key));
  const has = (kind: (e: GraphEdge) => boolean) => edges.some(kind);
  if (n > MOST) return <p className="hint cycle-many">This cycle has {n} modules, too many to draw clearly (a drawing has {MOST} at most). Its imports are listed below.</p>;
  return (
    <figure className="cycle-graph">
      <svg viewBox={`0 0 ${W} ${h}`} role="img"
        aria-label={`${n} modules and the ${edges.length} imports between them: ${edges.map((e) => said(e, cut.has(key(e)))).join("; ")}. The same imports are listed below.`}>
        <defs>
          {["", "cut"].map((k) => (
            <marker key={k} id={`${uid}-cycle-arrow${k && `-${k}`}`} className={k} viewBox="0 -4 8 8" refX={7} refY={0} markerUnits="userSpaceOnUse" markerWidth={9} markerHeight={9} orient="auto">
              <path d="M0,-4L8,0L0,4" />
            </marker>
          ))}
        </defs>
        {edges.map((e) => {
          const line = route(at, e.from, e.to, { x: cx, y: cy }, n === 2 ? 30 : 16);
          if (!line) return null;
          const isCut = cut.has(key(e));
          const { d, mid, angle } = line;
          return (
            <g key={key(e)} className={`edge ${kindOf(e, isCut)}`}>
              <title>{said(e, isCut)}</title>
              <path className="hit" d={d} />
              <path className="line" d={d} markerEnd={`url(#${uid}-cycle-arrow${isCut ? "-cut" : ""})`} />
              {isCut && <line className="bar" x1={0} y1={-BAR} x2={0} y2={BAR} transform={`translate(${mid.x.toFixed(1)},${mid.y.toFixed(1)}) rotate(${angle.toFixed(0)})`} />}
            </g>
          );
        })}
        {members.map((m, i) => {
          const p = at.get(m);
          if (!p) return null;
          // of many, the one at the top and the one at the bottom have their name above or below; the rest beside, right then left
          const side = few || i === 0 || 2 * i === n ? 0 : 2 * i < n ? 1 : -1;
          const below = side === 0 && (n === 2 || p.y >= cy);
          return (
            <g key={m} className="module">
              <title>{m}</title>
              <circle cx={p.x} cy={p.y} r={NODE} />
              <text x={p.x + side * (NODE + 6)} y={side ? p.y + 4 : below ? p.y + NODE + 15 : p.y - NODE - 7} textAnchor={side > 0 ? "start" : side < 0 ? "end" : "middle"}>{short(m)}</text>
            </g>
          );
        })}
      </svg>
      <figcaption className="cycle-key">
        <span><svg viewBox="0 0 30 10" aria-hidden="true"><line className="line" x1={1} y1={5} x2={29} y2={5} /></svg>import at the top of a file</span>
        {has((e) => e.lazy && !e.implicit) && <span><svg viewBox="0 0 30 10" aria-hidden="true"><line className="line lazy" x1={1} y1={5} x2={29} y2={5} /></svg>inside a function<InfoTip term="lazy_import" /></span>}
        {has((e) => e.implicit) && <span><svg viewBox="0 0 30 10" aria-hidden="true"><line className="line implicit" x1={1} y1={5} x2={29} y2={5} /></svg>implicit<InfoTip term="implicit_import" /></span>}
        {cut.size > 0 && <span><svg viewBox="0 0 30 10" aria-hidden="true"><line className="line cut" x1={1} y1={5} x2={29} y2={5} /><line className="bar" x1={15} y1={0} x2={15} y2={10} /></svg>in the fewest cuts (a hint)<InfoTip term="fewest_cuts" /></span>}
      </figcaption>
    </figure>
  );
}
