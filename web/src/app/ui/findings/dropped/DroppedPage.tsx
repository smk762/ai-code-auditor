"use client";
import "../findings.css";
import { Chart } from "@/components/Chart";
import { Card, Empty, InfoTip, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, int, pct } from "@/lib/format";
import { runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { css, neutral, series, type Token } from "@/lib/palette";
import type { Column } from "@/lib/table";

type Dropped = Json<"/audit/dropped-findings.json">;
type Drop = Dropped["drops"][number];
type Example = Drop["examples"][number];
const FILTERS = { repo: "", stage: "", reason: "" };
/** A share of what a step took in. A few of very many is never printed as zero. */
export const share = (n: number, of: number) => (n > 0 && n / of < 0.001 ? "<0.1%" : pct(n / of, n && n / of < 0.01 ? 1 : 0));

const STAGE: Record<string, string> = {
  response: "reading the model's reply", parse: "reading each item of the reply", suite: "checking suite-rule hits", dedupe: "removing repeats",
};
/** What a step counts, and what it drops (auditor/dropped_findings.py). */
const STAGE_INFO: Record<string, string> = {
  response: "Counts model replies. One that isn't a list of findings is dropped whole: what it held is unknown, the file is listed as not reviewed and heuristics stand in.",
  parse: "Counts the items of the replies that could be read. An item that isn't an object is dropped.",
  suite: "Counts hits of the suite's own rules. Dropped: a hit without a rule name or path, a convention rule (it enforces a shape, it isn't a finding), and a rule the catalogue doesn't describe.",
  dedupe: "Counts findings from every source. One repeating another's file, type, line and title is dropped.",
};
const REASON: Record<string, string> = {
  unparseable: "reply couldn't be read", not_an_object: "item wasn't an object", malformed_hit: "hit without a rule or path",
  convention_rule: "convention rule, not a finding", unknown_rule: "rule the catalogue doesn't describe", duplicate: "repeats another finding",
};
const KEPT: Token = series(0), DROPPED: Token = series(1);

const exampleText = (x: Example) => [x.file && `${x.file}${x.line ? `:${x.line}` : ""}`, x.rule, x.title, x.unit, x.item, x.reply,
  x.duplicate_of && `repeats ${x.duplicate_of}`].filter(Boolean).join(" · ");
const counts = (rows: Dropped["drops"], key: "repo" | "stage" | "reason") =>
  rows.reduce<Record<string, number>>((a, r) => ({ ...a, [r[key]]: (a[r[key]] ?? 0) + r.count }), {});

type Step = { stage: string; in: number; kept: number; dropped: number };
const STEP: Column<Step>[] = [
  { key: "stage", label: "Step", term: "drop_stage", render: (s) => <>{s.stage}{STAGE[s.stage] && <span className="muted"> · {STAGE[s.stage]}</span>}</> },
  { key: "in", label: "In", num: true, info: "What reached the step. Each step counts its own thing (replies, items, rule hits, findings), so one step's kept is not the next one's in." },
  { key: "kept", label: "Kept", num: true },
  { key: "dropped", label: "Dropped", num: true },
];

/** The scan's steps in order, each as its own bar of kept against dropped: the steps count different things, so
 *  each bar is a share of what that step saw, not a funnel narrowing one number. */
function Steps({ stages }: { stages: Dropped["stages"] }) {
  const steps: Step[] = Object.entries(stages).map(([stage, c]) => ({ stage, ...c }));
  if (!steps.length) return <Empty>No step recorded what it kept.</Empty>;
  return (
    <>
      <ol className="steps">
        {steps.map((s, i) => (
          <li key={s.stage}>
            <div className="top">
              <span className="name"><span className="n">{i + 1}</span>{STAGE[s.stage] ?? s.stage}
                {STAGE_INFO[s.stage] && <InfoTip label={`About the ${s.stage} step`}>{STAGE_INFO[s.stage]}</InfoTip>}</span>
              <span className="amount"><b>{int(s.dropped)}</b> dropped of {int(s.in)}{s.in > 0 && <span className="muted"> · {share(s.dropped, s.in)}</span>}</span>
            </div>
            <div className="track" role="img" aria-label={`${s.stage}: ${int(s.kept)} kept, ${int(s.dropped)} dropped of ${int(s.in)}`}>
              {!!s.kept && <div className="fill" title={`kept: ${int(s.kept)}`} style={{ flexGrow: s.kept, background: css(KEPT) }} />}
              {!!s.dropped && <div className="fill" title={`dropped: ${int(s.dropped)}`} style={{ flexGrow: s.dropped, background: css(DROPPED) }} />}
            </div>
          </li>
        ))}
      </ol>
      <div className="legend"><span><i style={{ background: css(KEPT) }} />kept</span><span><i style={{ background: css(DROPPED) }} />dropped</span></div>
      <div className="chart-foot">
        <div>Each bar is all that step saw. The steps count different things, so the bars are shares, not one number narrowing.</div>
        <ViewData id="steps" title="What each step kept" columns={STEP} rows={steps} keyOf={(s) => s.stage} note="The newest scan, its steps in order" />
      </div>
    </>
  );
}

const DROP: Column<Drop>[] = [
  { key: "repo", label: "Repo" },
  { key: "stage", label: "Step", term: "drop_stage" },
  { key: "reason", label: "Reason", value: (r) => REASON[r.reason] ?? r.reason },
  { key: "count", label: "Count", num: true },
  { key: "examples", label: "Examples", wide: true, info: "A few of the candidates dropped, as the scan recorded them: the file, and the rule, title or text that was dropped.",
    value: (r) => r.examples.map(exampleText).join(" | "),
    render: (r) => (!r.examples.length ? "—" : (
      <details><summary>{int(r.examples.length)} shown</summary><ul>{r.examples.map((x, i) => <li key={i} className="mono">{exampleText(x)}</li>)}</ul></details>
    )) },
];

export function DroppedPage() {
  const { data, error } = useApi("/audit/dropped-findings.json");
  const { state: f, set } = useUrlState(FILTERS);
  const head = (sub?: React.ReactNode) => <PageHead title="Dropped by the scan" sub={sub} />;
  if (!data) return <>{head()}{error.startsWith("404") ? <Empty>No scan has recorded its drops yet.</Empty> : <Waiting error={error} />}</>;
  const rows = data.drops.filter((r) => (!f.repo || r.repo === f.repo) && (!f.stage || r.stage === f.stage) && (!f.reason || r.reason === f.reason))
    .sort((a, b) => b.count - a.count);
  // A bar per reason, the most dropped first, split by repo. Each repo keeps its colour whatever the filters leave:
  // its place in the whole answer's list, and past eight the rest are one grey part.
  const repos = Object.entries(counts(data.drops, "repo")).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([r]) => r);
  const named = repos.length > 8 ? repos.slice(0, 7) : repos;
  const reasons = Object.entries(counts(rows, "reason")).sort((a, b) => b[1] - a[1]).map(([r]) => r);
  const of = (reason: string, inRepo: (repo: string) => boolean) => rows.reduce((a, r) => a + (r.reason === reason && inRepo(r.repo) ? r.count : 0), 0);
  const parts = [
    ...named.map((repo, i) => ({ label: repo, colour: series(i), values: reasons.map((x) => of(x, (r) => r === repo)) })),
    ...(repos.length > named.length ? [{ label: `other repos (${repos.length - named.length})`, colour: neutral(), values: reasons.map((x) => of(x, (r) => !named.includes(r))) }] : []),
  ].filter((p) => p.values.some(Boolean));
  const total = rows.reduce((a, r) => a + r.count, 0);
  return (
    <div className="findings">
      {head(<>Newest scan: <a className="mono" href={runUrl(data.run_id)}>{data.run_id}</a> · {ago(data.at)}</>)}
      <StaleNote error={error} />
      <Card title="What each step kept" term="dropped" hint="Candidates the newest scan didn't keep. They are not findings and count nowhere else.">
        <Steps stages={data.stages} />
      </Card>
      <Card title="What was dropped, by reason" hint="The most dropped first, each bar split by repo. The examples are behind “View data”.">
        <div className="toolbar" role="group" aria-label="Filters">
          <Pick label="Repo" value={f.repo} onChange={(repo) => set({ repo })} options={counts(data.drops, "repo")} />
          <Pick label="Step" value={f.stage} onChange={(stage) => set({ stage })} options={counts(data.drops, "stage")} />
          <Pick label="Reason" value={f.reason} onChange={(reason) => set({ reason })} options={counts(data.drops, "reason")} names={REASON} />
        </div>
        {!rows.length ? <Empty>{data.drops.length ? "Nothing dropped matches these filters." : "Nothing dropped."}</Empty> : (
          <>
            <Chart spec={stackedBars({ horizontal: true, labels: reasons.map((x) => REASON[x] ?? x), series: parts, format: int })}
              label={`Dropped candidates by reason: ${reasons.map((x) => `${REASON[x] ?? x} ${int(of(x, () => true))}`).join(", ")}. The same numbers are in the table behind “View data”.`} />
            <div className="chart-foot">
              <div><b>{int(total)}</b> dropped{rows.length < data.drops.length && " match these filters"}</div>
              <ViewData id="drops" title="What was dropped" columns={DROP} rows={rows} keyOf={(r) => `${r.repo}:${r.stage}:${r.reason}`} note="Per repo, step and reason, the most dropped first" />
            </div>
          </>
        )}
      </Card>
    </div>
  );
}
