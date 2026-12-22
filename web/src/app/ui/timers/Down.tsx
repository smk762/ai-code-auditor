"use client";
import { CopyLine } from "@/components/Handoff";
import { Card, Empty, Grid } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago } from "@/lib/format";

/** Everything the hourly watchdog last found down or failing, each with what it stops and the next step. */
export function Down() {
  const { data, error } = useApi("/audit/alerts.json", undefined, { poll: 60_000, mine: true });
  return (
    <div id="down"><Grid>
      <Card title="Down or failing" hint={<>Services the jobs need, the jobs themselves, and every other failing check.{data?.ran_at && <> Checked {ago(data.ran_at)}, hourly; after a fix, run <code>ai-audit watchdog</code> on the host to check again now.</>}</>}>
        {error && <p className="err" role="alert">Can&apos;t read what is down: {error}</p>}
        {data && (data.alerts.length ? (
          <div className="table-wrap"><table>
            <thead><tr><th>What</th><th>Affects</th><th>Since</th><th>Next step</th></tr></thead>
            <tbody>{data.alerts.map((a) => (
              <tr key={a.name}>
                <td><span className={`status ${a.level}`}>{a.text}</span></td>
                <td>{a.affects.join(", ") || <span className="muted">—</span>}</td>
                <td>{a.since ? ago(a.since) : "—"}</td>
                <td>
                  {a.next_step || (!a.commands.length && <span className="muted">—</span>)}
                  {a.commands.map((c) => <CopyLine key={c} text={c} label={`Command: ${c}`} />)}
                </td>
              </tr>
            ))}</tbody>
          </table></div>
        ) : !error && <Empty>{data.ran_at ? "Every service answers and every job is on schedule." : "Nothing checked yet: the hourly watchdog writes this, or run ai-audit watchdog on the host."}</Empty>)}
      </Card>
    </Grid></div>
  );
}
