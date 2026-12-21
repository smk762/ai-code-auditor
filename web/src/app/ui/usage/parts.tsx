"use client";
import type { ReactNode } from "react";
import { PageHead } from "@/components/ui";
import { int } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { asRange, builtAt, type Range, RANGES } from "./format";

const RANGE = { range: "month" };
export function useRange(): [Range, (r: Range) => void] {
  const { state, set } = useUrlState(RANGE);
  return [asRange(state.range), (range) => set({ range })];
}

type Totals = { generated_at: string; range_totals: { calls: number; input_tokens: number; output_tokens: number } };

/** A page heading with the time range to its right, and what that range adds up to. */
export function RangeHead({ title, data, range, setRange }: { title: string; data?: Totals; range: Range; setRange: (r: Range) => void }) {
  const t = data?.range_totals;
  return (
    <PageHead title={title} sub={data && t && `${int(t.calls)} calls · ${int(t.input_tokens)} in / ${int(t.output_tokens)} out tokens in range · updated ${builtAt(data.generated_at)}`}>
      <div role="group" aria-label="Time range" className="filters">
        {Object.entries(RANGES).map(([k, label]) => (
          <button key={k} type="button" aria-pressed={range === k} onClick={() => setRange(k as Range)}>{label}</button>
        ))}
      </div>
    </PageHead>
  );
}

/** A table folded under a chart. New work puts the table behind `ViewData` (components/ViewData.tsx) instead. */
export function TableView({ label = "Show as table", children }: { label?: string; children: ReactNode }) {
  return <details className="as-table"><summary>{label}</summary><div className="table-wrap">{children}</div></details>;
}
