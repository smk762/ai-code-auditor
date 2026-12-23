"use client";
import { type Column, DataTable } from "@/components/DataTable";
import { StackBar } from "@/components/StackBar";
import { Card, Empty, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { plural, words } from "@/lib/format";
import { neutral, series, type Token } from "@/lib/palette";
import "../architecture.css";

// A status keeps its colour whichever statuses a report has; one this list doesn't know is grey.
const KNOWN = ["pending", "approved", "rejected", "dismissed"];
const tokenOf = (status: string): Token => (KNOWN.includes(status) ? series(KNOWN.indexOf(status)) : neutral());
type Pattern = NonNullable<Json<"/audit/architecture/patterns.json">["patterns"]>[number];
const PATTERN: Column<Pattern>[] = [
  { key: "name", label: "Pattern", term: "pattern_proposal", render: (p) => <span className="mono">{p.name}</span> },
  { key: "status", label: "Status", info: "The proposal's status, as the pattern report gives it.", render: (p) => p.status },
  { key: "domain", label: "Domain", info: "The area the run filed the pattern under.", render: (p) => p.domain },
  { key: "recommendation", label: "Recommendation", info: "What the run suggests every repo does.", render: (p) => p.recommendation },
  { key: "risk", label: "Risk", info: "The run's note on the risk of standardising it.", className: "arch-ev", render: (p) => p.risk },
];

export function PatternsPage() {
  const { data, error } = useApi("/audit/architecture/patterns.json");
  const rows = data?.patterns;
  const statuses = Object.keys(data?.by_status ?? {}).sort((a, b) => (KNOWN.indexOf(a) + 1 || 99) - (KNOWN.indexOf(b) + 1 || 99) || a.localeCompare(b));
  return (
    <div className="arch-list">
      <PageHead title="Pattern proposals" sub={rows ? `${plural(rows.length, "proposal")} from the ecosystem run` : undefined} />
      <Grid>
        {!!rows?.length && (
          <Card title="By status" term="pattern_proposal" hint="Where the proposals stand.">
            <StackBar legend counts={data?.by_status ?? {}} parts={statuses.map((s) => ({ key: s, label: s ? words(s) : "without a status", color: tokenOf(s) }))} />
          </Card>
        )}
        <Card title={rows?.length ? "Proposals" : undefined} hint="Usage patterns seen across repos that could be standardised.">
          {data && <StaleNote error={error} />}
          {!data ? <Waiting error={error} /> : !rows ? <Empty>No pattern report yet: it is written by the ecosystem run.</Empty>
            : !rows.length ? <Empty>No proposals.</Empty> : (
              <DataTable label="Proposals" columns={PATTERN} rows={rows} />
            )}
        </Card>
      </Grid>
    </div>
  );
}
