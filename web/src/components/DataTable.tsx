"use client";
// The app's table, drawn from a list of columns (lib/table.ts): a click on a heading sorts by it, and a table long
// enough to need it has a box that filters its rows. The same list feeds the "View data" window and its downloads,
// so say a table's columns once and hand them to both.
import { type HTMLAttributes, type ReactNode, useState } from "react";
import { int } from "@/lib/format";
import { cellText, type Column, filterRows, type Sort, sortRows, turnSort, valueOf } from "@/lib/table";
import { Th } from "./ui";

export type { Column } from "@/lib/table";

/** A table shorter than this has no filter box unless it asks for one: every row is in view already. */
export const FILTER_FROM = 8;

/** What a row may carry: any `<tr>` attribute, and `data-*`. */
export type RowAttrs = HTMLAttributes<HTMLTableRowElement> & { [data: `data-${string}`]: string | boolean | undefined };

/** The sorting and filter behind DataTable, for the few tables it can't draw (two heading rows, a chart per row):
 *  `shown` is the rows to draw, `head(column)` is a heading's `sort` for `<Th>`, and `tools` is the filter box, or
 *  nothing for a table too short to need one. A table DataTable can draw never calls this. */
export function useTable<T>(columns: readonly Column<T>[], rows: readonly T[], { sort = true, start = null, filter, label }: {
  sort?: boolean; start?: Sort; filter?: boolean; label?: string;
} = {}) {
  const [by, setBy] = useState<Sort>(start);
  const [query, setQuery] = useState("");
  const filtering = filter ?? rows.length >= FILTER_FROM;
  const found = filtering ? filterRows(columns, rows, query) : rows;
  const shown = sort ? sortRows(columns, found, by) : found;
  const head = (c: Column<T>) => (sort && c.sort !== false ? { dir: by?.key === c.key ? by.dir : undefined, turn: () => setBy(turnSort(by, c)) } : undefined);
  const tools = filtering && (
    <div className="table-tools">
      <input type="search" value={query} aria-label={`Filter ${label ? label.toLowerCase() : "rows"}`} placeholder="Filter rows…" onChange={(e) => setQuery(e.target.value)} />
      {query.trim() !== "" && <span className="muted" role="status">{int(found.length)} of {int(rows.length)}</span>}
    </div>
  );
  /** What to say in place of the rows when the filter left none: nothing while there are rows, or there were none to begin with. */
  const none = rows.length && !shown.length ? <>No row has “{query.trim()}”.</> : null;
  return { shown, head, tools, none };
}

/** A table from `columns` and `rows`, with one line in it when there are none. A column with `term` or `info` has an
 *  info tip on its heading. `label` names the table for a screen reader and makes its box scroll by keyboard.
 *
 *  Every heading sorts unless its column says `sort: false`; `sort={false}` turns that off for the whole table and
 *  `start` is the sort it opens with (none: the order the rows came in). `filter` is the box that narrows the rows
 *  to those holding the words typed: on from FILTER_FROM rows, or say `true` or `false`. Both act on the rows the
 *  table was given: under a pager that is one page, so leave `filter` off where the page has a search of its own.
 *
 *  `row` gives a row its attributes (a click that opens it, `data-open`) and `tableClass` the table its class ("rows"). */
export function DataTable<T>({ columns, rows, keyOf, empty = "none", id, label, className = "", tableClass, row, sort = true, start = null, filter }: {
  columns: readonly Column<T>[]; rows: readonly T[]; keyOf?: (row: T) => string; empty?: ReactNode; id?: string; label?: string; className?: string;
  tableClass?: string; row?: (row: T) => RowAttrs | undefined; sort?: boolean; start?: Sort; filter?: boolean;
}) {
  const { shown, head, tools, none } = useTable(columns, rows, { sort, start, filter, label });
  const kind = (c: Column<T>) => [c.num ? "num" : "", c.wide ? "longtext" : "", c.className ?? ""].filter(Boolean).join(" ") || undefined;
  return (
    <>
      {tools}
      <div className={`table-wrap ${className}`.trim()} id={id} {...(label ? { role: "region", "aria-label": label, tabIndex: 0 } : {})}>
        <table className={tableClass}>
          <thead><tr>{columns.map((c) => (
            <Th key={c.key} num={c.num} term={c.term} info={c.info} className={c.className}
              sort={head(c)}>{c.label}</Th>
          ))}</tr></thead>
          <tbody>
            {shown.map((r, i) => (
              <tr key={keyOf?.(r) ?? i} {...row?.(r)}>{columns.map((c) => <td key={c.key} className={kind(c)}>{c.render ? c.render(r) : cellText(valueOf(c, r))}</td>)}</tr>
            ))}
            {!shown.length && <tr><td colSpan={columns.length} className="muted">{none ?? empty}</td></tr>}
          </tbody>
        </table>
      </div>
    </>
  );
}
