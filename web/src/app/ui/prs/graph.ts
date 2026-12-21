// Where each node of the "waits on" graph goes: columns from left to right, a thing in the column after whatever it
// waits on, so what holds others up is on the left and an arrow reads "holds up". Pure, so the tests can hold it.

/** `from` waits on `to`. */
export type Edge = { from: string; to: string };
export type Placed = {
  nodes: { ref: string; col: number; row: number }[];
  /** Drawn from the one that holds (`to`) to the one that waits (`from`). `back` closes a circle: it runs right to left. */
  links: { holder: string; waiter: string; back: boolean }[];
  cols: number; rows: number;
};

/** Lay out `edges`. Nodes keep the order they first appear in, and separate groups stack one under another. An edge
 *  that would close a circle is kept as a `back` link and takes no part in the columns, so every graph has a layout. */
export function place(edges: readonly Edge[]): Placed {
  const refs = [...new Set(edges.flatMap((e) => [e.to, e.from]))];
  const waitsOn = new Map(refs.map((r) => [r, [] as string[]]));
  const links: Placed["links"] = [];
  // depth-first from each node along "waits on": an edge to a node still being walked closes a circle
  const state = new Map<string, "walking" | "done">();
  const back = new Set<string>();
  const out = new Map(refs.map((r) => [r, edges.filter((e) => e.from === r).map((e) => e.to)]));
  const walk = (r: string) => {
    state.set(r, "walking");
    for (const to of out.get(r) ?? []) {
      if (state.get(to) === "walking") back.add(`${r}\n${to}`);
      else if (!state.has(to)) walk(to);
    }
    state.set(r, "done");
  };
  for (const r of refs) if (!state.has(r)) walk(r);
  const seen = new Set<string>();
  for (const e of edges) {
    const key = `${e.from}\n${e.to}`;
    if (seen.has(key) || e.from === e.to) continue;
    seen.add(key);
    const isBack = back.has(key);
    if (!isBack) waitsOn.get(e.from)?.push(e.to);
    links.push({ holder: e.to, waiter: e.from, back: isBack });
  }
  const col = new Map<string, number>();
  const depth = (r: string): number => {
    const known = col.get(r);
    if (known != null) return known;
    const d = Math.max(-1, ...(waitsOn.get(r) ?? []).map(depth)) + 1;
    col.set(r, d);
    return d;
  };
  refs.forEach(depth);
  // groups: nodes joined by any edge share rows; each group starts under the one before
  const group = new Map(refs.map((r) => [r, r]));
  const find = (r: string): string => { const g = group.get(r) ?? r; if (g === r) return r; const top = find(g); group.set(r, top); return top; };
  for (const l of links) group.set(find(l.holder), find(l.waiter));
  const groups = [...new Set(refs.map(find))];
  const nodes: Placed["nodes"] = [];
  let top = 0;
  for (const g of groups) {
    const used = new Map<number, number>();
    for (const r of refs.filter((x) => find(x) === g)) {
      const c = col.get(r) ?? 0, row = used.get(c) ?? 0;
      used.set(c, row + 1);
      nodes.push({ ref: r, col: c, row: top + row });
    }
    top += Math.max(1, ...used.values());
  }
  return { nodes, links, cols: nodes.length ? Math.max(...nodes.map((n) => n.col)) + 1 : 0, rows: top };
}
