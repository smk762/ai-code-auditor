"use client";
// The drawing: pan, zoom, drag, hover and arrow keys. What is selected, searched for and shown belongs to the page.
import { select, zoom, zoomIdentity, zoomTransform } from "d3";
import { type KeyboardEvent, type PointerEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { arrange, type Edge, edgePath, edgeWidth, iconId, type MapData, type MapNode, type Point, type RepoNode, SIDES, type Spot, towards } from "./places";
import icons from "./service-icons.json";

type Icon = { style: string; paths: string[] };
const ICONS: Record<string, Icon | undefined> = icons.icons;
const iconOf = (n: MapNode) => (n.kind === "service" ? ICONS[iconId(n)] : undefined);

let ruler: CanvasRenderingContext2D | null = null;
function textWidth(text: string, font = "11px"): number {
  ruler ??= document.createElement("canvas").getContext("2d");
  if (!ruler) return text.length * 6;
  ruler.font = `${font} ${getComputedStyle(document.body).fontFamily}`;
  return ruler.measureText(text).width;
}

const ARROW: Partial<Record<Edge["kind"], string>> = { flow: "url(#arrow-flow)", imports: "url(#arrow)", violation: "url(#arrow-bad)" };

/** `lit`: the nodes a search found, or null when there is no search. */
export function EcosystemMap({ data, edges, lit, selected, onSelect }: {
  data: MapData; edges: readonly Edge[]; lit: ReadonlySet<string> | null; selected: string | null; onSelect: (id: string | null) => void;
}) {
  const svg = useRef<SVGSVGElement>(null);
  const now = useRef<ReadonlyMap<string, Point>>(new Map()); // where each node is, dragged or not
  const root = useRef<SVGGElement>(null);
  const [hover, setHover] = useState<string | null>(null);
  const [moved, setMoved] = useState<Record<string, Point>>({});
  const [stop, setStop] = useState<string | null>(null); // the one node Tab lands on; arrows move it
  const base = useMemo(() => arrange(data, textWidth, (n) => !!iconOf(n)), [data]);
  const spots = useMemo(() => new Map([...base].map(([id, s]) => [id, { ...s, ...moved[id] }])), [base, moved]);

  useEffect(() => { now.current = spots; }, [spots]);

  const zoomer = useMemo(() => zoom<SVGSVGElement, unknown>().scaleExtent([0.2, 3])
    // On a node the mouse drags the node. One finger scrolls the page; two pan and zoom the map.
    .filter((e: MouseEvent | TouchEvent) => ("touches" in e ? e.touches.length > 1
      : e.type === "wheel" || (!e.button && !e.ctrlKey && !(e.target as Element).closest(".node")))), []);
  const glide = useCallback((change: (z: typeof zoomer, at: SVGSVGElement, smooth: boolean) => void) => {
    if (svg.current) change(zoomer, svg.current, !matchMedia("(prefers-reduced-motion: reduce)").matches);
  }, [zoomer]);
  const scaleBy = (k: number) => glide((z, at, smooth) => (smooth ? select(at).transition().duration(200).call(z.scaleBy, k) : select(at).call(z.scaleBy, k)));
  const fit = useCallback((animate: boolean) => glide((z, at, smooth) => {
    const b = root.current?.getBBox(), box = at.getBoundingClientRect();
    if (!b?.width || !box.width) return;
    const k = Math.min(1.6, 0.94 / Math.max(b.width / box.width, b.height / box.height));
    const to = zoomIdentity.translate(box.width / 2 - k * (b.x + b.width / 2), box.height / 2 - k * (b.y + b.height / 2)).scale(k);
    if (animate && smooth) select(at).transition().duration(350).call(z.transform, to); else select(at).call(z.transform, to);
  }), [glide]);
  /** Pan to a node that is out of sight. */
  const reveal = useCallback((id: string) => glide((z, at) => {
    const s = now.current.get(id), box = at.getBoundingClientRect();
    if (!s) return;
    const [x, y] = zoomTransform(at).apply([s.x, s.y]);
    if (x < 20 || y < 20 || x > box.width - 20 || y > box.height - 20) select(at).call(z.translateTo, s.x, s.y);
  }), [glide]);

  useEffect(() => {
    const at = svg.current;
    if (!at) return;
    zoomer.on("zoom", (e: { transform: { toString: () => string } }) => root.current?.setAttribute("transform", e.transform.toString()));
    select(at).call(zoomer).on("dblclick.zoom", null);
    let width = 0;
    const size = new ResizeObserver(() => {
      const now = at.getBoundingClientRect().width;
      if (now !== width) { width = now; fit(false); }
    });
    size.observe(at);
    return () => { size.disconnect(); select(at).on(".zoom", null); };
  }, [zoomer, fit]);
  useEffect(() => { if (selected) reveal(selected); }, [selected, reveal]);

  const focus = hover ?? selected;
  const near = useMemo(() => {
    if (!focus) return lit;
    const ids = new Set([focus, ...(hover ? [] : lit ?? [])]); // a search still shows beside an open node
    for (const e of edges) { if (e.source === focus) ids.add(e.target); if (e.target === focus) ids.add(e.source); }
    return ids;
  }, [focus, hover, edges, lit]);

  const tabStop = selected ?? stop ?? data.nodes[0]?.id;
  const keys = (e: KeyboardEvent, id: string) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return; // the browser's own: Alt+Left is Back
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSelect(id); return; }
    const to = towards(spots, id, e.key);
    if (!to) return;
    e.preventDefault();
    setStop(to);
    reveal(to);
    svg.current?.querySelector<SVGGElement>(`[data-node="${CSS.escape(to)}"]`)?.focus({ preventScroll: true });
  };

  return (
    <div className="map">
      <svg ref={svg} role="group" aria-label="Ecosystem map. Arrow keys move between nodes, Enter opens one."
        onClick={(e) => { if (e.target === svg.current) onSelect(null); }}>
        <defs>
          {(["arrow", "arrow-flow", "arrow-bad"] as const).map((id) => (
            <marker key={id} id={id} className={id} viewBox="0 -4 8 8" refX={8} refY={0} markerUnits="userSpaceOnUse" markerWidth={9} markerHeight={9} orient="auto"><path d="M0,-4L8,0L0,4" /></marker>
          ))}
        </defs>
        <g ref={root}>
          {SIDES.map((s) => <text key={s.label} className="side-label" x={s.x} y={s.y} textAnchor="middle">{s.label}</text>)}
          <g aria-hidden="true">
            {edges.map((e) => {
              const s = spots.get(e.source), t = spots.get(e.target);
              if (!s || !t) return null;
              const on = focus ? e.source === focus || e.target === focus : !lit || lit.has(e.source) || lit.has(e.target);
              const width = edgeWidth(e);
              return <path key={`${e.kind}:${e.source}:${e.target}:${e.label}`} d={edgePath(s, t)} markerEnd={ARROW[e.kind]}
                className={`edge ${e.kind}${on ? (focus ? " on" : "") : " dim"}`} style={width ? { strokeWidth: width } : undefined} />;
            })}
          </g>
          {data.nodes.map((n) => {
            const s = spots.get(n.id);
            return s && (
              <Node key={n.id} n={n} s={s} dim={!!near && !near.has(n.id)} selected={selected === n.id} tabStop={tabStop === n.id}
                onHover={setHover} onKey={keys} onSelect={onSelect} scale={() => (svg.current ? zoomTransform(svg.current).k : 1)}
                onMove={(p) => setMoved((was) => ({ ...was, [n.id]: p }))} />
            );
          })}
        </g>
      </svg>
      <div className="map-zoom" role="group" aria-label="Zoom">
        <button type="button" className="btn" aria-label="Zoom in" onClick={() => scaleBy(1.4)}>+</button>
        <button type="button" className="btn" aria-label="Zoom out" onClick={() => scaleBy(1 / 1.4)}>−</button>
        <button type="button" className="btn" onClick={() => fit(true)}>Fit</button>
      </div>
      <Legend data={data} />
    </div>
  );
}

