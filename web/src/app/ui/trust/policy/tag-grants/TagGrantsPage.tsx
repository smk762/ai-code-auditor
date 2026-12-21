"use client";
import { type FormEvent, useState } from "react";
import { CopyLine } from "@/components/Handoff";
import { Card, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { ago, plural } from "@/lib/format";
import { agentLine, personLine, sha } from "../../fmt";
import { Code, Codes, Expires, List, On, Source, Table } from "../../parts";
import { useSection } from "../../sections";
import { CommonInputs, LineForm, RevokeDialog, Said, useGrantForm, useWrite, type Write } from "../grants";

type Policy = Json<"/audit/trust/policy/tag.json">;
type Level = Policy["tag_route"]["levels"][number];
type State = Json<"/audit/trust/tagging/state.json">;
type Answer = Json<"/audit/trust/tagging.json">["repos"][number]["levels"][number];

const ROUTE = "/audit/autonomy/tag-grants";
// Until the slow read answers with the server's own limits. The server checks them whatever this form allows.
const LIMITS = { max_days: 30, min_reason: 20 };

const Levels = ({ of, value, onChange }: { of: readonly Level[]; value: Level; onChange: (l: Level) => void }) =>
  <select name="level" value={value} onChange={(e) => onChange(e.target.value as Level)}>{of.map((l) => <option key={l}>{l}</option>)}</select>;

function GrantForm({ levels, limits, write, reload }: { levels: readonly Level[]; limits: typeof LIMITS; write: Write; reload: () => void }) {
  const f = useGrantForm({ repo: "", level: levels[0] ?? "nightly", days: "7", reason: "", by: "" });
  const { v } = f;
  const body = (expires: string) => ({ repo: v.repo.trim(), level: v.level, reason: v.reason.trim(), by: v.by.trim(), expires });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    void write.run("Not granted", async () => {
      const res = await send("post", ROUTE, undefined, body(f.expires(Date.now())));
      reload();
      return `Granted ${res.id} until ${res.expires}`;
    });
  };
  return (
    <form id="tag-grant-form" onSubmit={submit} aria-label="Grant a tag level">
      <div className="fields">
        <label>Repo <input type="text" name="repo" required placeholder="forge" value={v.repo} onChange={(e) => f.set({ repo: e.target.value })} /></label>
        <label>Up to <Levels of={levels} value={v.level} onChange={(level) => f.set({ level })} /></label>
        <CommonInputs v={v} set={f.set} maxDays={limits.max_days} minReason={limits.min_reason} />
      </div>
      <div className="act"><button className="primary" disabled={write.busy}>Grant</button> <Said of={write} /></div>
      <p className="hint">A person&apos;s credential only (the shared token or an admin JWT): every agent token is refused, admin included.</p>
      <details><summary>Same request, as a line for a shell</summary>
        <CopyLine label="The same grant as a request" rows={3} text={personLine(ROUTE, body(f.shown), window.location.origin)} />
      </details>
    </form>
  );
}

function TagLine({ levels }: { levels: readonly Level[] }) {
  const [repo, setRepo] = useState("");
  const [level, setLevel] = useState<Level>(levels[0] ?? "nightly");
  return (
    <LineForm button="Copy the line" label="The tag line" line={agentLine("/audit/autonomy/tag", { repo: repo.trim() || "<repo>", level })}>
      <label>Repo <input type="text" name="repo" required placeholder="forge" value={repo} onChange={(e) => setRepo(e.target.value)} /></label>
      <label>Level <Levels of={levels} value={level} onChange={setLevel} /></label>
    </LineForm>
  );
}

function WhyNot({ of: x }: { of: Answer }) {
  const unchecked = Object.entries(x.not_checked);
  if (x.would_tag && !x.harm?.note && !unchecked.length) return <>—</>;
  return (
    <>
      {!x.would_tag && <><Codes codes={x.codes} />{x.reasons.map((m) => <div key={m} className="muted">{m}</div>)}</>}
      {unchecked.map(([k, why]) => <div key={k}>Not checked, <Code>{k}</Code>: {why}</div>)}
      {x.harm?.note && <div className="muted">{x.harm.note}</div>}
    </>
  );
}

