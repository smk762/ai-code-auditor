"use client";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { Bars, Meter } from "@/components/marks";
import { StackBar } from "@/components/StackBar";
import { Card, InfoTip, StaleNote } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import type { Json } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, int } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { neutral, series } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { pct } from "../fmt";
import { Code, NotYet, Tag } from "../parts";

type Report = Json<"/audit/trust/evidence.json">;

const CAUSE: Record<string, string> = {
  fix_is_the_test: "the fix is the test", patch_or_base: "patch or base", credentials: "permission or credentials",
  validator: "validator gap or fault", environment: "validator environment", not_testable: "not testable by design",
  no_test_ran: "no test could run", no_repro: "test doesn't show the bug", unknown: "unknown",
};
const FIDELITY = [
  { key: "exercises_the_bug", label: "exercises the bug", color: series(0) },
  { key: "adjacent", label: "adjacent: right code, wrong property", color: series(1) },
  { key: "unrelated", label: "unrelated to the finding", color: series(3) },
  { key: "unclear", label: "can't tell (not counted)", color: neutral() },
];
const UNVERIFIED = series(0), WAIVED = series(1);

/** How many hand labels there are against the fewest the share is stated on, as the server counts both. */
const Labelled = ({ n, min, href }: { n: number; min: number; href: string }) => (
  <span className="nowrap"><Meter value={n} of={min} label={`${int(n)} of ${int(min)} hand labels`} /> {int(n)} of {int(min)} hand labels · <a href={href}>Label them</a></span>
);

function Causes({ of: c }: { of: Report["causes"] }) {
  const shown = c.causes.filter((k) => c.by_cause[k]);
  const p = c.precision;
  const name = (k: string) => CAUSE[k] ?? k;
  if (!c.total) return <Card span={7} title="Why packs end unverified or waived" term="outcome_cause"><p className="muted" id="causes">No pack is unverified or resolved on a waiver.</p></Card>;
  const columns: Column<string>[] = [
    { key: "cause", label: "Cause", term: "outcome_cause", value: name },
    { key: "unverified", label: "Unverified", num: true, term: "unverified", value: (k) => c.by_outcome.unverified?.[k] ?? 0 },
    { key: "waived", label: "Waived", num: true, term: "waiver", value: (k) => c.by_outcome.waived?.[k] ?? 0 },
    { key: "labelled", label: "Hand labels", num: true, term: "cause_precision", value: (k) => p.by_cause?.[k]?.n ?? null },
    { key: "precision", label: "Agreement", num: true, term: "cause_precision", value: (k) => p.by_cause?.[k]?.precision ?? null, render: (k) => pct(p.by_cause?.[k]?.precision) },
    { key: "packs", label: "Packs", wide: true, info: "Up to eight of the cause's packs, by repo; the rest are counted.",
      value: (k) => (c.examples[k] ?? []).map((e) => e.pack_id).join(" "),
      render: (k) => <>{(c.examples[k] ?? []).map((e, i) => <span key={e.pack_id}>{i > 0 && ", "}<a href={packUrl(e.pack_id)} title={e.title}>{e.repo}</a></span>)}{(c.by_cause[k] ?? 0) > 8 && <span className="muted"> +{int((c.by_cause[k] ?? 0) - 8)}</span>}</> },
  ];
  const repos = Object.entries(c.by_repo);
  const byRepo: Column<[string, Record<string, number>]>[] = [
    { key: "repo", label: "Repo", value: ([r]) => r },
    ...shown.map((k): Column<[string, Record<string, number>]> => ({ key: k, label: name(k), num: true, value: ([, m]) => m[k] ?? 0 })),
  ];
  return (
    <ChartCard span={7} title="Why packs end unverified or waived" term="outcome_cause"
      hint={<span id="causes">{int(c.total)} packs that are unverified now or resolved on a waiver, one cause each. A report only: it changes no pack or gate.</span>}
      label={`Packs per cause, unverified against waived: ${shown.map((k) => `${name(k)} ${int(c.by_outcome.unverified?.[k])} and ${int(c.by_outcome.waived?.[k])}`).join("; ")}`}
      chart={stackedBars({ horizontal: true, labels: shown.map(name), format: int, series: [
        { label: "Unverified", colour: UNVERIFIED, values: shown.map((k) => c.by_outcome.unverified?.[k] ?? 0) },
        { label: "Waived", colour: WAIVED, values: shown.map((k) => c.by_outcome.waived?.[k] ?? 0) }] })}
      data={{ id: "causes", columns, rows: shown, keyOf: (k) => k, note: "One row per cause, with the packs behind it" }}>
      <div>
        {p.status === "measured" ? <>Agreement with hand labels: {pct(p.overall)} over {int(p.n)}. <a href="/ui/outcome-labels">Label more</a></>
          : <>Precision: insufficient ({int(p.n)} of {int(p.min_sample)} hand labels). <a href="/ui/outcome-labels">Label them</a></>}
        <InfoTip term="cause_precision" />
        {" · "}<ViewData id="causes-repos" label="By repo" title="Causes by repo" columns={byRepo} rows={repos} keyOf={([r]) => r} note="Packs per repo and cause" />
      </div>
    </ChartCard>
  );
}