function Node({ n, s, dim, selected, tabStop, scale, onHover, onKey, onSelect, onMove }: {
  n: MapNode; s: Spot; dim: boolean; selected: boolean; tabStop: boolean; scale: () => number;
  onHover: (id: string | null) => void; onKey: (e: KeyboardEvent, id: string) => void; onSelect: (id: string) => void; onMove: (p: Point) => void;
}) {
  const grab = useRef<{ px: number; py: number; x: number; y: number; moved: boolean } | null>(null);
  const dragged = useRef(false);
  const down = (e: PointerEvent<SVGGElement>) => {
    dragged.current = false;
    if (e.pointerType !== "mouse" || e.button) return;
    grab.current = { px: e.clientX, py: e.clientY, x: s.x, y: s.y, moved: false };
    e.currentTarget.setPointerCapture(e.pointerId);
  };
  const move = (e: PointerEvent<SVGGElement>) => {
    const g = grab.current;
    if (!g) return;
    const dx = e.clientX - g.px, dy = e.clientY - g.py;
    if (!g.moved && Math.hypot(dx, dy) < 4) return; // a click, not a drag
    g.moved = true;
    onMove({ x: g.x + dx / scale(), y: g.y + dy / scale() });
  };
  const up = () => { dragged.current = !!grab.current?.moved; grab.current = null; };
  return (
    <g className={`node ${n.kind}${dim ? " dim" : ""}${selected ? " selected" : ""}`} transform={`translate(${s.x},${s.y})`} data-node={n.id}
      tabIndex={tabStop ? 0 : -1} role="button" aria-pressed={selected} aria-label={n.label}
      onClick={() => { if (!dragged.current) onSelect(n.id); }} onKeyDown={(e) => onKey(e, n.id)}
      onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up}
      onMouseEnter={() => onHover(n.id)} onMouseLeave={() => onHover(null)}>
      <title>{n.kind === "repo" ? [n.id, n.role || n.area].filter(Boolean).join("\n") : `${n.label}\n${n.category}`}</title>
      {n.kind === "repo" ? <Repo n={n} r={s.r} /> : <Service n={n} s={s} />}
    </g>
  );
}

