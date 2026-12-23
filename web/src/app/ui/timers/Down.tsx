"use client";
import { type Column, DataTable } from "@/components/DataTable";
import { CopyLine } from "@/components/Handoff";
import { Card, Empty, Grid } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago } from "@/lib/format";

type Alert = Json<"/audit/alerts.json">["alerts"][number];
/** An alert sorts by how bad it is, not by its words. */
const ALERT: Column<Alert>[] = [
  { key: "text", label: "What", sort: (a) => (a.level === "critical" ? 1 : 0), render: (a) => <span className={`status ${a.level}`}>{a.text}</span> },
  { key: "affects", label: "Affects", value: (a) => a.affects.join(", "), render: (a) => a.affects.join(", ") || <span className="muted">—</span> },
  { key: "since", label: "Since", render: (a) => (a.since ? ago(a.since) : "—") },
  { key: "next_step", label: "Next step", value: (a) => [a.next_step, ...a.commands].filter(Boolean).join(" "), render: (a) => (
    <>
      {a.next_step || (!a.commands.length && <span className="muted">—</span>)}
      {a.commands.map((c) => <CopyLine key={c} text={c} label={`Command: ${c}`} />)}
    </>
  ) },
];

/** Everything the hourly watchdog last found down or failing, each with what it stops and the next step. */
export function Down() {
  const { data, error } = useApi("/audit/alerts.json", undefined, { poll: 60_000, mine: true });
  return (
    <div id="down"><Grid>
      <Card title="Down or failing" hint={<>Services the jobs need, the jobs themselves, and every other failing check.{data?.ran_at && <> Checked {ago(data.ran_at)}, hourly; after a fix, run <code>ai-audit watchdog</code> on the host to check again now.</>}</>}>
        {error && <p className="err" role="alert">Can&apos;t read what is down: {error}</p>}
        {data && (data.alerts.length ? (
          <DataTable label="Alerts" columns={ALERT} rows={data.alerts} keyOf={(a) => a.name} />
        ) : !error && <Empty>{data.ran_at ? "Every service answers and every job is on schedule." : "Nothing checked yet: the hourly watchdog writes this, or run ai-audit watchdog on the host."}</Empty>)}
      </Card>
    </Grid></div>
  );
}
