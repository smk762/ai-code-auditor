"use client";
// What blocks what, as a drawing: a box per pull request or issue, an arrow from the one that holds to the one that
// waits. The boxes are ordinary links (the keyboard reaches each), the arrows an SVG under them, and the whole
// picture is said in words for a screen reader. d3 only shapes the curves.
import { linkHorizontal } from "d3";
import { useSearchParams } from "next/navigation";
import { AppLink, ExtLink } from "@/components/AppLink";
import { prsUrl } from "@/lib/links";
import { type Edge, place } from "./graph";

const W = 132, H = 40, GAP_X = 56, GAP_Y = 22, PAD = 6, OVER = 18;
const curve = linkHorizontal<{ source: [number, number]; target: [number, number] }, [number, number]>();

export type BlockNode = { title: string; kind: string; url?: string | null; p0: boolean; open: boolean };

/** `edges` as the report gives them (`from` waits on `to`), `cut` the edge a cycle's report suggests removing, `about`
 *  what is known of each ref. A ref that is an open pull request leads to its row; another leads to GitHub. */
export function Blocks({ edges, cut, about }: { edges: readonly Edge[]; cut: readonly Edge[]; about: (ref: string) => BlockNode | undefined }) {
  const here = Object.fromEntries(useSearchParams());
  const g = place(edges);
  if (!g.nodes.length) return null;
  const where = new Map(g.nodes.map((n) => [n.ref, n]));
  // A link along one row with a box between its ends would run behind that box and come out as if it were the
  // box's own arrow. It goes over the row instead, from the top of one box to the top of the other.
  const taken = new Set(g.nodes.map((n) => `${n.col},${n.row}`));
  const hidden = (l: { holder: string; waiter: string; back: boolean }) => {
    const a = where.get(l.holder), b = where.get(l.waiter);
    return !l.back && !!a && !!b && a.row === b.row && Array.from({ length: Math.max(0, b.col - a.col - 1) }, (_, i) => a.col + 1 + i).some((c) => taken.has(`${c},${a.row}`));
  };
  const TOP = g.links.some(hidden) ? OVER : 0; // room above the first row for a link that goes over it
  const x = (col: number) => PAD + col * (W + GAP_X), y = (row: number) => PAD + TOP + row * (H + GAP_Y);
  const isCut = (l: { holder: string; waiter: string }) => cut.some((c) => c.from === l.waiter && c.to === l.holder);
  const width = x(g.cols - 1) + W + PAD, height = y(g.rows - 1) + H + PAD + (g.links.some((l) => l.back) ? 14 : 0);
  const said = g.links.map((l) => `${l.holder} holds up ${l.waiter}${isCut(l) ? " (the suggested link to cut)" : ""}`).join("; ");
  return (
    <div className="table-wrap">
      <div className="blocks" style={{ width, height }} role="group" aria-label={`What holds up what: ${said}`}>
        <svg width={width} height={height} aria-hidden="true">
          <defs>
            <marker id="blocks-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" /></marker>
          </defs>
          {g.links.map((l) => {
            const a = where.get(l.holder), b = where.get(l.waiter);
            if (!a || !b) return null;
            // forward: from the holder's right edge to the waiter's left. A link that closes a circle runs back under both.
            const d = l.back
              ? `M${x(a.col) + W / 2},${y(a.row) + H} C${x(a.col) + W / 2},${y(a.row) + H + 26} ${x(b.col) + W / 2},${y(b.row) + H + 26} ${x(b.col) + W / 2},${y(b.row) + H + 2}`
              : hidden(l) ? `M${x(a.col) + W / 2},${y(a.row)} C${x(a.col) + W / 2},${y(a.row) - OVER - 6} ${x(b.col) + W / 2},${y(b.row) - OVER - 6} ${x(b.col) + W / 2},${y(b.row) - 2}`
              : curve({ source: [x(a.col) + W, y(a.row) + H / 2], target: [x(b.col) - 2, y(b.row) + H / 2] }) ?? "";
            return <path key={`${l.holder}>${l.waiter}`} d={d} className={isCut(l) ? "cut" : undefined} markerEnd="url(#blocks-arrow)" />;
          })}
        </svg>
        {g.nodes.map((n) => {
          const node = about(n.ref);
          const body = <><b>{n.ref}</b><span>{node ? `${node.kind}${node.p0 ? " · P0" : ""}` : "not open here"}</span></>;
          const style = { left: x(n.col), top: y(n.row), width: W, height: H };
          const cls = `node${node?.p0 ? " p0" : ""}`;
          return node?.open
            ? <AppLink key={n.ref} className={cls} style={style} href={prsUrl({ ...here, open: n.ref })} title={node.title}>{body}</AppLink>
            : <span key={n.ref} className={cls} style={style} title={node?.title}><ExtLink href={node?.url}>{body}</ExtLink></span>;
        })}
      </div>
      <p className="blocks-key">An arrow runs from what holds to what waits on it.{cut.length > 0 && <> A dashed arrow is the link its report suggests cutting.</>}</p>
    </div>
  );
}
