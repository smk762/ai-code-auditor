"use client";
import { Pager } from "@/components/Pager";
import { Card, StaleNote } from "@/components/ui";
import type { Json } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { cameBackAs } from "../fmt";
import { Table, Tag } from "../parts";

type Activity = Json<"/audit/trust/activity.json">;
const LIMIT = 10;

function CameBack({ evidence }: { evidence: string }) {
  const { pack, text } = cameBackAs(evidence);
  return pack ? <a href={packUrl(pack)}>{text}</a> : <>{text}</>;
}

export function Recurrences({ of: d, error, offset, go }: { of: Activity; error: string; offset: number; go: (o: number) => void }) {
  return (
    <Card title="Packs that came back" hint={<>
      Resolved packs whose issue came back. <b>Disputed</b>: the pack was closed without a patch as already handled and the scanner still reports it, or
      the re-report was itself closed wontfix (already fixed, duplicate, false positive). <b>Regressed</b>: a fix that didn&apos;t hold. Matching is by
      file and title wording, so some pairs are two different issues in one file.
      {d.recurrences_total > d.recurrences.length && ` Listed: ${int(d.recurrences.length)} of ${int(d.recurrences_total)}.`}
    </>}>
      <StaleNote error={error} />
      <Table id="recur" heads={["Kind", "Repo", "Resolved pack", "Came back as", "Resolved"]} rows={d.recurrences.slice(offset, offset + LIMIT)} empty="No resolved pack has come back."
        cells={(e) => [<Tag key="" tone={e.kind === "regressed" ? "warn" : ""}>{e.kind}</Tag>, e.repo,
          <div key="" className="long"><a href={packUrl(e.pack_id)}>{e.title}</a><div className="muted mono source">{e.path}</div>{e.resolve_note && <div className="muted">{e.resolve_note}</div>}</div>,
          <div key="" className="long"><CameBack evidence={e.evidence} /></div>, <span key="" className="nowrap" title={e.resolved_at}>{ago(e.resolved_at)}</span>]} />
      <Pager offset={offset} limit={LIMIT} total={d.recurrences.length} go={go} />
    </Card>
  );
}
