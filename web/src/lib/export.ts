// A table as a file: CSV for a spreadsheet, JSON for a script. Built in the browser from rows the page already
// holds; nothing is asked of the API. The columns are the table's own (lib/table.ts).
import { type Cell, type Column, valueOf } from "./table";

const BOM = "\uFEFF"; // tells Excel the file is UTF-8
// A spreadsheet runs a cell that starts with one of these as a formula. Data is never a formula: a leading quote
// makes the cell text. A plain number keeps its sign, so −5 still adds up.
const FORMULA = /^\s*[=+\-@\t\r]/;
const PLAIN_NUMBER = /^-?\d+(\.\d+)?$/;

function field(v: Cell): string {
  if (v == null) return "";
  if (typeof v === "number") return Number.isFinite(v) ? String(v) : "";
  if (typeof v === "boolean") return v ? "true" : "false";
  const safe = FORMULA.test(v) && !PLAIN_NUMBER.test(v) ? `'${v}` : v;
  return /[",\r\n]|^\s|\s$/.test(safe) ? `"${safe.replaceAll('"', '""')}"` : safe;
}

/** RFC 4180 CSV of the rows, one heading line first: CRLF line ends, quotes doubled, and a UTF-8 mark at the start. */
export function toCsv<T>(columns: readonly Column<T>[], rows: readonly T[]): string {
  const lines = [columns.map((c) => field(c.label)), ...rows.map((r) => columns.map((c) => field(valueOf(c, r))))];
  return BOM + lines.map((l) => l.join(",")).join("\r\n") + "\r\n";
}

/** The rows as a JSON array of objects, each field named by its column's key. Nothing, and a number that isn't one,
 *  are null. */
export function toJson<T>(columns: readonly Column<T>[], rows: readonly T[]): string {
  const clean = (v: Cell) => (v == null || (typeof v === "number" && !Number.isFinite(v)) ? null : v);
  return `${JSON.stringify(rows.map((r) => Object.fromEntries(columns.map((c) => [c.key, clean(valueOf(c, r))]))), null, 2)}\n`;
}

const slug = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

/** "<page>-<table>-<yyyy-mm-dd>.<ext>": the page is its address without "/ui" ("/ui/usage/lanes" → "usage-lanes",
 *  the front page → "overview"), the day is the reader's own. */
export function fileName(pathname: string, table: string, ext: "csv" | "json", now = new Date()): string {
  const page = slug(pathname.replace(/^\/ui(\/|$)/, "/")) || "overview";
  const day = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  return [page, slug(table), day].filter(Boolean).join("-") + `.${ext}`;
}

export const MIME = { csv: "text/csv;charset=utf-8", json: "application/json" } as const;

/** Hand the browser a file to save. */
export function saveFile(name: string, mime: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: mime }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.hidden = true;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000); // after the browser has read it
}
