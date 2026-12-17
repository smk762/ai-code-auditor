"use client";
import { AppLink } from "@/components/AppLink";
import { Badge, Card, Empty, StaleNote, Waiting } from "@/components/ui";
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
          <th>Class</th>
          <th>Guard</th>
          <th className="num">Repos covered</th>
          <th className="num">Open baseline</th>
          <th className="num">New ({days}d)</th>
          <th>Remaining repos</th>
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
            <td className="num">
              <span className={r.done ? "status ok" : undefined}>{int(r.repos_covered)} / {int(r.repos_affected)}</span>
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
      <h3 style={{ marginTop: "1rem", marginBottom: "0.4rem" }}>Shared helpers (argus-cortex)</h3>
      <div className="table-wrap"><table>
        <thead>
          <tr>
            <th>Rule</th>
            <th>Cortex since</th>
            <th className="num">Repos done</th>
            <th className="num">Copies left</th>
            <th className="num">Exempt</th>
            <th className="num">Not reached</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((h) => (
            <tr key={h.rule}>
              <td className="mono">{h.rule}</td>
              <td>{h.since || "—"}</td>
              <td className="num">{int(h.done)} / {int(h.repos)}</td>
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
      hint="Per finding class: repos with a proven guard or exemption, current open baseline, and findings detected in the last 7 days (#771)."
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