/** Asked only when a repo has a grant. It reads GitHub, so it comes seconds after the rest. */
function NextTag({ asked }: { asked: boolean }) {
  const { data, error } = useApi("/audit/trust/tagging.json", undefined, { skip: !asked });
  if (!asked) return <p className="muted">Nothing to ask: no repo has a live tag grant.</p>;
  if (!data) return error ? <Waiting error={error} /> : <p className="muted" role="status">Asking the tag route: it reads GitHub for each repo and level, which takes a few seconds…</p>;
  return (
    <>
      <StaleNote error={error} />
      {data.repos.map((r) => (
        <div key={r.repo}>
          <h3>{r.repo}</h3>
          <Table heads={[{ label: "Level", term: "tag_level" }, { label: "Would tag", term: "route_would" }, "Or why not"]} rows={r.levels} keyOf={(x) => x.level} empty="no level" cells={(x) => [
            <><Code>{x.level}</Code>{!r.granted.includes(x.level) && <span className="muted"> not granted</span>}</>,
            x.would_tag ? <><Code>{x.tag}</Code> on <Code>{sha(x.sha)}</Code></> : <span className="muted">no</span>,
            <WhyNot key="" of={x} />]} />
        </div>
      ))}
      <p className="hint">Read {ago(data.generated_at)}{data.cached && " (kept a few minutes)"}. Only the act checks: <List of={Object.keys(data.not_checked)} />.</p>
    </>
  );
}

function Nightly({ of: n }: { of: State["nightly"] }) {
  if (!n) return <>The nightly step (<Code>ai-audit tag nightly</Code>) hasn&apos;t run yet.</>;
  return (
    <>
      Last nightly step (<Code>ai-audit tag nightly</Code>) <On iso={n.at} />{n.dry_run && " (dry run)"}:{" "}
      {n.note || n.calls.map((c, i) => (
        <span key={`${c.repo}/${c.level}`}>{i > 0 && " · "}{c.repo} <Code>{c.level}</Code> {c.outcome}{!!c.codes.length && <> (<List of={c.codes} />)</>}</span>
      ))}
    </>
  );
}

function LastTags({ of: t, error }: { of: State; error: string }) {
  return (
    <Card title="Last tags the server made">
      <StaleNote error={error} />
      <Table id="tag-recent" heads={["When", "Repo", "Tag", "Commit", "Asked by"]} rows={t.recent} keyOf={(r) => `${r.repo}/${r.tag}`} empty="The server hasn't made a tag yet."
        cells={(r) => [<On key="" iso={r.at} />, r.repo, <><Code>{r.tag}</Code> <span className="muted">{r.level}</span></>, <Code key="">{sha(r.sha)}</Code>,
          <>{r.caller || "—"}{r.grant && <div className="muted mono">{r.grant}</div>}</>]} />
      <p id="tag-nightly"><Nightly of={t.nightly} /></p>
    </Card>
  );
}

function LevelsCard({ of: t }: { of: State }) {
  return (
    <Card title="Levels and what each requires" hint={<>A grant for a level includes the levels below it. The same answer without the page: <Code>ai-audit trust status</Code>; per level, <Code>GET /audit/autonomy/tag/decide?repo=&amp;level=</Code>.</>}>
      <Table id="tag-levels" heads={[{ label: "Level", term: "tag_level" }, "Tags", "Requires, at the moment of the tag"]} rows={t.levels} keyOf={(l) => l.level} empty="none"
        cells={(l) => [<><Code>{l.level}</Code>{!!l.includes.length && <div className="muted">includes <List of={l.includes} /></div>}</>, l.tags, <Codes key="" codes={l.requires} />]} />
      <h3>Every level also needs</h3>
      <Codes codes={t.every_level} />
    </Card>
  );
}

