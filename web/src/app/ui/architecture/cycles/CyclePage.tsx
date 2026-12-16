"use client";
import { Crumbs } from "@/components/Crumbs";
import { usePathIds } from "@/lib/location";
import { cycleUrl } from "../parts";
import { CycleDetail } from "./CycleDetail";

const BASE = "/ui/architecture/cycles";

export function CyclePage() {
  const id = usePathIds(BASE)[0] ?? "";
  return (
    <>
      <Crumbs items={[{ label: "Cycles", href: BASE }, { label: id }]} list="cycles" base={BASE} id={id} urlOf={cycleUrl} />
      <CycleDetail id={id} />
    </>
  );
}
