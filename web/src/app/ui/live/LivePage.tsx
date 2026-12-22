"use client";
import "./live.css";
import { useEffect, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { Meter } from "@/components/marks";
import { Card, Empty, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Loaded, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { untilRun } from "../timers/timers";
import { clock, finished, finishedStatuses, type Item, running, snapshotAge, standingDue, upcoming, WINDOW } from "./live";

/** How often the page reads again while it is in view. */
export const POLL = 15_000;
/** How many of the newest finished pipeline runs "Finished" reads. */
const DONE_LIMIT = 50;
const KIND = { job: "job", run: "pipeline run", agent: "standing agent", pack: "pack" } as const;

/** `from` are the reads the list is made of: until each has answered, an empty list knows nothing, so it says
 *  "Loading…" or why a read failed rather than that there is nothing. */
function Feed({ items, at, empty, from }: { items: Item[]; at: (i: Item) => string; empty: string; from: Loaded<unknown>[] }) {
  if (!items.length) {
    const missing = from.filter((r) => r.data === undefined);
    return missing.length ? <Waiting error={missing.find((r) => r.error)?.error} /> : <Empty>{empty}</Empty>;
  }
  return (
    <ul className="feed">
      {items.map((i) => (
        <li key={i.key}>
          <span className="at" title={i.at}>{at(i)}</span>
          <span><AppLink className="what" href={i.href}>{i.what}</AppLink><span className="kind">{KIND[i.kind]}</span>
            {i.tone && <span className={`status ${i.tone}`} aria-hidden="true"> ●</span>}</span>
          {i.progress && <span className="progress"><Meter value={i.progress.value} of={i.progress.of} label={i.progress.label} />{i.progress.label}</span>}
          {i.note && <span className="note">{i.note}</span>}
        </li>
      ))}
    </ul>
  );
}

/** What the auditor is doing now, what it will do next, and what it just did. Reads again every 15 s while in view. */
export function LivePage() {
  const opt = { poll: POLL };
  // "now" for the relative times: moves on with each read, so "in 3 min" doesn't stand still between them
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), POLL); return () => clearInterval(t); }, []);
  const timers = useApi("/audit/timers.json", undefined, opt);
  const live = useApi("/audit/runs.json", { query: { status: "running", limit: 20 } }, opt);
  // finished runs only, by the statuses the running read's facets name: else runs left "running" crowd them out
  const done = useApi("/audit/runs.json", { query: { status: finishedStatuses(live.data?.statuses ?? {}), limit: DONE_LIMIT } },
    { ...opt, skip: !live.data });
  const agents = useApi("/audit/standing-agents.json", undefined, opt);
  const held = useApi("/audit/work/queue.json", { query: { show: "in_flight", sort: "updated", limit: 20 } }, opt);
  const reads = [timers, live, done, agents, held];
  const failed = [...new Set(reads.map((r) => r.error).filter(Boolean))]; // one note per message: a down API fails them all alike
  const units = timers.data?.units ?? [];

  if (!timers.data && !live.data && !held.data) return <><PageHead title="Live" /><Waiting error={failed[0]} /></>;
  const asOf = timers.data?.generated_at;
  const nowItems = running(units, live.data?.runs ?? [], held.data?.rows ?? [], now, asOf);
  const next = upcoming(units, now, WINDOW, asOf);
  const listAge = snapshotAge(asOf, now);
  const due = standingDue(agents.data?.agents ?? []);
  const past = finished(units, done.data?.runs ?? [], agents.data?.agents ?? [], now);
  const heldMore = (held.data?.total ?? 0) - (held.data?.rows.length ?? 0);
  const runsMore = (live.data?.total ?? 0) - (live.data?.runs.length ?? 0);
  const doneRuns = done.data?.runs ?? [];
  const oldest = doneRuns.at(-1)?.started_at;
  // the page holds the newest-started finished runs: when more exist and even the oldest of those started within the
  // window, an earlier-started run may also have finished in it
  const doneCut = (done.data?.total ?? 0) > doneRuns.length && !!oldest && now - Date.parse(oldest) <= WINDOW;

  return (
    <div className="live-page">
      <PageHead title="Live" sub={<><span className="pulse" data-stale={failed.length ? "" : undefined} aria-hidden="true" />
        Reads again every {POLL / 1000} s while this tab is open{asOf && <> · jobs as of {ago(asOf, now)}</>}</>} />
      {failed.map((e) => <StaleNote key={e} error={e} />)}
      <Grid label="Live">
        <Card span={12} title={`Running now (${int(nowItems.length)})`}
          info="Jobs are the host's scheduled services, pipeline runs are audits in progress, and packs are ones an agent has claimed or is working. A bar shows how far along a run is by repos, or a job by the time it usually takes."
          hint={heldMore > 0 || runsMore > 0 ? <>
            {runsMore > 0 && <>The {int(live.data?.runs.length ?? 0)} pipeline runs started last are listed: <AppLink href="/ui/runs?status=running">all {int(live.data?.total ?? 0)} running</AppLink>. </>}
            {heldMore > 0 && <>The {int(held.data?.rows.length ?? 0)} packs moved last are listed: <AppLink href="/ui/work?show=in_flight">all {int(held.data?.total ?? 0)} in flight</AppLink>.</>}
          </> : undefined}>
          <Feed items={nowItems} at={(i) => `since ${clock(i.at, now)}`} empty="Nothing is running." from={[timers, live, held]} />
        </Card>
        <Card span={6} title={`Next ${WINDOW / 3_600_000} hours (${int(next.length)})`} term="standing_agent" hint={<>Scheduled jobs. <AppLink href="/ui/timers">Every job and its schedule</AppLink>.</>}>
          <Feed items={next} at={(i) => untilRun(i.at, now)} empty={listAge ? `No job is due in the next day, by a job list written ${listAge} ago.` : "No job is due in the next day."}
            from={[timers]} />
          {!!due.length && (
            <details className="standing"><summary>Standing agents ({int(due.length)})</summary>
              <ul className="feed">{due.map((a) => (
                <li key={a.id}><span className="at">{a.when}</span>
                  <span><AppLink className="what" href="/ui/timers">{a.id}</AppLink><span className="kind">standing agent</span></span>
                  <span className="note">{a.responsibility}{a.last_run && ` · last ran ${ago(a.last_run, now)}`}</span></li>
              ))}</ul>
            </details>
          )}
        </Card>
        <Card span={6} title={`Finished in the last ${WINDOW / 3_600_000} hours (${int(past.length)})`}
          info="Job runs from the host's journal, finished pipeline runs and standing agents' recorded runs, newest first. A coloured dot is how it ended: its words are in the line under it."
          hint={<>{doneCut && <>The {int(doneRuns.length)} pipeline runs started last are listed, and more may have finished. </>}<AppLink href="/ui/runs">Every run</AppLink>.</>}>
          <Feed items={past} at={(i) => ago(i.at, now)} empty="Nothing finished in the last day." from={[timers, live, done, agents]} />
        </Card>
      </Grid>
    </div>
  );
}
