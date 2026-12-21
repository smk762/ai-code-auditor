"use client";
import "./usage.css";
import type { ReactNode } from "react";
import { Card, Empty, Grid, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, money, until, when } from "@/lib/format";
import { day, left } from "./format";

type Google = Json<"/audit/usage/google.json">;
type Bill = NonNullable<Google["billing"]>;
type Live = NonNullable<Google["live"]>;

/** A credit is negative, as Google writes it. */
const signed = (x: number) => (x < 0 ? `−${money(-x)}` : money(x));
const TONE: Record<string, string> = { ok: "ok", error: "critical", off: "", never: "" };
const SAYS: Record<string, string> = { ok: "read", error: "failed", off: "not set up", never: "never run" };

function Sources({ rows }: { rows: Google["sources"] }) {
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Source</th><th>State</th><th>Last read</th><th>Detail</th></tr></thead>
      <tbody>{rows.map((s) => (
        <tr key={s.id}><td>{s.label}</td><td><span className={`status ${TONE[s.status] ?? ""}`}>{SAYS[s.status] ?? s.status}</span></td>
          <td title={when(s.ok_at)}>{s.ok_at ? ago(s.ok_at) : "never"}</td><td className="text wide">{s.detail || "—"}</td></tr>
      ))}</tbody>
    </table></div>
  );
}

function Headline({ g, bill }: { g: Google; bill: Bill }) {
  const gemini = g.balances.find((b) => b.provider === "gemini");
  return (
    <Grid label="Google this budget month">
      <Kpi label="Net bill" value={signed(bill.net)} note={`from ${day(bill.month_start)} · billed through ${when(bill.through)}`} />
      <Kpi label="Cost before credits" value={signed(bill.gross)} note={`${signed(bill.credits)} credits`} />
      <Kpi label="Gemini calls in our ledger" value={money(bill.ledger_gemini)} note="this auditor's own count; the bill also has every other use of the account" />
      <Kpi label="Gemini balance left" value={gemini ? left(gemini.left, "overdrawn") : "unknown"}
        note={gemini ? `${money(gemini.reading)} read ${ago(gemini.read_at)}, ${signed(gemini.net_since)} billed since` : "needs a reading on the Budget page from after the bill's first day"} />
      {g.balances.filter((b) => b.provider === "vertex").map((b) => (
        <Kpi key={b.provider} label="Vertex AI balance left" value={left(b.left, "overdrawn")}
          note={`${money(b.reading)} read ${ago(b.read_at)}, ${signed(b.net_since)} billed since`} />
      ))}
    </Grid>
  );
}

function Services({ bill }: { bill: Bill }) {
  if (!bill.services.length) return <Empty>Nothing billed this budget month yet.</Empty>;
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Service</th><th>Projects</th><th className="num">Cost</th><th className="num">Credits</th><th className="num">Net</th></tr></thead>
      <tbody>{bill.services.map((s) => (
        <tr key={s.service}><td>{s.service || "(no service)"}</td><td className="wide">{s.projects.join(", ") || "—"}</td>
          <td className="num">{signed(s.gross)}</td><td className="num">{signed(s.credits)}</td><td className="num">{signed(s.net)}</td></tr>
      ))}</tbody>
    </table></div>
  );
}

function Requests({ rows }: { rows: Live["requests"] }) {
  if (!rows.length) return <Empty>No requests in the last 24 hours.</Empty>;
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Service</th><th>Project</th><th>Key</th><th className="num">Last hour</th><th className="num">Last 24 h</th><th className="num">Failed</th></tr></thead>
      <tbody>{rows.map((r) => (
        <tr key={`${r.service}:${r.project}:${r.credential}`}><td>{r.service.replace(/\.googleapis\.com$/, "")}</td><td>{r.project}</td><td className="wide">{r.credential || "—"}</td>
          <td className="num">{int(r.hour)}</td><td className="num">{int(r.day)}</td>
          <td className="num">{r.failed ? <span className="status warn">{int(r.failed)}</span> : 0}</td></tr>
      ))}</tbody>
    </table></div>
  );
}

