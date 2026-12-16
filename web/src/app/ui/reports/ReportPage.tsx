"use client";
import { Crumbs } from "@/components/Crumbs";
import { Markdown } from "@/components/Markdown";
import { PageHead, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { int, when } from "@/lib/format";
import { useHashScroll } from "@/lib/hash";
import { usePathIds } from "@/lib/location";
import "./reports.css";

export function ReportPage() {
  const name = usePathIds("/ui/reports")[0] ?? "";
  const { data, error } = useApi("/audit/reports/{name}/view.json", { path: { name } }, { skip: !name });
  useHashScroll(!!data);
  return (
    <>
      <Crumbs items={[{ label: "Runs", href: "/ui/runs" }, { label: name }]} />
      <PageHead title={name} sub={data && `${int(data.bytes)} bytes · written ${when(data.modified_at)} · overwritten by each run`} />
      {!data ? <Waiting error={error} /> : <article className="card report"><Markdown html={data.html} /></article>}
    </>
  );
}
