"use client";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Card, Empty, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, words } from "@/lib/format";
import { patched, useUrlState } from "@/lib/location";
import { day, reading, signed, usd, waitingFor } from "../fmt";
import { Code, On, Table, Verdict } from "../parts";
import { useSection } from "../sections";

type Changes = Json<"/audit/trust/harness-changes.json">;
type Change = Changes["changes"][number];
const LIMIT = 25;
const START = { state: "", offset: "0" };

const State = ({ of: c }: { of: Change }) => <Verdict state={c.state} label={words(c.state)} />;
const Read = ({ of: r }: { of: { value?: number | null; n?: number | null } | null | undefined }) =>
  <>{reading(r)}{r?.value != null && r.n != null && <span className="muted"> n={int(r.n)}</span>}</>;

function spentOn(s: Change["spend"]): string {
  return [s.lanes.join(", "), s.note_prefix && `note ${s.note_prefix}…`, s.manual_usd != null && `${usd(s.manual_usd)} outside the ledger`,
    s.status === "accruing" && "accruing", s.status === "ledger_unreadable" && "ledger unreadable"].filter(Boolean).join(" · ");
}
const Observed = ({ of: c }: { of: Change }) =>
  <>{signed(c.observed_effect)}{c.observed_effect != null && c.state === "insufficient" && <span className="muted"> (insufficient, not a gain)</span>}</>;

function ChangeDetail({ of: c }: { of: Change }) {
  const where = spentOn(c.spend);
  return (
    <div className="detail">
      <h2>{c.change}</h2>
      <p className="muted"><Code>{c.id}</Code> · {c.component}{c.problem && ` · ${c.problem}`} · <On iso={c.at} /></p>
      <p><State of={c} />{c.state === "waiting" && ` ${waitingFor(c)}`}</p>
      <h3>Why</h3><p>{c.rationale}</p>
      <h3>What judges it</h3>
      <p><Code>{c.metric}</Code>: expected {c.expect} ({c.better === "down" ? "lower" : "higher"} is better){c.expected_value && `, ${c.expected_value}`}</p>
      <Table heads={["", { num: "Before" }, { num: "After" }, { num: "Expected effect" }, { num: "Observed effect" }]} rows={[c]} empty=""
        cells={() => ["Metric", <Read key="" of={c.latest?.before ?? c.before} />, <Read key="" of={c.latest?.after} />, signed(c.expected_effect), <Observed key="" of={c} />]} />
      {c.latest?.margin != null && <p className="muted">A difference of up to {String(c.latest.margin)} is chance in samples like these.</p>}
      {c.latest && <p className="muted">Last observed <On iso={c.latest.at} />, {int(c.observations)} in all.</p>}
      <h3>What it cost</h3>
      <p>{usd(c.spend.usd, "unknown")}{where && <span className="muted"> · {where}</span>}</p>
      {c.usd_per_unit != null && <p>{usd(c.usd_per_unit)} per unit of gain</p>}
      {c.spend_lines.map((l) => <p key={l.at} className="muted">{usd(l.usd)} on <On iso={l.at} />: {l.note}</p>)}
    </div>
  );
}

function Counts({ of: d }: { of: Changes }) {
  return (
    <div className="facts" id="spendgain">
      {Object.entries(d.counts).filter(([, n]) => n).map(([k, n]) => <span key={k}>{int(n)} {words(k)}</span>)}
      <span>{usd(d.spend.usd)} spent on {int(d.spend.changes_priced)} priced changes</span>
      {!!d.spend.changes_unknown && <span>{int(d.spend.changes_unknown)} with spend unknown</span>}
    </div>
  );
}

export function HarnessChangesPage() {
  const { state: f, set } = useUrlState(START);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/trust/harness-changes.json", { query: { state: f.state, limit: LIMIT, offset } });
  const panel = useListPanel("harness-changes", data?.changes.map((c) => c.id), (id) =>
    `/ui/trust/harness-changes?${patched("", { ...f, open: id }, START)}`); // the filter and page too: the panel reads the change from the list
  useSection(!!data);
  return (
    <div className="trust">
      <PageHead title="Harness changes" sub={<>Each change to a prompt, guard, seed, evidence rule or autonomy setting: what it did and what it cost · <a href="/audit/trust/harness-changes.json">JSON</a></>} />
      <Card hint={<>
        Recorded with <Code>ai-audit harness-change</Code>. A gate metric is observed nightly once its judge date passes; below the gate&apos;s minimum
        sample, on either side, the verdict is <b>insufficient</b>, never a confirmation. Spend is read from the spend ledger when the page loads,
        plus anything paid outside it; a change that names no spend shows <b>unknown</b>, never $0. The effect is after minus before, in the
        metric&apos;s units; $ per unit of gain shows only when both are known, the gain is positive and the verdict isn&apos;t insufficient.
      </>}>
        <div id="changes" />
        {data && <Counts of={data} />}
        <div className="toolbar" role="group" aria-label="Filters">
          <Pick label="Verdict" value={f.state} options={data?.counts ?? {}} onChange={(state) => { panel.close(); set({ state, offset: "" }); }} />
        </div>
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.changes.length ? <Empty>{f.state ? "No change has this verdict." : "No change is recorded yet."}</Empty> : (
          <div className="table-wrap">
            <table className="rows">
              <thead><tr><th>Change</th><th>Date</th><th>Verdict</th><th>Metric</th><th className="num">Before</th><th className="num">After</th><th className="num">Expected</th><th className="num">Observed</th><th className="num">Spend</th><th className="num">$ / unit</th></tr></thead>
              <tbody>
                {data.changes.map((c) => (
                  <tr key={c.id} {...rowProps(panel, c.id)}>
                    <td><div className="change"><RowLink panel={panel} id={c.id}>{c.change}</RowLink></div><div className="muted mono">{c.id} · {c.component}</div></td>
                    <td className="nowrap">{day(c.at)}</td>
                    <td><State of={c} />{c.state === "waiting" && <div className="muted">{waitingFor(c)}</div>}</td>
                    <td className="mono metric">{c.metric}</td>
                    <td className="num"><Read of={c.latest?.before ?? c.before} /></td>
                    <td className="num"><Read of={c.latest?.after} /></td>
                    <td className="num">{c.expected_effect == null ? c.expect : signed(c.expected_effect)}</td>
                    <td className="num"><Observed of={c} /></td>
                    <td className="num">{usd(c.spend.usd, "unknown")}{c.spend.accruing && <div className="muted">accruing</div>}</td>
                    <td className="num">{usd(c.usd_per_unit)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {data && <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </Card>
      <SidePanel panel={panel} label="Harness change" full={null}>{(id) => {
        const c = data?.changes.find((x) => x.id === id);
        return c ? <ChangeDetail of={c} /> : data ? <p className="muted">This change isn&apos;t in the list as filtered.</p> : <Waiting error={error} />;
      }}</SidePanel>
    </div>
  );
}
