"use client";
import { StackBar } from "@/components/StackBar";
import { Card, Empty, Grid, PageHead, StaleNote, Th, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { plural, words } from "@/lib/format";
import { neutral, series, type Token } from "@/lib/palette";
import "../architecture.css";

// A status keeps its colour whichever statuses a report has; one this list doesn't know is grey.
const KNOWN = ["pending", "approved", "rejected", "dismissed"];
const tokenOf = (status: string): Token => (KNOWN.includes(status) ? series(KNOWN.indexOf(status)) : neutral());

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
              <div className="table-wrap"><table>
                <thead><tr>
                  <Th term="pattern_proposal">Pattern</Th>
                  <Th info="Where the proposal stands, as the pattern report records it.">Status</Th>
                  <Th info="The part of the code the pattern is about, such as logging or error handling.">Domain</Th>
                  <Th info="What the run suggests every repo does.">Recommendation</Th>
                  <Th info="What could go wrong in making it the standard, as the run judged it.">Risk</Th>
                </tr></thead>
                <tbody>
                  {rows.map((p, i) => (
                    <tr key={`${p.name}:${i}`}>
                      <td className="mono">{p.name}</td><td>{p.status}</td><td>{p.domain}</td><td>{p.recommendation}</td><td className="arch-ev">{p.risk}</td>
                    </tr>
                  ))}
                </tbody>
              </table></div>
            )}
        </Card>
      </Grid>
    </div>
  );
}
