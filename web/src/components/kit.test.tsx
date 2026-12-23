import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { define } from "@/lib/glossary";
import type { Column } from "@/lib/table";
import { DataTable } from "./DataTable";
import { InfoTip } from "./InfoTip";
import { Meter, Sparkline } from "./marks";
import { Card, Kpi, Th } from "./ui";

type Row = { repo: string; cost: number | null };
const COLS: Column<Row>[] = [{ key: "repo", label: "Repo", term: "pack" }, { key: "cost", label: "Spend", num: true, render: (r) => `$${r.cost}` }];

describe("InfoTip", () => {
  it("is a button described by its tooltip, which holds the glossary's words", () => {
    const html = renderToStaticMarkup(<InfoTip term="pack" />);
    const id = /aria-describedby="([^"]+)"/.exec(html)?.[1];
    expect(html).toContain('aria-label="About pack"');
    expect(html).toContain(`role="tooltip" id="${id}" popover="manual"`);
    expect(html).toContain(define("pack"));
  });
  it("takes words of the page's own, and a name for them", () => {
    const html = renderToStaticMarkup(<InfoTip label="About spend per call">Spend divided by calls.</InfoTip>);
    expect(html).toContain('aria-label="About spend per call"');
    expect(html).toContain("Spend divided by calls.");
  });
});

describe("a heading's info tip", () => {
  it("is named after the heading, and absent with neither a term nor words", () => {
    expect(renderToStaticMarkup(<Card title="Open packs" term="pack" />)).toContain('aria-label="About open packs"');
    expect(renderToStaticMarkup(<Card title="Open packs" />)).not.toContain("infotip");
    expect(renderToStaticMarkup(<Kpi label="Findings" value="3" info="One problem." />)).toContain('aria-label="About findings"');
    expect(renderToStaticMarkup(<table><thead><tr><Th num term="in_flight"><b>Busy</b></Th></tr></thead></table>)).toContain('aria-label="About busy"');
    // a heading made of pieces still names its tip by its words, with a term or with words of the page's own
    expect(renderToStaticMarkup(<table><thead><tr><Th info="Spend divided by calls.">$ per <abbr title="call">c.</abbr></Th></tr></thead></table>)).toContain('aria-label="About $ per c."');
    expect(renderToStaticMarkup(<table><thead><tr><Th term="in_flight"><i aria-hidden="true" /></Th></tr></thead></table>)).toContain('aria-label="About in flight"');
  });
});

describe("DataTable", () => {
  it("draws a heading per column with its tip, and each cell as the column renders it", () => {
    const html = renderToStaticMarkup(<DataTable columns={COLS} rows={[{ repo: "forge", cost: 2 }]} />);
    expect(html).toContain('<th scope="col" aria-sort="none"><button type="button" class="sort">Repo</button><span class="infotip"');
    expect(html).toContain('<th scope="col" class="num" aria-sort="none"><button type="button" class="sort">Spend</button></th>');
    expect(html).toContain('<td>forge</td><td class="num">$2</td>');
  });
  it("shows a missing value as a dash, and one line when there are no rows", () => {
    expect(renderToStaticMarkup(<DataTable columns={[{ key: "cost", label: "Spend" }]} rows={[{ cost: null }]} />)).toContain("<td>—</td>");
    expect(renderToStaticMarkup(<DataTable columns={COLS} rows={[]} empty="nothing spent" />)).toContain('<td colSpan="2" class="muted">nothing spent</td>');
  });
});

