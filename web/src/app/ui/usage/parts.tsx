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

export const Dot = ({ token }: { token: string }) => <span className="dot" style={{ background: `var(${token})` }} aria-hidden="true" />;

export type Bar = { key: string; label: ReactNode; amount: ReactNode; value: number; token: string };

/** Ranked bars on one scale, each with its name and amount in words. */
export function Bars({ rows }: { rows: Bar[] }) {
  const max = Math.max(0, ...rows.map((r) => r.value));
  return (
    <div className="bars">
      {rows.map((r) => (
        <div key={r.key}>
          <div className="top"><span className="name"><Dot token={r.token} />{r.label}</span><span className="amount">{r.amount}</span></div>
          <div className="track"><div className="fill" style={{ width: `${max ? (r.value / max) * 100 : 0}%`, background: `var(${r.token})` }} /></div>
        </div>
      ))}
    </div>
  );
}

export function TableView({ label = "Show as table", children }: { label?: string; children: ReactNode }) {
  return <details className="as-table"><summary>{label}</summary><div className="table-wrap">{children}</div></details>;
}
