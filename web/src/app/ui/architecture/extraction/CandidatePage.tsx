"use client";
import { Crumbs } from "@/components/Crumbs";
import { usePathIds } from "@/lib/location";
import { candidateUrl } from "../parts";
import { CandidateDetail } from "./CandidateDetail";

const BASE = "/ui/architecture/extraction";

export function CandidatePage() {
  const id = usePathIds(BASE)[0] ?? "";
  return (
    <>
      <Crumbs items={[{ label: "Extraction", href: BASE }, { label: id }]} list="extraction" base={BASE} id={id} urlOf={candidateUrl} />
      <CandidateDetail id={id} />
    </>
  );
}
