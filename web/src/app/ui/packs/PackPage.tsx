"use client";
import { Crumbs } from "@/components/Crumbs";
import { packUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";
import { PackDetail } from "./PackDetail";

export function PackPage() {
  const id = usePathIds("/ui/packs")[0] ?? "";
  return (
    <>
      <Crumbs items={[{ label: "Work", href: "/ui/work" }, { label: id }]} list="work" base="/ui/work" id={id} urlOf={packUrl} />
      <PackDetail id={id} />
    </>
  );
}
