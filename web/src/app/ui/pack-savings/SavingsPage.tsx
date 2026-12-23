"use client";
import "./savings.css";
import { useState } from "react";
import { AppLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { FILTER_FROM } from "@/components/DataTable";
import { Bars } from "@/components/marks";
import { Card, Empty, Grid, InfoTip, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { timeSeries } from "@/lib/charts";
import { ago, int, plural, when } from "@/lib/format";
import type { Term } from "@/lib/glossary";
import { findingsUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { neutral, series } from "@/lib/palette";
import { type Column, filterRows } from "@/lib/table";
import { Axis, ceilNice, IntervalMark } from "@/components/marks";
import { by, pct, SORTS, type SortKey, tok } from "./savings";

type Answer = Json<"/audit/pack-savings.json">;
type Report = Exclude<Answer, { history: unknown }>;
type Point = Extract<Answer, { history: unknown }>["history"][number];

// Each measure keeps its place in the series order, so it keeps its colour.
const SERIES = [
  { key: "median_saving_vs_targeted", label: "vs targeted" },
  { key: "session_saving", label: "per session" },
  { key: "saving_vs_source", label: "vs source" },
] as const;
const times = (x: number | null | undefined) => (x == null ? "—" : `${x.toFixed(1)}×`);

function Headline({ r }: { r: Report }) {
  const { summary: s, per_pack: p } = r;
  return (
    <Grid label="Headline numbers">
      <Kpi label="Saving vs targeted reading" term="targeted_reading" value={pct(s.median_saving_vs_targeted)} note={`median repo · ${tok(s.bundle_tokens)} bundle vs ${tok(s.targeted_tokens)} targeted, all repos`} />
      <Kpi label="Per-session saving" info="The same saving with the orientation files counted on both sides, since they load in every session with or without packs."
        value={pct(s.session_saving)} note={`with ${tok(s.orientation_tokens)} orientation tokens counted on both sides`} />
      <Kpi label="Saving vs full source crawl" term="source_crawl" value={pct(s.saving_vs_source)} note={`${tok(s.source_tokens)} source tokens across repos`} />
      <Kpi label="Pack brief vs cited file" info="How many times larger the file a pack cites is than the pack's full brief, for the median pack."
        value={p.median_file_to_brief == null ? "—" : `${times(p.median_file_to_brief)} smaller`}
        note={p.packs ? `median over ${int(p.packs)} packs · p25 ${times(p.p25_file_to_brief)} · p75 ${times(p.p75_file_to_brief)}` : "no pack cites a file that could be read"} />
    </Grid>
  );
}

const HISTORY: Column<Point>[] = [
  { key: "generated_at", label: "Measured", render: (h) => when(h.generated_at) },
  { key: "pack_count", label: "Packs", num: true, term: "pack" },
  { key: "median_saving_vs_targeted", label: "vs targeted (median)", num: true, term: "targeted_reading", render: (h) => pct(h.median_saving_vs_targeted) },
  { key: "session_saving", label: "Session", num: true, info: "The saving with the orientation files counted on both sides.", render: (h) => pct(h.session_saving) },
  { key: "saving_vs_source", label: "vs source", num: true, term: "source_crawl", render: (h) => pct(h.saving_vs_source) },
  { key: "median_file_to_brief", label: "Brief vs file", num: true, info: "How many times larger the cited file is than the brief, for the median pack.", render: (h) => (h.median_file_to_brief ? times(h.median_file_to_brief) : "—") },
  { key: "bundle_tokens", label: "Bundle tokens", num: true, term: "pack_bundle" },
  { key: "targeted_tokens", label: "Targeted tokens", num: true },
  { key: "source_tokens", label: "Source tokens", num: true },
  { key: "orientation_tokens", label: "Orientation tokens", num: true, term: "orientation" },
];
const stamp = (iso: string) => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

function Trend({ points, error }: { points: Point[] | undefined; error: string }) {
  const title = "Savings over time";
  const hint = "The share of tokens an agent doesn't read when it takes the bundle, against three ways of reading without it. One point per measurement.";
  if (!points) return <Card span={7} title={title} hint={hint}><Waiting error={error} /></Card>;
  const last = points.at(-1);
  return (
    <ChartCard span={7} title={title} hint={hint} height={260} empty="No history yet."
      info="Against targeted: reading only the files the packs cite. Per session: the same, with the orientation files that load either way counted on both sides. Against source: crawling the whole repo."
      label={`Pack token savings over time${last ? `. Latest: ${SERIES.map((s) => `${pct(last[s.key])} ${s.label}`).join(", ")}` : ""}`}
      chart={timeSeries({ labels: points.map((h) => stamp(h.generated_at)), series: SERIES.map((s) => ({ label: s.label, values: points.map((h) => h[s.key] ?? null) })), format: (n) => pct(n) })}
      data={{ id: "history", columns: HISTORY, rows: [...points].reverse(), keyOf: (h) => h.generated_at, note: "One row per measurement, the newest first" }}>
      <StaleNote error={error} />
      {last && <span>Latest: {SERIES.map((s) => `${pct(last[s.key])} ${s.label}`).join(" · ")}</span>}
    </ChartCard>
  );
}

/** One pack's three sizes, and how much larger the file is than the brief across packs. */
function PerPack({ p }: { p: Report["per_pack"] }) {
  const sizes = [
    { key: "compact", label: "Compact brief", value: p.median_compact_tokens, token: series(0) },
    { key: "brief", label: "Full brief", value: p.median_brief_tokens, token: series(0) },
    { key: "file", label: "The file it cites", value: p.median_cited_file_tokens, token: neutral() },
  ].flatMap((s) => (s.value == null ? [] : [{ ...s, value: s.value, amount: <>{tok(s.value)} tokens</> }]));
  const mid = p.median_file_to_brief, lo = p.p25_file_to_brief, hi = p.p75_file_to_brief;
  const top = ceilNice(Math.max(mid ?? 0, hi ?? 0));
  return (
    <Card span={5} title="One pack: its brief against the file it cites" term="specialist"
      hint={p.packs ? `Median tokens over the ${int(p.packs)} packs whose cited file could be read.` : undefined}>
      {!p.packs || !sizes.length ? <Empty>Nothing to compare yet.</Empty> : (
        <>
          <Bars rows={sizes} />
          {mid != null && (
            <div className="ratio">
              <p>The file is <b>{times(mid)}</b> the brief for the median pack{lo != null && hi != null && <>, and between {times(lo)} and {times(hi)} for the middle half of packs</>}.</p>
              <IntervalMark value={mid} lower={lo} upper={hi} max={top}
                label={`Cited file against brief: ${times(mid)} for the median pack${lo != null && hi != null ? `, ${times(lo)} to ${times(hi)} for the middle half` : ""}`} />
              <Axis ticks={[0, top / 2, top]} max={top} format={(n) => `${n}×`} />
            </div>
          )}
        </>
      )}
    </Card>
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

type Repo = Report["repos"][number];
/** What the filter box reads of a repo: its row's figures, and the imports named under its name. */
const REPO: Column<Repo>[] = (Object.keys(SORTS) as SortKey[]).map((k) => ({
  key: k, label: SORTS[k].label, ...(k === "repo" ? { value: (r: Repo) => [r.repo, ...r.broken_imports].join(" ") } : {}),
}));

function Repos({ repos }: { repos: Report["repos"] }) {
  const { state, set } = useUrlState(SORT);
  const [query, setQuery] = useState("");
  const found = filterRows(REPO, repos, query);
  const key = (state.sort in SORTS ? state.sort : SORT.sort) as SortKey;
  const up = state.dir === "asc";
  const turn = (k: SortKey) => set({ sort: k, dir: k === key ? (up ? "desc" : "asc") : k === "repo" ? "asc" : "desc" });
  return (
    <>
    {(repos.length >= FILTER_FROM || query !== "") && ( // words already typed keep their box when the list gets shorter
      <div className="table-tools">
        <input type="search" value={query} aria-label="Filter repos" placeholder="Filter rows…" onChange={(e) => setQuery(e.target.value)} />
        {query.trim() !== "" && <span className="muted" role="status">{int(found.length)} of {int(repos.length)}</span>}
      </div>
    )}
    <div className="table-wrap"><table>
      <thead><tr>{(Object.keys(SORTS) as SortKey[]).map((k) => {
        const s: { label: string; num: boolean; term?: Term; info?: string } = SORTS[k];
        return (
          <th key={k} className={s.num ? "num" : undefined} aria-sort={k === key ? (up ? "ascending" : "descending") : "none"}>
            <button type="button" onClick={() => turn(k)}>{s.label}</button>
            {s.term ? <InfoTip term={s.term} label={`About ${s.label.toLowerCase()}`} /> : s.info ? <InfoTip label={`About ${s.label.toLowerCase()}`}>{s.info}</InfoTip> : null}
          </th>
        );
      })}</tr></thead>
      <tbody>
        {!repos.length && <tr><td colSpan={Object.keys(SORTS).length} className="empty">No repos measured.</td></tr>}
        {!!repos.length && !found.length && <tr><td colSpan={Object.keys(SORTS).length} className="muted">No row has “{query.trim()}”.</td></tr>}
        {found.sort(by(key, up)).map((r) => (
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
    </>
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
        <Trend points={points} error={past.error} />
        {r && <PerPack p={r.per_pack} />}
        {r && (
          <Card title="Per repo" term="pack_bundle" hint="Estimated tokens per repo, and the share the bundle saves. Each heading explains its column; click one to sort.">
            <Repos repos={r.repos} />
          </Card>
        )}
      </Grid>
    </div>
  );
}
