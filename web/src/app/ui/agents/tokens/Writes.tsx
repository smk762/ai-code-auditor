"use client";
import { Card, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { int } from "@/lib/format";
import { Code, Table } from "../../trust/parts";
import { useSection } from "../../trust/sections";

/** Every write request, refused ones included. Its own request, so it shows without the tokens list's credential. */
export function Writes() {
  const { data: d, error } = useApi("/audit/actions.json");
  const callers = Object.entries(d?.by_caller ?? {});
  useSection(!!d || !!error);
  return (
    <Card title="Write requests" hint={<>
      Every request that changes state, refused ones included, is one line in an append-only log (<Code>reports/api_actions.jsonl</Code>): route, ids, how
      the caller authenticated, status and a request id that pack histories carry. Never the token or the request body.
    </>}>
      <div id="actions" />
      {!d ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <div className="facts">
            <span>{int(d.requests)} write requests in {int(d.days)} days</span>
            {!!callers.length && <span className="muted">by caller: {callers.map(([c, n]) => `${c} ${int(n)}`).join(" · ")}</span>}
          </div>
          <Table heads={["Day", "Refused route (4xx)", { num: "Refused" }]} rows={d.refused} empty="No refused requests."
            cells={(x) => [<span key="" className="nowrap">{x.day}</span>, <Code key="">{x.route}</Code>, int(x.count)]} />
        </>
      )}
    </Card>
  );
}
