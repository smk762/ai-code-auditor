// Which pack the page shows, and which one it moves on to.

type Row = { id: string };

/** The pack the address names, whether or not it still waits (its page says so); else the first not put off. */
export const shown = (rows: readonly Row[], named: string, later: ReadonlySet<string>): string =>
  named || (rows.find((r) => !later.has(r.id))?.id ?? "");

/** The next pack to decide after `from`, round to the start, passing over those put off; "" when there is none. */
export function following(rows: readonly Row[], from: string, later: ReadonlySet<string>): string {
  const at = rows.findIndex((r) => r.id === from);
  for (let k = 1; k <= rows.length; k++) {
    const r = rows[(at + k) % rows.length];
    if (r && r.id !== from && !later.has(r.id)) return r.id;
  }
  return "";
}

/** The pack one step along the list, put off or not; "" past either end. A pack that left the list steps to its start. */
export const beside = (rows: readonly Row[], from: string, step: 1 | -1): string => {
  const at = rows.findIndex((r) => r.id === from);
  return rows[at < 0 && step < 0 ? -1 : at + step]?.id ?? "";
};
