"use client";
import { type FormEvent, useRef, useState } from "react";
import { ExtLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { ChartRows } from "@/components/ChartCard";
import { DataTable, useTable } from "@/components/DataTable";
import { type Part, StackBar } from "@/components/StackBar";
import { Card, InfoTip, PageHead, StaleNote, Th, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { stackedBars } from "@/lib/charts";
import { neutral, series, status } from "@/lib/palette";
import { cellText, type Column, valueOf } from "@/lib/table";
import { agentTokens } from "../agents/agent";
import "./prs.css";
import { type Week, weeks } from "./weeks";
import { get, type Json, useApi } from "@/lib/api";
import { copyFrom, copyLater } from "@/lib/clipboard";
import { ago, int } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { sha } from "../trust/fmt";
import { Code, NotYet, On, Tag } from "../trust/parts";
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

/** Who the server credits each merged PR to, in a fixed order: a state's colour where it is one, each named under the bar. */
const CREDIT: Part[] = [
  { key: "verified", label: "verified", color: status("ok") }, { key: "unverified", label: "not verified", color: status("warn") },
  { key: "before_record", label: "before the record", color: neutral() }, { key: "pending", label: "not yet in the mirror", color: series(6) },
];
/** The per-week series for every PR no agent is credited with: not verified, before the record and not yet in the
 *  mirror together. Not the credit bar's "not verified", which is the first of the three alone. */
const NOT_VERIFIED = "no agent credited";

const PR: Column<Pr>[] = [
  { key: "pr", label: "PR", wide: true, value: (p) => `${p.repo}#${p.number}`, search: (p) => p.title, render: (p) => <div className="long"><ExtLink href={p.url}>{p.repo}#{p.number}</ExtLink> {p.title}</div> },
  { key: "merged_at", label: "Merged", term: "mature", render: (p) => <span className="nowrap" title={p.merged_at ?? undefined}>{ago(p.merged_at)}</span> },
  { key: "agent", label: "Agent", term: "verified_pr", value: (p) => (p.attribution === "verified" ? p.agent : null),
    search: (p) => (p.attribution === "verified" ? null : `${(p.claimed_agents ?? []).join(" ")} not verified`), render: (p) => <Who of={p} /> },
  { key: "follow_ups", label: "Follow-ups", info: "Commits on the mirror's dev branch after the merge that revert the PR or name it in a fix. \"No mirror\" means the repo's mirror has not seen the merge yet.",
    value: (p) => [...(p.reverts ?? []).map((s) => `revert ${sha(s, 8)}`), ...(p.fixes ?? []).map((s) => `fix ${sha(s, 8)}`)].join(" ") || null, render: (p) => <FollowUps of={p} /> },
];
const WEEK = (agents: string[]): Column<Week>[] => [
  { key: "week", label: "Week of" },
  ...agents.map((a): Column<Week> => ({ key: a, label: a, num: true, value: (w) => w.by[a] ?? 0 })),
  { key: "merged", label: "Merged", num: true },
  { key: "reverts", label: "Reverted", num: true, term: "harm" },
  { key: "fixes", label: "Fixed forward", num: true, term: "fix_forward" },
  { key: "maturing", label: "Still maturing", num: true, term: "mature" },
];

/** Merges per week, stacked by the agent the server credits, and under it the PRs of that week that were later
 *  reverted or fixed forward. Weeks are counted here from the PRs the report lists, so a partial list says so. */
function PerWeek({ prs, partial }: { prs: Pr[]; partial: string }) {
  const by = weeks(prs.map((p) => ({ at: p.merged_at, who: p.attribution === "verified" && p.agent ? p.agent : NOT_VERIFIED, reverted: !!p.reverts?.length, fixed: !!p.fixes?.length, mature: p.mature })));
  if (by.length < 1) return null;
  const agents = [...new Set(by.flatMap((w) => Object.keys(w.by)))].sort((a, b) => Number(a === NOT_VERIFIED) - Number(b === NOT_VERIFIED) || a.localeCompare(b));
  const colour = agentTokens(agents.filter((a) => a !== NOT_VERIFIED));
  const labels = by.map((w) => new Date(`${w.week}T00:00`).toLocaleDateString(undefined, { day: "numeric", month: "short" }));
  const followed = by.some((w) => w.reverts || w.fixes);
  return (
    <ChartRows
      rows={[
        { title: "Merged per week, by credited agent", height: 190, label: `Agent PRs merged per week over ${int(by.length)} weeks, stacked by the agent the server credits`,
          chart: stackedBars({ labels, format: int, series: agents.map((a) => ({ label: a, colour: colour[a] ?? neutral(), values: by.map((w) => w.by[a] ?? 0) })) }) },
        ...(followed ? [{
          title: <>Of those, later reverted<InfoTip term="harm" /> or fixed forward<InfoTip term="fix_forward" /></>,
          height: 120, label: "Merged agent PRs per week that were later reverted or fixed forward",
          chart: stackedBars({ labels, format: int, series: [
            // a PR that was reverted and also fixed forward is one PR: it is in the reverted part only
            { label: "reverted", colour: status("critical"), values: by.map((w) => w.reverts) }, { label: "fixed forward only", colour: status("warn"), values: by.map((w) => w.fixes - w.both) }] }),
        }] : []),
      ]}
      data={{ id: "weeks", title: "Agent PRs merged per week", columns: WEEK(agents), rows: by, keyOf: (w) => w.week, note: partial || "Every merged agent PR the report lists" }}>
      <p>Weeks start on Monday (UTC), by merge date.{partial && ` ${partial}`}</p>
    </ChartRows>
  );
}

function AgentPrList({ of: prs, offset, go }: { of: Activity["agent_prs"]; offset: number; go: (o: number) => void }) {
  // The page holds the whole list and shows ten of it: sorted and filtered across all of it, then cut into pages.
  // A new sort or word starts at the first page again, where its first rows are.
  const { shown, head, tools, none } = useTable(PR, prs?.prs ?? [], { label: "Agent PRs", changed: () => { if (offset) go(0); } });
  const at = offset < shown.length ? offset : 0; // an offset past the end (an old link, a shorter list): the first page
  const rows = shown.slice(at, at + LIMIT);
  if (!prs) return <Card title="Agent PRs"><p className="muted" id="prs">No PR list cached yet: run <Code>ai-audit trust --github</Code>.</p></Card>;
  const a = prs.attribution;
  const partial = prs.merged > prs.prs.length ? `Only the newest ${int(prs.prs.length)} of ${int(prs.merged)} merged PRs are listed, so older weeks are missing or short.` : "";
  return (
    <Card title="Agent PRs" info={<>
      Merged PRs that fix audit packs: the body names a pack id, or the title fixes ai-code-auditor findings. A revert is a commit on the mirror&apos;s
      {" "}<Code>dev</Code> within {int(prs.mature_days)} days that reverts one of the PR&apos;s commits or names it. A fix-forward is a later <Code>fix…</Code> commit
      that names it.
    </>} hint="Merged pull requests that fix audit packs, and who the server credits them to.">
      <div className="credit">
        <h3>Credit<InfoTip term="verified_pr" /></h3>
        <StackBar parts={CREDIT} counts={a} legend />
        <p className="hint">What these mean: not verified<InfoTip label="About not verified">No diff the server validated under an agent&apos;s token matches what was merged, so no agent is credited. What the PR&apos;s own text claims is shown in the list, never counted.</InfoTip>
          {" · "}before the record<InfoTip term="before_record" /></p>
      </div>
      <PerWeek prs={prs.prs} partial={partial} />
      {tools}
      <div className="table-wrap" id="prs">
        <table>
          <thead><tr>{PR.map((c) => <Th key={c.key} term={c.term} info={c.info} sort={head(c)}>{c.label}</Th>)}</tr></thead>
          <tbody>
            {rows.map((p) => (
              <tr key={`${p.repo}#${p.number}`}>{PR.map((c) => <td key={c.key} className={c.wide ? "longtext" : undefined}>{c.render ? c.render(p) : cellText(valueOf(c, p))}</td>)}</tr>
            ))}
            {!rows.length && <tr><td colSpan={PR.length} className="muted">{none ?? "No agent PRs found."}</td></tr>}
          </tbody>
        </table>
      </div>
      <Pager offset={at} limit={LIMIT} total={shown.length} go={go} />
      <div className="chart-foot"><p>{partial}</p><ViewData id="prs" title="Agent PRs" columns={PR} rows={prs.prs} keyOf={(p) => `${p.repo}#${p.number}`} note={partial || "Every merged agent PR the report lists, newest first"} label="View all as data" /></div>
    </Card>
  );
}

type Opened = Json<"/audit/prs/opened.json">;
type OpenedRow = Opened["records"][number];

const OPENED: Column<OpenedRow>[] = [
  { key: "pr", label: "PR", value: (p) => `${p.repo}#${p.pr}`, render: (p) => <span className="mono">{p.repo}#{p.pr}</span> },
  { key: "at", label: "Opened", render: (p) => <span className="nowrap" title={p.at}>{ago(p.at)}</span> },
  { key: "agent", label: "Agent", info: "The agent whose token made the call: the server reads it from the token, not from what the call says.", render: (p) => <Code>{p.agent}</Code> },
  { key: "head", label: "Head", info: "The commit at the tip of the PR's branch at the moment it was registered.", render: (p) => <Code>{sha(p.head, 12)}</Code> },
  { key: "pack_backed", label: "Backed by", info: "Pack: the PR fixes an audit pack. Feature: it is other work, with no pack behind it.", value: (p) => (p.pack_backed ? "pack" : "feature") },
];

type Handoff = "/audit/prs/opened/handoff" | "/audit/prs/audit/handoff";

/** Names a PR and copies the line that fetches *route*'s instruction for it. */
function HandoffForm({ route, hint }: { route: Handoff; hint: string }) {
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
    const job = get(route, { query: { repo: repo.trim(), pr: n } });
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
    <form className="handoff" onSubmit={(e) => void copy(e)}>
      <p className="hint">{hint}</p>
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
  );
}

/** The record of who opened a PR. Registering copies a line that fetches the instruction; the POST takes the agent's token. */
function OpenedPrs() {
  const { data, error } = useApi("/audit/prs/opened.json");
  // its table is drawn after its own answer, which may come after the page's: a link to it scrolls once it is there
  useSection((!!data || !!error) && typeof window !== "undefined" && window.location.hash === "#opened");
  return (
    <Card title="PRs opened" info={<>
      An agent registers a PR it opened, with its own token. The server checks the PR is open against <Code>dev</Code> and
      keeps the first record: who, the head at that moment, and whether a pack backs it. A later call is logged and leaves
      the first record as it is. This does not merge the PR and does not change merge trust.
    </>} hint={<>
      The PRs agents registered when they opened them.
      {data && data.total > data.records.length && ` Showing the newest ${int(data.records.length)} of ${int(data.total)}.`}
      {!!data?.attempts && ` ${int(data.attempts)} later ${data.attempts === 1 ? "call was" : "calls were"} logged.`}
    </>}>
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <DataTable id="opened" columns={OPENED} rows={data.records} keyOf={(p) => `${p.repo}#${p.pr}`} empty="No agent has registered a PR yet." />
          <HandoffForm route="/audit/prs/opened/handoff" hint="Copy a line for the agent that opened the PR. It fetches the instruction, then calls the route with its own token." />
        </>
      )}
    </Card>
  );
}

type Trial = Json<"/audit/prs/audit.json">;
const ARM: Column<Trial["arms"][number]>[] = [
  { key: "arm", label: "Group", value: (a) => (a.arm === "audited" ? "Audited before merging" : "Not audited") },
  { key: "dealt", label: "PRs", num: true },
  { key: "merged", label: "Read after merging", num: true, info: "PRs the usual audit after the merge has read. Only these count in the rate." },
  { key: "lines", label: "Lines added", num: true },
  { key: "findings", label: "Findings introduced", num: true, info: "Findings of MEDIUM severity or worse that the audit after the merge found on lines the PR added." },
  { key: "per_1000_lines", label: "Per 1,000 lines", num: true, render: (a) => (a.per_1000_lines === null ? <span className="muted">not yet</span> : a.per_1000_lines.toFixed(2)) },
];
const pct = (x: number) => `${x > 0 ? "+" : ""}${Math.round(x * 100)}%`;

/** What the two groups' rates say so far, never more than the interval allows. */
function verdict(d: Trial): string {
  if (d.change === null || d.change_low === null || d.change_high === null) return "Too few merged PRs in both groups to compare yet.";
  const range = `${pct(d.change)}, and the true change is probably between ${pct(d.change_low)} and ${pct(d.change_high)}`;
  return d.change_low <= 0 && d.change_high >= 0 ? `Audited PRs so far: ${range}. That could still be chance.` : `Audited PRs so far: ${range}.`;
}

/** The pre-merge audit trial: both groups' rates, and the line an author's session fetches its findings with. */
function PreMergeAudit() {
  const { data: d, error } = useApi("/audit/prs/audit.json");
  return (
    <Card title="Audit before merging" info={<>
      A trial. When an agent registers a PR that adds {d ? int(d.min_added_lines) : "enough"} lines or more, chance decides whether the server audits the
      added lines before it merges. The agent then fixes each finding or dismisses it with a reason. It is advice: it holds up no merge.
    </>} hint="Does showing an agent its findings before the merge leave fewer of them behind?">
      {!d ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!d.enabled && <p className="hint">The trial is off: no new PR joins it.</p>}
          <DataTable id="pr-audit" columns={ARM} rows={d.arms} keyOf={(a) => a.arm} empty="No PR is in the trial yet." />
          <p>{verdict(d)}</p>
          <p className="hint">
            {int(d.audits.done)} audits done{d.audits.failed > 0 && `, ${int(d.audits.failed)} failed`}, ${d.audits.usd.toFixed(2)} spent. Of {int(d.audits.findings)} findings handed over: {int(d.audits.fixed)} fixed, {int(d.audits.dismissed)} dismissed, {int(d.audits.unanswered)} not answered.
          </p>
          <HandoffForm route="/audit/prs/audit/handoff" hint="Copy a line for the agent that wrote the PR. It fetches the PR's findings and how to answer them." />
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
    <div className="trust pr-trust" id="agent-prs">
      <PageHead title="Agent PRs" sub={d ? <>merged, and registered when opened · measured <On iso={d.generated_at} /> · <a href="/audit/trust/activity.json">JSON</a></> : "merged, and registered when opened"} />
      <div className="grid">
        {!d ? <div className="span-12"><NotYet error={error} /></div> : (
          <>
            {error && <div className="span-12"><StaleNote error={error} /></div>}
            <AgentPrList of={d.agent_prs} offset={Math.max(0, Number(state.prs) || 0)} go={(o) => set({ prs: String(o) })} />
          </>
        )}
        <OpenedPrs />
        <PreMergeAudit />
      </div>
    </div>
  );
}
