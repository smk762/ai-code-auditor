"use client";
import { Chart } from "@/components/Chart";
import { Badge, Card, Empty, StaleNote, Th, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { int, plural } from "@/lib/format";
import { neutral, status } from "@/lib/palette";
import type { Column } from "@/lib/table";

type Errors = Json<"/audit/night/provider-errors.json">;
type Provider = Errors["providers"][number];

const day = (iso: string) => new Date(`${iso}T00:00`).toLocaleDateString(undefined, { day: "numeric", month: "short" });
const fine = (p: Provider) => Math.max(0, p.sessions - p.errors - p.at_limit);
const PROVIDER: Column<Provider>[] = [
  { key: "label", label: "Provider" },
  { key: "sessions", label: "Sessions", num: true },
  { key: "errors", label: "Ended in an error", num: true },
  { key: "at_limit", label: "Stopped at a limit", num: true, term: "at_limit" },
  { key: "fine", label: "Ended normally", num: true, value: fine },
];

/** Each provider's sessions as one bar: how many ended in an error, how many stopped at a limit, and the rest. */
function Providers({ data }: { data: Errors }) {
  const rows = data.providers;
  const errors = rows.reduce((a, p) => a + p.errors, 0), sessions = rows.reduce((a, p) => a + p.sessions, 0);
  return (
    <>
      <Chart label={`Pack-loop sessions per provider over ${data.days} days, split into those that ended in an error, stopped at a limit, or ended normally. The same numbers are in the table behind “View data”.`}
        spec={stackedBars({ horizontal: true, labels: rows.map((p) => p.label), format: int, series: [
          { label: "Ended in an error", colour: status("critical"), values: rows.map((p) => p.errors) },
          { label: "Stopped at a limit", colour: status("warn"), values: rows.map((p) => p.at_limit) },
          { label: "Ended normally", colour: neutral(), values: rows.map(fine) },
        ] })} />
      <div className="chart-foot">
        <div>{errors ? <><b>{int(errors)}</b> of {plural(sessions, "session")} ended in an error</> : `${plural(sessions, "session")}, none ended in an error`}</div>
        <ViewData id="providers" title="Sessions by provider" columns={PROVIDER} rows={rows} keyOf={(p) => p.id} note={`Pack-loop sessions over the last ${data.days} days`} />
      </div>
    </>
  );
}

/** Its own request: this failing leaves the rest of the pack loop on the page. */
export function ProviderErrors() {
  const { data, error } = useApi("/audit/night/provider-errors.json", undefined, { poll: 300_000 });
  return (
    <Card title="Provider errors in the pack loop" hint={<>What the pack loop&apos;s sessions ended in over the last {data?.days ?? 30} days, by model provider.</>}
      info="Errors that differ only in ids, paths or numbers count as one. A session that stopped at its own turn or budget limit isn't an error.">
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!data.providers.length ? <Empty>No pack-loop session in the last {data.days} days.</Empty> : <Providers data={data} />}
          {!!data.signatures.length && (
            <div className="table-wrap signatures"><table>
              <thead><tr>
                <Th>Provider</Th><Th term="error_signature">Error</Th>
                <Th info="Before it started: the provider refused before the model was asked anything. During the session: the error came after work had begun.">When</Th>
                <Th num>Sessions</Th><Th num info="On how many nights the error was seen.">Nights</Th><Th>First seen</Th><Th>Last seen</Th>
              </tr></thead>
              <tbody>{data.signatures.map((s) => (
                <tr key={`${s.provider}:${s.started}:${s.text}`}>
                  <td>{s.label}<div className="ids">{s.models.join(", ")}</div></td>
                  <td className="why">{s.text}</td><td>{s.started ? "during the session" : "before it started"}</td>
                  <td className="num">{int(s.sessions)}</td><td className="num">{int(s.nights)}</td>
                  <td>{day(s.first_seen)}{s.new && <> <Badge title="First seen on the loop's latest night">new</Badge></>}</td><td>{day(s.last_seen)}</td>
                </tr>
              ))}</tbody>
            </table></div>
          )}
          {data.total > data.signatures.length && <p className="hint">Showing the latest {int(data.signatures.length)} of {int(data.total)}.</p>}
        </>
      )}
    </Card>
  );
}
