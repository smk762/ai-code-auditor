"use client";
import "./usage.css";
import { type FormEvent, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { Card, Empty, Grid, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { money } from "@/lib/format";
import { builtAt, day, laneLabel, left, ofCap } from "./format";

type Budget = Json<"/audit/usage/budget.json">;
const NEAR = 0.85;

function Headline({ m }: { m: Budget["month"] }) {
  // a cap of $0 is a cap: only null means none
  const tone = m.cap == null ? null : m.projected >= m.cap ? ["critical", m.cap === 0 ? "cap $0" : "Over cap at this rate"]
    : m.projected >= NEAR * m.cap ? ["warn", "Close to cap"] : null;
  return (
    <Grid label="This budget month">
      <Kpi label="Claude spent this budget month" value={money(m.spent)}
        note={`${m.cap ? `${ofCap(m.spent, m.cap)} of ${money(m.cap)} cap` : m.cap === 0 ? "cap $0: every capped call is refused" : "no total cap"}${m.other_profiles ? ` · ${money(m.other_profiles)} by other profiles` : ""}`} />
      <Kpi label="Left this month" value={m.cap == null ? "—" : left(m.cap - m.spent)} note={`resets ${day(m.resets)} · ${m.days_left} days`} />
      <Kpi label="Burn rate" value={`${money(m.burn_per_day)}/day`} note={`recurring, last 7 days · ${money(m.one_off)} one-off excluded`} />
      <Kpi label="Projected at reset" value={money(m.projected)} note={
        <>{tone ? <span className={`status ${tone[0]}`}>⚠ {tone[1]}</span> : m.cap == null ? "no total cap" : `${ofCap(m.projected, m.cap)} of cap`}
          {" · "}<AppLink href="/ui/usage/forecast">forecast</AppLink></>} />
    </Grid>
  );
}

function Accounts({ rows }: { rows: Budget["accounts"] }) {
  if (!rows.length) return <Empty>No providers.</Empty>;
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Provider</th><th className="num">Budget left</th><th className="num">Credit left</th><th>Reading</th><th className="num">Burn/day</th><th>Runs out</th></tr></thead>
      <tbody>
        {rows.map(({ id, label, budget: b, credit: c, credit_left, burn_per_day, run_out, resets }) => (
          <tr key={id}>
            <td>{label}</td>
            <td className="num">{b.cap == null ? <>no cap <span className="muted">({money(b.spent)} spent)</span></>
              : <><span className={(b.left ?? 0) < 0 ? "status critical" : undefined}>{left(b.left)}</span> <span className="muted">of {money(b.cap)}</span></>}</td>
            {/* no reading is "unknown", never $0 */}
            <td className="num">{credit_left == null ? <span className="status warn">unknown</span>
              : <span className={credit_left < 0 ? "status critical" : undefined}>{left(credit_left, "overdrawn")}</span>}</td>
            <td className="text">{c ? `${money(c.reading)} · ${c.read_at.replace("T", " ").slice(0, 16)} UTC · ${c.age_days} d ago${c.note ? ` · ${c.note}` : ""}` : "no reading"}</td>
            <td className="num">{money(burn_per_day)}</td>
            <td>{!run_out ? "—" : run_out.warn ? <span className="status critical">⚠ ~{day(run_out.date)}, before the {day(resets)} reset</span> : `~${day(run_out.date)}`}</td>
          </tr>
        ))}
      </tbody>
    </table></div>
  );
}

const PROVIDERS = { anthropic: "Anthropic", xai: "xAI", gemini: "Gemini", openai: "OpenAI" };

/** Only a person may record a reading: the API refuses every agent token. */
function CreditForm({ done }: { done: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<{ text: string; bad: boolean } | null>(null);
  const submit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (busy) return;
    const form = e.currentTarget;
    const f = new FormData(form);
    setBusy(true);
    setSaid(null);
    try {
      const a = await send("post", "/audit/usage/credit", undefined,
        { provider: String(f.get("provider")), usd: Number(f.get("usd")), note: String(f.get("note") ?? "") });
      setSaid({ text: `Recorded: ${a.label} credit, ${left(a.credit_left, "overdrawn")}${(a.credit_left ?? 0) < 0 ? "" : " left"}.`, bad: false });
      form.reset();
      void done();
    } catch (err) {
      setSaid({ text: `Not recorded: ${err instanceof Error ? err.message : String(err)}`, bad: true });
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <form className="credit" aria-label="Record a credit reading" onSubmit={submit}>
        <label>Provider<select name="provider" required>{Object.entries(PROVIDERS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
        <label>Balance (USD)<input name="usd" type="number" min="0" step="0.01" required /></label>
        <label>Note<input name="note" type="text" maxLength={200} placeholder="console, after top-up" /></label>
        <button type="submit" className="primary" disabled={busy}>{busy ? "Recording…" : "Record reading"}</button>
        <span role="status" className={said?.bad ? "err" : undefined}>{said?.text}</span>
      </form>
      <p className="hint">Needs a person&apos;s credential (the API token; no agent token). Same as <code>ai-audit credit set &lt;provider&gt; &lt;usd&gt;</code> or <code>POST /audit/usage/credit</code>.</p>
    </>
  );
}

type Lane = Budget["lanes"][number];
const used = (l: Lane) => (l.cap ? l.month_spent / l.cap : 0);

function LaneCaps({ lanes }: { lanes: Lane[] }) {
  return (
    <div className="bars">
      {[...lanes].sort((a, b) => used(b) - used(a) || b.month_spent - a.month_spent).map((l) => {
        const tone = !l.cap ? "" : used(l) >= 1 ? "critical" : used(l) >= NEAR ? "warn" : "";
        const pct = Math.min(used(l), 1) * 100;
        return (
          <div key={l.lane}>
            <div className="top">
              <span className="name">{laneLabel(l.lane)}{tone && <> <span className={`status ${tone}`}>{tone === "critical" ? "⛔ capped" : "⚠ near cap"}</span></>}</span>
              <span className="amount">{money(l.month_spent)}{l.cap == null ? " · no cap" : l.cap === 0 ? " · switched off (cap $0)" : ` of ${money(l.cap)}`}</span>
            </div>
            {!!l.cap && (
              <div className="track of-cap" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(pct)} aria-label={`${laneLabel(l.lane)}, share of its cap`}>
                <div className={`fill ${tone}`} style={{ width: `${pct}%` }} />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function BudgetPage() {
  const { data, error, reload } = useApi("/audit/usage/budget.json", undefined, { poll: 60_000 });
  return (
    <div className="usage">
      <PageHead title="Budget" sub={data ? <>Model API spend since {day(data.month.start)} · updated {builtAt(data.generated_at)} · what it achieved: <AppLink href="/ui/cost">cost efficiency</AppLink></> : undefined} />
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <Headline m={data.month} />
          <Grid>
            <Card title="Budget and credit left, per provider"
              hint="Budget left: this budget month's cap (config/limits.yaml) minus spend. Credit left: the account's prepaid balance as a person last read it, minus the spend recorded here since. Other use of the same account isn't seen, so record a fresh reading now and then. Runs out: at the last 7 days' recurring burn.">
              <Accounts rows={data.accounts} />
              <CreditForm done={reload} />
            </Card>
            <Card title="Lane budgets this month" hint="Spend against each lane's monthly cap, fullest first. A lane at its cap refuses calls until the reset.">
              <LaneCaps lanes={data.lanes} />
            </Card>
          </Grid>
        </>
      )}
    </div>
  );
}
