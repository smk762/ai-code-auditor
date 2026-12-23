// The size-band cards: cost per success by the PR's own hand-written lines, and how each tier spreads over the bands.
import { DataTable } from "@/components/DataTable";
import { Card } from "@/components/ui";
import { int, pct, tierLevel } from "@/lib/format";
import type { Column } from "@/lib/table";
import { modelLabel } from "../usage/format";
import { dash, Mono, type Report, usd, work } from "./parts";

type BySize = Report["efficiency_by_size"][number];
type ByTier = Report["size_by_tier"][number];

const SIZE: Column<BySize>[] = [
  { key: "action_type", label: "Work", render: (x) => work(x.action_type) },
  { key: "model", label: "Model", render: (x) => (x.model ? <Mono>{modelLabel(x.model)}</Mono> : dash) },
  { key: "size_band", label: "Own lines", info: "The PR's own hand-written added lines: generated, vendored and fixture files, and a stack parent's lines, left out." },
  { key: "n", label: "n", num: true },
  { key: "success_share", label: "Success", num: true, render: (x) => pct(x.success_share) },
  { key: "mean_usd", label: "Mean $", num: true, term: "backed_cost", render: (x) => usd(x.mean_usd) },
  { key: "usd_per_success", label: "$ / success", num: true, term: "cost_per_success", render: (x) => usd(x.usd_per_success) },
];

function tierColumns(bands: string[]): Column<ByTier>[] {
  return [
    { key: "action_type", label: "Work", render: (x) => work(x.action_type) },
    { key: "tier", label: "Tier", first: "desc", sort: (x) => tierLevel(x.tier), render: (x) => x.tier ?? dash },
    { key: "n", label: "Sessions", num: true },
    { key: "sized", label: "Sized", num: true, info: "Sessions whose PR has a size: one with no PR, or not sized yet, has none.",
      value: (x) => x.sized, render: (x) => <>{int(x.sized)} <span className="muted">of {int(x.with_pr)} with a PR</span></> },
    ...bands.map((b): Column<ByTier> => ({ key: `band:${b}`, label: b, num: true, value: (x) => x.bands[b] ?? 0 })),
    { key: "median_added", label: "Median lines", num: true },
    { key: "p90_added", label: "90th pct lines", num: true },
  ];
}

export function SizeCards({ r }: { r: Report }) {
  if (!r.size_bands.length) return null;  // a report built before the size bands
  return (
    <>
      <Card title={<span id="by-size">Cost per success by PR size</span>}
        hint="Tiers pooled. Cost follows a PR's size within a model, and tier is the finding's severity, not the fix's size: compare a model against itself across bands, or two models within one. A smaller PR is partly the work's own outcome, so a band is no verdict.">
        <DataTable columns={SIZE} rows={r.efficiency_by_size} keyOf={(x) => `${x.action_type}:${x.model}:${x.size_band}`}
          empty="no session in this window names a sized PR" />
      </Card>
      <Card title={<span id="size-by-tier">Sessions per tier by PR size</span>}
        hint="How each tier's sessions spread over the size bands: where one tier's PRs run bigger, its cost per success does too.">
        <DataTable columns={tierColumns(r.size_bands)} rows={r.size_by_tier} keyOf={(x) => `${x.action_type}:${x.tier}`}
          empty="no session in this window" />
      </Card>
    </>
  );
}
