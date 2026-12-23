// Pieces the findings pages share: where the packs of a set of findings stand, as one bar.
import { type Part, StackBar } from "@/components/StackBar";
import { InfoTip } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { words } from "@/lib/format";
import { byPackState, outline, PACK_STATES, packState, packStatus } from "@/lib/palette";
import { STATUSES } from "../packs/parts";

/** The pack states a stored status can be in, in the palette's order and colours: claimed and in progress are both in
 *  flight, as on every page. A finding without a pack is an outline, so it can't be read as obsolete's grey. */
export const PACK_PARTS: Part[] = [
  ...PACK_STATES.filter((state) => STATUSES.some((s) => packState(s) === state))
    .map((state) => ({ key: state, label: state === "todo" ? "open" : words(state), color: packStatus(state) })),
  { key: "none", label: "no pack", color: outline(), outline: true },
];
const labelOf = (state: string | undefined) => PACK_PARTS.find((p) => p.key === state)?.label ?? "";

/** Where the packs of a set of findings stand, with its counts under it, and each stored status behind View data. */
export function PackBar({ counts, of }: { counts: Record<string, number>; of: string }) {
  const drawn: Record<string, number> = { ...byPackState(counts), none: counts.none ?? 0 };
  const parts = PACK_PARTS.filter((p) => drawn[p.key]);
  if (!parts.length) return null;
  const rows = [...STATUSES.map((s) => ({ status: words(s), part: labelOf(packState(s)), findings: counts[s] ?? 0 })),
    { status: "no pack", part: labelOf("none"), findings: drawn.none ?? 0 }];
  return (
    <div className="packbar">
      <div className="cap">Packs of {of}<InfoTip term="pack" /><ViewData id="packs" title={`Packs of ${of}`} rows={rows} keyOf={(r) => r.status}
        note="One row per stored status; the bar draws claimed and in progress as one, in flight" columns={[
          { key: "status", label: "Pack status" }, { key: "part", label: "Drawn as" }, { key: "findings", label: "Findings", num: true },
        ]} /></div>
      <StackBar parts={parts} counts={drawn} legend />
    </div>
  );
}
