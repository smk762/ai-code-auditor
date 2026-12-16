"use client";
import { Card, Empty, PageHead, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { plural } from "@/lib/format";
import "../architecture.css";

export function PatternsPage() {
  const { data, error } = useApi("/audit/architecture/patterns.json");
  const rows = data?.patterns;
  const states = Object.entries(data?.by_status ?? {}).map(([status, n]) => `${n} ${status || "without a status"}`).join(", ");
  return (
    <>
      <PageHead title="Pattern proposals" sub={rows ? [plural(rows.length, "proposal"), states].filter(Boolean).join(" · ") : undefined} />
      <Card hint="Usage patterns seen across repos that could be standardised.">
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !rows ? <Empty>No pattern report yet: it is written by the ecosystem run.</Empty>
          : !rows.length ? <Empty>No proposals.</Empty> : (
            <div className="table-wrap"><table>
              <thead><tr><th>Pattern</th><th>Status</th><th>Domain</th><th>Recommendation</th><th>Risk</th></tr></thead>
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
    </>
  );
}
