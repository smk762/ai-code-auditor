"use client";
import { type FormEvent, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { CopyLine } from "@/components/Handoff";
import { Card, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { plural } from "@/lib/format";
import { agentLine, personLine } from "../../fmt";
import { Code, Expires, List, Source, Table } from "../../parts";
import { useSection } from "../../sections";
import { CommonInputs, LineForm, RevokeDialog, Said, useGrantForm, useWrite, type Write } from "../grants";

type Policy = Json<"/audit/trust/policy/tag.json">;
type Level = Policy["tag_route"]["levels"][number];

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

export function TagGrantsPage() {
  const policy = useApi("/audit/trust/policy/tag.json");
  const decided = useApi("/audit/autonomy/tag-grants.json"); // asks GitHub per grant, so seconds behind the rest
  const write = useWrite();
  const [revoking, setRevoking] = useState("");
  const p = policy.data, t = p?.tag_route;
  useSection(!!p);
  const reload = () => { void policy.reload(); void decided.reload(); };
  const limits = decided.data ?? LIMITS;
  const would = (id: string) => {
    const d = decided.data?.grants.find((g) => g.id === id)?.decide;
    if (d) return <>{d.would_tag ? "tag" : <span className="muted">not tag</span>}<div className="muted">{d.text}</div>{decided.error && <div className="err">Could not ask again: {decided.error}</div>}</>;
    return <span className={decided.error ? "err" : "muted"}>{decided.error ? `Could not ask: ${decided.error}` : "asking GitHub…"}</span>;
  };
  return (
    <div className="trust" id="tag-grants-head">
      <PageHead title="Tag grants" sub="Nothing on this page tags a repo. A person grants a level here; the tag route tags when it is asked and every condition holds then." />
      {!p || !t ? <Waiting error={policy.error} /> : (
        <div className="grid">
          <Card title="Live grants" hint={<>{p.tag_grants.rule} <Source>{p.tag_grants.source}</Source></>}>
            <StaleNote error={policy.error} />
            <Table id="tag-grants" heads={["Repo", "Up to", "Reason", "By", "Expires", "The route would", ""]} rows={p.tag_grants.live} keyOf={(r) => r.id} empty="no live tag grant" cells={(r) => [
              <><Code>{r.repo}</Code><div className="muted mono">{r.id}</div></>, <Code key="">{r.level}</Code>, <div key="" className="long">{r.reason}</div>, r.by,
              <span key="" className="nowrap"><Expires iso={r.expires} /></span>, <div key="" className="long">{would(r.id)}</div>,
              <button key="" type="button" className="secondary" disabled={write.busy} aria-label={`Revoke ${r.id}`} onClick={() => setRevoking(r.id)}>Revoke</button>]} />
            <p className="hint">&quot;The route would&quot; is the tag route&apos;s answer now for the repo at its level, read from GitHub and the server&apos;s records (nothing is tagged): <Code>{t.decide}</Code>. Every level: <AppLink href="/ui/trust/tagging">Tagging</AppLink>.</p>
          </Card>
          <Card title="Grant a tag level"><GrantForm levels={p.tag_grants.levels} limits={limits} write={write} reload={reload} /></Card>
          <Card title="The line that asks for a tag" hint={<>Ask the route with this line (an agent&apos;s own token, or a person&apos;s credential), MCP <Code>tag_repo</Code>, or <Code>ai-audit tag run</Code>; whether it would: <Code>tag_decide</Code>.</>}>
            <div id="tag-line"><TagLine levels={t.levels} /></div>
          </Card>
          <Card title="What the tag route checks" hint={<>
            {t.rule} <Code>{t.route}</Code>; ahead of time <Code>{t.decide}</Code>. An rc waits {plural(t.rc_age_nights, "night")} after its nightly; next
            versions <List of={Object.entries(t.next_version).map(([r, v]) => `${r}: ${v}`)} />. <Source>{t.source}</Source>
          </>}>
            <Table id="tag-conditions" heads={["Refusal code", "Level", "Must hold", "Source"]} rows={t.conditions} keyOf={(r) => r.code} empty="none"
              cells={(r) => [<Code key="">{r.code}</Code>, <List key="" of={r.levels} />, r.rule, <Source key="">{r.source}</Source>]} />
          </Card>
        </div>
      )}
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
