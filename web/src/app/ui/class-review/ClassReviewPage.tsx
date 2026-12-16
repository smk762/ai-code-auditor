"use client";
import "../labelling/labelling.css";
import type { ReactNode } from "react";
import { Badge, Empty, FoldCard, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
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
    {distance != null && <span className="muted mono" title="cosine distance"> {distance.toFixed(3)}</span>}
  </>
);
const Packs = ({ packs }: { packs: Pack[] }) => <ul>{packs.map((p) => <li key={p.pack_id}><PackLine p={p} /></li>)}</ul>;

function Section({ panel, title, hint, n, none, children }: { panel: string; title: string; hint: string; n: number; none: string; children: ReactNode }) {
  return (
    <FoldCard panel={panel} title={`${title} (${int(n)})`} hint={hint}>
      {n ? children : <p className="muted">No {none} at this threshold.</p>}
    </FoldCard>
  );
}

export function ClassReviewPage() {
  const { data: r, error } = useApi("/audit/class-review.json");
  return (
    <div className="class-review">
      <PageHead title="What the neighbourhoods say about the classes" sub={r && <>
        {int(r.packs)} active packs ({int(r.classed)} classed, {int(r.unclassed)} unclassed), {int(r.pairs)} close pairs at distance ≤ {r.threshold}{r.repo && ` in ${r.repo}`}, built {ago(r.generated_at)}.
      </>} />
      {!r ? (noRound(error) ? <Empty>No report yet. Run <code>ai-audit embeddings class-review</code>.</Empty> : <Waiting error={error} />) : <>
        <StaleNote error={error} />
        <section className="card fold">
          <p>{r.agreement.predicted && r.agreement.precision != null
            ? <><b>How far to trust a suggestion:</b> the same vote named a classed pack&apos;s own class {int(r.agreement.right)} times of {int(r.agreement.predicted)} ({Math.round(100 * r.agreement.precision)}%), covering {Math.round(100 * (r.agreement.coverage ?? 0))}% of classed packs.</>
            : "The vote made no prediction on classed packs at this threshold: suggestions can't be checked."}</p>
          <p className="hint">Active packs, grouped by meaning (class-free embeddings, pgvector) and compared with their finding classes (#360). Evidence only: nothing here writes a class. A change to <code>config/finding_classes.yaml</code> is recorded with <code>ai-audit harness-change add</code>. Rebuild with <code>ai-audit embeddings class-review</code>.</p>
        </section>
        <Section panel="suggestions" title="Suggestions" n={r.suggestions.length} none="suggestions"
          hint="An unclassed pack whose close classed neighbours agree on one class.">
          {r.suggestions.map((s) => (
            <div className="item" key={s.pack.pack_id}>
              <p><b>{s.suggested}</b> for <a href={packUrl(s.pack.pack_id)}>{s.pack.title || s.pack.pack_id}</a> <span className="muted mono">{s.pack.repo}</span>{" "}
                <span className="muted">(votes: {Object.entries(s.votes).map(([k, v]) => `${k} ${int(v)}`).join(", ")})</span></p>
              <Packs packs={s.neighbours} />
            </div>
          ))}
        </Section>
        <Section panel="new_class" title="New class candidates" n={r.new_class.length} none="new-class candidates"
          hint="Unclassed packs close to each other and to no classed pack: a mistake with no name.">
          {r.new_class.map((g) => (
            <div className="item" key={g.packs[0]?.pack_id}>
              <p>{int(g.size)} unclassed packs: <b>{VERDICT[g.verdict] ?? g.verdict}</b>{g.models_agreed && <> (<span className="mono">{g.models_agreed}</span>)</>}</p>
              <Packs packs={g.packs} />
            </div>
          ))}
        </Section>
        <Section panel="split" title="Split candidates" n={r.split.length} none="split candidates"
          hint="One class falling into separate tight groups.">
          {r.split.map((s) => (
            <div className="item" key={s.finding_class}>
              <p><b>{s.finding_class}</b> ({int(s.packs)} packs) falls into groups of {s.groups.map((g) => int(g.size)).join(", ")}</p>
              {s.groups.map((g) => <Packs key={g.packs[0]?.pack_id} packs={g.packs} />)}
            </div>
          ))}
        </Section>
        <Section panel="boundary" title="Boundary candidates" n={r.boundary.length} none="boundary candidates"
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
