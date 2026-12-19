"use client";
import { useEffect, useRef } from "react";
import { int } from "@/lib/format";

/** Page the offset should sit on. Past the end (the list shrank, or a filter did) means the last page that still has a row. */
function settledOffset(offset: number, limit: number, total: number): number {
  if (!(limit > 0) || !(total > 0)) return 0;
  const last = Math.floor((total - 1) / limit) * limit;
  return offset < 0 || offset >= total ? last : offset;
}

/** "1–100 of 4,431". An offset past the end is an empty page, never an inverted range like "101–90". */
function pageLabel(offset: number, limit: number, total: number): string {
  if (!(total > 0)) return "0";
  if (offset >= total) return `0 of ${int(total)}`;
  const start = Math.min(offset + 1, total);
  const end = Math.max(start, Math.min(total, offset + limit));
  return `${int(start)}–${int(end)} of ${int(total)}`;
}

/** "1–100 of 4,431" with previous and next page. `go` gets the new offset. */
export function Pager({ offset, limit, total, go }: { offset: number; limit: number; total: number; go: (offset: number) => void }) {
  const next = settledOffset(offset, limit, total);
  const asked = useRef<number | null>(null);
  // Ask the parent to drop a stale offset back onto a page that has rows. Once per target, so a `go` that
  // re-renders before the offset updates cannot loop.
  useEffect(() => {
    if (next === offset) {
      asked.current = null;
      return;
    }
    if (asked.current === next) return;
    asked.current = next;
    go(next);
  }, [next, offset, go]);
  if (total <= limit && offset === 0) return null;
  return (
    <div className="pager" role="group" aria-label="Pages">
      <button type="button" className="secondary" disabled={offset <= 0} onClick={() => go(settledOffset(Math.max(0, offset - limit), limit, total))}>Previous page</button>
      <span className="muted">{pageLabel(offset, limit, total)}</span>
      <button type="button" className="secondary" disabled={offset + limit >= total} onClick={() => go(offset + limit)}>Next page</button>
    </div>
  );
}
