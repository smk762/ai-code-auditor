"use client";
import { Unread } from "@/components/marks";
import { Card, InfoTip, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { ago, until, when } from "@/lib/format";
import type { Column } from "@/lib/table";
import { winPct } from "./format";

type Window = Json<"/audit/usage/windows.json">["windows"][number];
type Verdict = NonNullable<Window["verdict"]>;

const PROVIDERS: Record<string, string> = { anthropic: "Anthropic", antigravity: "Antigravity", gemini: "Google", openai: "OpenAI", xai: "xAI" };
const LENGTHS: Record<string, string> = { "5h": "5 hours", "": "window not given" };
// spare capacity is information, not a fault or a pass: it takes no state colour
const VERDICTS: Record<Verdict, { says: string; tone: string }> = {
  running_out: { says: "Runs out before the reset", tone: "status critical" },
  spent: { says: "Used up", tone: "status critical" },
  on_track: { says: "On track", tone: "status ok" },
  spare: { says: "Spare", tone: "status" },
};
const provider = (w: Window) => PROVIDERS[w.provider] ?? w.provider;
const length = (w: Window) => LENGTHS[w.window] ?? w.window;
const nameOf = (w: Window) => `${w.group}, ${length(w)}`;
const rate = (x: number) => `${x > 0 && x < 0.01 ? "<0.01" : Number(x.toFixed(2))}% an hour`;
/** "resets in 3 h", or that the time has gone by since the API answered. */
const ahead = (iso: string, verb: string) => { const s = until(iso); return s === "expired" ? "that time has passed" : `${verb}${s}`; };

const COLUMNS: Column<Window>[] = [
  { key: "provider", label: "Provider", value: provider },
  { key: "group", label: "Plan" },
  { key: "window", label: "Window", value: length },
  { key: "used_pct", label: "Used %", num: true, info: "As last read. A dash is unknown, never none." },
  { key: "window_left_pct", label: "Time left %", num: true },
  { key: "resets_at", label: "Resets", render: (w) => when(w.resets_at) },
  { key: "read_at", label: "Last read", value: (w) => w.reading?.read_at, render: (w) => (w.reading ? when(w.reading.read_at) : "never") },
  { key: "source", label: "Read by", value: (w) => w.reading?.source },
  { key: "stale", label: "Stale" },
  { key: "recent_rate", label: "Recent %/h", num: true, term: "recent_rate", value: (w) => w.recent?.pct_per_hour },
  { key: "readings", label: "Readings", num: true, value: (w) => w.recent?.readings },
  { key: "span_hours", label: "Over hours", num: true, value: (w) => w.recent?.span_hours },
  { key: "so_far_rate", label: "So far %/h", num: true, term: "so_far_rate", value: (w) => w.so_far?.pct_per_hour },
  { key: "verdict", label: "Forecast", term: "window_forecast", value: (w) => w.verdict, render: (w) => (w.verdict ? VERDICTS[w.verdict].says : "none") },
  { key: "projected", label: "Used % by the reset", num: true, info: "At the recent rate. Over 100 means it runs out first.", value: (w) => w.projection?.projected_used_pct },
  { key: "runs_out_at", label: "Runs out", value: (w) => w.projection?.runs_out_at, render: (w) => when(w.projection?.runs_out_at) },
  { key: "projected_so_far", label: "Used % by the reset, so-far rate", num: true, value: (w) => w.projection?.at_so_far_rate?.projected_used_pct },
  { key: "use_all", label: "%/h to use it all", num: true, value: (w) => w.projection?.use_all_pct_per_hour },
  { key: "summary", label: "In words", wide: true },
];

/** The share used against the share of the window's time that has gone, on one scale from 0 to 100%. */
function Track({ w }: { w: Window }) {
  if (w.used_pct == null) return <Unread label={`${nameOf(w)}: the share used is unknown`} />;
  const gone = w.window_left_pct == null ? null : 100 - w.window_left_pct;
  const to = w.projection && Math.min(100, w.projection.projected_used_pct);
  const label = `${nameOf(w)}: ${winPct(w.used_pct)} used${w.stale ? " when last read, which is stale" : ""}${gone == null ? "" : `, ${winPct(gone)} of its time gone`}${
    w.projection ? `; at the recent rate ${w.projection.runs_out_at ? "it runs out before the reset" : `${winPct(w.projection.projected_used_pct)} by the reset`}` : ""}`;
  return (
    <span className={`plan-track${w.stale ? " old" : ""}`} role="img" aria-label={label} title={label}>
      <span className="bar">
        {to != null && <i className="next" style={{ width: `${to}%` }} />}
        <i className="used" style={{ width: `${w.used_pct}%` }} />
      </span>
      {gone != null && <i className="gone" style={{ left: `${gone}%` }} />}
    </span>
  );
}

/** What the forecast says, and what it rests on: its readings, and whether the window's other rate agrees. */
function Forecast({ w }: { w: Window }) {
  const { projection: p, recent, verdict } = w;
  const state = verdict && <b className={VERDICTS[verdict].tone}>{VERDICTS[verdict].says}</b>;
  if (!p) return <>{state ?? <b className="muted">No forecast</b>}{w.no_projection && verdict !== "spent" && <div className="muted">{w.no_projection.text}</div>}</>;
  const check = p.at_so_far_rate;
  const outcome = check && (check.runs_out_at ? `runs out ${when(check.runs_out_at)}` : `${winPct(check.projected_used_pct)} used by the reset`);
  return (
    <>
      {state}
      <div>{p.runs_out_at ? <>{when(p.runs_out_at)} <span className="muted">({ahead(p.runs_out_at, "")})</span></>
        : <>{winPct(p.projected_used_pct)} used by the reset, {winPct(p.spare_pct)} left over</>}</div>
      {recent && <div className="muted">from {recent.readings} readings over {recent.span_hours} h</div>}
      {check && (check.agrees ? <div className="muted">The rate so far agrees: {outcome}</div>
        : <div className="status warn">Unsure: at the rate so far, {outcome}</div>)}
    </>
  );
}

function Row({ w }: { w: Window }) {
  const gone = w.window_left_pct == null ? null : 100 - w.window_left_pct;
  return (
    <li>
      <div className="name">
        <b>{w.group}</b> · {length(w)}
        <div className="muted">{provider(w)}{w.resets_at && <> · <span title={when(w.resets_at)}>{ahead(w.resets_at, "resets ")}</span></>}</div>
      </div>
      <div className="pace">
        <Track w={w} />
        <div>
          {w.used_pct == null ? <span className="status warn">unknown</span> : <b>{winPct(w.used_pct)} used</b>}
          {gone != null && <> · {winPct(gone)} of the time gone</>}
          {w.stale && <> · <span className="status warn">stale</span></>}
          <span className="muted"> · {w.reading ? <span title={when(w.reading.read_at)}>read {ago(w.reading.read_at)}{w.reading.source === "person" && " by a person"}</span> : "never read"}</span>
        </div>
        {(w.recent?.pct_per_hour != null || w.so_far?.pct_per_hour != null) && (
          <div className="muted">{[w.recent?.pct_per_hour != null && `${rate(w.recent.pct_per_hour)} recently`, w.so_far?.pct_per_hour != null && `${rate(w.so_far.pct_per_hour)} so far`].filter(Boolean).join(" · ")}</div>
        )}
      </div>
      <div className="says"><Forecast w={w} /></div>
    </li>
  );
}

/** Each plan window's use against its time to the reset. Its own read, so a failure here leaves the rest of the page. */
export function PlanWindows() {
  const { data, error } = useApi("/audit/usage/windows.json", undefined, { poll: 60_000 });
  return (
    <Card id="plan-windows" title="Plan windows: use against time left" term="plan_window"
      hint="A bar past its time mark is being used faster than the window passes. The forecast carries the recent rate on to the reset.">
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <div className="plan-key legend inline">
            <span><i className="used" />Used</span>
            <span><i className="next" />By the reset, at the recent rate<InfoTip term="recent_rate" /></span>
            <span><i className="gone" />Time gone</span>
            <span><i className="mk-unread meter" />Unknown</span>
            <span>Rate so far<InfoTip term="so_far_rate" /></span>
            <span>Forecast<InfoTip term="window_forecast" /></span>
          </div>
          <ul className="plan-windows" aria-label="Plan windows">{data.windows.map((w) => <Row key={`${w.provider}:${w.group}:${w.window}`} w={w} />)}</ul>
          <div className="chart-foot">
            <p className="muted">Shares of a plan, not dollars. A plan its provider doesn&apos;t report is known only from a person&apos;s reading: <code>ai-audit provider-usage reading</code>.</p>
            <ViewData id="plan-windows" title="Plan windows" columns={COLUMNS} rows={data.windows} keyOf={(w) => `${w.provider}:${w.group}:${w.window}`}
              note="Shares of each window, 0 to 100; times in UTC in a download" />
          </div>
        </>
      )}
    </Card>
  );
}
