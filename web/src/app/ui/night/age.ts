/** Whether a stored report's time is more than `hours` ago, so a page can say its data is old. A time it can't read
 *  counts as old. */
export function olderThan(iso: string | null | undefined, hours: number, now = Date.now()): boolean {
  const at = new Date(iso ?? "").getTime();
  return Number.isNaN(at) || now - at > hours * 3_600_000;
}