function Limits({ live }: { live: Live }) {
  return (
    <>
      {live.output_tokens.length ? (
        <div className="table-wrap"><table>
          <thead><tr><th>Model</th><th className="num">Output tokens, last hour</th><th className="num">Last 24 h</th></tr></thead>
          <tbody>{live.output_tokens.map((t) => <tr key={t.model}><td>{t.model}</td><td className="num">{int(t.hour)}</td><td className="num">{int(t.day)}</td></tr>)}</tbody>
        </table></div>
      ) : <Empty>No output tokens in the last 24 hours.</Empty>}
      {live.limits.length > 0 && (
        <div className="table-wrap"><table>
          <thead><tr><th>Model</th><th>Gemini limit</th><th className="num">Used</th><th className="num">Limit</th><th className="num">Refused, 24 h</th></tr></thead>
          <tbody>{live.limits.map((l) => (
            <tr key={`${l.project}:${l.model}:${l.limit_name}`}><td>{l.model}</td><td className="wide">{l.limit_name}</td>
              <td className="num">{l.used == null ? "unknown" : int(l.used)}</td><td className="num">{l.limit == null ? "unknown" : int(l.limit)}</td>
              <td className="num">{l.refused ? <span className="status warn">{int(l.refused)}</span> : 0}</td></tr>
          ))}</tbody>
        </table></div>
      )}
    </>
  );
}

function Quotas({ rows }: { rows: Google["quotas"] }) {
  if (!rows.length) return <Empty>No quota read yet.</Empty>;
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Models</th><th>Window</th><th className="num">Left</th><th>Resets</th><th>Read</th></tr></thead>
      <tbody>{rows.map((q) => (
        <tr key={`${q.group}:${q.window}`}><td>{q.group}</td><td>{q.window === "5h" ? "5 hours" : q.window || "—"}</td>
          {/* what was left before the window started again says nothing about now */}
          <td className="num">{q.stale || q.remaining_pct == null ? "unknown"
            : <span className={q.remaining_pct < 10 ? "status warn" : undefined}>{Math.floor(q.remaining_pct)}%</span>}</td>
          <td title={when(q.resets_at)}>{q.stale ? "has reset since it was read" : q.resets_at ? until(q.resets_at) : q.remaining_pct === 100 ? "not started" : "unknown"}</td>
          <td title={when(q.read_at)}>{ago(q.read_at)}</td></tr>
      ))}</tbody>
    </table></div>
  );
}

/** After a failed read the figures are the last good ones: say so beside them, not only under Sources. */
function LiveStale({ g }: { g: Google }) {
  const s = g.sources.find((x) => x.id === "monitoring");
  if (!g.live || !s || s.status === "ok") return null;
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
            <Card title="Bill by service" hint="Every Google Cloud service on the billing account, from its BigQuery export. It lags by up to a day or more.">
              {data.billing ? <Services bill={data.billing} /> : <NotRead>No bill read yet.</NotRead>}
            </Card>
            <Card title="Requests, last 24 hours" hint="From Cloud Monitoring, about 3 minutes behind, up to the last read. Failed: any answer that isn't a 2xx.">
              <LiveStale g={data} />
              {data.live ? <Requests rows={data.live.requests} /> : <NotRead>No live usage read yet.</NotRead>}
            </Card>
            <Card title="Gemini tokens and limits" hint="Used: the busiest minute of the last hour for a per-minute limit, the total since midnight Pacific for a per-day one.">
              <LiveStale g={data} />
              {data.live ? <Limits live={data.live} /> : <NotRead>No live usage read yet.</NotRead>}
            </Card>
            <Card title="Antigravity quotas" hint="What is left of each rolling window, from agy on the host."><Quotas rows={data.quotas} /></Card>
            <Card title="Sources" hint="ai-audit provider-usage sync reads each one on the host when it is due. A failed read leaves the last good figures here."><Sources rows={data.sources} /></Card>
          </Grid>
        </>
      )}
    </div>
  );
}
