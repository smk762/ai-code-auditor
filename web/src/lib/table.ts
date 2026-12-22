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
