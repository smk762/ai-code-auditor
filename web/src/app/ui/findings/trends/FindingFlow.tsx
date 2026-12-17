"use client";
import { Card, StaleNote } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int } from "@/lib/format";
import { Code, NotYet, Table } from "../../trust/parts";
import { useSection } from "../../trust/sections";

type Activity = Json<"/audit/trust/activity.json">;

function Flow({ of: flow }: { of: Activity["flow"] }) {
  const weeks = Object.entries(flow).reverse();
  const types = [...new Set(weeks.flatMap(([, w]) => [...Object.keys(w.new), ...Object.keys(w.gone)]))].sort();
  return (
    <Card title="Finding flow" hint="Every repo, whatever is picked above. Per ISO week, findings new to a repo's scan and findings gone since its previous scan, by finding type (rewordings in the same file paired).">
      <Table id="flow" heads={["Week", ...types.flatMap((t) => [{ num: `${t} new` }, { num: `${t} gone` }])]} rows={weeks} keyOf={([w]) => w} empty="Needs two scans of a repo."
        cells={([w, f]) => [<Code key="">{w}</Code>, ...types.flatMap((t) => [int(f.new[t]), int(f.gone[t])])]} />
    </Card>
  );
}

/** Its own request (the trust report's activity), so the chart above stays if it fails. */
export function FindingFlow() {
  const { data, error } = useApi("/audit/trust/activity.json");
  useSection(!!data || !!error);
  return (
    <div className="trust">
      {data ? <><StaleNote error={error} /><Flow of={data.flow} /></> : <Card title="Finding flow"><NotYet error={error} /></Card>}
    </div>
  );
}
