"use client";
import "./savings.css";
import { useCallback } from "react";
import { AppLink } from "@/components/AppLink";
import { Chart, token } from "@/components/Chart";
import { Card, Empty, Grid, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural, when } from "@/lib/format";
import { findingsUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { by, pct, SORTS, type SortKey, tok } from "./savings";

type Answer = Json<"/audit/pack-savings.json">;
type Report = Exclude<Answer, { history: unknown }>;
type Point = Extract<Answer, { history: unknown }>["history"][number];

// One colour and one dash per measure, so the lines can be told apart without colour.
const SERIES = [
  { key: "median_saving_vs_targeted", label: "vs targeted (median repo)", colour: "--series-1", dash: [], css: "solid" },
  { key: "session_saving", label: "per session, incl. orientation", colour: "--series-3", dash: [6, 4], css: "dashed" },
  { key: "saving_vs_source", label: "vs full source crawl", colour: "--series-7", dash: [2, 3], css: "dotted" },
] as const;

function Headline({ r }: { r: Report }) {
  const { summary: s, per_pack: p } = r;
  const times = (x: number | null | undefined) => (x == null ? "—" : `${x.toFixed(1)}×`);
  return (
    <Grid label="Headline numbers">
      <Kpi label="Saving vs targeted reading" value={pct(s.median_saving_vs_targeted)} note={`median repo · ${tok(s.bundle_tokens)} bundle vs ${tok(s.targeted_tokens)} targeted, all repos`} />
      <Kpi label="Per-session saving" value={pct(s.session_saving)} note={`with ${tok(s.orientation_tokens)} orientation tokens counted on both sides`} />
      <Kpi label="Saving vs full source crawl" value={pct(s.saving_vs_source)} note={`${tok(s.source_tokens)} source tokens across repos`} />
      <Kpi label="Pack brief vs cited file" value={p.median_file_to_brief == null ? "—" : `${times(p.median_file_to_brief)} smaller`}
        note={p.packs ? `median over ${int(p.packs)} packs · p25 ${times(p.p25_file_to_brief)} · p75 ${times(p.p75_file_to_brief)}` : "no pack cites a file that could be read"} />
    </Grid>
  );
}

function Trend({ points }: { points: Point[] }) {
  const make = useCallback(() => ({
    type: "line" as const,
    data: {
      labels: points.map((h) => new Date(h.generated_at).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })),
      datasets: SERIES.map((s) => ({
        label: s.label, data: points.map((h) => h[s.key]), borderColor: token(s.colour), backgroundColor: token(s.colour),
        borderDash: [...s.dash], borderWidth: 2, pointRadius: points.length < 20 ? 4 : 0, pointHoverRadius: 5,
        pointBorderColor: token("--surface-1"), pointBorderWidth: 2, spanGaps: true,
      })),
    },
    options: {
      interaction: { mode: "index" as const, intersect: false },
      scales: {
        x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
        y: { min: 0, max: 1, border: { display: false }, ticks: { stepSize: 0.25, callback: (v: string | number) => `${Number(v) * 100}%` } },
      },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: (c: { dataset: { label?: string }; parsed: { y: number | null } }) => ` ${c.dataset.label}: ${pct(c.parsed.y)}` } },
      },
    },
  }), [points]);
  const last = points.at(-1);
  if (!last) return <Empty>No history yet.</Empty>;
  return (
    <>
      <Chart make={make} height={260} label={`Pack token savings over time. Latest: ${SERIES.map((s) => `${pct(last[s.key])} ${s.label}`).join(", ")}`} />
      <div className="legend">{SERIES.map((s) => <span key={s.key}><i style={{ borderColor: `var(${s.colour})`, borderTopStyle: s.css }} />{s.label}: {pct(last[s.key])}</span>)}</div>
      <details><summary>Show as table</summary>
        <div className="table-wrap"><table>
          <thead><tr><th>Measured</th><th className="num">Packs</th><th className="num">vs targeted (median)</th><th className="num">Session</th><th className="num">vs source</th><th className="num">Brief vs file</th></tr></thead>
          <tbody>{[...points].reverse().map((h) => (
            <tr key={h.generated_at}><td>{when(h.generated_at)}</td><td className="num">{int(h.pack_count)}</td><td className="num">{pct(h.median_saving_vs_targeted)}</td>
              <td className="num">{pct(h.session_saving)}</td><td className="num">{pct(h.saving_vs_source)}</td><td className="num">{h.median_file_to_brief ? `${h.median_file_to_brief.toFixed(1)}×` : "—"}</td></tr>
          ))}</tbody>
        </table></div>
      </details>
    </>
  );
}

