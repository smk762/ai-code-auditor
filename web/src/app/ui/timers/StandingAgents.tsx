"use client";
// Recurring jobs an agent session works (config/agents.yaml). A job's schedule holds only the line copied
// here, which fetches that run's instructions from GET /audit/standing-agents/{id}/handoff.
import { useRef, useState } from "react";
import { type Column, useTable } from "@/components/DataTable";
import { CopyLine } from "@/components/Handoff";
import { Meter } from "@/components/marks";
import { Card, Grid, StaleNote, Th, Waiting } from "@/components/ui";
import { get, type Json, useApi } from "@/lib/api";
import { copyLater } from "@/lib/clipboard";
import { ago, money } from "@/lib/format";

type Agent = Json<"/audit/standing-agents.json">["agents"][number];
type Handed = { id: string; busy: boolean; text: string; copied: boolean; error: string };

const TONE: Record<Agent["status"], string> = { ok: "ok", waiting: "", ended: "", overdue: "warn", failing: "warn", expired: "warn", stopped: "critical" };

const lastOf = (a: Agent) => a.runs.at(-1);
const BAD = ["", "warn", "critical"];
/** What the headings sort by: a status by how bad it is, the last run by when it was. */
const COLUMNS: Column<Agent>[] = [
  { key: "status", label: "Status", value: (a) => `${a.status} ${a.why ?? ""}`, sort: (a) => BAD.indexOf(TONE[a.status]) },
  { key: "id", label: "Job", value: (a) => `${a.id} ${a.responsibility}` },
  { key: "when", label: "Schedule", value: (a) => `${a.when} until ${a.until}` },
  { key: "last", label: "Last run", value: (a) => { const last = lastOf(a); return last ? `${last.outcome} ${last.note ?? ""}` : null; }, sort: (a) => lastOf(a)?.at },
  { key: "spent_usd", label: "Spend" },
];
const [STATUS, JOB, SCHEDULE, LAST, SPEND] = COLUMNS as [Column<Agent>, Column<Agent>, Column<Agent>, Column<Agent>, Column<Agent>];

function Row({ a, onCopy }: { a: Agent; onCopy: () => void }) {
  const last = lastOf(a);
  return (
    <tr>
      <td><span className={`status ${TONE[a.status]}`}>{a.status}</span>{a.why && <div className="muted">{a.why}</div>}</td>
      <td className="job-name"><b>{a.id}</b><div className="muted">{a.responsibility}</div></td>
      <td>{a.when}<div className="muted">until {a.until}</div></td>
      <td>{last ? <>{last.outcome} {ago(last.at)}<div className="muted">{last.note}</div></> : <span className="muted">none yet</span>}</td>
      <td>{a.spend_cap_usd > 0
        ? <span className="cap"><Meter value={a.spent_usd} of={a.spend_cap_usd} label={`${money(a.spent_usd)} of the ${money(a.spend_cap_usd)} cap spent`} />{money(a.spent_usd)} of {money(a.spend_cap_usd)}</span>
        : <span className="muted">no paid model</span>}</td>
      <td><button type="button" className="secondary" aria-label={`Copy agent instruction for ${a.id}`} onClick={onCopy}>Copy agent instruction</button></td>
    </tr>
  );
}

export function StandingAgents() {
  const { data, error } = useApi("/audit/standing-agents.json", undefined, { poll: 300_000 });
  const [handed, setHanded] = useState<Handed | null>(null);
  const turn = useRef(0); // only the last job asked for is shown
  const copy = async (id: string) => {
    const mine = ++turn.current;
    const job = get("/audit/standing-agents/{agent_id}/handoff", { path: { agent_id: id } });
    const copying = copyLater(job.then((h) => h.instruction));
    setHanded({ id, busy: true, text: "", copied: false, error: "" });
    let next: Handed;
    try {
      next = { id, busy: false, text: (await job).instruction, copied: await copying, error: "" };
    } catch (e) {
      await copying.catch(() => false);
      next = { id, busy: false, text: "", copied: false, error: e instanceof Error ? e.message : String(e) };
    }
    if (turn.current === mine) setHanded(next);
  };
  // The last heading is only a name for the buttons' column, which DataTable has no way to say: the table is drawn here.
  const { shown, head, tools, none } = useTable(COLUMNS, data?.agents ?? [], { label: "Standing agents" });
  if (!error && !data?.agents.length) return null;
  return (
    <Grid>
      <Card title="Standing agents" term="standing_agent" hint="Copy a job's instruction into its schedule: each run fetches the current text. Every run is recorded, quiet ones too.">
        {!data?.agents.length ? <Waiting error={error} /> : (
          <>
            <StaleNote error={error} />
            {tools}
            <div className="table-wrap"><table>
              <thead><tr>
                <Th sort={head(STATUS)} info="Ok, waiting (its term has not started), overdue (a run was missed), expired (its term is over with no verdict), ended (with a verdict), stopped (failed runs in a row, or spend over its cap), or failing: failed runs in a row of a job that runs on regardless.">Status</Th>
                <Th sort={head(JOB)}>Job</Th><Th sort={head(SCHEDULE)}>Schedule</Th><Th sort={head(LAST)}>Last run</Th>
                <Th sort={head(SPEND)} info="What the agent recorded spending over the job's term, against the job's cap. It is the agent's own record, not the spend ledger's. A job with no cap may call no paid model.">Spend</Th>
                <th aria-label="Hand over" />
              </tr></thead>
              <tbody>
                {shown.map((a) => <Row key={a.id} a={a} onCopy={() => void copy(a.id)} />)}
                {none && <tr><td colSpan={6} className="muted">{none}</td></tr>}
              </tbody>
            </table></div>
            {handed?.busy && <p className="hint" role="status">Fetching the instructions…</p>}
            {handed?.error && <p className="err" role="alert">Could not fetch the hand-off: {handed.error}</p>}
            {handed?.text && (
              <>
                <p className="hint" role="status">{handed.copied ? `Copied the line for ${handed.id}.` : `The line for ${handed.id}: press Copy.`}</p>
                <CopyLine key={handed.id} text={handed.text} label="Agent instruction" />
              </>
            )}
          </>
        )}
      </Card>
    </Grid>
  );
}
