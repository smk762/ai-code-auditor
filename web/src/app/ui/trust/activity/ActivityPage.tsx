"use client";
import { ExtLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { Card, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { cameBackAs, sha } from "../fmt";
import { Code, NotYet, On, Table, Tag } from "../parts";
import { useSection } from "../sections";

type Activity = Json<"/audit/trust/activity.json">;
type Pr = NonNullable<Activity["agent_prs"]>["prs"][number];
const LIMIT = 10;
const START = { back: "0", prs: "0" }; // each list's offset

function CameBack({ evidence }: { evidence: string }) {
  const { pack, text } = cameBackAs(evidence);
  return pack ? <a href={packUrl(pack)}>{text}</a> : <>{text}</>;
}

function Recurrences({ of: d, offset, go }: { of: Activity; offset: number; go: (o: number) => void }) {
  return (
    <Card title="Packs that came back" hint={<>
      Resolved packs whose issue came back. <b>Disputed</b>: the pack was closed without a patch as already handled and the scanner still reports it, or
      the re-report was itself closed wontfix (already fixed, duplicate, false positive). <b>Regressed</b>: a fix that didn&apos;t hold. Matching is by
      file and title wording, so some pairs are two different issues in one file.
      {d.recurrences_total > d.recurrences.length && ` Listed: ${int(d.recurrences.length)} of ${int(d.recurrences_total)}.`}
    </>}>
      <Table id="recur" heads={["Kind", "Repo", "Resolved pack", "Came back as", "Resolved"]} rows={d.recurrences.slice(offset, offset + LIMIT)} empty="No resolved pack has come back."
        cells={(e) => [<Tag key="" tone={e.kind === "regressed" ? "warn" : ""}>{e.kind}</Tag>, e.repo,
          <div key="" className="long"><a href={packUrl(e.pack_id)}>{e.title}</a><div className="muted mono source">{e.path}</div>{e.resolve_note && <div className="muted">{e.resolve_note}</div>}</div>,
          <div key="" className="long"><CameBack evidence={e.evidence} /></div>, <span key="" className="nowrap" title={e.resolved_at}>{ago(e.resolved_at)}</span>]} />
      <Pager offset={offset} limit={LIMIT} total={d.recurrences.length} go={go} />
    </Card>
  );
}

/** The server's record credits an agent; what the PR's own text claims is shown, never counted. */
function Who({ of: p }: { of: Pr }) {
  if (p.attribution === "verified") return <Code>{p.agent}</Code>;
  const claimed = (p.claimed_agents ?? []).join(", ");
  return <span className="muted" title={p.attribution_problem ?? undefined}>{claimed && `claimed by ${claimed}, `}not verified{p.attribution === "before_record" && " (before the record)"}</span>;
}

function FollowUps({ of: p }: { of: Pr }) {
  if (!p.observed) return <span className="muted">no mirror</span>;
  const reverts = p.reverts ?? [], fixes = p.fixes ?? [];
  if (!reverts.length && !fixes.length) return <span className="muted">none{!p.mature && " yet"}</span>;
  return <>{reverts.map((s) => <span key={s}><Tag tone="warn">revert {sha(s, 8)}</Tag> </span>)}{fixes.map((s) => <span key={s}><Tag>fix {sha(s, 8)}</Tag> </span>)}</>;
}

function AgentPrs({ of: prs, offset, go }: { of: Activity["agent_prs"]; offset: number; go: (o: number) => void }) {
  if (!prs) return <Card title="Agent PRs"><p className="muted" id="prs">No PR list cached yet: run <Code>ai-audit trust --github</Code>.</p></Card>;
  const a = prs.attribution;
  return (
    <Card title="Agent PRs" hint={<>
      Merged PRs that fix audit packs: the body names a pack id, or the title fixes ai-code-auditor findings. A revert is a commit on the mirror&apos;s
      {" "}<Code>dev</Code> within {int(prs.mature_days)} days that reverts one of the PR&apos;s commits or names it. A fix-forward is a later <Code>fix…</Code> commit
      that names it. A PR counts for an agent only when that agent&apos;s own token validated its exact diff before it merged: {int(a.verified)} verified,
      {" "}{int(a.unverified)} not, {int(a.before_record)} merged before the record began, {int(a.pending)} not yet in the mirror.
      {prs.merged > prs.prs.length && ` Listed: the newest ${int(prs.prs.length)} of ${int(prs.merged)}.`}
    </>}>
      <Table id="prs" heads={["PR", "Merged", "Agent", "Follow-ups"]} rows={prs.prs.slice(offset, offset + LIMIT)} keyOf={(p) => `${p.repo}#${p.number}`} empty="No agent PRs found."
        cells={(p) => [<div key="" className="long"><ExtLink href={p.url}>{p.repo}#{p.number}</ExtLink> {p.title}</div>,
          <span key="" className="nowrap" title={p.merged_at ?? undefined}>{ago(p.merged_at)}</span>, <Who key="" of={p} />, <FollowUps key="" of={p} />]} />
      <Pager offset={offset} limit={LIMIT} total={prs.prs.length} go={go} />
    </Card>
  );
}

function Writes() {
  const { data: d, error } = useApi("/audit/actions.json");
  const callers = Object.entries(d?.by_caller ?? {});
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

function Flow({ of: flow }: { of: Activity["flow"] }) {
  const weeks = Object.entries(flow).reverse();
  const types = [...new Set(weeks.flatMap(([, w]) => [...Object.keys(w.new), ...Object.keys(w.gone)]))].sort();
  return (
    <Card title="Finding flow" hint="Per ISO week, findings new to a repo's scan and findings gone since its previous scan, by finding type (rewordings in the same file paired).">
      <Table id="flow" heads={["Week", ...types.flatMap((t) => [{ num: `${t} new` }, { num: `${t} gone` }])]} rows={weeks} keyOf={([w]) => w} empty="Needs two scans of a repo."
        cells={([w, f]) => [<Code key="">{w}</Code>, ...types.flatMap((t) => [int(f.new[t]), int(f.gone[t])])]} />
    </Card>
  );
}

export function ActivityPage() {
  const { state, set } = useUrlState(START);
  const { data: d, error } = useApi("/audit/trust/activity.json");
  useSection(!!d);
  const at = (s: string) => Math.max(0, Number(s) || 0);
  return (
    <div className="trust">
      <PageHead title="Activity" sub={<>What came back, what agents merged and who wrote{d && <> · measured <On iso={d.generated_at} /> · <a href="/audit/trust/activity.json">JSON</a></>}</>} />
      <div className="grid">
        {!d ? <div className="span-12"><NotYet error={error} /></div> : (
          <>
            {error && <div className="span-12"><StaleNote error={error} /></div>}
            <Recurrences of={d} offset={at(state.back)} go={(o) => set({ back: String(o) })} />
            <AgentPrs of={d.agent_prs} offset={at(state.prs)} go={(o) => set({ prs: String(o) })} />
          </>
        )}
        <Writes />
        {d && <Flow of={d.flow} />}
      </div>
    </div>
  );
}
