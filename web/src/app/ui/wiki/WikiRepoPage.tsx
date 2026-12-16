"use client";
import { useEffect } from "react";
import { Crumbs } from "@/components/Crumbs";
import { Empty, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { wikiUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";

/** A repo's wiki has no page of its own: its address leads to its first page. */
export function WikiRepoPage() {
  const repo = usePathIds("/ui/wiki")[0] ?? "";
  const { data, error } = useApi("/audit/wiki");
  const first = data?.repos.find((r) => r.repo === repo)?.pages[0]?.slug;
  useEffect(() => { if (first) window.location.replace(wikiUrl(repo, first) + window.location.hash); }, [repo, first]);
  const why = data?.missing.find((m) => m.repo === repo)?.reason;
  return (
    <>
      <Crumbs items={[{ label: "Wiki", href: "/ui/wiki" }, { label: repo }]} />
      {!data || first ? <Waiting error={first ? "" : error} /> : <Empty>No wiki for {repo}{why && `: ${why}`}.</Empty>}
    </>
  );
}