function Fidelity({ of: f }: { of: Report["fidelity"] }) {
  const rows = Object.entries(f.labels);
  const known = new Set(FIDELITY.map((p) => p.key));
  const parts = [...FIDELITY, ...rows.filter(([k]) => !known.has(k)).map(([k]) => ({ key: k, label: k, color: neutral() }))];
  const columns: Column<[string, number]>[] = [
    { key: "label", label: "Label", value: ([k]) => parts.find((p) => p.key === k)?.label ?? k },
    { key: "packs", label: "Packs", num: true, value: ([, n]) => n },
  ];
  return (
    <Card span={5} title="Do repro tests exercise the bug?" term="repro_fidelity"
      hint={<>{int(f.repro_resolved)} packs resolved on a repro. Informational only: it changes no pack or gate.</>}>
      <div id="fidelity">
        {!rows.some(([, n]) => n) ? <p className="muted">No label yet.</p> : <StackBar parts={parts} counts={f.labels} legend />}
        <p className="facts">
          {f.status === "measured" ? <span>{pct(f.exercises_rate)} of {int(f.n)} labelled exercise the bug.</span> : <span>Share: insufficient.</span>}
          <Labelled n={f.n} min={f.min_sample} href="/ui/repro-labels" />
        </p>
      </div>
      <div className="chart-foot"><div /><ViewData id="fidelity" title="Repro fidelity labels" columns={columns} rows={rows} keyOf={([k]) => k} note="Hand labels on resolved repro packs" /></div>
    </Card>
  );
}

type Item = Report["runtime"]["items"][number];
const RUNTIME: Column<Item>[] = [
  { key: "title", label: "Pack", wide: true, render: (i) => <a href={packUrl(i.pack_id)}>{i.title || i.pack_id}</a> },
  { key: "repo", label: "Repo" },
  { key: "needs", label: "Needs", info: "The running system the waiver says the behaviour needs.", render: (i) => <Tag>{i.needs}</Tag> },
  { key: "waiver", label: "Waiver", term: "waiver", wide: true, render: (i) => <div className="long muted">{i.waiver}</div> },
  { key: "resolved_at", label: "Resolved", render: (i) => (i.resolved_at ? new Date(i.resolved_at).toLocaleDateString() : "—") },
];

function Runtime({ of: r }: { of: Report["runtime"] }) {
  const other = Object.values(r.not_runtime).reduce((a, b) => a + b, 0);
  if (!r.total) return <Card title="Runtime-unchecked resolutions" term="runtime_unchecked"><p className="muted" id="runtime">No pack was resolved on a waiver that needs a running system.</p></Card>;
  const repos = Object.entries(r.by_repo).sort((a, b) => b[1] - a[1]);
  return (
    <Card title="Runtime-unchecked resolutions" term="runtime_unchecked" hint={<>
      {int(r.total)} packs resolved on a waiver because the behaviour needs a running system; <Code>validate_patch</Code> runs without one. A report only: it changes no pack, headline or gate.
      {!!other && ` ${int(other)} other not-testable or environment waivers are harness gaps or have nothing to test, so they aren't listed.`}
      {r.total > r.items.length && ` Showing the newest ${int(r.items.length)}.`}
    </>}>
      <div className="split">
        <div>
          <h3>By repo</h3>
          <Bars rows={repos.map(([k, n]) => ({ key: k, label: k, value: n, token: series(0), amount: int(n) }))} />
        </div>
        {/* one cell of the grid: a long table brings its filter box with it, which would take a cell of its own */}
        <div><DataTable id="runtime" columns={RUNTIME} rows={r.items} keyOf={(i) => i.pack_id} empty="none" /></div>
      </div>
    </Card>
  );
}

type Repo = Report["repos"][number];
const REPOS: Column<Repo>[] = [
  { key: "repo", label: "Repo" },
  { key: "validator", label: "Validator resolutions", num: true, term: "validator_resolution" },
  { key: "lint_rate", label: "Lint-only", num: true, term: "lint_only", render: (r) => pct(r.lint_rate) },
  { key: "observed", label: "Observed", num: true, term: "observed" },
  { key: "regressed", label: "Regressed", num: true, term: "regressed", render: (r) => (r.regressed ? int(r.regressed) : "—") },
  { key: "disputed", label: "Disputed", num: true, term: "disputed", render: (r) => (r.disputed ? int(r.disputed) : "—") },
  { key: "persistence", label: "Persistence", num: true, term: "scan_persistence", render: (r) => pct(r.persistence) },
];

/** How far a resolved pack can be believed, per repo and by cause. Its own request: the gates stay if it fails. */
export function Evidence({ data: d, error }: { data: Report | undefined; error: string }) {
  return (
    <>
      <div className="span-12" id="evidence">
        <h2 className="part">Per repo and causes</h2>
        <p className="hint">How far a resolved pack can be believed{d && <> · measured {ago(d.generated_at)} · <a href="/audit/trust/evidence.json">JSON</a></>}</p>
        {!d ? <NotYet error={error} /> : <StaleNote error={error} />}
      </div>
      {d && (
        <>
          <Causes of={d.causes} />
          <Fidelity of={d.fidelity} />
          <Runtime of={d.runtime} />
          <Card title="Per repo" hint="Each repo's share of the headline numbers. The info icon on a heading says what the column counts.">
            <DataTable id="repos" columns={REPOS} rows={d.repos} keyOf={(r) => r.repo} empty="No data yet." />
          </Card>
        </>
      )}
    </>
  );
}
