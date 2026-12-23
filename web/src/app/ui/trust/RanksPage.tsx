"use client";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { AppLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Card, Empty, InfoTip, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural, rankLevel, tierLevel } from "@/lib/format";
import { epicNeeds, pct1 } from "./fmt";
import { Bar, BoundsBar, Code, Issue, RankBadges, Verdict } from "./parts";
import { TRUST_SECTIONS, unitHash, useMovedSections } from "./sections";
import { UnitDetail } from "./UnitDetail";

type Units = Json<"/audit/trust/units.json">;
type Gates = Json<"/audit/trust/gates.json">;

const unitUrl = (unit: string) => `/ui/trust?open=${encodeURIComponent(unit)}`;
const EFFECT: Record<string, string> = {
  short: "too few packs", below: "below tolerance", above: "above tolerance", unclear: "unclear",
};

type Unit = Units["units"][number];
/** The standings table's columns. A rank sorts by how much it allows, not by its name. */
const unitColumns = (panel: ListPanel): Column<Unit>[] => [
  { key: "agent", label: "Agent", render: (u) => <RowLink panel={panel} id={u.unit} className="mono nowrap">{u.agent}</RowLink> },
  { key: "tier", label: "Tier", term: "tier", first: "desc", sort: (u) => tierLevel(u.tier) },
  { key: "rank", label: "Rank", term: "rank", first: "desc", sort: (u) => rankLevel(u.rank), render: (u) => <><Code>{u.rank}</Code><RankBadges of={u.badges} /></> },
  { key: "run", label: "Harm run", term: "harm_run", first: "desc", sort: (u) => u.fraction,
    render: (u) => <Bar fraction={u.fraction} label={`${int(u.run)} / ${int(u.n)}${u.maturing ? ` · ${int(u.maturing)} maturing` : ""}`} /> },
  { key: "harms", label: "Harms", num: true, term: "harm", render: (u) => int(u.harms) },
  { key: "waiting_labels", label: "Waiting labels", num: true, term: "waiting_labels", render: (u) => int(u.waiting_labels) },
  { key: "verdict", label: "Effectiveness", term: "effectiveness", sort: (u) => (u.packs ? u.came_back / u.packs : null), search: (u) => EFFECT[u.verdict], render: (u) => (
    <div className="effect">
      {EFFECT[u.verdict] ?? u.verdict}
      <span className="muted"> · {u.verdict === "short" ? `${int(u.packs)} / ${int(u.min_sample)} packs` : `${int(u.came_back)} of ${int(u.packs)} came back`}</span>
      {!!u.packs && <BoundsBar mini of={u} />}
      {!!u.packs && <div className="muted nowrap" title="95% bounds against the tolerance">{pct1(u.lower)}–{pct1(u.upper)} vs {pct1(u.tolerance)}</div>}
    </div>
  ) },
  { key: "blocker", label: "Next", info: "What still stands between the unit and the next rank, in the server's words.", value: (u) => (u.next_rank ? `${u.next_rank}: ${u.blocker ?? ""}` : null),
    search: (u) => (!u.next_rank ? "nothing higher" : !u.blocker ? "its record earns" : null), render: (u) => (
    <div className="next">
      {!u.next_rank ? <span className="muted">nothing higher</span>
        : !u.blocker ? <>its record earns {u.next_rank}</>
        : <><span className="muted">for {u.next_rank}:</span> {u.blocker}{u.blockers > 1 && <span className="muted"> +{u.blockers - 1} more</span>}</>}
    </div>
  ) },
];

