"use client";
import { Bars } from "@/components/marks";
import { Card, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { int } from "@/lib/format";
import { series } from "@/lib/palette";
import { Code, Table } from "../../trust/parts";
import { useSection } from "../../trust/sections";

/** One count across a few names, most first, with each share of the whole in words. */
function Split({ title, of, total }: { title: string; of: Record<string, number>; total: number }) {
  const rows = Object.entries(of).sort((a, b) => b[1] - a[1]);
  if (!rows.length) return null;
  return (
    <div>
      <h3>{title}</h3>
      <Bars rows={rows.map(([name, n]) => ({ key: name, label: name, value: n, token: series(0), amount: <>{int(n)}{total > 0 && ` · ${Math.round((n / total) * 100)}%`}</> }))} />
    </div>
  );
}

/** Every write request, refused ones included. Its own request, so it shows without the tokens list's credential. */
export function Writes() {
  const { data: d, error } = useApi("/audit/actions.json");
  useSection(!!d || !!error);
  return (
    <Card title="Write requests" info={<>
      Every request that changes state, refused ones included, is one line in an append-only log (<Code>reports/api_actions.jsonl</Code>): route, ids, how
      the caller authenticated, status and a request id that pack histories carry. Never the token or the request body.
    </>} hint="Every request that changes state, by where it went and who sent it. The log keeps no reads.">
      <div id="actions" />
      {!d ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <div className="facts"><span>{int(d.requests)} write requests in {int(d.days)} days</span></div>
          <div className="writes">
            <Split title="By route" of={d.by_route} total={d.requests} />
            <Split title="By how the caller signed in" of={d.by_caller} total={d.requests} />
            <Split title="By where it came from" of={d.by_origin} total={d.requests} />
          </div>
          <h3 className="refused">Refused</h3>
          <Table heads={["Day", "Refused route (4xx)", { num: "Refused" }]} rows={d.refused} empty="No refused requests."
            cells={(x) => [<span key="" className="nowrap">{x.day}</span>, <Code key="">{x.route}</Code>, int(x.count)]} />
        </>
      )}
    </Card>
  );
}
