"use client";
import { ExtLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { Bars } from "@/components/marks";
import { StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, money } from "@/lib/format";
import { neutral } from "@/lib/palette";
import { pct1, prName, sha } from "./fmt";
import { Bar, BoundsBar, Code, Codes, Expires, On, PrLink, RankBadges, Tag } from "./parts";

type Ranks = Json<"/audit/trust/ranks.json">;
type Unit = Ranks["units"][number];
const KIND: Record<string, string> = { revert: "reverted", harm_label: "fix-forward labelled harmful" };

const prOf = (x: Unit["recent"][number]) => (x.url ? prName(x.url) : `${x.repo}#${x.pr ?? "?"}`);
const RECENT: Column<Unit["recent"][number]>[] = [
  { key: "at", label: "When", render: (x) => <On iso={x.at} /> },
  { key: "pr", label: "PR", value: prOf, render: (x) => <ExtLink href={x.url}>{prOf(x)}</ExtLink> },
  { key: "outcome", label: "Outcome", render: (x) => x.outcome },
  { key: "who", label: "Who", render: (x) => x.who },
  { key: "codes", label: "Why not", value: (x) => x.codes.map((k) => `${k.code}: ${k.text}`).join("\n"), render: (x) => (x.codes.length ? <Codes codes={x.codes} /> : "—") },
];
const COST: Column<Unit["cost"]["rows"][number]>[] = [
  { key: "action_type", label: "Work", render: (x) => <>{x.action_type}{x.is_estimate && <>{" "}<Tag title="interactive work is priced at the mean pack-loop session of the same model and tier: an order of magnitude, not a bill">estimated</Tag></>}</> },
  { key: "model", label: "Model", render: (x) => <Code>{x.model ?? "—"}</Code> },
  { key: "n", label: "n", num: true, render: (x) => int(x.n) },
  { key: "resolved", label: "Resolved", num: true, render: (x) => int(x.resolved) },
  { key: "usd_per_success", label: "$ per success", num: true, value: (x) => (x.is_estimate ? x.estimate_per_success : x.usd_per_success),
    render: (x) => (!x.is_estimate ? money(x.usd_per_success) : x.estimate_per_success == null ? "—" : `~${money(x.estimate_per_success)}`) },
  { key: "tokens_per_success", label: "Tokens per success", num: true, render: (x) => (x.tokens_per_success == null ? "—" : int(x.tokens_per_success)) },
];

/** "claude-code:opus/LOW" → its agent and tier. The tier is what follows the last slash. */
export function splitUnit(unit: string) {
  const i = unit.lastIndexOf("/");
  return { agent: unit.slice(0, Math.max(0, i)), tier: unit.slice(i + 1) };
}

function Toward({ c, labelPage }: { c: Unit; labelPage: string }) {
  const { run: r, next: nx, effectiveness: e } = c;
  const m = r.maturing;
  return (
    <>
      <h3>Toward {nx.rank ?? "nothing higher"}</h3>
      {!nx.rank ? <p>{nx.keeps}</p> : !nx.needs.length ? <p>Nothing left: its record earns {nx.rank}.</p> : (
        <ol className="needs">{nx.needs.map((x) => <li key={x.code}>{x.text}{x.code === "harm_labels" && <> (<a href={labelPage}>label them</a>)</>}</li>)}</ol>
      )}
      <Bar fraction={nx.progress.fraction} label={`harm run: ${int(r.run)} of ${int(r.n)} mature verified PRs with no harm`} />
      <ul>
        <li>
          {int(m.count)} PR(s) still maturing ({int(m.mature_days)} days after merge)
          {m.oldest_matures_at && <>; the oldest matures <Expires iso={m.oldest_matures_at} /> (<On iso={m.oldest_matures_at} />)</>}
          {!!m.prs.length && <>: {m.prs.slice(0, 8).map((x, i) => <span key={x.pr ?? i}>{i > 0 && ", "}<PrLink url={x.pr} /></span>)}{m.prs.length > 8 && ` +${int(m.prs.length - 8)}`}</>}
        </li>
        <li>{int(r.candidates.count)} fix-forward(s) waiting for a person&apos;s harm label{!!r.candidates.count && <>: <a href={r.candidates.page}>label them</a></>}</li>
        <li>
          {int(r.prs)} verified PR(s) observed, {int(r.harms)} harm event(s), {int(r.unproven)} without validate_patch evidence (not counted)
          {!!r.not_counted && `, ${int(r.not_counted)} not verified or not observable (never count)`}
        </li>
        <li>
          Effectiveness: {e.verdict === "short" ? `${int(e.packs)} of the ${int(e.min_sample)} verified packs effectiveness needs before it is judged`
            : <>{int(e.came_back)} of {int(e.packs)} packs came back ({pct1(e.rate)}); 95% bounds {pct1(e.lower)}–{pct1(e.upper)} vs the tolerance {pct1(e.tolerance)}: <Code>{e.verdict}</Code></>}
        </li>
      </ul>
      <Bar fraction={e.sample_fraction} label={`effectiveness sample: ${int(e.packs)} of ${int(e.min_sample)} packs`} />
      {!!e.packs && <BoundsBar of={e} />}
    </>
  );
}

function LastHarm({ of: h }: { of: Unit["last_harm"] }) {
  if (!h) return <p className="muted">Nothing has broken its run.</p>;
  return (
    <p>
      <PrLink url={h.pr} />, merged <On iso={h.at} />: {KIND[h.kind] ?? h.kind}. {h.why}
      {h.labelled_by && <> Labelled by {h.labelled_by} <On iso={h.labelled_at} />.</>}
      {!!h.reverts?.length && <> Revert commit(s): {h.reverts.slice(0, 3).map((x, i) => <span key={x}>{i > 0 && ", "}<Code>{sha(x, 9)}</Code></span>)}.</>}
    </p>
  );
}

const ranked = (of: Record<string, number>) => Object.entries(of).sort((a, b) => b[1] - a[1])
  .map(([k, n]) => ({ key: k, label: k, value: n, token: neutral(), amount: int(n) }));

export function UnitDetail({ unit }: { unit: string }) {
  const { agent, tier } = splitUnit(unit);
  const { data, error } = useApi("/audit/trust/ranks.json", { query: { agent, tier } }, { skip: !agent });
  if (!data) return agent ? <Waiting error={error} /> : <p className="muted">No such unit.</p>;
  const c = data.units.find((u) => u.unit === unit);
  if (!c) return <p className="muted">No unit <Code>{unit}</Code>.</p>;
  return (
    <div className="detail">
      <StaleNote error={error} />
      <h2><Code>{c.agent}</Code> in {c.tier}</h2>
      <h3>Rank and why</h3>
      <p><Code>{c.rank}</Code><RankBadges of={c.badges} />{c.since && <span className="muted"> since <On iso={c.since} /></span>}: {c.reason}</p>
      <Toward c={c} labelPage={data.harm_label_page} />
      <h3>What broke the last run</h3>
      <LastHarm of={c.last_harm} />
      <h3>What it unlocks now</h3>
      <ul>{c.unlocks.lines.map((l) => <li key={l}>{l}</li>)}</ul>
      <h3>Recent merges and refusals</h3>
      {!c.recent.length ? <p className="muted">No merge-route answer or merge outside the route for this unit yet.</p> : (
        <DataTable label="Merges and refusals" columns={RECENT} rows={c.recent} empty="" />
      )}
      <h3>Cost <Tag>{c.cost.note}</Tag></h3>
      {!c.cost.rows.length ? <p className="muted">{data.cost.missing || "No priced work for this agent in this tier in the cost window."}</p> : (
        <DataTable label="Cost per success" columns={COST} rows={c.cost.rows} empty="" />
      )}
      <h3>Before records (doesn&apos;t count)</h3>
      <p>{c.prior ? <><Tag>prior: never added in</Tag> {c.prior.text}</> : <span className="muted">none</span>}</p>
      {!!Object.keys(c.by_repo).length && (
        <>
          <h3>Where the work was (shown, never gated on)</h3>
          <div className="split even" id="unit-where">
            <div><div className="muted">By repo</div><Bars rows={ranked(c.by_repo)} /></div>
            {!!Object.keys(c.by_class).length && <div><div className="muted">By finding class</div><Bars rows={ranked(c.by_class)} /></div>}
          </div>
        </>
      )}
    </div>
  );
}