/** What a person comes here to learn first: do the gates pass, who may merge, and what holds the rest back. */
function Standing({ units, gates, gatesError }: { units: Units | undefined; gates: Gates | undefined; gatesError: string }) {
  const read = gates?.gates.filter((g) => g.status === "fail") ?? [];
  const failing = read.filter((g) => !g.informational);
  const exit = gates?.exit;
  const s = gates?.summary;
  const left = exit && epicNeeds(exit, s?.pending ?? 0);
  const merging = units?.units.filter((u) => u.may_merge || u.merge_by_grant) ?? [];
  return (
    <section className="card" aria-label="Where things stand">
      <dl className="standing">
        <dt>Gates</dt>
        <dd>
          {gates && <StaleNote error={gatesError} />}
          {gatesError && !gates ? <span className="err">Could not load the gates: {gatesError}</span> : !gates ? <span className="muted">Loading…</span>
            : !s ? <>Not evaluated yet: <Code>ai-audit eval trust</Code> takes the first reading.</> : (
              <>
                <AppLink href="/ui/trust/gates#gates">{int(s.pass)} pass · {int(s.fail)} fail · {int(s.insufficient)} need data · {int(s.pending)} not built</AppLink>
                {read.length > failing.length && <span className="muted"> · {plural(read.length - failing.length, "information-only gate")} below target</span>}
                {exit && <div>Epic <Issue n={64}>#64</Issue>: {exit.met ? <span className="status ok">done</span> : `not done, it still needs ${left}`}</div>}
                {failing.map((g) => (
                  <div key={g.id}>
                    <Verdict state="fail" /> {g.description}
                    {g.suspends_on_fail && <span className="status critical"> suspends all merging</span>}
                  </div>
                ))}
              </>
            )}
        </dd>
        {units && (
          <>
            <dt>May merge</dt>
            <dd>
              {merging.length ? merging.map((u, i) => (
                <span key={u.unit}>{i > 0 && ", "}<Code>{u.unit}</Code>{!u.may_merge && " (by grant)"}</span>
              )) : "No agent in any tier: every PR waits for a person."}
              {" "}· <AppLink href="/ui/trust/policy/merge-grants">{plural(units.grants_live, "live grant")}</AppLink>
            </dd>
            <dt>Holding back</dt>
            <dd>
              <AppLink href="/ui/trust/policy#overrides">{plural(units.suspensions_active, "suspension")}</AppLink>
              {" "}· <a href={units.harm_label_page}>{plural(units.pending_harm_candidates, "fix-forward")} waiting for a harm label</a>
              {" "}({int(units.pending_harm_candidates_verified)} on verified PRs, which hold a promotion back)
            </dd>
          </>
        )}
      </dl>
    </section>
  );
}

export function RanksPage() {
  useMovedSections(TRUST_SECTIONS);
  const { data, error } = useApi("/audit/trust/units.json");
  const gates = useApi("/audit/trust/gates.json");
  const panel = useListPanel("trust-units", data?.units.map((u) => u.unit), unitUrl);

  const router = useRouter();
  useEffect(() => { // an old link to one unit's part opens its panel
    const unit = data?.units.find((u) => unitHash(u.unit) === window.location.hash);
    if (unit) router.replace(unitUrl(unit.unit));
  }, [data, router]);

  const p = data?.policy;
  const quiet = data ? [...new Set(data.no_history.map((c) => c.agent))].filter((a) => !data.units.some((u) => u.agent === a)) : [];
  return (
    <div className="trust">
      <PageHead title="Agent trust" sub={data && (
        <>
          State refreshed {data.refreshed_at ? ago(data.refreshed_at) : "never"}
          {!data.state_has_ranks && " (the stored state is from before ranks: the nightly refresh writes the first)"}
          {" "}· <a href="/audit/trust/ranks.json">JSON</a>
        </>
      )} />
      <div className="grid">
        <div className="span-12"><Standing units={data} gates={gates.data} gatesError={gates.error} /></div>
        <Card title="Where each agent stands" term="rank"
          info={p && (
            <>
              An agent has a rank in each risk tier: <Code>report</Code> (findings only), <Code>pr</Code> (opens PRs a person merges) or
              {" "}<Code>merge</Code> (the server merges on green CI). The ceiling now is <Code>{p.ceiling}</Code>. Merge needs a harm run
              of {Object.entries(p.earn).map(([t, n]) => `${t} ${int(n)}`).join(", ")} and effectiveness on {int(p.effectiveness.min_sample)}+ packs.
            </>
          )}
          hint={p && <>One row per agent and risk tier; the ceiling<InfoTip term="ceiling" /> now is <Code>{p.ceiling}</Code>. Open a row for the reason, what is left and what broke the last run.</>}>
          {data && <StaleNote error={error} />}
          {!data ? <Waiting error={error} /> : !data.units.length ? <Empty>No unit has a history, a grant, a pin or a suspension yet.</Empty> : (
            <DataTable id="units" tableClass="rows" label="Agents" columns={unitColumns(panel)} rows={data.units} keyOf={(u) => u.unit} row={(u) => rowProps(panel, u.unit)} order={panel.order} />
          )}
          {!!quiet.length && p && (
            <p className="hint">No history in any tier: {quiet.map((a, i) => <span key={a}>{i > 0 && ", "}<Code>{a}</Code></span>)} (each at <Code>{p.default}</Code>, the default).</p>
          )}
          <p className="hint">
            The rank is what <Code>/audit/autonomy/decide</Code> answers for a change in that tier alone; the run toward the next rank is the
            nightly state&apos;s. The rules: <AppLink href="/ui/trust/policy">the trust policy</AppLink>. Cost per success:
            {" "}<a href="/ui/cost">cost efficiency</a> (cost never moves a rank). The same answer without the page:
            {" "}<Code>GET /audit/trust/ranks.json?agent=&amp;tier=</Code> or <Code>ai-audit trust status [--agent A] [--tier T]</Code>.
          </p>
        </Card>
      </div>
      <SidePanel panel={panel} label="Agent in a tier" full={null}>{(unit) => <UnitDetail unit={unit} />}</SidePanel>
    </div>
  );
}
