"use client";
import { type FormEvent, useRef, useState } from "react";
import { ExtLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { Card, PageHead, StaleNote, Waiting } from "@/components/ui";
import { get, type Json, useApi } from "@/lib/api";
import { copyFrom, copyLater } from "@/lib/clipboard";
import { ago, int } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { sha } from "../trust/fmt";
import { Code, NotYet, On, Table, Tag } from "../trust/parts";
import { useSection } from "../trust/sections";

type Activity = Json<"/audit/trust/activity.json">;
type Pr = NonNullable<Activity["agent_prs"]>["prs"][number];
const LIMIT = 10;
const START = { prs: "0" }; // the merged list's offset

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

function AgentPrList({ of: prs, offset, go }: { of: Activity["agent_prs"]; offset: number; go: (o: number) => void }) {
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
  // its table is drawn after its own answer, which may come after the page's: a link to it scrolls once it is there
  useSection((!!data || !!error) && typeof window !== "undefined" && window.location.hash === "#opened");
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
    const copying = copyLater(job.then((h) => h.instruction));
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

/** Merged agent PRs (from the trust report) and the PRs agents registered when they opened them: Pull requests' second tab. */
export function AgentPrsPage() {
  const { state, set } = useUrlState(START);
  const { data: d, error } = useApi("/audit/trust/activity.json");
  useSection(!!d || !!error);
  return (
    <div className="trust" id="agent-prs">
      <PageHead title="Agent PRs" sub={d ? <>merged, and registered when opened · measured <On iso={d.generated_at} /> · <a href="/audit/trust/activity.json">JSON</a></> : "merged, and registered when opened"} />
      <div className="grid">
        {!d ? <div className="span-12"><NotYet error={error} /></div> : (
          <>
            {error && <div className="span-12"><StaleNote error={error} /></div>}
            <AgentPrList of={d.agent_prs} offset={Math.max(0, Number(state.prs) || 0)} go={(o) => set({ prs: String(o) })} />
          </>
        )}
        <OpenedPrs />
      </div>
    </div>
  );
}
