"use client";
import { int } from "@/lib/format";

/** "1–100 of 4,431" with previous and next page. `go` gets the new offset. */
export function Pager({ offset, limit, total, go }: { offset: number; limit: number; total: number; go: (offset: number) => void }) {
  if (total <= limit && offset === 0) return null;
  return (
    <div className="pager" role="group" aria-label="Pages">
      <button type="button" className="secondary" disabled={offset <= 0} onClick={() => go(Math.max(0, offset - limit))}>Previous page</button>
      <span className="muted">{total ? `${int(offset + 1)}–${int(Math.min(total, offset + limit))} of ${int(total)}` : "0"}</span>
      <button type="button" className="secondary" disabled={offset + limit >= total} onClick={() => go(offset + limit)}>Next page</button>
    </div>
  );
}
