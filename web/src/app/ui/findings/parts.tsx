// Pieces the findings pages share: the pack statuses as parts of one bar, in a fixed order and colour.
import { type Part, StackBar } from "@/components/StackBar";
import { InfoTip } from "@/components/ui";
import { words } from "@/lib/format";
import { neutral, series } from "@/lib/palette";
import { STATUSES } from "../packs/parts";

/** Each pack status keeps its colour on every findings page; a finding without a pack is the grey. */
export const PACK_PARTS: Part[] = [
  ...STATUSES.map((s, i) => ({ key: s as string, label: words(s), color: series(i) as string })),
  { key: "none", label: "no pack", color: neutral() },
];

/** Where the packs of a set of findings stand, as one bar with its counts under it. */
export function PackBar({ counts, of }: { counts: Record<string, number>; of: string }) {
  if (!PACK_PARTS.some((p) => counts[p.key])) return null;
  return (
    <div className="packbar">
      <div className="cap">Packs of {of}<InfoTip term="pack" /></div>
      <StackBar parts={PACK_PARTS.filter((p) => counts[p.key])} counts={counts} legend />
    </div>
  );
}
