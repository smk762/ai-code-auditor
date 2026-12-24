"use client";
import { DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { StackBar } from "@/components/StackBar";
import { Card, Empty, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { int, words } from "@/lib/format";
import { patched, useUrlState } from "@/lib/location";
import { css, neutral, sequential, status, type Token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { day, reading, signed, usd, waitingFor } from "../fmt";
import { Code, On, Verdict } from "../parts";
import { useSection } from "../sections";

type Changes = Json<"/audit/trust/harness-changes.json">;
type Change = Changes["changes"][number];
const LIMIT = 25;
const START = { state: "", offset: "0" };

const State = ({ of: c }: { of: Change }) => <Verdict state={c.state} label={words(c.state)} />;
const Read = ({ of: r }: { of: { value?: number | null; n?: number | null } | null | undefined }) =>
  <>{reading(r)}{r?.value != null && r.n != null && <span className="muted"> n={int(r.n)}</span>}</>;

function spentOn(s: Change["spend"]): string {
  return [s.lanes.join(", "), s.note_prefix && `note ${s.note_prefix}…`, s.manual_usd != null && `${usd(s.manual_usd)} outside the ledger`,
    s.status === "accruing" && "accruing", s.status === "ledger_unreadable" && "ledger unreadable"].filter(Boolean).join(" · ");
}
const Observed = ({ of: c }: { of: Change }) =>
  <>{signed(c.observed_effect)}{c.observed_effect != null && c.state === "insufficient" && <span className="muted"> (insufficient, not a gain)</span>}</>;

// the server's verdict picks the colour; the word is always beside it
const TONE: Record<string, Token> = { as_expected: status("ok"), contrary: status("critical") };
const VERDICTS = [
  { key: "as_expected", label: "as expected", color: status("ok") }, { key: "no_change", label: "no change", color: neutral() },
  { key: "contrary", label: "contrary", color: status("critical") }, { key: "insufficient", label: "insufficient", color: status("warn") },
  { key: "waiting", label: "waiting", color: sequential(0.2) ?? neutral() },
];

/** The metric before the change and after it, on one scale that holds zero: a ring where it was, a dot where it is
 *  now in the colour of the server's verdict, and which way is better. A change not yet observed has the ring alone.
 *  The scale starts at zero unless a reading is below it (a metric that is a difference can be), and then under that. */
function Dumbbell({ of: c }: { of: Change }) {
  const before = c.latest?.before ?? c.before, after = c.latest?.after;
  const b = before?.value, a = after?.value;
  if (b == null) return <span className="muted">—</span>;
  const low = Math.min(0, b, a ?? 0), far = Math.max(0, b, a ?? 0);
  const top = far <= 1 ? Math.min(1, far * 1.25 || (low < 0 ? 0 : 1)) : far * 1.25;
  const bottom = low * 1.25;
  const at = (x: number) => (Math.max(0, Math.min(1, (x - bottom) / (top - bottom)))) * 100;
  const tone = TONE[c.state];
  const good = c.better === "down" ? "lower is better" : "higher is better";
  return (
    <div className="dumbbell-wrap">
      <div className={`dumbbell ${c.better === "down" ? "down" : "up"}`} role="img" title={good}
        aria-label={`Before ${reading(before)}${a == null ? ", not observed yet" : `, after ${reading(after)}`}; ${good}; ${words(c.state)}`}>
        {a != null && <i className="link" style={{ left: `${Math.min(at(a), at(b))}%`, width: `${Math.abs(at(a) - at(b))}%` }} />}
        <i className="before" style={{ left: `${at(b)}%` }} />
        {a != null && <i className="after" style={{ left: `${at(a)}%`, background: css(tone ?? neutral()) }} />}
      </div>
      <div className="reading nowrap" title={good}>
        <Read of={before} /> → {a == null ? <span className="muted">not observed yet</span> : <b><Read of={after} /></b>}
      </div>
      {c.observed_effect != null && <div className="muted">observed <Observed of={c} /></div>}
    </div>
  );
}

const COLUMNS: Column<Change>[] = [
  { key: "id", label: "Id" },
  { key: "change", label: "Change", term: "harness_change", wide: true },
  { key: "component", label: "Component" },
  { key: "at", label: "Date", render: (c) => day(c.at) },
  { key: "state", label: "Verdict", term: "change_verdict", render: (c) => words(c.state) },
  { key: "metric", label: "Metric", term: "judging_metric" },
  { key: "better", label: "Better is", render: (c) => (c.better === "down" ? "lower" : "higher") },
  { key: "before", label: "Before", num: true, value: (c) => (c.latest?.before ?? c.before)?.value ?? null, render: (c) => reading(c.latest?.before ?? c.before) },
  { key: "before_n", label: "Before n", num: true, value: (c) => (c.latest?.before ?? c.before)?.n ?? null },
  { key: "after", label: "After", num: true, value: (c) => c.latest?.after?.value ?? null, render: (c) => reading(c.latest?.after) },
  { key: "after_n", label: "After n", num: true, value: (c) => c.latest?.after?.n ?? null },
  { key: "expected_effect", label: "Expected", num: true, term: "expected_effect", render: (c) => (c.expected_effect == null ? c.expect : signed(c.expected_effect)) },
  { key: "observed_effect", label: "Observed", num: true, term: "observed_effect", render: (c) => <Observed of={c} /> },
  { key: "margin", label: "Chance margin", num: true, term: "chance_margin", value: (c) => c.latest?.margin ?? null },
  { key: "spend", label: "Spend", num: true, info: "Read from the spend ledger, plus anything paid outside it. Empty means unknown, never $0.", value: (c) => c.spend.usd, render: (c) => usd(c.spend.usd, "unknown") },
  { key: "usd_per_unit", label: "$ / unit", num: true, term: "usd_per_unit", render: (c) => usd(c.usd_per_unit) },
];

/** The list on screen: fewer columns than the download's, with the picture in place of its figures. */
const listColumns = (panel: ListPanel): Column<Change>[] => [
  { key: "change", label: "Change", value: (c) => `${c.change}\n${c.id} · ${c.component}`, sort: (c) => c.change,
    render: (c) => <><div className="change"><RowLink panel={panel} id={c.id}>{c.change}</RowLink></div><div className="muted mono">{c.id} · {c.component}</div></> },
  { key: "at", label: "Date", className: "nowrap", render: (c) => day(c.at) },
  { key: "state", label: "Verdict", term: "change_verdict", render: (c) => <><State of={c} />{c.state === "waiting" && <div className="muted">{waitingFor(c)}</div>}</> },
  { key: "metric", label: "Metric", term: "judging_metric", render: (c) => <span className="mono metric">{c.metric}</span> },
  { key: "observed_effect", label: "Before → after", render: (c) => <Dumbbell of={c} />,
    info: "The metric when the change was recorded (the ring) and at its last observation (the dot, in the colour of the verdict), on a scale that holds zero. The arrowhead at one end of the line points the way that is better. Observed is after minus before, in the metric's units." },
  { key: "spend", label: "Spend", num: true, value: (c) => c.spend.usd, render: (c) => <>{usd(c.spend.usd, "unknown")}{c.spend.accruing && <div className="muted">accruing</div>}</>,
    info: "Read from the spend ledger when the page loads, plus anything paid outside it. A change that names no spend shows unknown, never $0." },
  { key: "usd_per_unit", label: "$ / unit", num: true, term: "usd_per_unit", render: (c) => usd(c.usd_per_unit) },
];

const READINGS: Column<Change>[] = [
  { key: "what", label: "", value: () => "Metric" },
  { key: "before", label: "Before", num: true, render: (c) => <Read of={c.latest?.before ?? c.before} /> },
  { key: "after", label: "After", num: true, render: (c) => <Read of={c.latest?.after} /> },
  { key: "expected_effect", label: "Expected effect", num: true, render: (c) => signed(c.expected_effect) },
  { key: "observed_effect", label: "Observed effect", num: true, render: (c) => <Observed of={c} /> },
];

function ChangeDetail({ of: c }: { of: Change }) {
  const where = spentOn(c.spend);
  return (
    <div className="detail">
      <h2>{c.change}</h2>
      <p className="muted"><Code>{c.id}</Code> · {c.component}{c.problem && ` · ${c.problem}`} · <On iso={c.at} /></p>
      <p><State of={c} />{c.state === "waiting" && ` ${waitingFor(c)}`}</p>
      <h3>Why</h3><p>{c.rationale}</p>
      <h3>What judges it</h3>
      <p><Code>{c.metric}</Code>: expected {c.expect} ({c.better === "down" ? "lower" : "higher"} is better){c.expected_value && `, ${c.expected_value}`}</p>
      <Dumbbell of={c} />
      <DataTable label="Before and after" columns={READINGS} rows={[c]} empty="" sort={false} />
      {c.latest?.margin != null && <p className="muted">A difference of up to {String(c.latest.margin)} is chance in samples like these.</p>}
      {c.latest && <p className="muted">Last observed <On iso={c.latest.at} />, {int(c.observations)} in all.</p>}
      <h3>What it cost</h3>
      <p>{usd(c.spend.usd, "unknown")}{where && <span className="muted"> · {where}</span>}</p>
      {c.usd_per_unit != null && <p>{usd(c.usd_per_unit)} per unit of gain</p>}
      {c.spend_lines.map((l) => <p key={l.at} className="muted">{usd(l.usd)} on <On iso={l.at} />: {l.note}</p>)}
    </div>
  );
}

function Counts({ of: d }: { of: Changes }) {
  const known = new Set(VERDICTS.map((v) => v.key));
  const parts = [...VERDICTS, ...Object.keys(d.counts).filter((k) => !known.has(k)).map((k) => ({ key: k, label: words(k), color: neutral() }))];
  return (
    <div id="spendgain">
      <div className="summary-bar"><StackBar parts={parts} counts={d.counts} legend /></div>
      <div className="facts">
        <span>{usd(d.spend.usd)} spent on {int(d.spend.changes_priced)} priced changes</span>
        {!!d.spend.changes_unknown && <span>{int(d.spend.changes_unknown)} with spend unknown</span>}
      </div>
    </div>
  );
}

export function HarnessChangesPage() {
  const { state: f, set } = useUrlState(START);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/trust/harness-changes.json", { query: { state: f.state, limit: LIMIT, offset } });
  const panel = useListPanel("harness-changes", data?.changes.map((c) => c.id), (id) =>
    `/ui/trust/harness-changes?${patched("", { ...f, open: id }, START)}`); // the filter and page too: the panel reads the change from the list
  useSection(!!data);
  return (
    <div className="trust">
      <PageHead title="Harness changes" sub={<>Each change to a prompt, guard, seed, evidence rule or autonomy setting: what it did and what it cost · <a href="/audit/trust/harness-changes.json">JSON</a></>} />
      <Card title="What each change did" term="harness_change" hint={<>
        Recorded with <Code>ai-audit harness-change</Code>. Below the minimum sample on either side the verdict is <b>insufficient</b>, never a
        confirmation; a change that names no spend shows <b>unknown</b>, never $0.
      </>}>
        <div id="changes" />
        {data && <Counts of={data} />}
        <div className="toolbar" role="group" aria-label="Filters">
          <Pick label="Verdict" value={f.state} options={data?.counts ?? {}} onChange={(state) => { panel.close(); set({ state, offset: "" }); }} />
        </div>
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.changes.length ? <Empty>{f.state ? "No change has this verdict." : "No change is recorded yet."}</Empty> : (
          <DataTable tableClass="rows" label="Changes" filter={false} columns={listColumns(panel)} rows={data.changes} keyOf={(c) => c.id} row={(c) => rowProps(panel, c.id)} order={panel.order} />
        )}
        {data && !!data.changes.length && (
          <div className="chart-foot">
            <div>Expected and observed effects, samples and the chance margin are in the table.</div>
            <ViewData id="changes" title="Harness changes" columns={COLUMNS} rows={data.changes} keyOf={(c) => c.id}
              note={`Only the ${int(data.changes.length)} of ${int(data.total)} changes loaded on this page${f.state ? `, verdict ${words(f.state)}` : ""}`} />
          </div>
        )}
        {data && <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </Card>
      <SidePanel panel={panel} label="Harness change" full={null}>{(id) => {
        const c = data?.changes.find((x) => x.id === id);
        return c ? <ChangeDetail of={c} /> : data ? <p className="muted">This change isn&apos;t in the list as filtered.</p> : <Waiting error={error} />;
      }}</SidePanel>
    </div>
  );
}
