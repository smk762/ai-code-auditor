"use client";
import { useState } from "react";
import { ExtLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { type Part, StackBar } from "@/components/StackBar";
import { Card, Empty, FoldCard, Grid, InfoTip, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { send, useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { prsUrl, safeUrl } from "@/lib/links";
import { define } from "@/lib/glossary";
import { useUrlState } from "@/lib/location";
import { neutral, series, status } from "@/lib/palette";
import { Approvals } from "./Approvals";
import { Blocks } from "./Blocks";
import { Chip, days, P0, PrDetail, Refs, Why } from "./PrDetail";
import { held, inState, ofRepo, planRows, type Report, STATES } from "./prs";

const FILTERS = { repo: "", state: "" };

/** The five states every open pull request is in exactly one of, worst first, each with its colour. */
const STATE_PARTS: Part[] = [
  { key: "blocked", label: "Blocked", color: status("critical") }, { key: "waiting", label: "Waiting", color: series(6) },
  { key: "pending", label: "Checks or review", color: status("warn") }, { key: "ready", label: "Ready", color: status("ok") },
  { key: "draft", label: "Drafts", color: neutral() },
];
const STATE_COLOUR = Object.fromEntries(STATE_PARTS.map((p) => [p.key, p.color]));

type Pr = Report["prs"][number];
/** The open pull requests' columns. A state sorts by how bad it is, in the order of the bar above the list. */
const prColumns = (panel: ListPanel, staleDays: number): Column<Pr>[] => [
  { key: "pr", label: "Pull request", term: "p0", className: "title", value: (p) => `${p.ref} ${p.title}`, render: (p) => (
    <>
      <RowLink panel={panel} id={p.ref}>{p.ref}</RowLink> {p.title}
      {(p.p0 || p.release) && <div className="pr-chips">{p.p0 && <P0 />}{p.release && <Chip>release</Chip>}</div>}
    </>
  ) },
  { key: "state", label: "State", sort: (p) => { const i = STATE_PARTS.findIndex((s) => s.key === p.state); return i < 0 ? null : i; },
    info: <>Blocked, waiting on another, checks or review still to come, ready to merge, or a draft; the chips say why. <b>Stacked</b>: {define("stacked")} <b>Wrong base</b>: {define("wrong_base")} <b>Behind</b>: {define("behind")}</>,
    render: (p) => (
      <>
        {p.state}
        {/* every open PR needs review here, so that alone is no news */}
        <div className="pr-chips"><Why kinds={p.blockers.map((b) => b.kind).filter((k) => k !== "review_required" && k !== p.state)} /></div>
      </>
    ) },
  { key: "next_action", label: "Next", className: "title", info: "What the report suggests doing next, and the pull requests this one holds up.",
    value: (p) => [p.next_action, ...p.blocks].join(" "), render: (p) => <>{p.next_action}{!!p.blocks.length && <div className="muted">Holds up {p.blocks.join(", ")}</div>}</> },
  { key: "idle_days", label: "Idle", num: true, info: `Days since the pull request last changed. The Idle button lists those at ${int(staleDays)} days or more.`, render: (p) => days(p.idle_days) },
];
type Issue = Report["issues"][number];
const issueColumns = (open: ReadonlySet<string>): Column<Issue>[] => [
  { key: "issue", label: "Issue", className: "title", value: (i) => `${i.ref} ${i.title}`, render: (i) => <><ExtLink href={i.url}>{i.ref}</ExtLink> {i.title}{i.p0 && <> <P0 /></>}</> },
  { key: "waits_on", label: "Waits on", value: (i) => i.waits_on.join(", "), render: (i) => <Refs refs={i.waits_on} open={open} /> },
];

function Linchpins({ d, repo, open }: { d: Report; repo: string; open: ReadonlySet<string> }) {
  const { cycles, roots } = held(d, repo);
  if (!cycles.length && !roots.length) return null;
  const label = d.labels?.label ?? "P0";
  // the edges among what is shown here: a linchpin, what it holds, and a circle's members
  const shown = new Set([...roots.flatMap((l) => l.chains.flat()), ...cycles.flatMap((c) => c.members)]);
  const edges = d.edges.filter((e) => shown.has(e.from) && shown.has(e.to));
  const prs = new Map(d.prs.map((p) => [p.ref, p]));
  const issues = new Map(d.issues.map((i) => [i.ref, i]));
  const pins = new Map(d.linchpins.map((l) => [l.ref, l]));
  const about = (ref: string) => {
    const pr = prs.get(ref), issue = issues.get(ref), pin = pins.get(ref);
    if (pr) return { title: pr.title, kind: pr.state, url: pr.url, p0: pr.p0, open: true };
    if (issue) return { title: issue.title, kind: "issue", url: issue.url, p0: issue.p0, open: false };
    return pin ? { title: pin.title, kind: pin.kind === "pr" ? "pull request" : "issue", url: pin.url, p0: true, open: false } : undefined;
  };
  return (
    <Card title="Clear these first (P0)" term="linchpin" hint="Open pull requests and issues that hold up work in another repo, or wait on each other in a circle.">
      <Blocks edges={edges} cut={cycles.map((c) => c.cut)} about={about} />
      {cycles.map((c) => (
        <div key={c.id} className="held cycle">
          <div><P0 /> <b>Dependency cycle{c.cross_repo && ` across ${c.repos.join(", ")}`}</b><InfoTip term="dependency_cycle" /></div>
          <div className="chain"><Refs refs={c.members} open={open} /></div>
          <div><b>Cut:</b> {c.cut.suggestion}</div>
        </div>
      ))}
      {roots.map((l) => (
        <div key={l.ref} className="held">
          <div className="title"><P0 /> <ExtLink href={l.url}>{l.ref}</ExtLink> {l.title}</div>
          <div className="pr-chips">
            <Chip>{l.kind === "pr" ? "PR" : "issue"}</Chip><Chip tone="critical">holds {l.repos_held.join(", ")}</Chip>
            {l.draft && <Chip>draft</Chip>}{l.labels.includes(label) && <Chip>labelled</Chip>}
          </div>
          <div><b>Next:</b> {l.next_action}</div>
        </div>
      ))}
    </Card>
  );
}

function Plan({ d, repo, open }: { d: Report; repo: string; open: ReadonlySet<string> }) {
  const rows = planRows(d.plan.filter((s) => ofRepo(s.ref, repo)));
  return (
    <FoldCard panel="plan" title="Suggested order" info="What others wait on first, then whatever unblocks the most; release PRs before the rest; oldest first." hint="The report's order to clear things in.">
      {!rows.length ? <Empty>Nothing to do.</Empty> : (
        <ol className="plan">
          {rows.map((row) => (
            <li key={row.at}>
              <span className="n">{row.at}</span>
              {"merges" in row ? (
                <div>
                  <div className="act">Merge {row.merges.length} ready PR{row.merges.length === 1 ? "" : "s"}</div>
                  <div className="pr-chips">{row.merges.map((s) => <Chip key={s.ref} tone="ok"><ExtLink href={s.url} title={s.title}>{s.ref}</ExtLink></Chip>)}</div>
                </div>
              ) : (
                <div>
                  <div className="act">{row.step.action}</div>
                  <div className="muted"><ExtLink href={row.step.url}>{row.step.ref}</ExtLink> · {row.step.title}</div>
                  <div className="pr-chips">
                    {row.step.p0 && <P0 />}{row.step.release && <Chip>release</Chip>}
                    {!!row.step.unblocks.length && <Chip tone="ok">unblocks <Refs refs={row.step.unblocks} open={open} /></Chip>}
                    {!!row.step.after.length && <Chip tone="wait">after <Refs refs={row.step.after} open={open} /></Chip>}
                  </div>
                </div>
              )}
            </li>
          ))}
        </ol>
      )}
    </FoldCard>
  );
}

function WaitingIssues({ d, repo, open }: { d: Report; repo: string; open: ReadonlySet<string> }) {
  const issues = d.issues.filter((i) => i.waits_on.length && (!repo || i.repo === repo));
  if (!issues.length) return null;
  return (
    <FoldCard panel="issues" title={`Issues waiting on something (${int(issues.length)})`} hint="Open issues that name another open issue or pull request they wait on.">
      <DataTable label="Waiting issues" columns={issueColumns(open)} rows={issues} keyOf={(i) => i.ref} />
    </FoldCard>
  );
}

/** Read GitHub again now, rather than at the next hour. It asks for the token, and takes a while for many repos. */
function Refresh({ done }: { done: () => Promise<void> }) {
  const [state, setState] = useState<{ busy: boolean; error: string }>({ busy: false, error: "" });
  const go = async () => {
    setState({ busy: true, error: "" });
    try {
      await send("post", "/audit/prs/refresh");
      await done();
      setState({ busy: false, error: "" });
    } catch (e) {
      setState({ busy: false, error: e instanceof Error ? e.message : String(e) });
    }
  };
  return (
    <>
      <span role="status" className={state.error ? "err" : "muted"}>{state.busy ? "Reading GitHub…" : state.error}</span>
      <button type="button" disabled={state.busy} onClick={go}>Refresh now</button>
    </>
  );
}

export function PrsPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const { data: d, error, reload } = useApi("/audit/prs.json", {}, { poll: 300_000 });
  const mine = d?.prs.filter((p) => !f.repo || p.repo === f.repo) ?? [];
  const rows = mine.filter((p) => inState(p, f.state, d?.stale_days ?? 0));
  const open = new Set(d?.prs.map((p) => p.ref));
  const byRef = new Map(d?.prs.map((p) => [p.ref, p]));
  // a pull request's own page is on GitHub
  const panel = useListPanel("prs", d && rows.map((p) => p.ref), (ref) => safeUrl(byRef.get(ref)?.url) ?? prsUrl({ open: ref }));
  const perRepo: Record<string, number> = {};
  for (const p of [...(d?.prs ?? [])].sort((a, b) => a.repo.localeCompare(b.repo))) perRepo[p.repo] = (perRepo[p.repo] ?? 0) + 1;

  return (
    <div className="prs">
      <PageHead title="Pull requests" sub={d && `${int(d.repos_checked)} repos · updated ${ago(d.generated_at)} · refreshed hourly`}>
        <Refresh done={reload} />
      </PageHead>
      {!d ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!!d.errors.length && <p className="err" role="alert">Not read: {d.errors.map((e) => `${e.repo} (${e.error})`).join("; ")}</p>}
          {!!d.issues_unread?.length && <p className="muted">Issues not read in {d.issues_unread.join(", ")}: the GitHub token needs read access to issues there. Their pull requests are listed, but an issue there that holds up other work is not.</p>}
          <p className="spoken">{d.spoken || "No open pull requests."}</p>
          <Grid>
            <Approvals repo={f.repo} />
            <Linchpins d={d} repo={f.repo} open={open} />
            <Card>
              <div className="state-bar"><StackBar parts={STATE_PARTS} counts={Object.fromEntries(STATE_PARTS.map((s) => [s.key, mine.filter((p) => p.state === s.key).length]))} /></div>
              <div className="toolbar" role="group" aria-label="Filters">
                <Pick label="Repo" value={f.repo} onChange={(v) => set({ repo: v })} options={perRepo} />
                <div className="states">
                  {STATES.map(([key, label]) => (
                    <button key={key} type="button" aria-pressed={f.state === key} onClick={() => set({ state: key })}>
                      {STATE_COLOUR[key] && <i style={{ background: `var(${STATE_COLOUR[key]})` }} aria-hidden="true" />}{key === "idle" ? `Idle ${int(d.stale_days)} d or more` : label} <b>{int(mine.filter((p) => inState(p, key, d.stale_days)).length)}</b>
                    </button>
                  ))}
                </div>
              </div>
              {!rows.length ? <Empty>{f.state === "blocked" ? "Nothing is blocked." : f.state === "ready" ? "Nothing ready to merge." : "No pull requests match."}</Empty> : (
                <DataTable tableClass="rows" label="Open PRs" columns={prColumns(panel, d.stale_days)} rows={rows} keyOf={(p) => p.ref} row={(p) => rowProps(panel, p.ref)} order={panel.order} />
              )}
            </Card>
            <Plan d={d} repo={f.repo} open={open} />
            <WaitingIssues d={d} repo={f.repo} open={open} />
          </Grid>
        </>
      )}
      <SidePanel panel={panel} label="Pull request" full="On GitHub">
        {(ref) => { const p = byRef.get(ref); return p ? <PrDetail p={p} open={open} /> : d ? <Empty>{ref} is not open any more.</Empty> : <Waiting error={error} />; }}
      </SidePanel>
    </div>
  );
}
