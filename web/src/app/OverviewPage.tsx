"use client";
import { ChevronRight } from "lucide-react";
import { AppLink } from "@/components/AppLink";
import { type Part, SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { Card, Empty, Grid, Kpi, PageHead, RunStatus, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, duration, int, money, plural } from "@/lib/format";
import { findingsUrl, openPacksUrl, prsUrl, runUrl } from "@/lib/links";
import { GROUPS } from "@/lib/nav";
import "./overview.css";

type Data = Json<"/audit/summary.json">;

const PACK_PARTS: Part[] = [
  ["open", "--series-1"], ["claimed", "--series-4"], ["in_progress", "--series-7"], ["unverified", "--series-5"],
  ["resolved", "--series-3"], ["wontfix", "--neutral"], ["obsolete", "--neutral"],
].map(([key = "", color = ""]) => ({ key, color, label: key.replace("_", " ") }));

/** What each menu entry is for, by its label. An entry with no line here still shows. */
const ABOUT: Record<string, string> = {
  Repos: "Each repo's dev tip, last audit, findings, packs and readiness.",
  Runs: "Every audit run, with per-repo results and what changed.",
  Findings: "Severity by repo, with filters; new and fixed since the last run.",
  Packs: "Agent coding packs by status; move them along.",
  "Pull requests": "What is stuck, why, and the order to clear it.",
  Wiki: "Generated docs per repo; every claim cites the code it was checked against.",
  Usage: "Model API spend by provider, model, lane and hour.",
  "Pack savings": "Estimated tokens agents save by reading packs instead of code.",
  Night: "What the overnight conductor did: missions, findings, PRs, spend.",
  Topology: "How the packages and the services around them connect.",
  Architecture: "Violations, extraction candidates to approve, pattern proposals.",
};
const menu = (label: string, otherwise: string) =>
  GROUPS.flatMap((g) => g.items).find((i) => i.label === label)?.href ?? otherwise;
const USAGE = menu("Usage", "/ui/usage");

function target(kind: Data["attention"][number]["kind"], d: Data): string {
  switch (kind) {
    case "suspended": return "/ui/trust/gates#gates";
    case "run": return d.last_run ? runUrl(d.last_run.run_id) : "/ui/runs";
    case "spend": return USAGE;
    case "alert": return "/ui/timers#down";
    case "jobs": return menu("Timers", "/ui/timers");
    case "prs_p0": return prsUrl();
    case "prs_blocked": return prsUrl({ state: "blocked" });
    case "decisions": return menu("Night", "/ui/night");
    case "packs_high": return openPacksUrl({ severity: "CRITICAL,HIGH" });
    case "packs_unverified": return "/ui/work?show=unverified";
    case "merges_unread": return menu("Timers", "/ui/timers"); // the watchdog's row counts it; the fix is in the item's text
  }
}

function Attention({ d }: { d: Data }) {
  return (
    <Card title="Needs attention" hint={d.night?.headline ? <>Last night: {d.night.headline} ({ago(d.night.generated_at)}) · <AppLink href={menu("Night", "/ui/night")}>night summary</AppLink></> : undefined}>
      {d.attention.length ? (
        <ul className="attention">
          {d.attention.map((a, i) => (
            <li key={`${a.kind}-${i}`}><AppLink href={target(a.kind, d)} data-level={a.level}>{a.text}<ChevronRight size={14} aria-hidden="true" /></AppLink></li>
          ))}
        </ul>
      ) : <Empty>{d.errors.length ? "Nothing in the data that loaded; some of it did not." : "Nothing needs you right now."}</Empty>}
    </Card>
  );
}

// What the two headline counts are, since they differ by an order of magnitude and are easy to read as the same thing.
const FINDING_INFO = "A finding is one problem a scan reported in a repo's code. This counts the newest run that stored " +
  "findings: a report, not work.";
const PACK_INFO = "A pack is one unit of agent work, usually made from one finding: a brief saying what to change and what " +
  "proves the fix. Packs build up across every scan until closed, so there are more of them than findings in one run.";

function Tiles({ d }: { d: Data }) {
  const { last_run: run, findings: f, packs: p, spend: s, prs } = d;
  const st = p?.status_counts ?? {};
  return (
    <Grid label="Headline numbers">
      <Kpi label="Last run" value={run ? <a href={runUrl(run.run_id)}><RunStatus value={run.status} /></a> : "—"}
        note={run ? `${run.pipeline} · ${ago(run.started_at)} · ${duration(run.duration_ms)}` : "no runs recorded"} />
      <Kpi label="Findings" info={FINDING_INFO} value={f ? <AppLink href="/ui/findings">{int(f.total)}</AppLink> : "—"}
        note={f ? (
          <>
            <AppLink href={findingsUrl({ severity: "CRITICAL" })}>{int(f.by_severity.CRITICAL)} critical</AppLink> · <AppLink href={findingsUrl({ severity: "HIGH" })}>{int(f.by_severity.HIGH)} high</AppLink> · {f.pipeline} {ago(f.started_at)}
          </>
        ) : "no run has findings stored yet"} />
      <Kpi label="Open packs" info={PACK_INFO} value={p ? <AppLink href="/ui/work">{int(st.open)}</AppLink> : "—"}
        note={p ? `${int((st.claimed ?? 0) + (st.in_progress ?? 0))} claimed or in progress · ${int(p.total)} total` : "pack index unavailable"} />
      <Kpi label="Open pull requests" value={prs ? <AppLink href={prsUrl()}>{int(prs.open)}</AppLink> : "—"}
        note={prs ? <><AppLink href={prsUrl({ state: "ready" })}>{int(prs.ready)} ready</AppLink> · <AppLink href={prsUrl({ state: "blocked" })}>{int(prs.blocked)} blocked</AppLink> · {ago(prs.generated_at)}</> : "not read from GitHub yet"} />
      <Kpi label="Spend this month" value={s ? <AppLink href={USAGE}>{money(s.spent)}</AppLink> : "—"}
        note={!s ? "ledger unavailable" : s.cap ? `${((s.spent / s.cap) * 100).toFixed(0)}% of ${money(s.cap)} cap` : "no total cap"} />
    </Grid>
  );
}

export function OverviewPage() {
  const { data: d, error } = useApi("/audit/summary.json", {}, { poll: 60_000 });
  return (
    <div className="overview">
      <PageHead title="Overview" sub={d ? `Updated ${d.generated_at.slice(11, 16)}` : undefined} />
      {!d ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!!d.errors.length && <p className="err" role="alert">Some data is missing: {d.errors.join("; ")}</p>}
          <Grid><Attention d={d} /></Grid>
          <Tiles d={d} />
          <Grid>
            <Card span={6} title="Findings by severity" hint={d.findings
              ? <>Newest audit with findings: <a className="mono" href={runUrl(d.findings.run_id)}>{d.findings.run_id}</a> ({plural(d.findings.repos, "repo")}), {ago(d.findings.started_at)}.</>
              : "Newest finished audit that stored findings."}>
              {d.findings?.total ? <StackBar parts={SEVERITY_PARTS} counts={d.findings.by_severity} legend /> : <Empty>No findings to show.</Empty>}
            </Card>
            <Card span={6} title="Packs by status" hint={d.packs?.updated_at ? `Pack index updated ${ago(d.packs.updated_at)}.` : "Every pack, open and closed."}>
              {d.packs?.total ? <StackBar parts={PACK_PARTS} counts={d.packs.status_counts} legend /> : <Empty>{d.packs ? "No packs yet." : "The pack index could not be read."}</Empty>}
            </Card>
          </Grid>
        </>
      )}
      <Grid>
        <Card title="All pages" className="pages">
          {GROUPS.map((g) => (
            <section key={g.label}>
              <h3>{g.label}</h3>
              <ul>
                {g.items.filter((i) => i.href !== "/").map((i) => (
                  <li key={i.href}><AppLink href={i.href}>{i.label}</AppLink>{ABOUT[i.label] && <p>{ABOUT[i.label]}</p>}</li>
                ))}
              </ul>
            </section>
          ))}
        </Card>
      </Grid>
    </div>
  );
}
