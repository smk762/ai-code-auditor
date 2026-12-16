"use client";
import "../findings.css";
import { Card, Empty, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";

type Dropped = Json<"/audit/dropped-findings.json">;
type Example = Dropped["drops"][number]["examples"][number];
const FILTERS = { repo: "", stage: "", reason: "" };

const STAGE: Record<string, string> = {
  response: "reading the model's reply", parse: "reading each item of the reply", suite: "checking suite-rule hits", dedupe: "removing repeats",
};
const REASON: Record<string, string> = {
  unparseable: "reply couldn't be read", not_an_object: "item wasn't an object", malformed_hit: "hit without a rule or path",
  convention_rule: "convention rule, not a finding", unknown_rule: "rule the catalogue doesn't describe", duplicate: "repeats another finding",
};

const exampleText = (x: Example) => [x.file && `${x.file}${x.line ? `:${x.line}` : ""}`, x.rule, x.title, x.unit, x.item, x.reply,
  x.duplicate_of && `repeats ${x.duplicate_of}`].filter(Boolean).join(" · ");
const counts = (rows: Dropped["drops"], key: "repo" | "stage" | "reason") =>
  rows.reduce<Record<string, number>>((a, r) => ({ ...a, [r[key]]: (a[r[key]] ?? 0) + r.count }), {});

export function DroppedPage() {
  const { data, error } = useApi("/audit/dropped-findings.json");
  const { state: f, set } = useUrlState(FILTERS);
  const head = (sub?: React.ReactNode) => <PageHead title="Dropped by the scan" sub={sub} />;
  if (!data) return <>{head()}{error.startsWith("404") ? <Empty>No scan has recorded its drops yet.</Empty> : <Waiting error={error} />}</>;
  const rows = data.drops.filter((r) => (!f.repo || r.repo === f.repo) && (!f.stage || r.stage === f.stage) && (!f.reason || r.reason === f.reason))
    .sort((a, b) => b.count - a.count);
  return (
    <div className="findings">
      {head(<>Newest scan: <a className="mono" href={runUrl(data.run_id)}>{data.run_id}</a> · {ago(data.at)}</>)}
      <StaleNote error={error} />
      <Card title="What each step kept" hint="Candidates the newest nightly scan didn't keep, and why. These are not findings and count nowhere else.">
        <div className="table-wrap"><table>
          <thead><tr><th>Step</th><th className="num">In</th><th className="num">Kept</th><th className="num">Dropped</th></tr></thead>
          <tbody>{Object.entries(data.stages).map(([s, c]) => (
            <tr key={s}><td>{s}{STAGE[s] && <span className="muted"> · {STAGE[s]}</span>}</td><td className="num">{int(c.in)}</td><td className="num">{int(c.kept)}</td><td className="num"><b>{int(c.dropped)}</b></td></tr>
          ))}</tbody>
        </table></div>
      </Card>
      <Card title="What was dropped">
        <div className="toolbar" role="group" aria-label="Filters">
          <Pick label="Repo" value={f.repo} onChange={(repo) => set({ repo })} options={counts(data.drops, "repo")} />
          <Pick label="Step" value={f.stage} onChange={(stage) => set({ stage })} options={counts(data.drops, "stage")} />
          <Pick label="Reason" value={f.reason} onChange={(reason) => set({ reason })} options={counts(data.drops, "reason")} names={REASON} />
        </div>
        {!rows.length ? <Empty>{data.drops.length ? "Nothing dropped matches these filters." : "Nothing dropped."}</Empty> : (
          <div className="table-wrap"><table>
            <thead><tr><th>Repo</th><th>Step</th><th>Reason</th><th className="num">Count</th><th>Examples</th></tr></thead>
            <tbody>{rows.map((r) => (
              <tr key={`${r.repo}:${r.stage}:${r.reason}`}>
                <td>{r.repo}</td><td>{r.stage}</td><td>{REASON[r.reason] ?? r.reason}</td><td className="num">{int(r.count)}</td>
                <td>{!r.examples.length ? "—" : (
                  <details><summary>{int(r.examples.length)} shown</summary><ul>{r.examples.map((x, i) => <li key={i} className="mono">{exampleText(x)}</li>)}</ul></details>
                )}</td>
              </tr>
            ))}</tbody>
          </table></div>
        )}
      </Card>
    </div>
  );
}
