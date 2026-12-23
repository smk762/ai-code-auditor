"use client";
import { AppLink } from "@/components/AppLink";
import { Meter } from "@/components/marks";
import { type Column, DataTable } from "@/components/DataTable";
import { Badge, Card, Empty, InfoTip, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int } from "@/lib/format";
import { packUrl } from "@/lib/links";

type Coverage = Json<"/audit/night/class-coverage.json">;

type ClassRow = Coverage["classes"][number];
type Helper = Coverage["shared_helpers"][number];

/** Coverage sorts by the share of repos covered, not the count. */
const classColumns = (days: number): Column<ClassRow>[] => [
  { key: "class_id", label: "Class", term: "finding_class", render: (r) => (
    <>
      <AppLink href={packUrl(r.pack_id)}>{r.class_id}</AppLink>
      {r.done && <> <Badge>done</Badge></>}
    </>
  ) },
  { key: "guard_type", label: "Guard", term: "guard", value: (r) => [r.guard_type, r.reference_helper].filter(Boolean).join(" "), render: (r) => (
    <>
      {r.guard_type || "—"}
      {r.reference_helper && <div className="ids">{r.reference_helper}</div>}
    </>
  ) },
  { key: "repos_covered", label: "Repos covered", term: "class_coverage", sort: (r) => (r.repos_affected ? r.repos_covered / r.repos_affected : null), render: (r) => (
    <span className="covered"><Meter value={r.repos_covered} of={r.repos_affected} tone={r.done ? "ok" : undefined} label={`${int(r.repos_covered)} of ${int(r.repos_affected)} repos covered`} />
      <span className={r.done ? "status ok" : undefined}>{int(r.repos_covered)} / {int(r.repos_affected)}</span></span>
  ) },
  { key: "open_baseline", label: "Open baseline", num: true, term: "open_baseline", render: (r) => int(r.open_baseline) },
  { key: "new_last_week", label: `New (${days}d)`, num: true, info: "Findings in this class first detected within the window, whatever became of them.",
    render: (r) => (r.new_last_week ? <span className="status warn">+{int(r.new_last_week)}</span> : "0") },
  { key: "remaining", label: "Remaining repos", className: "why", info: "Affected repos with neither a proven guard nor an exemption yet.", value: (r) => r.remaining.join(", "), render: (r) => (
    r.remaining.length ? (
      <>
        {r.remaining.slice(0, 6).join(", ")}
        {r.remaining.length > 6 && <span className="muted"> +{int(r.remaining.length - 6)} more</span>}
      </>
    ) : <span className="muted">none</span>
  ) },
];

const HELPER: Column<Helper>[] = [
  { key: "rule", label: "Rule", className: "mono" },
  { key: "since", label: "First release", info: "The first release of the shared library that ships all of this rule's helpers." },
  { key: "done", label: "Repos done", info: "Repos the rule reaches and finds no copy in, of all the repos checked.", sort: (h) => (h.repos ? h.done / h.repos : null), render: (h) => (
    <span className="covered"><Meter value={h.done} of={h.repos} tone={h.repos > 0 && h.done >= h.repos ? "ok" : undefined} label={`${int(h.done)} of ${int(h.repos)} repos done`} />{int(h.done)} / {int(h.repos)}</span>
  ) },
  { key: "copies", label: "Copies left", num: true, term: "copies_left", render: (h) => (h.copies ? <span className="status warn">{int(h.copies)}</span> : "0") },
  { key: "exempt", label: "Exempt", num: true, term: "helper_exempt", render: (h) => int(h.exempt) },
  { key: "not_reached", label: "Not reached", num: true, term: "not_reached", value: (h) => h.not_reached.length,
    render: (h) => <span title={h.not_reached.length ? h.not_reached.join(", ") : undefined}>{int(h.not_reached.length)}</span> },
];

function ClassTable({ rows, days }: { rows: Coverage["classes"]; days: number }) {
  if (!rows.length) return <Empty>No class-guard packs emitted yet.</Empty>;
  return <DataTable label="Class guards" columns={classColumns(days)} rows={rows} keyOf={(r) => r.pack_id} />;
}

function HelpersTable({ rows }: { rows: Coverage["shared_helpers"] }) {
  if (!rows.length) return null;
  return (
    <>
      <h3 className="helpers">Shared helpers<InfoTip term="shared_helper" /></h3>
      <DataTable label="Shared helpers" columns={HELPER} rows={rows} keyOf={(h) => h.rule} />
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