const SORT = { sort: "saving_vs_targeted", dir: "desc" };

/** A saving below zero is a bar of its own colour, grown from the right — not an empty track like 0%. */
function SavingBar({ saving }: { saving: number | null | undefined }) {
  const v = saving ?? 0;
  const sign = v < 0 ? "neg" : v > 0 ? "pos" : "zero";
  return (
    <div className="bar" data-sign={sign}>
      <div className="track"><div className={sign === "neg" ? "fill neg" : "fill"} style={{ width: `${Math.min(100, Math.abs(v) * 100)}%` }} /></div>
      <span>{pct(saving)}</span>
    </div>
  );
}

function Repos({ repos }: { repos: Report["repos"] }) {
  const { state, set } = useUrlState(SORT);
  const key = (state.sort in SORTS ? state.sort : SORT.sort) as SortKey;
  const up = state.dir === "asc";
  const turn = (k: SortKey) => set({ sort: k, dir: k === key ? (up ? "desc" : "asc") : k === "repo" ? "asc" : "desc" });
  return (
    <div className="table-wrap"><table>
      <thead><tr>{(Object.keys(SORTS) as SortKey[]).map((k) => (
        <th key={k} className={SORTS[k].num ? "num" : undefined} aria-sort={k === key ? (up ? "ascending" : "descending") : "none"}>
          <button type="button" onClick={() => turn(k)}>{SORTS[k].label}</button>
        </th>
      ))}</tr></thead>
      <tbody>
        {!repos.length && <tr><td colSpan={Object.keys(SORTS).length} className="empty">No repos measured.</td></tr>}
        {[...repos].sort(by(key, up)).map((r) => (
          <tr key={r.repo}>
            <td><AppLink href={findingsUrl({ repo: r.repo })}>{r.repo}</AppLink>
              {!!r.broken_imports.length && <div className="status warn">⚠ {plural(r.broken_imports.length, "broken import")}: <span className="mono">{r.broken_imports.join(", ")}</span></div>}</td>
            <td className="num">{tok(r.bundle_tokens)}</td><td className="num">{tok(r.targeted_tokens)}</td><td className="num">{tok(r.source_tokens)}</td><td className="num">{tok(r.orientation_tokens)}</td>
            <td><SavingBar saving={r.saving_vs_targeted} /></td>
            <td className="num">{pct(r.saving_vs_source)}</td>
            <td className="num">{int(r.specialists_in_bundle)} <span className="muted">/ {int(r.specialist_candidates)}</span></td>
          </tr>
        ))}
      </tbody>
    </table></div>
  );
}

export function SavingsPage() {
  const now = useApi("/audit/pack-savings.json");
  const past = useApi("/audit/pack-savings.json", { query: { history: true } });
  const r = now.data && !("history" in now.data) ? now.data : undefined;
  const points = past.data && "history" in past.data ? past.data.history : undefined;
  const none = now.error.startsWith("404");
  return (
    <div className="savings">
      <PageHead title="Agent pack savings" sub={r && (
        <>Estimated ({r.method}), measured {ago(r.generated_at)} · {int(r.pack_count)} packs, {plural(r.summary.repos, "repo")} · bundle cap {int(r.token_budget)} tokens · <a href="/audit/pack-savings.json">JSON</a></>)} />
      {none && !r ? <Empty>No measurement yet. Run <code>ai-audit pack-savings</code> (it also runs after every pack emit).</Empty> : !r && <Waiting error={now.error} />}
      {r && <><StaleNote error={now.error} /><Headline r={r} /></>}
      <Grid>
        <Card title="Savings over time" hint="Share of tokens an agent doesn't read when it uses the default mission bundle instead of reading the cited files (targeted), the whole repo (source), or per session including the orientation docs that load either way. One point per measurement.">
          {points ? <><StaleNote error={past.error} /><Trend points={points} /></> : <Waiting error={past.error} />}
        </Card>
        {r && (
          <Card title="Per repo" hint={<>Estimated tokens (characters ÷ 4). <b>Bundle</b>: what packs hand an agent. <b>Targeted</b>: the files those packs cite, plus the README and ecosystem map. <b>Source</b>: every scanned source file. <b>Orientation</b>: CLAUDE.md, AGENTS.md and their imports, loaded either way. Click a heading to sort.</>}>
            <Repos repos={r.repos} />
          </Card>
        )}
      </Grid>
    </div>
  );
}
