"use client";
import { Crumbs } from "@/components/Crumbs";
import { Empty } from "@/components/ui";
import { findingUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";
import { FindingDetail } from "./FindingDetail";

export function FindingPage() {
  const id = usePathIds("/ui/findings")[0] ?? "";
  return (
    <>
      <Crumbs items={[{ label: "Findings", href: "/ui/findings" }, { label: `Finding ${id}` }]} list="findings" base="/ui/findings" id={id} urlOf={findingUrl} />
      {/^\d+$/.test(id) ? <FindingDetail id={id} /> : id && <Empty>A finding&apos;s address ends in its number. There is none called “{id}”.</Empty>}
    </>
  );
}