function Service({ n, s }: { n: MapNode; s: Spot }) {
  const icon = iconOf(n);
  return (
    <>
      <rect x={-s.w / 2} y={-s.h / 2} width={s.w} height={s.h} rx={6} />
      {icon && (
        <svg x={-s.w / 2 + 8} y={-7} width={14} height={14} viewBox="0 0 24 24" className={`svc-icon ${icon.style}`}>
          {icon.paths.map((d) => <path key={d} d={d} />)}
        </svg>
      )}
      <text textAnchor="middle" x={icon ? 9.5 : 0} y={4}>{n.label}</text>
    </>
  );
}

function Repo({ n, r }: { n: RepoNode; r: number }) {
  const [noMark, setNoMark] = useState(false);
  // each tag starts where the one before it ends
  const tags = n.badges.reduce<{ label: string; x: number; w: number }[]>((list, label) => {
    const last = list.at(-1);
    return [...list, { label, x: last ? last.x + last.w + 3 : r + 4, w: textWidth(label, "600 8px") + 10 }];
  }, []);
  return (
    <>
      <circle className="backing" r={r} />
      {n.mark && !noMark ? (["light", "dark"] as const).map((variant) => (
        <image key={variant} className={`for-${variant}`} href={`/audit/brand/packages/${encodeURIComponent(n.label)}.svg?variant=${variant}`}
          x={-r} y={-r} width={2 * r} height={2 * r} onError={() => setNoMark(true)} />
      )) : <Ring group={n.group} r={r} />}
      {n.violations > 0 && <circle className="violated" r={r + 4} />}
      <text x={r + 4} y={tags.length ? -1 : 4}>{n.label}</text>
      {tags.map((t) => (
        <g key={t.label} className="tag" transform={`translate(${t.x},5)`}><rect width={t.w} height={11} rx={3} /><text x={5} y={8}>{t.label}</text></g>
      ))}
    </>
  );
}

const Ring = ({ group, r }: { group: string; r: number }) => (
  <>
    <circle className={`ring${group === "external" ? " external" : ""}`} r={r * 0.72} />
    {group !== "external" && <circle className="eye" data-stage={group} r={r * 0.26} />}
  </>
);

function Legend({ data }: { data: MapData }) {
  const used = new Set(data.nodes.map((n) => (n.kind === "repo" ? n.group : "")));
  return (
    <div className="map-legend">
      {Object.entries(data.groups).filter(([g]) => used.has(g)).map(([g, label]) => (
        <span key={g}><svg width={14} height={14} viewBox="-7 -7 14 14" aria-hidden="true"><Ring group={g} r={7.6} /></svg>{label}</span>
      ))}
      <span><i />external service</span>
      <span>
        <svg className="weights" width={34} height={12} viewBox="0 0 34 12" aria-hidden="true"><line x1={1} y1={6} x2={14} y2={6} strokeWidth={1.3} /><line x1={19} y1={6} x2={33} y2={6} strokeWidth={4} /></svg>
        thicker link: found in more files
      </span>
    </div>
  );
}
