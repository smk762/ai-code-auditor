"use client";
import { Crumbs } from "@/components/Crumbs";
import { runUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";
import { RunDetail } from "./RunDetail";

export function RunPage() {
  const id = usePathIds("/ui/runs")[0] ?? "";
  return (
    <>
      <Crumbs items={[{ label: "Runs", href: "/ui/runs" }, { label: id }]} list="runs" base="/ui/runs" id={id} urlOf={runUrl} />
      <RunDetail id={id} />
    </>
  );
}
