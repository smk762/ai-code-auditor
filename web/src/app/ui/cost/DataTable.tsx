import type { ReactNode } from "react";

/** A column: its heading, and "num" for figures (right-aligned) or "text" for prose (kept wide enough to read). */
export type Col = string | [heading: string, kind: "num" | "text"];

/** A plain table from rows of cells, with one line in it when there are none. */
export function DataTable({ cols, rows, empty = "none" }: { cols: Col[]; rows: ReactNode[][]; empty?: string }) {
  const kind = (c: Col | undefined) => (Array.isArray(c) ? c[1] : undefined);
  return (
    <div className="table-wrap"><table>
      <thead><tr>{cols.map((c) => { const h = Array.isArray(c) ? c[0] : c; return <th key={h} className={kind(c)}>{h}</th>; })}</tr></thead>
      <tbody>
        {rows.length ? rows.map((cells, i) => <tr key={i}>{cells.map((cell, j) => <td key={j} className={kind(cols[j])}>{cell}</td>)}</tr>)
          : <tr><td colSpan={cols.length} className="muted">{empty}</td></tr>}
      </tbody>
    </table></div>
  );
}
