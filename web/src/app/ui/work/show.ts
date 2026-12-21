// Which statuses the queue shows. Open work unless asked: closed packs and dedupe's duplicates are a click away.
import type { Json } from "@/lib/api";
import type { Term } from "@/lib/glossary";
import { neutral, series, type Token } from "@/lib/palette";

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
/** Each group's colour, the same on every Work chart, and its glossary term. The order of GROUPS keeps neighbours
 *  apart for colour-blind readers (checked light and dark); obsolete is the grey of "no longer there". */
export const GROUP_TOKEN: Record<Group, Token> = {
  todo: series(0), in_flight: series(4), unverified: series(3), resolved: series(2), wontfix: series(1), duplicate: series(6), obsolete: neutral(),
};
export const GROUP_TERM: Record<Group, Term> = {
  todo: "todo", in_flight: "in_flight", unverified: "unverified", resolved: "resolved", wontfix: "wontfix", duplicate: "duplicate_pack", obsolete: "obsolete",
};
export const GROUP_LABEL = Object.fromEntries(GROUPS.map(([g, label]) => [g, label])) as Record<Group, string>;
/** The group a pack status belongs to, for a status met outside the queue (a run's outcome, a pack's history). */
export const groupOf = (status: string): Group | undefined =>
  (Object.hasOwn(OF_STATUS, status) && status !== "all" ? OF_STATUS[status]?.[0] : undefined);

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
