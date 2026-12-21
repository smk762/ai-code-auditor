# The web app

The pages people use, as a Next.js static export served by nginx in the `audit-web` container. It has no server code:
every page reads the audit API as JSON, on the same address (nginx passes `/audit`, `/mcp`, `/docs` and `/reports` on).

```bash
npm ci
npm run dev                 # against a running API: AUDIT_API_URL, default http://127.0.0.1:8765
npm run lint && npm run typecheck && npm test
npm run build && npm run e2e   # browser tests over fixtures/, no API running
node scripts/shot.mjs /tmp '/ui/runs' '/ui/runs@390x800' '/ui/runs#dark'   # screenshots over the fixtures
```

## Adding or moving a page

1. **Route.** The JSON it reads is a route tagged `ui` (a read route goes in `auditor/routes/<area>.py`) with a model in
   `auditor/api_models/<area>.py`. Lists take `limit` and `offset` and return `total`. Run
   `python scripts/ui_contract.py`, then `npm run api:types`. `useApi`, `get` and `send` accept only those routes.
2. **Page.** `src/app/ui/<area>/page.tsx` holds only the title and the component beside it. Add the address to `STATIC`
   in `routes.mjs`, or to `DYNAMIC` when it ends in an id (see `src/app/ui/runs/[id]`).
3. **Menu.** `src/lib/nav.json`, or its `leftOut` with a reason. A page with sub-pages lists them as `children`; the
   first is at the parent's own address, and the tabs across the top come from the same list.
4. **Fixtures.** `fixtures/<area>/*.json` with invented data (this repo is public), listed in that folder's
   `index.json`. A Python test holds each to its route's model.
5. **Tests.** `e2e/<area>.spec.ts` over what a person does there. Any script error or blocked inline script fails.

## Patterns to reuse

- Filters, sort, page and the open item live in the address: `useUrlState`.
- A list whose rows open: `useListPanel`, `rowProps`, `RowLink`, `SidePanel`; the detail page's `Crumbs` takes the same
  list name. Keys: J and K step, Esc closes.
- A link whose address came from data: `ExtLink` (https only). HTML from the server's `render_markdown()`: `Markdown`.
- A write: `send`, which asks for the token when the API wants one. One at a time: disable the control until it answers.
- A queue a person labels: `useLabelQueue` and `LabelPage` (`src/app/ui/labelling`). `blind` keeps ids, which name
  repos, out of the address.
- Handing work to an agent: `useHandoff` and `HandoffBox`, or `CopyLine` for text the page already has.
- Every piece below is drawn on `/ui/kit` over invented numbers (`src/app/ui/kit/KitPage.tsx` is the code to copy).

### Explaining a word: info tips and the glossary

An info icon beside a heading opens a sentence or two on hover, keyboard focus or a tap. It is never clipped by a card
or a scrolling table. Give a heading `term=` (a key of the glossary: a typo fails typecheck) or `info=` (words only this
page needs). `Card`, `FoldCard`, `Kpi`, `Th` and a table column all take both; `InfoTip` goes inline in a sentence.

```tsx
<Card title="Open packs" term="pack">…</Card>
<Kpi label="Unverified" value={int(n)} term="unverified" />
<Th num info="Spend divided by calls.">$/call</Th>
<p>Packs in flight<InfoTip term="in_flight" /> are left out.</p>
<InfoTip label="About the cap">Words of this page's own.</InfoTip>
```

A term used on more than one page goes in the glossary, `src/lib/glossary/`. Keys are `lower_case`, unique across
the files. A definition says what the thing is, from the module that owns it, in at most 240 characters and with no
digits: a threshold is the server's to state (`glossary.test.ts` fails otherwise).

A term used by more than one area lives in `core.ts`; area files (`review.ts`, `findings.ts`, `work.ts`, `trust.ts`,
`spend.ts`, `ops.ts`, `structure.ts`, `labelling.ts`) hold only terms their own pages use. Look in `core.ts` before
adding one: the same key in two files fails the test once both are on `dev`. If another area turns out to need a term
of yours, move it to `core.ts` rather than defining it twice. A tip is not a place for what a reader must see to use the page: that stays on it.

### Tables: `DataTable` and columns

Say a table's columns once, as `Column<Row>[]` (`src/lib/table.ts`), and hand them to `DataTable`. `value` is the
cell's data (a plain number, an ISO date) and `render` is how the screen shows it; without them the cell is `row[key]`.

