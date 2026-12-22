"use client";
// Pictures the Work pages share: the backlog as one bar split by status, open work per repo, and a list of short
// definitions for an info tip that explains a whole legend at once.
import type { ReactNode } from "react";
import { AppLink } from "@/components/AppLink";
import { Dot } from "@/components/marks";
import { InfoTip } from "@/components/ui";
import type { Json } from "@/lib/api";
import { type ChartSpec, stackedBars } from "@/lib/charts";
import { int } from "@/lib/format";
import { css, type Token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { GROUP_LABEL, GROUP_TOKEN, GROUPS, OPEN_WORK } from "./show";

type Counts = Json<"/audit/work/queue.json">["counts"];
export type RepoWork = Json<"/audit/work/history.json">["repos"][number];

/** Names and what each means, for one info tip beside a legend. Spans, since a tip sits inside a line of text. */
export const Defs = ({ rows }: { rows: readonly { name: string; token?: Token; text: ReactNode }[] }) => (
  <span className="work-defs">
    {rows.map((r) => <span key={r.name}>{r.token && <Dot token={r.token} />}<b>{r.name}</b>: {r.text}</span>)}
  </span>
);

/** Every pack that matches the filters as one bar split by status, over the switches that say which statuses the
 *  list shows. A status the list leaves out is faded in the bar; its switch says so in words. */
export function Pipeline({ counts, show, toggle }: { counts?: Counts; show: readonly string[]; toggle: (group: string) => void }) {
  const of = (g: string) => counts?.[g] ?? 0;
  const total = GROUPS.reduce((a, [g]) => a + of(g), 0);
  return (
    <div className="pipeline">
      {total > 0 && (
        <div className="bar" role="img" aria-label={`Packs by status: ${GROUPS.map(([g, label]) => `${label} ${int(of(g))}`).join(", ")}`}>
          {GROUPS.filter(([g]) => of(g)).map(([g, label]) => (
            <i key={g} title={`${label}: ${int(of(g))}`} data-off={show.includes(g) ? undefined : ""}
              style={{ flexGrow: of(g), background: css(GROUP_TOKEN[g]) }} />
          ))}
        </div>
      )}
      <div className="filters show" role="group" aria-label="Statuses to show">
        <span className="muted">Show
          <InfoTip label="About the statuses"><Defs rows={GROUPS.map(([g, label, note]) => ({ name: label, token: GROUP_TOKEN[g], text: note }))} /></InfoTip>
        </span>
        {GROUPS.map(([g, label]) => (
          <button key={g} type="button" aria-pressed={show.includes(g)} onClick={() => toggle(g)}>
            <Dot token={GROUP_TOKEN[g]} />{label}{counts && <span className="n"> {int(of(g))}</span>}
          </button>
        ))}
      </div>
    </div>
  );
}

const openOf = (r: RepoWork) => r.todo + r.in_flight + r.unverified;

/** Open work per repo as stacked bars, the repo with the most first, and the table behind them. `top` keeps that
 *  many repos and adds the rest up in a last row; `href` makes a repo's name in the table a link to it. */
export function repoWork(repos: readonly RepoWork[], o: { top?: number; href?: (repo: string) => string } = {}): {
  chart: ChartSpec; label: string; columns: Column<RepoWork>[]; rows: RepoWork[];
} {
  const rows = [...repos].sort((a, b) => openOf(b) - openOf(a));
  const rest = o.top && rows.length > o.top ? rows.slice(o.top) : [];
  const sum = (k: "todo" | "in_flight" | "unverified") => rest.reduce((a, r) => a + r[k], 0);
  const drawn = rest.length ? [...rows.slice(0, o.top), { repo: `Other (${rest.length})`, todo: sum("todo"), in_flight: sum("in_flight"), unverified: sum("unverified") }] : rows;
  const href = o.href;
  return {
    chart: stackedBars({
      horizontal: true, labels: drawn.map((r) => r.repo), format: int,
      series: OPEN_WORK.map((g) => ({ label: GROUP_LABEL[g], colour: GROUP_TOKEN[g], values: drawn.map((r) => r[g as "todo"]) })),
    }),
    label: `Open packs per repo, split into to do, in flight and unverified${rows[0] ? `; the most are in ${rows[0].repo}, ${int(openOf(rows[0]))}` : ""}`,
    columns: [
      { key: "repo", label: "Repo", ...(href ? { render: (r: RepoWork) => <AppLink href={href(r.repo)}>{r.repo}</AppLink> } : {}) },
      { key: "todo", label: "To do", num: true, term: "todo" },
      { key: "in_flight", label: "In flight", num: true, term: "in_flight" },
      { key: "unverified", label: "Unverified", num: true, term: "unverified" },
      { key: "open", label: "Open", num: true, value: openOf },
    ],
    rows,
  };
}
