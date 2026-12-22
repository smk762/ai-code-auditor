"use client";
import "./labelling.css";
import { AppLink } from "@/components/AppLink";
import { Card, Grid, InfoTip, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import type { Term } from "@/lib/glossary";

type Queue = Json<"/audit/labelling.json">["queues"][number];
// `what` is what a labeller is asked; `why` is what the labels are for, behind the info icon.
const ABOUT: Record<string, { href: string; name: string; what: string; why: string; term?: Term }> = {
  outcome: { href: "/ui/outcome-labels", name: "Outcomes", what: "Why a pack ended unverified or waived.", why: "Measures the rules that name the cause." },
  harm: { href: "/ui/harm-labels", name: "Harm", what: "Whether a later fix means the agent's PR broke something.", why: "Moves trust ranks; a waiting one can hold a promotion back." },
  introduced: { href: "/ui/introduced-labels", name: "Introduced", what: "Whether a finding on a line the merge added is real.", why: "Decides if such findings may ever block a PR." },
  recurrence: { href: "/ui/recurrence-labels", name: "Recurrence", what: "Whether a resolved issue came back.", why: "Measures what the same-file matcher misses." },
  "recurrence-recheck": { href: "/ui/recurrence-labels?round=recheck", name: "Recurrence: blind recheck", what: "Some of the same pairs again, against the written definition.", why: "", term: "blind_recheck" },
  "recurrence-matched": { href: "/ui/recurrence-labels?round=matched", name: "Recurrence: matcher check", what: "Pairs the recurrence metric links, mixed with pairs it doesn't.", why: "", term: "matcher_check" },
  repro: { href: "/ui/repro-labels", name: "Repro", what: "Whether the test that resolved a pack exercises its bug.", why: "Measures the evidence bar." },
  "class-relabel": { href: "/ui/class-relabel", name: "Class relabel", what: "Gold findings a new class may take.", why: "", term: "gold_set" },
  "class-gold": { href: "/ui/class-gold", name: "Class gold set", what: "The class of findings nobody has labelled, for the classifier's held-out score.", why: "", term: "held_out" },
  "class-gold-recheck": { href: "/ui/class-gold?recheck=1", name: "Class gold set: re-check", what: "Your labels in the classes most often read too widely, against their definitions.", why: "", term: "class_recheck" },
  "class-gold-settle": { href: "/ui/class-gold?settle=1", name: "Class gold set: settle", what: "Some findings of a scored set, picked afresh. Don't open the set itself first: it shows your first picks.", why: "", term: "settle_round" },
};

const open = (q: Queue) => !q.missing && q.answered < q.total && q.counted < q.needed;

/** Labels a queue that waits can still get towards what it needs: the counted labels it is short of, and no more than
 *  its items without a label. A skip is a label too (`answered` has it), so a skipped item waits for nobody. */
const short = (q: Queue) => Math.max(0, Math.min(q.needed - q.counted, q.total - q.answered));

export function QueuesPage() {
  const { data, error } = useApi("/audit/labelling.json");
  const waiting = data?.queues.filter(open) ?? [];
  const groups: [string, string, Queue[]][] = [
    ["Waiting for labels", "Every queue has what it needs.", waiting],
    ["Done, or not started", "None.", data?.queues.filter((q) => !open(q)) ?? []],
  ];
  return (
    <>
      <PageHead title="Labelling queues" sub="What waits for a person's judgement" />
      {!data ? <Waiting error={error} /> : <>
        <StaleNote error={error} />
        <Grid>
          <Kpi span={4} label="Queues waiting" value={int(waiting.length)} note={`of ${plural(data.queues.length, "queue")}`} />
          <Kpi span={4} label="Labels still needed" value={int(waiting.reduce((a, q) => a + short(q), 0))} term="counted_label"
            note="items with no label yet that a waiting queue still needs" />
          <Kpi span={4} label="Labels given" value={int(data.queues.reduce((a, q) => a + q.answered, 0))}
            note={`${int(data.queues.reduce((a, q) => a + q.answered - q.counted, 0))} of them skips, which never count`} />
          {groups.map(([title, none, queues], k) => (
            <Card key={title} title={title}>
              {k === 0 && queues.length > 0 && (
                <p className="queue-key">
                  <span><i className="counted" />counted<InfoTip term="counted_label" /></span>
                  <span><i className="skipped" />skipped</span>
                  <span><i className="left" />no label yet</span>
                  <span><i className="mark" />labels needed<InfoTip term="minimum_sample" /></span>
                </p>
              )}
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
  const skipped = q.answered - q.counted;
  const share = (n: number) => `${q.total ? Math.max(0, Math.min(100, (100 * n) / q.total)) : 0}%`;
  return (
    <li>
      <div>
        {about ? <AppLink className="name" href={about.href}>{about.name}</AppLink> : <span className="name">{q.id}</span>}
        {about?.why ? <InfoTip label={`About ${about.name.toLowerCase()}`}>{about.why}</InfoTip> : about?.term && <InfoTip term={about.term} label={`About ${about.name.toLowerCase()}`} />}
        <p>{about?.what}</p>
      </div>
      <div className="state">
        {q.missing ? <span className="muted">{q.missing.replaceAll("`", "")}</span> : !q.total ? <span className="muted">Nothing queued.</span> : <>
          <strong>{int(q.counted)} of {int(q.needed)}</strong> {q.needed < q.total && "needed"}
          <span className="progress" role="img"
            aria-label={`${int(q.counted)} counted, ${int(skipped)} skipped, ${int(q.total - q.answered)} without a label, of ${int(q.total)}; ${int(q.needed)} needed`}>
            <i className="counted" data-done={enough || undefined} style={{ width: share(q.counted) }} />
            <i className="skipped" style={{ width: share(skipped) }} />
            {q.needed < q.total && <b style={{ left: share(q.needed) }} />}
          </span>
          <span className="muted">{skipped > 0 && `${int(skipped)} skipped · `}{q.answered === q.total ? "every item has a label" : `${int(q.total - q.answered)} without a label`}{q.generated_at && ` · built ${ago(q.generated_at)}`}</span>
        </>}
      </div>
    </li>
  );
}
