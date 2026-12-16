"use client";
import "./labelling.css";
import { AppLink } from "@/components/AppLink";
import { Card, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";

type Queue = Json<"/audit/labelling.json">["queues"][number];
const ABOUT: Record<string, { href: string; name: string; what: string }> = {
  outcome: { href: "/ui/outcome-labels", name: "Outcomes", what: "Why a pack ended unverified or waived. Measures the rules that name the cause." },
  harm: { href: "/ui/harm-labels", name: "Harm", what: "Whether a later fix means the agent's PR broke something. Moves trust ranks; a waiting one can hold a promotion back." },
  introduced: { href: "/ui/introduced-labels", name: "Introduced", what: "Whether a finding on a line the merge added is real. Decides if such findings may ever block a PR." },
  recurrence: { href: "/ui/recurrence-labels", name: "Recurrence", what: "Whether a resolved issue came back. Measures what the same-file matcher misses." },
  "recurrence-recheck": { href: "/ui/recurrence-labels?round=recheck", name: "Recurrence: blind recheck", what: "Some of the same pairs again, against the written definition." },
  "recurrence-matched": { href: "/ui/recurrence-labels?round=matched", name: "Recurrence: matcher check", what: "Pairs the recurrence metric links, mixed with pairs it doesn't." },
  repro: { href: "/ui/repro-labels", name: "Repro", what: "Whether the test that resolved a pack exercises its bug. Measures the evidence bar." },
  "class-relabel": { href: "/ui/class-relabel", name: "Class relabel", what: "Gold findings a new class may take." },
  "class-gold": { href: "/ui/class-gold", name: "Class gold set", what: "The class of findings nobody has labelled, for the classifier's held-out score." },
  "class-gold-recheck": { href: "/ui/class-gold?recheck=1", name: "Class gold set: re-check", what: "Your labels in the classes most often read too widely, against their definitions." },
  "class-gold-settle": { href: "/ui/class-gold?settle=1", name: "Class gold set: settle", what: "Some findings of a scored set, picked afresh. Don't open the set itself first: it shows your first picks." },
};

const open = (q: Queue) => !q.missing && q.answered < q.total && q.counted < q.needed;

export function QueuesPage() {
  const { data, error } = useApi("/audit/labelling.json");
  const groups: [string, string, Queue[]][] = [
    ["Waiting for labels", "Every queue has what it needs.", data?.queues.filter(open) ?? []],
    ["Done, or not started", "None.", data?.queues.filter((q) => !open(q)) ?? []],
  ];
  return (
    <>
      <PageHead title="Labelling queues" sub="What waits for a person's judgement" />
      {!data ? <Waiting error={error} /> : <>
        <StaleNote error={error} />
        <Grid>
          {groups.map(([title, none, queues]) => (
            <Card key={title} title={title}>
              {queues.length ? <ul className="queues">{queues.map((q) => <Line key={q.id} q={q} />)}</ul> : <p className="muted">{none}</p>}
            </Card>
          ))}
        </Grid>
      </>}
    </>
  );
}

function Line({ q }: { q: Queue }) {
  const about = ABOUT[q.id];
  const enough = q.counted >= q.needed;
  return (
    <li>
      <div>
        {about ? <AppLink className="name" href={about.href}>{about.name}</AppLink> : <span className="name">{q.id}</span>}
        <p>{about?.what}</p>
      </div>
      <div className="state">
        {q.missing ? <span className="muted">{q.missing.replaceAll("`", "")}</span> : !q.total ? <span className="muted">Nothing queued.</span> : <>
          <strong>{int(q.counted)} of {int(q.needed)}</strong> {q.needed < q.total && "needed"}
          <span className="track" aria-hidden="true"><i data-done={enough || undefined} style={{ width: `${Math.min(100, (100 * q.counted) / (q.needed || 1))}%` }} /></span>
          <span className="muted">{q.answered === q.total ? "every item has a label" : `${int(q.total - q.answered)} without a label`}{q.generated_at && ` · built ${ago(q.generated_at)}`}</span>
        </>}
      </div>
    </li>
  );
}