```tsx
const COLUMNS: Column<Row>[] = [
  { key: "repo", label: "Repo" },
  { key: "packs", label: "Open packs", num: true, term: "pack" },
  { key: "cost", label: "Spend", num: true, render: (r) => money(r.cost) },
  { key: "rate", label: "$/call", num: true, value: (r) => r.cost / r.calls, render: (r) => money(r.cost / r.calls) },
];
<DataTable columns={COLUMNS} rows={rows} keyOf={(r) => r.repo} empty="no repo spent" />
```

A hand-written `<table>` (rows that open, sortable headings) keeps working: use `<Th>` for a heading that needs a tip.

### The table behind a link: `ViewData`, with CSV and JSON

When a picture says it better, the table leaves the page and goes behind a "View data" link: a window with the same
`DataTable`, and CSV and JSON downloads built from the same columns (`value`, never `render`, so a spreadsheet gets
12.5 and not "$12.50"). The open window is `?data=<id>` in the address, beside `?open=`: Back closes it. `id` is short,
lower case and unique on its page; the file is `<page>-<id>-<date>.csv`.

```tsx
<ViewData id="processes" title="Hungriest processes" columns={COLUMNS} rows={rows} keyOf={(r) => r.name}
  note="US dollars, this budget month" label="View data" />
```

It exports what the page holds: for a paged list say so in `note`, or leave the list on the page.

### Charts: a preset in a `ChartCard`

`ChartCard` is a card, its chart, and the "View data" link to the chart's numbers; `data` is required, so no chart
ships without its table. The chart is a preset from `src/lib/charts.ts`: give it data and `format` (`money`, `int`,
`pct`, `compact` from `lib/format.ts`; `tick` for a shorter axis), build it inline, write no Chart.js options.

| The numbers | Preset |
|---|---|
| A measure or a few over time | `timeSeries({ labels, series })`; `area` for one line, `zero: false` when changes matter more than size |
| Parts of a total, per day or category | `stackedBars({ labels, series })`; `horizontal` for long names |
| One measure across things | `rankedBars({ rows })`: largest first, value at the bar's end; `top` folds the tail into "Other"; `keepOrder` for a list the API ranked |
| Two opposite amounts (new and gone, over and under) | `divergingBars({ labels, positive, negative })` |
| A rate with its interval and sample size | `dotInterval({ rows })`; `reference` draws a line at a value the API gave, never a number written in the app |
| One number, or a trend in a cell | not a chart: `Kpi`, or a mark below |

```tsx
<ChartCard span={8} title="Spend per day, by lane" term="lane" label="Spend per day, stacked by lane"
  chart={stackedBars({ labels: days.map(day), series: lanes.map((l) => ({ label: l.label, colour: l.token, values: l.perDay })), format: money })}
  data={{ id: "daily", columns: COLUMNS, rows: days }} empty="No spend yet." />
```

`label` says what the picture shows for a screen reader. `children` go under the chart (a total, a caveat). A chart no
preset fits still goes through `Chart make={…}`; put a `ViewData` beside it. `usage/LanesPage.tsx` is the worked page.

### Colours: ask the palette

Never write a token's name or a hex. `src/lib/palette.ts` answers by the job a colour does, and presets and marks take
what it returns:

```ts
series(i)            // the i-th series, fixed order; a 9th is grey: fold the tail into "Other"
severity("HIGH")     // the severity scale
status("warn")       // ok, warn, critical: a state, never a series, and always with its word
sequential(v / max)  // how much, one hue; undefined for nothing
diverging(v / max)   // −1…1 around grey; DIVERGING.positive / .negative for the two sides of a bar
css(token)           // for a style: background: css(series(0))
```

A thing keeps its colour on every chart of a page (a lane, a model): map it to an index once, as `usage/format.ts`
does, and pass `colour` in the series. Colour is never the only sign: a legend, a label or a word says it too.

### Small marks (`src/components/marks.tsx`)

```tsx
<Bars rows={[{ key, label, value, token: series(0), amount: <>{money(v)} · 35%</> }]} />   // ranked, named, with amounts
<Sparkline values={trend} />                              // a trend in a table cell
<Meter value={3} of={5} steps label="Level 3 of 5" /> 3 of 5    // a level; print the words beside it
<Meter value={spent} of={cap} tone="warn" label="82% of the cap" />
<Dot token={laneToken(lane)} />{laneLabel(lane)}
```
