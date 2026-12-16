"use client";
import { type FormEvent, useRef, useState } from "react";
import { ExtLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { Card, PageHead, StaleNote, Waiting } from "@/components/ui";
import { get, type Json, useApi } from "@/lib/api";
import { copyFrom, copyLater } from "@/lib/clipboard";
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

type Opened = Json<"/audit/prs/opened.json">;
type OpenedRow = Opened["records"][number];

/** The record of who opened a PR. Registering copies a line that fetches the instruction; the POST takes the agent's token. */
function OpenedPrs() {
  const { data, error } = useApi("/audit/prs/opened.json");
  const [repo, setRepo] = useState("");
  const [pr, setPr] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  const turn = useRef(0); // a later request or an edit to the form makes an earlier answer stale
  const [hand, setHand] = useState<{ instruction: string; prompt: string; error: string; copied: boolean } | null>(null);
  const n = Number(pr);
  const ready = repo.trim() !== "" && Number.isInteger(n) && n >= 1;
  const edit = (set: (v: string) => void) => (v: string) => { turn.current++; setHand(null); set(v); };

  async function copy(e: FormEvent) {
    e.preventDefault();
    const mine = ++turn.current;
    if (!ready) {
      setHand({ instruction: "", prompt: "", error: "Name the repo and the PR number.", copied: false });
      return;
    }
    const job = get("/audit/prs/opened/handoff", { query: { repo: repo.trim(), pr: n } });
    // an edit to the form while this is fetched makes it stale: fail the clipboard write rather than copy the old line
    const copying = copyLater(job.then((h) => { if (turn.current !== mine) throw new Error("stale"); return h.instruction; }));
    try {
      const got = await job;
      const copied = await copying;
      if (turn.current === mine) setHand({ instruction: got.instruction, prompt: got.prompt, error: "", copied });
    } catch (err) {
      if (turn.current === mine) setHand({ instruction: "", prompt: "", error: err instanceof Error ? err.message : String(err), copied: false });
    }
  }

  return (
    <Card title="PRs opened" hint={<>
      An agent registers a PR it opened, with its own token. The server checks the PR is open against <Code>dev</Code> and
      keeps the first record: who, the head at that moment, and whether a pack backs it. A later call is logged and leaves
      the first record as it is. This does not merge the PR and does not change merge trust.
      {data && data.total > data.records.length && ` Showing the newest ${int(data.records.length)} of ${int(data.total)}.`}
      {!!data?.attempts && ` ${int(data.attempts)} later ${data.attempts === 1 ? "call was" : "calls were"} logged.`}
    </>}>
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <Table id="opened" heads={["PR", "Opened", "Agent", "Head", "Backed by"]} rows={data.records} keyOf={(p: OpenedRow) => `${p.repo}#${p.pr}`}
            empty="No agent has registered a PR yet."
            cells={(p) => [<span key="" className="mono">{p.repo}#{p.pr}</span>,
              <span key="" className="nowrap" title={p.at}>{ago(p.at)}</span>, <Code key="">{p.agent}</Code>,
              <Code key="">{sha(p.head, 12)}</Code>, p.pack_backed ? "pack" : "feature"]} />
          <form className="handoff" onSubmit={(e) => void copy(e)}>
            <p className="hint">Copy a line for the agent that opened the PR. It fetches the instruction, then calls the route with its own token.</p>
            <div className="row">
              <label>Repo <input value={repo} size={18} aria-label="Repo" onChange={(e) => edit(setRepo)(e.target.value)} /></label>
              <label>PR <input value={pr} size={6} inputMode="numeric" aria-label="PR number" onChange={(e) => edit(setPr)(e.target.value)} /></label>
              <button type="submit" className="primary" disabled={!ready}>Copy the instruction</button>
            </div>
            {hand?.error && <p className="err" role="alert">{hand.error}</p>}
            {hand?.instruction && (
              <>
                <textarea ref={box} readOnly rows={2} value={hand.instruction} aria-label="Agent instruction" />
                <div className="row">
                  <button type="button" className="secondary" onClick={async () => { if (!box.current) return; const mine = turn.current; const copied = await copyFrom(box.current); if (turn.current === mine) setHand((h) => h && { ...h, copied }); }}>Copy</button>
                  <span className="muted" role="status">{hand.copied ? "Copied." : "Not copied yet: press Copy."}</span>
                </div>
                <details><summary>What the agent will read</summary><textarea readOnly rows={6} value={hand.prompt} aria-label="Full instructions" /></details>
              </>
            )}
          </form>
        </>
      )}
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
      <PageHead title="Activity" sub={<>What came back, what agents merged and which PRs they opened{d && <> · measured <On iso={d.generated_at} /> · <a href="/audit/trust/activity.json">JSON</a></>}</>} />
      <div className="grid">
        {!d ? <div className="span-12"><NotYet error={error} /></div> : (
          <>
            {error && <div className="span-12"><StaleNote error={error} /></div>}
            <Recurrences of={d} offset={at(state.back)} go={(o) => set({ back: String(o) })} />
            <AgentPrs of={d.agent_prs} offset={at(state.prs)} go={(o) => set({ prs: String(o) })} />
          </>
        )}
        <OpenedPrs />
        <Writes />
        {d && <Flow of={d.flow} />}
      </div>
    </div>
  );
}
