// Which statuses the queue shows. Open work unless asked: closed packs and dedupe's duplicates are a click away.
import type { Json } from "@/lib/api";

type Group = Json<"/audit/work/queue.json">["rows"][number]["group"];

/** A pack's group, its label, and what it means. */
export const GROUPS: readonly (readonly [Group, string, string])[] = [
  ["todo", "To do", "open, ready to hand over"],
  ["in_flight", "In flight", "claimed or in progress"],
  ["unverified", "Unverified", "fixed without evidence: still open"],
  ["resolved", "Resolved", "closed with a fix"],
  ["wontfix", "Wontfix", "someone decided not to fix it"],
  ["duplicate", "Duplicates", "closed because another pack covers it"],
  ["obsolete", "Obsolete", "no longer applies"],
];
export const OPEN_WORK: readonly Group[] = ["todo", "in_flight", "unverified"];

/** Each pack status's group, for an address from the packs list this page replaced (`?status=open,claimed`). */
const OF_STATUS: Record<string, readonly Group[]> = {
  open: ["todo"], claimed: ["in_flight"], in_progress: ["in_flight"], unverified: ["unverified"], resolved: ["resolved"],
  wontfix: ["wontfix", "duplicate"], obsolete: ["obsolete"], all: GROUPS.map(([g]) => g),
};

/** The groups an old `status` (or `cols`) names, as `show` writes them; "" when it names none. */
export const groupsOfStatus = (status: string) =>
  [...new Set(status.split(",").flatMap((s) => (Object.hasOwn(OF_STATUS, s.trim()) ? OF_STATUS[s.trim()] : [])))].join(",");

/** The groups from the address, else the ones kept in this browser, else the open ones. */
export function shownGroups(fromUrl: string, kept: string): Group[] {
  for (const list of [fromUrl, kept]) {
    const names = list.split(",");
    const known = GROUPS.map(([g]) => g).filter((g) => names.includes(g));
    if (known.length) return known;
  }
  return [...OPEN_WORK];
}

/** `show` with one group switched. The last one stays on: a list of nothing helps nobody. */
export function toggled(show: readonly Group[], group: string): Group[] {
  const next = GROUPS.map(([g]) => g).filter((g) => (g === group) !== show.includes(g));
  return next.length ? next : [...show];
}
