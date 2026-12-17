"use client";
import "./live.css";
import { useEffect, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { Card, Empty, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { untilRun } from "../timers/timers";
import { clock, finished, type Item, running, snapshotAge, standingDue, upcoming, WINDOW } from "./live";

/** How often the page reads again while it is in view. */
export const POLL = 15_000;
const KIND = { job: "job", run: "pipeline run", agent: "standing agent", pack: "pack" } as const;

function Feed({ items, at, empty }: { items: Item[]; at: (i: Item) => string; empty: string }) {
  if (!items.length) return <Empty>{empty}</Empty>;
  return (
    <ul className="feed">
      {items.map((i) => (
        <li key={i.key}>
          <span className="at" title={i.at}>{at(i)}</span>
          <span><AppLink className="what" href={i.href}>{i.what}</AppLink><span className="kind">{KIND[i.kind]}</span>
            {i.tone && <span className={`status ${i.tone}`} aria-hidden="true"> ●</span>}</span>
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
  const done = useApi("/audit/runs.json", { query: { limit: 30 } }, opt);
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

  return (
    <div className="live-page">
      <PageHead title="Live" sub={<><span className="pulse" data-stale={failed.length ? "" : undefined} aria-hidden="true" />
        Reads again every {POLL / 1000} s while this tab is open{asOf && <> · jobs as of {ago(asOf, now)}</>}</>} />
      {failed.map((e) => <StaleNote key={e} error={e} />)}
      <Grid label="Live">
        <Card span={12} title={`Running now (${int(nowItems.length)})`}
          hint={heldMore > 0 ? <>The {int(held.data?.rows.length ?? 0)} packs moved last are listed: <AppLink href="/ui/work?show=in_flight">all {int(held.data?.total ?? 0)} in flight</AppLink>.</> : undefined}>
          <Feed items={nowItems} at={(i) => `since ${clock(i.at, now)}`} empty="Nothing is running." />
        </Card>
        <Card span={6} title={`Next ${WINDOW / 3_600_000} hours (${int(next.length)})`} hint={<>Scheduled jobs. <AppLink href="/ui/timers">Every job and its schedule</AppLink>.</>}>
          <Feed items={next} at={(i) => untilRun(i.at, now)} empty={listAge ? `No job is due in the next day, by a job list written ${listAge} ago.` : "No job is due in the next day."} />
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
        <Card span={6} title={`Finished in the last ${WINDOW / 3_600_000} hours (${int(past.length)})`} hint={<><AppLink href="/ui/runs">Every run</AppLink>.</>}>
          <Feed items={past} at={(i) => ago(i.at, now)} empty="Nothing finished in the last day." />
        </Card>
      </Grid>
    </div>
  );
}
