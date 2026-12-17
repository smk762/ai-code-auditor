"use client";
import { Card, StaleNote } from "@/components/ui";
import type { Json } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { pct } from "../fmt";
import { Code, NotYet, Table, Tag } from "../parts";

type Report = Json<"/audit/trust/evidence.json">;

const CAUSE: Record<string, string> = {
  fix_is_the_test: "the fix is the test", patch_or_base: "patch or base", credentials: "permission or credentials",
  validator: "validator gap or fault", environment: "validator environment", not_testable: "not testable by design",
  no_test_ran: "no test could run", no_repro: "test doesn't show the bug", unknown: "unknown",
};
const FIDELITY: Record<string, string> = {
  exercises_the_bug: "exercises the bug", adjacent: "adjacent: right code, wrong property",
  unrelated: "unrelated to the finding", unclear: "can't tell (not counted)",
};

function Causes({ of: c }: { of: Report["causes"] }) {
  const shown = c.causes.filter((k) => c.by_cause[k]);
  const p = c.precision;
  if (!c.total) return <Card title="Why packs end unverified or waived"><p className="muted" id="causes">No pack is unverified or resolved on a waiver.</p></Card>;
  return (
    <Card title="Why packs end unverified or waived" hint={<>
      {int(c.total)} packs that are unverified now or resolved on a waiver, one cause each (rules, no model calls). A report only: it changes no pack or
      gate. {p.status === "measured" ? `Agreement with hand labels: ${pct(p.overall)} over ${int(p.n)}.` : `Precision: insufficient (${int(p.n)} of ${int(p.min_sample)} hand labels).`}
      {" "}<a href="/ui/outcome-labels">Label them</a>.
    </>}>
      <Table id="causes" heads={["Cause", { num: "Unverified" }, { num: "Waived" }, "Packs"]} rows={shown} keyOf={(k) => k} empty="" cells={(k) => {
        const total = c.by_cause[k] ?? 0, agreed = p.by_cause?.[k];
        return [
          <>{CAUSE[k] ?? k}{agreed && <span className="muted"> {pct(agreed.precision)} of {int(agreed.n)} labelled</span>}</>,
          int(c.by_outcome.unverified?.[k]), int(c.by_outcome.waived?.[k]),
          <>{(c.examples[k] ?? []).map((e, i) => <span key={e.pack_id}>{i > 0 && ", "}<a href={packUrl(e.pack_id)} title={e.title}>{e.repo}</a></span>)}{total > 8 && <span className="muted"> +{int(total - 8)}</span>}</>];
      }} />
      <details><summary>By repo</summary>
        <Table heads={["Repo", ...shown.map((k) => ({ num: CAUSE[k] ?? k }))]} rows={Object.entries(c.by_repo)} keyOf={([r]) => r} empty="none"
          cells={([r, m]) => [r, ...shown.map((k) => (m[k] ? int(m[k]) : "—"))]} />
      </details>
    </Card>
  );
}

function Fidelity({ of: f }: { of: Report["fidelity"] }) {
  return (
    <Card title="Do repro tests exercise the bug?" hint={<>
      {int(f.repro_resolved)} packs resolved on a test that fails on dev and passes with the fix. That proves <i>a</i> test, not that it tests the finding.
      Informational only: it changes no pack or gate. {f.status === "measured" ? `${pct(f.exercises_rate)} of ${int(f.n)} labelled exercise the bug.`
        : `Share: insufficient (${int(f.n)} of ${int(f.min_sample)} hand labels).`} <a href="/ui/repro-labels">Label them</a>.
    </>}>
      <Table id="fidelity" heads={["Label", { num: "Packs" }]} rows={Object.entries(f.labels)} keyOf={([k]) => k} empty="No label yet." cells={([k, n]) => [FIDELITY[k] ?? k, int(n)]} />
    </Card>
  );
}

function Runtime({ of: r }: { of: Report["runtime"] }) {
  const other = Object.values(r.not_runtime).reduce((a, b) => a + b, 0);
  if (!r.total) return <Card title="Runtime-unchecked resolutions"><p className="muted" id="runtime">No pack was resolved on a waiver that needs a running system.</p></Card>;
  return (
    <Card title="Runtime-unchecked resolutions" hint={<>
      {int(r.total)} packs resolved on a waiver because the behaviour needs a running system (a live service, GPU, hardware, database, network or a check
      by hand). <Code>validate_patch</Code> runs hermetically, so nothing has checked these fixes against what is deployed. Kept apart from repro and tests
      resolutions, and a report only: it changes no pack, headline or gate.
      {!!other && ` ${int(other)} other not-testable or environment waivers are harness gaps or have nothing to test, so they aren't listed.`}
      {r.total > r.items.length && ` Showing the newest ${int(r.items.length)}.`}
    </>}>
      <Table id="runtime" heads={["Pack", "Repo", "Needs", "Waiver", "Resolved"]} rows={r.items} keyOf={(i) => i.pack_id} empty="none" cells={(i) => [
        <a key="" href={packUrl(i.pack_id)}>{i.title || i.pack_id}</a>, i.repo, <Tag key="">{i.needs}</Tag>, <div key="" className="long muted">{i.waiver}</div>,
        i.resolved_at ? new Date(i.resolved_at).toLocaleDateString() : "—"]} />
      <details><summary>By repo</summary>
        <Table heads={["Repo", { num: "Runtime-unchecked" }]} rows={Object.entries(r.by_repo)} keyOf={([k]) => k} empty="none" cells={([k, n]) => [k, int(n)]} />
      </details>
    </Card>
  );
}

/** How far a resolved pack can be believed, per repo and by cause. Its own request: the gates stay if it fails. */
export function Evidence({ data: d, error }: { data: Report | undefined; error: string }) {
  return (
    <>
      <div className="span-12" id="evidence">
        <h2 className="part">Per repo and causes</h2>
        <p className="hint">How far a resolved pack can be believed{d && <> · measured {ago(d.generated_at)} · <a href="/audit/trust/evidence.json">JSON</a></>}</p>
        {!d ? <NotYet error={error} /> : <StaleNote error={error} />}
      </div>
      {d && (
        <>
          <Causes of={d.causes} />
          <Fidelity of={d.fidelity} />
          <Runtime of={d.runtime} />
          <Card title="Per repo" hint={<><b>Lint-only</b>: share of validator resolutions where no tests ran. <b>Regressed</b>: resolved packs whose issue came back after the fix. <b>Persistence</b>: share of a scan&apos;s findings the next scan of the repo reports again.</>}>
            <Table id="repos" heads={["Repo", { num: "Validator resolutions" }, { num: "Lint-only" }, { num: "Observed" }, { num: "Regressed" }, { num: "Disputed" }, { num: "Persistence" }]}
              rows={d.repos} keyOf={(r) => r.repo} empty="No data yet." cells={(r) => [r.repo, int(r.validator), pct(r.lint_rate), int(r.observed),
                r.regressed ? int(r.regressed) : "—", r.disputed ? int(r.disputed) : "—", pct(r.persistence)]} />
          </Card>
        </>
      )}
    </>
  );
}