export function TagGrantsPage() {
  const policy = useApi("/audit/trust/policy/tag.json");
  const decided = useApi("/audit/autonomy/tag-grants.json"); // asks GitHub per grant, so seconds behind the rest
  const write = useWrite();
  const [revoking, setRevoking] = useState("");
  const state = useApi("/audit/trust/tagging/state.json"); // the tags made, the levels and the nightly step
  const p = policy.data, t = p?.tag_route, s = state.data;
  // the levels and tags made are drawn without the policy too, so a link to them scrolls once both answers are in
  useSection((!!p || !!policy.error) && (!!s || !!state.error));
  const reload = () => { void policy.reload(); void decided.reload(); void state.reload(); };
  // The tagging state is its own request: it shows whether or not the grants' policy could be read.
  // Keyed on the grants, so a grant or revoke made here asks the tag route again.
  const nextTag = (
    <Card title="What the next tag would do" className="next-tag">
      <div id="tag-next">{s ? <NextTag key={s.grants.map((g) => g.id).join(" ")} asked={!!s.grants.length} /> : <Waiting error={state.error} />}</div>
    </Card>
  );
  const made = s ? <><LastTags of={s} error={state.error} /><LevelsCard of={s} /></> : <Card title="Last tags the server made"><Waiting error={state.error} /></Card>;
  const limits = decided.data ?? LIMITS;
  const would = (id: string) => {
    const d = decided.data?.grants.find((g) => g.id === id)?.decide;
    if (d) return <>{d.would_tag ? "tag" : <span className="muted">not tag</span>}<div className="muted">{d.text}</div>{decided.error && <div className="err">Could not ask again: {decided.error}</div>}</>;
    return <span className={decided.error ? "err" : "muted"}>{decided.error ? `Could not ask: ${decided.error}` : "asking GitHub…"}</span>;
  };
  return (
    <div className="trust" id="tag-grants-head">
      <PageHead title="Tagging" sub="Nothing on this page tags a repo. A person grants a level here; the tag route tags when it is asked and every condition holds then. It never merges." />
      {(!p || !t) && <Waiting error={policy.error} />}
      {/* One tree whether or not the policy is in: the next tag keeps its place, so the policy arriving after the
          tagging state doesn't remount it and ask the tag route (which reads GitHub) a second time. */}
      <div className="grid">
        {p && t && (
          <Card title="Live grants" term="tag_grant" hint={<>{p.tag_grants.rule} <Source>{p.tag_grants.source}</Source></>}>
            <StaleNote error={policy.error} />
            <Table id="tag-grants" heads={["Repo", { label: "Up to", term: "tag_level" }, "Reason", "By", "Expires", { label: "The route would", term: "route_would" }, ""]} rows={p.tag_grants.live} keyOf={(r) => r.id} empty="no live tag grant" cells={(r) => [
              <><Code>{r.repo}</Code><div className="muted mono">{r.id}</div></>, <Code key="">{r.level}</Code>, <div key="" className="long">{r.reason}</div>, r.by,
              <span key="" className="nowrap"><Expires iso={r.expires} /></span>, <div key="" className="long">{would(r.id)}</div>,
              <button key="" type="button" className="secondary" disabled={write.busy} aria-label={`Revoke ${r.id}`} onClick={() => setRevoking(r.id)}>Revoke</button>]} />
            <p className="hint">&quot;The route would&quot; is the tag route&apos;s answer now for the repo at its level, read from GitHub and the server&apos;s records (nothing is tagged): <Code>{t.decide}</Code>. Every level: <a href="#tag-levels">below</a>.</p>
          </Card>
        )}
        {nextTag}
        {p && t && (
          <>
            <Card title="Grant a tag level"><GrantForm levels={p.tag_grants.levels} limits={limits} write={write} reload={reload} /></Card>
            <Card title="The line that asks for a tag" hint={<>Ask the route with this line (an agent&apos;s own token, or a person&apos;s credential), MCP <Code>tag_repo</Code>, or <Code>ai-audit tag run</Code>; whether it would: <Code>tag_decide</Code>.</>}>
              <div id="tag-line"><TagLine levels={t.levels} /></div>
            </Card>
            <Card title="What the tag route checks" hint={<>
              {t.rule} <Code>{t.route}</Code>; ahead of time <Code>{t.decide}</Code>. An rc waits {plural(t.rc_age_nights, "night")} after its nightly; next
              versions <List of={Object.entries(t.next_version).map(([r, v]) => `${r}: ${v}`)} />. <Source>{t.source}</Source>
            </>}>
              <Table id="tag-conditions" heads={[{ label: "Refusal code", term: "refusal_code" }, "Level", "Must hold", "Source"]} rows={t.conditions} keyOf={(r) => r.code} empty="none"
                cells={(r) => [<Code key="">{r.code}</Code>, <List key="" of={r.levels} />, r.rule, <Source key="">{r.source}</Source>]} />
            </Card>
          </>
        )}
        {made}
      </div>
      {revoking && (
        <RevokeDialog id={revoking} minReason={limits.min_reason} write={write} close={() => setRevoking("")} revoke={async (reason, by) => {
          await send("post", "/audit/autonomy/tag-grants/{grant_id}/revoke", { path: { grant_id: revoking } }, { reason, by });
          reload();
          return `Revoked ${revoking}`;
        }} />
      )}
    </div>
  );
}
