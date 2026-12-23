"use client";
import { type FormEvent, useState } from "react";
import { CopyLine } from "@/components/Handoff";
import { AppLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { Card, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { agentLine, personLine } from "../../fmt";
import { Code, Expires, List, Source } from "../../parts";
import { useSection } from "../../sections";
import { CommonInputs, LineForm, RevokeDialog, Said, useGrantForm, useWrite, type Write } from "../grants";

type Grants = Json<"/audit/autonomy/grants.json">;
type Policy = Json<"/audit/trust/policy/merge.json">;
type Tier = "LOW" | "MEDIUM" | "HIGH";

const ROUTE = "/audit/autonomy/grants";
const EMPTY = { agent: "", repos: "", tier_ceiling: "" as "" | Tier, days: "7", reason: "", by: "" };

function GrantForm({ limits, write, reload }: { limits: Grants; write: Write; reload: () => void }) {
  const f = useGrantForm(EMPTY);
  const { v } = f;
  const body = (expires: string) => ({
    agent: v.agent.trim(), repos: v.repos.split(",").map((r) => r.trim()).filter(Boolean), tier_ceiling: v.tier_ceiling,
    reason: v.reason.trim(), by: v.by.trim(), expires,
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    void write.run("Not granted", async () => {
      const res = await send("post", ROUTE, undefined, body(f.expires(Date.now())));
      reload();
      return `Granted ${res.id} until ${res.expires}`;
    });
  };
  return (
    <form id="grant-form" onSubmit={submit} aria-label="Grant merge">
      <div className="fields">
        <label>Agent <input type="text" name="agent" required placeholder="claude-code:claude-opus-5.5 or *" value={v.agent} onChange={(e) => f.set({ agent: e.target.value })} /></label>
        <label>Repos <input type="text" name="repos" required placeholder="comma-separated" value={v.repos} onChange={(e) => f.set({ repos: e.target.value })} /></label>
        <label>Tier up to <select name="tier_ceiling" value={v.tier_ceiling} onChange={(e) => f.set({ tier_ceiling: e.target.value as "" | Tier })}>
          <option value="">any</option><option>LOW</option><option>MEDIUM</option><option>HIGH</option>
        </select></label>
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

function AgentsLine() {
  const [repo, setRepo] = useState("");
  const [pr, setPr] = useState("");
  return (
    <LineForm button="Copy the agent's line" label="The agent's merge line" line={agentLine("/audit/autonomy/merge", { repo: repo.trim() || "<repo>", pr: Number(pr) || 0 })}>
      <label>Repo <input type="text" name="repo" required placeholder="forge" value={repo} onChange={(e) => setRepo(e.target.value)} /></label>
      <label>PR <input type="number" name="pr" min={1} required value={pr} onChange={(e) => setPr(e.target.value)} /></label>
    </LineForm>
  );
}

const conditionColumns: Column<Policy["merge_route"]["conditions"][number]>[] = [
  { key: "code", label: "Refusal code", term: "refusal_code", render: (r) => <Code>{r.code}</Code> },
  { key: "rule", label: "Must hold" },
  { key: "source", label: "Source", render: (r) => <Source>{r.source}</Source> },
];

const TIERS: string[] = ["LOW", "MEDIUM", "HIGH"];
/** The live grants' columns. A grant with no ceiling covers every tier, so it sorts above HIGH. */
const grantColumns = (busy: boolean, revoke: (id: string) => void): Column<Grants["grants"][number]>[] => [
  { key: "agent", label: "Agent", value: (r) => `${r.agent} ${r.id}`, render: (r) => <><Code>{r.agent}</Code><div className="muted mono">{r.id}</div></> },
  { key: "repos", label: "Repos", value: (r) => r.repos.join(", "), render: (r) => <List of={r.repos} /> },
  { key: "tier_ceiling", label: "Tier up to", term: "tier_up_to", value: (r) => r.tier_ceiling || "any", sort: (r) => (r.tier_ceiling ? TIERS.indexOf(r.tier_ceiling) : TIERS.length),
    render: (r) => <Code>{r.tier_ceiling || "any"}</Code> },
  { key: "reason", label: "Reason", render: (r) => <div className="long">{r.reason}</div> },
  { key: "by", label: "By" },
  { key: "expires", label: "Expires", render: (r) => <span className="nowrap"><Expires iso={r.expires} /></span> },
  { key: "revoke", label: "", sort: false, value: () => null,
    render: (r) => <button type="button" className="secondary" disabled={busy} aria-label={`Revoke ${r.id}`} onClick={() => revoke(r.id)}>Revoke</button> },
];

function Conditions({ of: m, error }: { of: Policy["merge_route"]; error: string }) {
  const c = m.credential;
  return (
    <Card title="What the merge route checks" hint={<>{m.rule} <Code>{m.route}</Code>, method <Code>{m.method}</Code> into <Code>{m.base}</Code>. <Source>{m.source}</Source></>}>
      <StaleNote error={error} />
      <p>
        Merge identity <Code>{c.setting}</Code>: {c.set ? c.text : <strong>{c.text}</strong>}{c.problem && `: ${c.problem}`}.
        {c.identity && <> Merges as <Code>{c.identity}</Code>.</>} <span className="muted">{c.rule}</span>
      </p>
      <DataTable id="merge-conditions" label="Merge conditions" columns={conditionColumns} rows={m.conditions} keyOf={(r) => r.code} />
    </Card>
  );
}

export function MergeGrantsPage() {
  const grants = useApi("/audit/autonomy/grants.json");
  const policy = useApi("/audit/trust/policy/merge.json");
  const write = useWrite();
  const [revoking, setRevoking] = useState("");
  const g = grants.data, p = policy.data;
  useSection(!!g && !!p);
  const reload = () => void grants.reload();
  return (
    <div className="trust">
      <PageHead title="Merge grants" sub={<>Nothing on this page merges a PR. A person grants or revokes merge here, or merges the PR on GitHub themselves.</>} />
      <div className="grid">
        <Card title="Live grants" term="merge_grant" hint={p && <>{p.merge_grants.rule} <Source>{p.merge_grants.source}</Source></>}>
          {g && <StaleNote error={grants.error} />}
          {!g ? <Waiting error={grants.error} /> : (
            <DataTable id="grants" label="Merge grants" columns={grantColumns(write.busy, setRevoking)} rows={g.grants} keyOf={(r) => r.id} empty="no live grant" />
          )}
          <p className="hint" id="merge-who">
            A grant merges nothing by itself: it lets the merge route say yes when the agent asks, with its own agent token (MCP <Code>merge_pr</Code>, or the
            line below). To merge now, merge the PR on GitHub yourself.
          </p>
        </Card>
        <Card title="Grant merge" hint="Only verified records earn a rank, so a grant is how a person vouches for an agent whose good history predates them.">
          {g ? <GrantForm limits={g} write={write} reload={reload} /> : <Waiting error={grants.error} />}
        </Card>
        <Card title="The agent's merge line" hint={<>
          After a grant, nothing merges until the agent asks. It asks the server to merge its own green PR with its own token: MCP <Code>merge_pr</Code> (whether
          it may: <Code>merge_decide</Code>), or this line.
        </>}>
          <div id="merge-line"><AgentsLine /></div>
        </Card>
        {p ? <Conditions of={p.merge_route} error={policy.error} /> : <Card title="What the merge route checks"><Waiting error={policy.error} /></Card>}
      </div>
      <p className="hint">What earns merge without a grant: <AppLink href="/ui/trust/policy#earned">the trust policy</AppLink>.</p>
      {revoking && g && (
        <RevokeDialog id={revoking} minReason={g.min_reason} write={write} close={() => setRevoking("")} revoke={async (reason, by) => {
          await send("post", "/audit/autonomy/grants/{grant_id}/revoke", { path: { grant_id: revoking } }, { reason, by });
          reload();
          return `Revoked ${revoking}`;
        }} />
      )}
    </div>
  );
}
