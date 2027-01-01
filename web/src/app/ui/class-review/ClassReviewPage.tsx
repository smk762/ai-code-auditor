"use client";
import "../labelling/labelling.css";
import type { ReactNode } from "react";
import { ChartCard } from "@/components/ChartCard";
import { StackBar } from "@/components/StackBar";
import { Badge, Empty, FoldCard, Grid, InfoTip, Kpi, PageHead, StaleNote, type TipProps, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { rankedBars, stackedBars } from "@/lib/charts";
import { ago, int, pct, plural } from "@/lib/format";
import { neutral, series } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { packUrl } from "@/lib/links";
import { noRound } from "../labelling/LabelPage";

type Review = Json<"/audit/class-review.json">;
type Pack = Review["suggestions"][number]["pack"];

// What the three class models said about a new-class group (class_review.VERDICT_TEXT).
const VERDICT: Record<string, string> = {
  no_agreed_class: "no agreed class: a gap in the taxonomy",
  existing_class_without_guard: "the models agree on a class that has no guard, so it is never written",
  outside_taxonomy: "the models agree on a label outside the taxonomy",
  agreed_guarded_class: "the models agree on a guarded class (not written yet, or a stale index)",
};

const PackLine = ({ p, distance = p.distance }: { p: Pack; distance?: number | null }) => (
  <>
    {p.finding_class ? <Badge>{p.finding_class}</Badge> : <span className="muted">unclassed</span>}{" "}
    <a href={packUrl(p.pack_id)}>{p.title || p.pack_id}</a> <span className="muted mono">{p.repo}</span>
    {distance != null && <span className="muted mono" title="cosine distance: nought is the same text, larger is less alike"> {distance.toFixed(3)}</span>}
  </>
);
const Packs = ({ packs }: { packs: Pack[] }) => <ul>{packs.map((p) => <li key={p.pack_id}><PackLine p={p} /></li>)}</ul>;

function Section({ panel, title, hint, n, none, term, children }: TipProps & { panel: string; title: string; hint: string; n: number; none: string; children: ReactNode }) {
  return (
    <FoldCard panel={panel} title={`${title} (${int(n)})`} hint={hint} term={term}>
      {n ? children : <p className="muted">No {none} at this threshold.</p>}
    </FoldCard>
  );
}

/** Who said what, as one bar: a class keeps its place in the order given, and the words under the bar say which is
 *  which. What isn't a class ("(no agreement)") is grey. */
function Said({ counts }: { counts: Record<string, number> }) {
  const names = Object.keys(counts).sort((a, b) => (counts[b] ?? 0) - (counts[a] ?? 0) || a.localeCompare(b));
  let k = 0;
  const parts = names.map((name) => ({ key: name, label: name, color: name.startsWith("(") ? neutral() : series(k++) }));
  return <div className="said-bar"><StackBar parts={parts} counts={counts} legend /></div>;
}

/** An axis tick for a count: whole numbers only. */
const whole = (n: number) => (Number.isInteger(n) ? int(n) : "");

type Boundary = Review["boundary"][number];
const BOUNDARY: Column<Boundary>[] = [
  { key: "a", label: "Class", term: "finding_class", value: (b) => b.classes[0] },
  { key: "b", label: "Other class", value: (b) => b.classes[1] },
  { key: "pairs", label: "Close pairs", num: true, term: "close_pair" },
];
type Split = Review["split"][number];
// The report puts every pack of the class in exactly one group, so a pack close to no other is a "group" of one.
// A group here is two packs or more, largest first; how many make a tight group is the server's to say.
const together = (s: Split) => s.groups.filter((g) => g.size > 1).sort((a, b) => b.size - a.size);
const sizes = (groups: Split["groups"]) => groups.reduce((a, g) => a + g.size, 0);
const alone = (s: Split) => Math.max(0, s.packs - sizes(together(s)));
const SPLIT: Column<Split>[] = [
  { key: "finding_class", label: "Class", term: "finding_class" },
  { key: "packs", label: "Packs", num: true },
  { key: "groups", label: "Groups", num: true, info: "Sets of two or more packs of the class that are close to each other and to no pack of another set.", value: (s) => together(s).length },
  { key: "sizes", label: "Group sizes", value: (s) => together(s).map((g) => g.size).join(" + ") },
  { key: "rest", label: "On their own", num: true, info: "Packs of the class close to no other pack of it.", value: alone },
];
const DRAWN = 6; // groups with a colour of their own; the ones after them are one part of the bar

function Charts({ r }: { r: Review }) {
  const most = Math.max(0, ...r.split.map((s) => together(s).length));
  const groups = Array.from({ length: Math.min(most, DRAWN) }, (_, i) => i);
  const later = (s: Split) => sizes(together(s).slice(DRAWN));
  return (
    <>
      <ChartCard span={6} title="Classes that overlap" term="class_boundary" empty="No close pair crosses two classes at this threshold."
        hint="Pairs of classes with the most close pairs between them: too fine a cut, or rules that overlap."
        label="Close pairs of packs whose classes differ, per pair of classes, the most first"
        chart={rankedBars({ rows: r.boundary.map((b) => ({ label: b.classes.join(" / "), value: b.pairs })), top: 12, format: int, tick: whole })}
        data={{ id: "boundary", columns: BOUNDARY, rows: r.boundary, keyOf: (b) => b.classes.join("/"), note: `Cosine distance at most ${r.threshold}` }} />
      <ChartCard span={6} title="Classes that fall apart" term="class_split" empty="No class falls into separate groups at this threshold."
        hint="Each bar is one class, cut into its groups of close packs, the largest first: too coarse a class."
        label="Each class that falls into separate groups, as one bar cut by group size, with the packs close to no other at its end"
        chart={stackedBars({
          horizontal: true, labels: r.split.map((s) => s.finding_class), format: int, tick: whole,
          series: [
            ...groups.map((i) => ({ label: `Group ${i + 1}`, colour: series(i), values: r.split.map((s) => together(s)[i]?.size ?? 0) })),
            ...(r.split.some((s) => later(s) > 0) ? [{ label: "Smaller groups", colour: series(DRAWN), values: r.split.map(later) }] : []),
            ...(r.split.some((s) => alone(s) > 0) ? [{ label: "On their own", colour: neutral(), values: r.split.map(alone) }] : []),
          ],
        })}
        data={{ id: "split", columns: SPLIT, rows: r.split, keyOf: (s) => s.finding_class, note: `Cosine distance at most ${r.threshold}` }} />
    </>
  );
}

export function ClassReviewPage() {
  const { data: r, error } = useApi("/audit/class-review.json");
  const a = r?.agreement;
  return (
    <div className="class-review">
      <PageHead title="Class review" sub={r && <>
        What the neighbourhoods<InfoTip term="neighbourhood" /> of active packs say about the finding classes{r.repo && ` in ${r.repo}`} · built {ago(r.generated_at)}
      </>} />
      {!r ? (noRound(error) ? <Empty>No report yet. Run <code>ai-audit embeddings class-review</code>.</Empty> : <Waiting error={error} />) : <>
        <StaleNote error={error} />
        <Grid label="The report in numbers">
          <Kpi label="Active packs" value={int(r.packs)} info="Packs not yet closed. A class is written onto a pack only when every class model agrees on it; the rest stay unclassed on purpose."
            note={`${int(r.classed)} classed (${pct(r.packs ? r.classed / r.packs : null)}) · ${int(r.unclassed)} unclassed`} />
          <Kpi label="Close pairs" value={int(r.pairs)} term="close_pair"
            note={<>at distance<InfoTip term="cosine_distance" /> ≤ {r.threshold}</>} />
          <Kpi label="Vote precision" value={a?.predicted && a.precision != null ? pct(a.precision) : "—"} term="vote_precision"
            note={a?.predicted ? `${int(a.right)} right of ${plural(a.predicted, "prediction")}` : "no prediction at this threshold: suggestions can't be checked"} />
          <Kpi label="Vote coverage" value={a?.coverage != null ? pct(a.coverage) : "—"} term="vote_coverage"
            note={a ? `${int(a.predicted)} of ${plural(a.classed_packs, "classed pack")}` : undefined} />
          <Charts r={r} />
        </Grid>
        <p className="hint note">Evidence only: nothing here writes a class.<InfoTip label="About this report">
          Active packs are grouped by meaning, from embeddings made without the class, and compared with their finding classes. A change to <code>config/finding_classes.yaml</code> that follows is recorded with <code>ai-audit harness-change add</code>. Rebuild the report with <code>ai-audit embeddings class-review</code>.
        </InfoTip></p>
        <Section panel="suggestions" title="Suggestions" n={r.suggestions.length} none="suggestions" term="class_suggestion"
          hint="An unclassed pack whose close classed neighbours agree on one class.">
          {r.suggestions.map((s) => (
            <div className="item" key={s.pack.pack_id}>
              <p><b>{s.suggested}</b> for <a href={packUrl(s.pack.pack_id)}>{s.pack.title || s.pack.pack_id}</a> <span className="muted mono">{s.pack.repo}</span></p>
              <p className="muted">Its neighbours&apos; votes:</p>
              <Said counts={s.votes} />
              <Packs packs={s.neighbours} />
            </div>
          ))}
        </Section>
        <Section panel="new_class" title="New class candidates" n={r.new_class.length} none="new-class candidates" term="new_class_candidate"
          hint="Unclassed packs close to each other and to no classed pack: a mistake with no name.">
          {r.new_class.map((g) => (
            <div className="item" key={g.packs[0]?.pack_id}>
              <p>{int(g.size)} unclassed packs: <b>{VERDICT[g.verdict] ?? g.verdict}</b>{g.models_agreed && <> (<span className="mono">{g.models_agreed}</span>)</>}</p>
              {Object.keys(g.models_said).length > 0 && <><p className="muted">What the class models said of them:</p><Said counts={g.models_said} /></>}
              <Packs packs={g.packs} />
            </div>
          ))}
        </Section>
        <Section panel="split" title="Split candidates" n={r.split.length} none="split candidates" term="class_split"
          hint="One class falling into separate tight groups.">
          {r.split.map((s) => (
            <div className="item" key={s.finding_class}>
              <p><b>{s.finding_class}</b> ({int(s.packs)} packs) falls into groups of {together(s).map((g) => int(g.size)).join(", ")}{alone(s) > 0 && `, with ${int(alone(s))} on their own`}</p>
              {together(s).map((g) => <Packs key={g.packs[0]?.pack_id} packs={g.packs} />)}
            </div>
          ))}
        </Section>
        <Section panel="boundary" title="Boundary candidates" n={r.boundary.length} none="boundary candidates" term="class_boundary"
          hint="Close packs with different classes.">
          {r.boundary.map((b) => (
            <div className="item" key={b.classes.join("/")}>
              <p><b>{b.classes[0]}</b> / <b>{b.classes[1]}</b>: {int(b.pairs)} close pairs</p>
              <ul>{b.examples.map((e) => (
                <li key={`${e.a.pack_id}/${e.b.pack_id}`}><PackLine p={e.a} distance={null} /><br /><PackLine p={e.b} distance={e.distance} /></li>
              ))}</ul>
            </div>
          ))}
        </Section>
      </>}
    </div>
  );
}
