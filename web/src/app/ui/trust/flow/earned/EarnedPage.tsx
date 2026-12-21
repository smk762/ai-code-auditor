"use client";
import { AppLink } from "@/components/AppLink";
import { Card, Empty, PageHead, StaleNote } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, plural } from "@/lib/format";
import { NotYet } from "../../parts";
import { Logo } from "../FlowPage";
import { harnessOf, modelOf, providerOf, TIERS } from "../layout-flow";
import "../flow.css";
import "./earned.css";

type Data = Json<"/audit/trust/earned.json">;
type Unit = Data["units"][number];

/** Each part of a unit's merged PRs, in the order the bar draws them: first what counts toward the rank. */
const PARTS = [
  { key: "run", words: "in the clean run", cls: "run" },
  { key: "pending", words: "still maturing", cls: "pending" },
  { key: "unproven", words: "unproven", cls: "unproven" },
  { key: "earlier", words: "before the last harm", cls: "earlier" },
  { key: "harms", words: "harmful", cls: "harm" },
] as const;

function Bar({ u, scale, days }: { u: Unit; scale: number; days: number }) {
  const at = (n: number) => `${(n / scale) * 100}%`;
  return (
    <div className={`earned-bar tier-${u.tier}`} role="img" aria-label={`${PARTS.map((p) => `${u[p.key]} ${p.words}`).join(", ")}${u.pending ? ` (maturing means merged in the last ${days} days)` : ""}; merge asks for a run of ${u.needs}`}>
      {PARTS.map((p) => !!u[p.key] && <i key={p.key} className={p.cls} style={{ width: at(u[p.key]) }} />)}
      <b className="need" style={{ left: at(u.needs) }} title={`The run merge asks for: ${u.needs}`} />
    </div>
  );
}

function Tier({ tier, units, days }: { tier: string; units: Unit[]; days: number }) {
  const scale = Math.max(1, ...units.map((u) => Math.max(u.needs, u.prs)));
  return (
    <section className="earned-tier">
      <h3><i className={`tier-${tier}`} />{tier}<span className="faint"> · bars end at {int(scale)} PRs; the line is the run merge asks for in this tier</span></h3>
      {units.map((u) => (
        <div className="earned-row" key={u.agent} data-unit={`${u.agent}/${u.tier}`}>
          <svg width="28" height="28" viewBox="0 0 28 28" aria-hidden="true"><Logo of={providerOf(modelOf(u.agent))} x={0} y={0} /></svg>
          <div className="who"><b>{modelOf(u.agent)}</b><span className="faint"> {harnessOf(u.agent)} · rank {u.rank}</span></div>
          <Bar u={u} scale={scale} days={days} />
          <div className="sum"><b>{int(u.run)}</b> of {int(u.needs)} clean · {int(u.pending)} maturing{u.harms ? <span className="bad"> · {plural(u.harms, "harm")}</span> : null}</div>
        </div>
      ))}
    </section>
  );
}

function Numbers({ units, days }: { units: Unit[]; days: number }) {
  return (
    <div className="table-wrap">
      <table className="rows" id="earned-rows">
        <thead><tr><th>Agent</th><th>Tier</th><th>Rank</th><th className="num">Merged PRs</th><th className="num">Clean run</th><th className="num">Run asked</th><th className="num">Merged in last {days} days (maturing)</th><th className="num">Unproven</th><th className="num">Before last harm</th><th className="num">Harmful</th></tr></thead>
        <tbody>
          {units.map((u) => (
            <tr key={`${u.agent}/${u.tier}`}>
              <td className="mono">{u.agent}</td><td>{u.tier}</td><td>{u.rank}</td>
              <td className="num">{int(u.prs)}</td><td className="num">{int(u.run)}</td><td className="num">{int(u.needs)}</td>
              <td className="num">{int(u.pending)}</td><td className="num">{int(u.unproven)}</td><td className="num">{int(u.earlier)}</td><td className="num">{int(u.harms)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function EarnedPage() {
  const { data: d, error } = useApi("/audit/trust/earned.json");
  return (
    <div className="trust">
      <PageHead title="Trust earned" sub={d && <>Every merged PR on record, not just this week · from the autonomy state · <a href="/audit/trust/earned.json">JSON</a></>} />
      <div className="grid">
        <Card title="Work claimed is not trust earned">
          <div className="earned-split">
            <div>
              <h4>Claimed <span className="faint">· <AppLink href="/ui/trust/flow">the Flow tab</AppLink></span></h4>
              <p>How much work an agent was handed, and how it ended: packs taken in the range you pick there (a day or a week), counted as soon as they are claimed. A fast agent running in a loop can lead it by a wide margin.</p>
            </div>
            <div>
              <h4>Earned <span className="faint">· this tab</span></h4>
              <p>What an agent has proved, over its whole record. Only a merged PR that was checked, has sat through the maturing period and did no harm counts. A run of them earns a rank; a harmful one starts the run again. This is what decides who may merge.</p>
            </div>
          </div>
          <p className="hint">The two tabs span different time: a short range of claims against every merged PR on record. A PR merged in the last {d ? d.mature_days : 7} days is still maturing, so those PRs are the same week the Flow tab shows (“this week” on each row). A model that took a burst of work this week can lead the Flow tab and still hold a short clean run here. The rank follows this tab.</p>
        </Card>
        <Card title="Merged PRs by what they count for" hint="Solid is the clean run that earns rank. Striped PRs are still maturing and will count if they stay clean. Grey ones are unproven or came before a harm and no longer count. Red ones did harm.">
          {d && <StaleNote error={error} />}
          {!d ? <NotYet error={error} /> : !d.units.length ? <Empty>No agent has a merged PR on record.</Empty> : (
            <>
              {TIERS.map((t) => {
                const rows = d.units.filter((u) => u.tier === t).sort((a, b) => b.run - a.run || b.prs - a.prs);
                return rows.length ? <Tier key={t} tier={t} units={rows} days={d.mature_days} /> : null;
              })}
              <p className="hint flow-key">
                <span><i className="e-run" />clean run</span><span><i className="e-pending" />merged this week, maturing</span><span><i className="e-unproven" />unproven</span>
                <span><i className="e-earlier" />before the last harm</span><span><i className="e-harm" />harmful</span>
              </p>
              {!!d.unnamed_prs && <p className="hint">Not drawn: {plural(d.unnamed_prs, "merged PR")} no agent token named.</p>}
            </>
          )}
        </Card>
        {d && !!d.units.length && <Card title="The same numbers"><Numbers units={d.units} days={d.mature_days} /></Card>}
      </div>
    </div>
  );
}
