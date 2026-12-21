"use client";
import { useState } from "react";
import { ChartCard } from "@/components/ChartCard";
import { Card, Pick, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { divergingBars } from "@/lib/charts";
import { int, words } from "@/lib/format";
import type { Column } from "@/lib/table";
import { useSection } from "../../trust/sections";

type Activity = Json<"/audit/trust/activity.json">;
type Week = [string, Activity["flow"][string]];
const sum = (o: Record<string, number>) => Object.values(o).reduce((a, b) => a + b, 0);

/** New against gone per ISO week, every type added up or one type alone; the table behind has every type. */
function Flow({ of: flow }: { of: Activity["flow"] }) {
  const [type, setType] = useState("");
  const weeks: Week[] = Object.entries(flow).sort(([a], [b]) => a.localeCompare(b));
  const types = [...new Set(weeks.flatMap(([, w]) => [...Object.keys(w.new), ...Object.keys(w.gone)]))].sort();
  const one = types.includes(type) ? type : "";
  const count = (side: Record<string, number>) => (one ? side[one] ?? 0 : sum(side));
  const columns: Column<Week>[] = [
    { key: "week", label: "Week", info: "The ISO week of the later of the two scans compared.", value: ([w]) => w, render: ([w]) => <span className="mono">{w}</span> },
    ...types.flatMap((t): Column<Week>[] => [
      { key: `${t}_new`, label: `${words(t)} new`, num: true, value: ([, w]) => w.new[t] ?? 0 },
      { key: `${t}_gone`, label: `${words(t)} gone`, num: true, value: ([, w]) => w.gone[t] ?? 0 },
    ]),
    { key: "new", label: "All new", num: true, value: ([, w]) => sum(w.new) },
    { key: "gone", label: "All gone", num: true, value: ([, w]) => sum(w.gone) },
  ];
  const said = one ? `${words(one)} findings` : "findings";
  return (
    <ChartCard title="Finding flow" term="finding_flow" hint="Every repo, whatever is picked above: findings new to a repo's scan above the line, findings gone since its previous scan below."
      empty="Needs two scans of a repo." height={240}
      label={`New and gone ${said} per week: ${weeks.map(([w, f]) => `${w} ${int(count(f.new))} new, ${int(count(f.gone))} gone`).join("; ")}`}
      chart={divergingBars({ labels: weeks.map(([w]) => w), positive: { label: "New", values: weeks.map(([, f]) => count(f.new)) }, negative: { label: "Gone", values: weeks.map(([, f]) => count(f.gone)) }, format: int })}
      data={{ id: "flow", columns, rows: [...weeks].reverse(), keyOf: ([w]) => w, note: "Findings per ISO week and finding type, the newest week first" }}>
      {types.length > 1 && <Pick label="Type" value={one} onChange={setType} options={Object.fromEntries(types.map((t) => [t, null]))} all="all types" />}
    </ChartCard>
  );
}

/** Its own request (the trust report's activity), so the chart above stays if it fails. `id` is where old
 *  `#flow` links land. */
export function FindingFlow() {
  const { data, error } = useApi("/audit/trust/activity.json");
  useSection(!!data || !!error);
  return (
    <div id="flow">
      {data ? <><StaleNote error={error} /><Flow of={data.flow} /></> : <Card title="Finding flow"><Waiting error={error} /></Card>}
    </div>
  );
}
