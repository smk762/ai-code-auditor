"use client";
import { Badge, Card, Empty, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, plural } from "@/lib/format";

type Errors = Json<"/audit/night/provider-errors.json">;

const day = (iso: string) => new Date(`${iso}T00:00`).toLocaleDateString(undefined, { day: "numeric", month: "short" });

const Provider = ({ p }: { p: Errors["providers"][number] }) => (
  <li><b>{p.label}</b>: {p.errors ? <span className="status warn">{int(p.errors)} of {plural(p.sessions, "session")} ended in an error</span> : `${plural(p.sessions, "session")}, none ended in an error`}
    {!!p.at_limit && ` · ${int(p.at_limit)} stopped at a limit`}</li>
);

/** Its own request: this failing leaves the night on the page. */
export function ProviderErrors() {
  const { data, error } = useApi("/audit/night/provider-errors.json", undefined, { poll: 300_000 });
  return (
    <Card title="Provider errors in the pack loop" hint={<>What the pack loop&apos;s sessions ended in over the last {data?.days ?? 30} days, whichever night is open above. Errors that differ only in ids, paths or numbers count as one. A session that stopped at its own turn or budget limit isn&apos;t an error.</>}>
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!data.providers.length ? <Empty>No pack-loop session in the last {data.days} days.</Empty> : <ul className="plain">{data.providers.map((p) => <Provider key={p.id} p={p} />)}</ul>}
          {!!data.signatures.length && (
            <div className="table-wrap"><table>
              <thead><tr><th>Provider</th><th>Error</th><th>When</th><th className="num">Sessions</th><th className="num">Nights</th><th>First seen</th><th>Last seen</th></tr></thead>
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