describe("a table's sorting and filter", () => {
  const many = Array.from({ length: 8 }, (_, i) => ({ repo: `r${i}`, cost: i }));
  it("opens in the sort it was given, marked on that heading, and leaves a column that can't be sorted a plain heading", () => {
    const html = renderToStaticMarkup(<DataTable columns={[COLS[0]!, { ...COLS[1]!, sort: false }]} rows={many.slice(0, 3)} start={{ key: "repo", dir: "desc" }} />);
    expect(html).toContain('aria-sort="descending"');
    expect(html).toContain('<th scope="col" class="num">Spend</th>');
    expect([...html.matchAll(/<td>(r\d)<\/td>/g)].map((m) => m[1])).toEqual(["r2", "r1", "r0"]);
    expect(renderToStaticMarkup(<DataTable columns={COLS} rows={many} sort={false} />)).not.toContain("aria-sort");
  });
  it("has a filter box from eight rows, named after the table, or when asked for one", () => {
    expect(renderToStaticMarkup(<DataTable columns={COLS} rows={many} label="Repos" />)).toContain('<input type="search" aria-label="Filter repos"');
    expect(renderToStaticMarkup(<DataTable columns={COLS} rows={many.slice(1)} />)).not.toContain('type="search"');
    expect(renderToStaticMarkup(<DataTable columns={COLS} rows={many.slice(1)} filter />)).toContain('type="search"');
    expect(renderToStaticMarkup(<DataTable columns={COLS} rows={many} filter={false} />)).not.toContain('type="search"');
  });
  it("puts a column's class on its heading and cells, and a cell class on the cells alone", () => {
    const html = renderToStaticMarkup(<DataTable columns={[{ ...COLS[0]!, className: "nowrap", cellClass: "mono" }]} rows={many.slice(0, 1)} />);
    expect(html).toContain('<td class="nowrap mono">r0</td>');
    expect(html).toMatch(/<th scope="col" class="nowrap"/);
    expect(html).not.toMatch(/<th[^>]*mono/);
  });
  it("gives a row its attributes and the table its class", () => {
    const html = renderToStaticMarkup(<DataTable columns={COLS} rows={many.slice(0, 1)} tableClass="rows" row={(r) => ({ "data-open": r.repo === "r0" || undefined })} />);
    expect(html).toContain('<table class="rows">');
    expect(html).toContain('<tr data-open="true">');
  });
});

describe("marks", () => {
  it("a meter says its share in words and never overfills", () => {
    const html = renderToStaticMarkup(<Meter value={150} of={100} label="150% of the cap" tone="critical" />);
    expect(html).toContain('role="img" aria-label="150% of the cap"');
    expect(html).toContain("width:100%");
    expect(html).toContain("var(--critical)");
    expect(renderToStaticMarkup(<Meter value={1} of={0} label="none" />)).toContain("width:0%");
  });
  it("a stepped meter has a block per step, the first ones on", () => {
    const html = renderToStaticMarkup(<Meter value={3} of={4} steps label="Level 3 of 4" />);
    expect(html.match(/<i/g)).toHaveLength(4);
    expect(html.match(/data-on/g)).toHaveLength(3);
  });
  it("steps only when both ends are whole; a fraction is the continuous share", () => {
    // 2.5 of 5 used to light 3 of 5 blocks (i < 2.5) instead of half.
    const half = renderToStaticMarkup(<Meter value={2.5} of={5} steps label="2.5 of 5" />);
    expect(half).not.toContain("steps");
    expect(half).toContain("width:50%");
    expect(half.match(/<i/g)).toHaveLength(1);
    // 5 of 5.5 used to draw floor(5.5) blocks and light every one, so the bar looked full.
    const odd = renderToStaticMarkup(<Meter value={5} of={5.5} steps label="5 of 5.5" />);
    expect(odd).not.toContain("steps");
    expect(odd).not.toContain("width:100%");
    expect(odd.match(/<i/g)).toHaveLength(1);
  });
  it("a sparkline reads its values, and draws nothing for one point", () => {
    expect(renderToStaticMarkup(<Sparkline values={[1, 2, 3]} />)).toContain('aria-label="Trend: 1, 2, 3"');
    expect(renderToStaticMarkup(<Sparkline values={[1]} />)).toBe("");
    // shares between 0 and 1 use the height as counts do: the line is not flattened by a span of at least 1
    const ys = (values: number[]) => [...renderToStaticMarkup(<Sparkline values={values} />).matchAll(/[\d.]+,([\d.]+)/g)].map((m) => Number(m[1]));
    expect(ys([0.1, 0.2, 0.4])).toEqual(ys([10, 20, 40]));
    expect(new Set(ys([0, 0, 0])).size).toBe(1);
  });
});
