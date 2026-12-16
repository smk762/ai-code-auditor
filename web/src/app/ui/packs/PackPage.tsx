"use client";
import { Crumbs } from "@/components/Crumbs";
import { packUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";
import { PackDetail } from "./PackDetail";

export function PackPage() {
  const id = usePathIds("/ui/packs")[0] ?? "";
  return (
    <>
      <Crumbs items={[{ label: "Packs", href: "/ui/packs" }, { label: id }]} list="packs" base="/ui/packs" id={id} urlOf={packUrl} />
      <PackDetail id={id} />
    </>
  );
}
