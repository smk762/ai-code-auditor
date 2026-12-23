// Where a floating tip goes: under its anchor and centred on it, moved sideways to stay on screen, and above the
// anchor when there is no room below.

type Box = { left: number; top: number; right: number; bottom: number };
type Size = { width: number; height: number };

/** The tip's top-left corner in the viewport. `gap` is the space between anchor and tip, `edge` the least distance
 *  from the screen's edges. A tip wider than the screen starts at the left edge. */
export function place(anchor: Box, tip: Size, view: Size, gap = 6, edge = 8): { left: number; top: number } {
  const centred = (anchor.left + anchor.right) / 2 - tip.width / 2;
  const left = Math.max(edge, Math.min(centred, view.width - tip.width - edge));
  const below = anchor.bottom + gap;
  const above = anchor.top - gap - tip.height;
  const top = below + tip.height + edge > view.height && above >= edge ? above : below;
  return { left: Math.round(left), top: Math.round(top) };
}
