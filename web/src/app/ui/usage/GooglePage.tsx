"use client";
import "./usage.css";
import type { ReactNode } from "react";
import { AppLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { Bars } from "@/components/marks";
import { Card, Empty, Grid, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { divergingBars } from "@/lib/charts";
import { ago, int, money, until, when } from "@/lib/format";
import { series } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { day, left } from "./format";
import { MeterRow } from "@/components/marks";

type Google = Json<"/audit/usage/google.json">;
type Bill = NonNullable<Google["billing"]>;
type Live = NonNullable<Google["live"]>;

/** A credit is negative, as Google writes it. */
const signed = (x: number) => (x < 0 ? `−${money(-x)}` : money(x));
const TONE: Record<string, string> = { ok: "ok", error: "critical", off: "", never: "" };
const SAYS: Record<string, string> = { ok: "read", error: "failed", off: "not set up", never: "never run" };
const service = (name: string) => name.replace(/\.googleapis\.com$/, "");

type Source = Google["sources"][number];
const SOURCE: Column<Source>[] = [
  { key: "label", label: "Source" },
  { key: "status", label: "State", info: "Read: the last try worked. Failed: it didn't, and the figures on this page are the last good ones. Not set up and never run are not errors.",
    value: (s) => SAYS[s.status] ?? s.status, render: (s) => <span className={`status ${TONE[s.status] ?? ""}`}>{SAYS[s.status] ?? s.status}</span> },
  { key: "ok_at", label: "Last read", info: "When this source last answered. Everything on the page from it is as of then.",
    render: (s) => <span title={when(s.ok_at)}>{s.ok_at ? ago(s.ok_at) : "never"}</span> },
  { key: "detail", label: "Detail", className: "text wide", render: (s) => s.detail || "—" },
];

function Sources({ rows }: { rows: Google["sources"] }) {
  return <DataTable label="Sources" columns={SOURCE} rows={rows} keyOf={(s) => s.id} />;
}

function Headline({ g, bill }: { g: Google; bill: Bill }) {
  const gemini = g.balances.find((b) => b.provider === "gemini");
  const balance = "A person's credit reading minus the net bill for the hours after it. The bill lags, so the figure reaches only as far as the bill does.";
  return (
    <Grid label="Google this budget month">
      <Kpi label="Net bill" term="net_bill" value={signed(bill.net)} note={`from ${day(bill.month_start)} · billed through ${when(bill.through)}`} />
      <Kpi label="Cost before credits" info="What every service on the billing account cost, before Google's own credits are taken off." value={signed(bill.gross)} note={`${signed(bill.credits)} credits`} />
      <Kpi label="Gemini calls in our ledger" info="This auditor's own count of what its Gemini calls cost. Google's bill also holds every other use of the account, so the two differ."
        value={money(bill.ledger_gemini)} note="this auditor's calls only" />
      <Kpi label="Gemini balance left" info={balance} value={gemini ? left(gemini.left, "overdrawn") : "unknown"}
        note={gemini ? `${money(gemini.reading)} read ${ago(gemini.read_at)}, ${signed(gemini.net_since)} billed since` : "needs a reading on the Budget page from after the bill's first day"} />
      {g.balances.filter((b) => b.provider === "vertex").map((b) => (
        <Kpi key={b.provider} label="Vertex AI balance left" info={balance} value={left(b.left, "overdrawn")}
          note={`${money(b.reading)} read ${ago(b.read_at)}, ${signed(b.net_since)} billed since`} />
      ))}
    </Grid>
  );
}

type Service = Bill["services"][number];
const SERVICE: Column<Service>[] = [
  { key: "service", label: "Service", render: (s) => s.service || "(no service)" },
  { key: "projects", label: "Projects", wide: true, value: (s) => s.projects.join(", "), render: (s) => s.projects.join(", ") || "—" },
  { key: "gross", label: "Cost", num: true, info: "Before credits.", render: (s) => signed(s.gross) },
  { key: "credits", label: "Credits", num: true, info: "What Google took off the cost. Negative, as Google writes it.", render: (s) => signed(s.credits) },
  { key: "net", label: "Net", num: true, term: "net_bill", render: (s) => signed(s.net) },
];

/** Each service's cost to the right and the credits taken off it to the left: what is left between them is the net.
 *  The chart takes each side as a size, so a cost below zero (Google's own correction of an earlier charge) goes to
 *  the left with the credits, where money taken off belongs: drawn as given it would read as a charge. */
function Services({ bill }: { bill: Bill }) {
  const corrected = bill.services.some((s) => s.gross < 0);
  return (
    <ChartCard span={7} title="Bill by service" term="net_bill" empty="Nothing billed this budget month yet."
      hint="Every Google Cloud service on the billing account, from its BigQuery export: cost against the credits taken off it. It lags by up to a day or more."
      label={`Cost and credits per Google Cloud service; net ${signed(bill.net)}`}
      chart={divergingBars({ horizontal: true, labels: bill.services.map((s) => s.service || "(no service)"), format: money, tick: (n) => `$${n.toLocaleString()}`,
        positive: { label: "Cost before credits", values: bill.services.map((s) => Math.max(0, s.gross)) },
        negative: { label: corrected ? "Credits and corrections" : "Credits", values: bill.services.map((s) => s.credits + Math.min(0, s.gross)) } })}
      data={{ id: "services", columns: SERVICE, rows: bill.services, keyOf: (s) => s.service, note: "US dollars this budget month" }}>
      <p><b>{signed(bill.net)}</b> net: {signed(bill.gross)} cost, {signed(bill.credits)} credits</p>
    </ChartCard>
  );
}

type Request = Live["requests"][number];
const REQUEST: Column<Request>[] = [
  { key: "service", label: "Service", render: (r) => service(r.service) },
  { key: "project", label: "Project" },
  { key: "credential", label: "Key", wide: true, info: "The credential the requests were made with, as Cloud Monitoring names it." },
  { key: "hour", label: "Last hour", num: true },
  { key: "day", label: "Last 24 h", num: true },
  { key: "failed", label: "Failed", num: true, info: "Any answer that isn't a 2xx, in the last 24 hours." },
];

function Requests({ rows }: { rows: Live["requests"] }) {
  if (!rows.length) return <Empty>No requests in the last 24 hours.</Empty>;
  // two keys in one project are two rows: each names its key, or the two would read the same
  const shared = (r: Request) => rows.filter((o) => o.service === r.service && o.project === r.project).length > 1;
  return (
    <>
      <Bars rows={rows.map((r) => ({
        key: `${r.service}:${r.project}:${r.credential}`, value: r.day, token: series(0),
        label: <>{service(r.service)} <span className="muted">· {r.project}{shared(r) && <> · {r.credential || "no key"}</>}</span></>,
        amount: <>{int(r.day)} · {int(r.hour)} in the last hour{!!r.failed && <> · <span className="status warn">{int(r.failed)} failed</span></>}</>,
      }))} />
      <div className="chart-foot"><div /><ViewData id="requests" title="Requests, last 24 hours" columns={REQUEST} rows={rows} keyOf={(r) => `${r.service}:${r.project}:${r.credential}`} /></div>
    </>
  );
}

type Tokens = Live["output_tokens"][number];
const TOKENS: Column<Tokens>[] = [
  { key: "model", label: "Model" },
  { key: "hour", label: "Output tokens, last hour", num: true },
  { key: "day", label: "Last 24 h", num: true },
];
/** "GenerateRequestsPerDayPerProject" → "generate requests per day per project". */
const limitName = (name: string) => name.replace(/([a-z0-9])([A-Z])/g, "$1 $2").toLowerCase();

function Limits({ live }: { live: Live }) {
  return (
    <>
      {live.limits.length > 0 && (
        <ul className="mk-meters" aria-label="Gemini limits">{live.limits.map((l) => {
          const read = l.used != null && l.limit != null;
          return (
            <li key={`${l.project}:${l.model}:${l.limit_name}`} title={l.limit_name}>
              {/* a limit or a use nobody read is unknown: never a bar at zero */}
              <MeterRow name={<>{l.model} <span className="muted">· {limitName(l.limit_name)}</span></>} value={read ? l.used : null} of={l.limit} tone={l.refused ? "warn" : undefined}
                said={<>{l.used == null ? "use unknown" : int(l.used)} of {l.limit == null ? "a limit that is unknown" : int(l.limit)}</>}
                label={read ? `${l.model}: ${int(l.used)} of ${int(l.limit)} used` : `${l.model}: ${l.limit == null ? "the limit" : "the use"} was not read`}
                more={l.refused ? <span className="status warn">{int(l.refused)} refused in the last 24 h</span> : "none refused in the last 24 h"} />
            </li>
          );
        })}</ul>
      )}
      <h3>Output tokens</h3>
      {live.output_tokens.length ? <DataTable columns={TOKENS} rows={live.output_tokens} keyOf={(t) => t.model} /> : <Empty>No output tokens in the last 24 hours.</Empty>}
    </>
  );
}

const LOW = 10; // percent left under which a window reads as a warning

function Quotas({ rows }: { rows: Google["quotas"] }) {
  if (!rows.length) return <Empty>No quota read yet.</Empty>;
  return (
    <ul className="mk-meters" aria-label="Antigravity quotas">{rows.map((q) => {
      // what was left before the window started again says nothing about now
      const known = !q.stale && q.remaining_pct != null;
      const window = q.window === "5h" ? "5 hours" : q.window;
      const resets = q.stale ? "has reset since it was read" : q.resets_at ? `resets ${until(q.resets_at)}` : q.remaining_pct === 100 ? "not started" : "reset unknown";
      return (
        <li key={`${q.group}:${q.window}`}>
          <MeterRow name={<>{q.group}{window && <span className="muted"> · {window}</span>}</>} value={known ? q.remaining_pct : null} of={100}
            tone={known && (q.remaining_pct ?? 0) < LOW ? "warn" : undefined}
            said={known ? <span className={(q.remaining_pct ?? 0) < LOW ? "status warn" : undefined}>{Math.floor(q.remaining_pct ?? 0)}% left</span> : "unknown"}
            label={known ? `${q.group}${window ? `, ${window}` : ""}: ${Math.floor(q.remaining_pct ?? 0)}% left` : `${q.group}${window ? `, ${window}` : ""}: what is left is unknown`}
            more={<><span title={when(q.resets_at)}>{resets}</span> · <span title={when(q.read_at)}>read {ago(q.read_at)}</span></>} />
        </li>
      );
    })}</ul>
  );
}

/** After a failed read the figures are the last good ones: say so beside them, not only under Sources. */
function LiveStale({ g }: { g: Google }) {
  const s = g.sources.find((x) => x.id === "monitoring");
  // Monitoring can report an error for a quota sub-read while its request
  // series is still current.  A stale quota is the marker that the error did
  // not invalidate the live figures themselves.
  if (!g.live || !s || s.status === "ok" || (s.status === "error" && g.quotas.some((q) => q.stale))) return null;
  return <p className="status warn">Not up to date: the last read {s.status === "off" ? "is from before this was switched off" : "failed"}. Each project&apos;s figures end at its own last good read.</p>;
}

const NotRead = ({ children }: { children: ReactNode }) => <Empty>{children} See &ldquo;Google&apos;s bill, live usage and Antigravity quotas&rdquo; in docs/deployment.md.</Empty>;

export function GooglePage() {
  const { data, error } = useApi("/audit/usage/google.json", undefined, { poll: 60_000 });
  return (
    <div className="usage">
      <PageHead title="Google" sub="What Google says was billed and used, and Antigravity's quotas. In USD." />
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {data.billing && <Headline g={data} bill={data.billing} />}
          <Grid>
            {data.billing ? <Services bill={data.billing} /> : <Card span={7} title="Bill by service" term="net_bill"><NotRead>No bill read yet.</NotRead></Card>}
            <Card span={5} title="Requests, last 24 hours" hint="From Cloud Monitoring, a few minutes behind, up to the last read."
              info="Counted per service, project and key. Failed is any answer that isn't a 2xx.">
              <LiveStale g={data} />
              {data.live ? <Requests rows={data.live.requests} /> : <NotRead>No live usage read yet.</NotRead>}
            </Card>
            <Card span={6} title="Gemini tokens and limits" hint="How much of each Gemini limit is used, and what it refused."
              info="Used is the busiest minute of the last hour for a per-minute limit, and the total since midnight Pacific for a per-day one.">
              <LiveStale g={data} />
              {data.live ? <Limits live={data.live} /> : <NotRead>No live usage read yet.</NotRead>}
            </Card>
            <Card span={6} title="Antigravity quotas" term="quota_window" hint={<>What is left of each rolling window, from agy on the host. How fast each is used: <AppLink href="/ui/usage#plan-windows">plan windows</AppLink>.</>}><Quotas rows={data.quotas} /></Card>
            <Card title="Sources" hint="ai-audit provider-usage sync reads each one on the host when it is due. A failed read leaves the last good figures here."><Sources rows={data.sources} /></Card>
          </Grid>
        </>
      )}
    </div>
  );
}
