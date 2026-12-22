"use client";
import { AppLink } from "@/components/AppLink";
import { Meter } from "@/components/marks";
import { Badge, Card, Empty, InfoTip, StaleNote, Th, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int } from "@/lib/format";
import { packUrl } from "@/lib/links";

type Coverage = Json<"/audit/night/class-coverage.json">;

function ClassTable({ rows, days }: { rows: Coverage["classes"]; days: number }) {
  if (!rows.length) return <Empty>No class-guard packs emitted yet.</Empty>;
  return (
    <div className="table-wrap"><table>
      <thead>
        <tr>
          <Th term="finding_class">Class</Th>
          <Th term="guard">Guard</Th>
          <Th term="class_coverage">Repos covered</Th>
          <Th num term="open_baseline">Open baseline</Th>
          <Th num info="Findings in this class first detected within the window, whatever became of them.">New ({days}d)</Th>
          <Th info="Affected repos with neither a proven guard nor an exemption yet.">Remaining repos</Th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.pack_id}>
            <td>
              <AppLink href={packUrl(r.pack_id)}>{r.class_id}</AppLink>
              {r.done && <> <Badge>done</Badge></>}
            </td>
            <td>
              {r.guard_type || "—"}
              {r.reference_helper && <div className="ids">{r.reference_helper}</div>}
            </td>
            <td>
              <span className="covered"><Meter value={r.repos_covered} of={r.repos_affected} tone={r.done ? "ok" : undefined} label={`${int(r.repos_covered)} of ${int(r.repos_affected)} repos covered`} />
                <span className={r.done ? "status ok" : undefined}>{int(r.repos_covered)} / {int(r.repos_affected)}</span></span>
            </td>
            <td className="num">{int(r.open_baseline)}</td>
            <td className="num">{r.new_last_week ? <span className="status warn">+{int(r.new_last_week)}</span> : "0"}</td>
            <td className="why">
              {r.remaining.length ? (
                <>
                  {r.remaining.slice(0, 6).join(", ")}
                  {r.remaining.length > 6 && <span className="muted"> +{int(r.remaining.length - 6)} more</span>}
                </>
              ) : <span className="muted">none</span>}
            </td>
          </tr>
        ))}
      </tbody>
    </table></div>
  );
}

function HelpersTable({ rows }: { rows: Coverage["shared_helpers"] }) {
  if (!rows.length) return null;
  return (
    <>
      <h3 className="helpers">Shared helpers<InfoTip term="shared_helper" /></h3>
      <div className="table-wrap"><table>
        <thead>
          <tr>
            <Th>Rule</Th>
            <Th info="The first release of the shared library that ships all of this rule's helpers.">First release</Th>
            <Th info="Repos the rule reaches and finds no copy in, of all the repos checked.">Repos done</Th>
            <Th num term="copies_left">Copies left</Th>
            <Th num term="helper_exempt">Exempt</Th>
            <Th num term="not_reached">Not reached</Th>
          </tr>
        </thead>
        <tbody>
          {rows.map((h) => (
            <tr key={h.rule}>
              <td className="mono">{h.rule}</td>
              <td>{h.since || "—"}</td>
              <td><span className="covered"><Meter value={h.done} of={h.repos} tone={h.repos > 0 && h.done >= h.repos ? "ok" : undefined} label={`${int(h.done)} of ${int(h.repos)} repos done`} />{int(h.done)} / {int(h.repos)}</span></td>
              <td className="num">{h.copies ? <span className="status warn">{int(h.copies)}</span> : "0"}</td>
              <td className="num">{int(h.exempt)}</td>
              <td className="num" title={h.not_reached.length ? h.not_reached.join(", ") : undefined}>{int(h.not_reached.length)}</td>
            </tr>
          ))}
        </tbody>
      </table></div>
    </>
  );
}

/** Its own request: this failing leaves the night on the page. */
export function ClassCoverage() {
  const { data, error } = useApi("/audit/night/class-coverage.json", undefined, { poll: 300_000 });
  return (
    <Card
      title="Class guards and shared helpers"
      term="class_coverage"
      hint="Per finding class: how far its guard reaches, what is still open, and what was newly found."
    >
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <ClassTable rows={data.classes} days={data.days} />
          <HelpersTable rows={data.shared_helpers} />
        </>
      )}
    </Card>
  );
}
