// A table's columns, said once: the screen (components/DataTable), the "View data" window and the CSV and JSON
// downloads (lib/export.ts) all read the same list, so a download always has the columns and rows the table shows.
import type { ReactNode } from "react";
import type { Term } from "./glossary";

/** What a cell holds, as data. */
export type Cell = string | number | boolean | null | undefined;

export type Column<T> = {
  /** Unique in the table: the React key, the JSON download's field name, and the row's own field when `value` is left out. */
  key: string;
  /** The heading, on screen and in the CSV. */
  label: string;
  /** Figures: right-aligned, and written as numbers in a download. */
  num?: boolean;
  /** An info tip on the heading: a glossary key, or `info` for words of this table's own. */
  term?: Term;
  info?: ReactNode;
  /** The cell's data: what a download writes, and what the screen shows unless `render` says otherwise. Left out, it
   *  is `row[key]`. Give the plain value (12.5, not "$12.50"), so a spreadsheet can add it up. */
  value?: (row: T) => Cell;
  /** How the screen shows the cell (money, a link, a badge). It must say the same thing `value` does. */
  render?: (row: T) => ReactNode;
  /** Prose: kept wide enough to read on a narrow screen. */
  wide?: boolean;
  /** What the heading sorts by, when it isn't `value` (a date's time for a cell that reads "3h ago"); `false` for a
   *  column with no order (a row's buttons). */
  sort?: false | ((row: T) => Cell);
  /** Words the screen shows that `value` doesn't hold (a title beside a number, a code said in plain words), so the
   *  filter finds the row by them. A download never writes them. */
  search?: (row: T) => Cell;
  /** Which way the first click sorts, when it isn't figures largest first and words A to Z: "desc" for a level
   *  (severity, rank) or a figure drawn as a bar, so the first click shows the most. */
  first?: Direction;
  /** A class on the column's cells and heading ("nowrap", "wide"). */
  className?: string;
  /** A class on the cells alone ("mono"): the heading stays as every other heading. */
  cellClass?: string;
};

/** A column's data for a row. */
export function valueOf<T>(col: Column<T>, row: T): Cell {
  if (col.value) return col.value(row);
  const v = (row as Record<string, unknown>)[col.key];
  if (v == null || typeof v === "string" || typeof v === "number" || typeof v === "boolean") return v;
  // A plain object keeps its structure as JSON: String() would write "[object Object]". An array stays a comma-joined
  // list, as the export tests pin it.
  if (typeof v === "object" && !Array.isArray(v)) {
    try {
      return JSON.stringify(v);
    } catch {
      return String(v); // a circular object has no JSON
    }
  }
  return String(v);
}

/** A cell's data as the screen shows it when the column has no `render`: nothing is a dash, never a 0. */
export function cellText(v: Cell): string {
  if (v == null || v === "" || (typeof v === "number" && !Number.isFinite(v))) return "—";
  if (typeof v === "number") return v.toLocaleString();
  if (typeof v === "boolean") return v ? "yes" : "no";
  return v;
}

export type Direction = "asc" | "desc";
/** Which column a table is sorted by, and which way; nothing is the order the rows came in. */
export type Sort = { key: string; dir: Direction } | null;

const blank = (v: Cell) => v == null || v === "" || (typeof v === "number" && Number.isNaN(v));
const TEXT = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
/** Two cells in rising order: numbers by size, words by the alphabet with the digits in them read as numbers
 *  ("#9" before "#10"), no before yes. */
export function compareCells(a: Cell, b: Cell): number {
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (typeof a === "boolean" && typeof b === "boolean") return Number(a) - Number(b);
  return TEXT.compare(String(a), String(b));
}

const sortValue = <T,>(col: Column<T>, row: T): Cell => (typeof col.sort === "function" ? col.sort(row) : valueOf(col, row));

/** The next sort after a click on `col`'s heading: figures largest first, words A to Z, then the other way, then the
 *  order the rows came in. */
export function turnSort<T>(sort: Sort, col: Column<T>): Sort {
  const first: Direction = col.first ?? (col.num ? "desc" : "asc");
  if (sort?.key !== col.key) return { key: col.key, dir: first };
  return sort.dir === first ? { key: col.key, dir: first === "asc" ? "desc" : "asc" } : null;
}

/** `rows` in `sort`'s order, as a new list. Rows with nothing in the column come last either way, and rows that tie
 *  keep the order they came in. A sort by a column the table doesn't have, or one that can't be sorted, changes nothing. */
export function sortRows<T>(columns: readonly Column<T>[], rows: readonly T[], sort: Sort): T[] {
  const col = sort && columns.find((c) => c.key === sort.key);
  if (!sort || !col || col.sort === false) return [...rows];
  const sign = sort.dir === "asc" ? 1 : -1;
  return rows.map((row, i) => ({ row, i, v: sortValue(col, row) })).sort((a, b) => {
    const [x, y] = [blank(a.v), blank(b.v)];
    if (x || y) return Number(x) - Number(y) || a.i - b.i;
    return sign * compareCells(a.v, b.v) || a.i - b.i;
  }).map((x) => x.row);
}

/** The rows that have every word of `query` somewhere in their cells' data or their columns' `search` words, any
 *  case. A yes-or-no cell is searched as the "yes" or "no" the screen shows, and a code as written or as the screen
 *  says it ("in_progress", "in progress"). No words: every row. */
export function filterRows<T>(columns: readonly Column<T>[], rows: readonly T[], query: string): T[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return [...rows];
  const said = (v: Cell) => (v == null ? "" : typeof v === "boolean" ? cellText(v) : String(v));
  return rows.filter((row) => {
    const data = columns.map((c) => (c.search ? `${said(valueOf(c, row))}\n${said(c.search(row))}` : said(valueOf(c, row)))).join("\n").toLowerCase();
    const text = data.includes("_") ? `${data}\n${data.replaceAll("_", " ")}` : data;
    return words.every((w) => text.includes(w));
  });
}
