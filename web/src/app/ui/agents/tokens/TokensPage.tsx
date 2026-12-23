"use client";
import { type FormEvent, useCallback, useRef, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { Card, Empty, Grid, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { apiUrl, type Json, send, useApi } from "@/lib/api";
import { ago, int, plural, until, when } from "@/lib/format";
import { define } from "@/lib/glossary";
import { useUrlState } from "@/lib/location";
import { type Ask, Confirm } from "./Confirm";
import { type Issue, issueLines, listLine, type Revoke, revokeLines, rotateLines } from "./commands";
import { NewToken, type Shown } from "./NewToken";
import { Writes } from "./Writes";
import "../agents.css";

type Report = Json<"/audit/agents/tokens.json">;
type Token = Report["tokens"][number];
type Flash = { text: string; bad: boolean };

const FILTERS = { agent: "", model: "", scope: "", label: "", dead: "0" };
const BLANK: Issue = { tool: "claude-code", model: "", scope: "work", expires_days: 90, label: "", note: "", confirm_admin: false };
const TONE: Record<Token["state"], string> = { live: "ok", rotating: "warn", revoked: "critical", expired: "critical" };
const choices = (values: string[] | undefined) => Object.fromEntries((values ?? []).map((v) => [v, null]));
const live = (t: Token) => t.state === "live" || t.state === "rotating";
/** A state sorts by how far the token is from working, not by its name. */
const STATES: Token["state"][] = ["live", "rotating", "expired", "revoked"];

export function TokensPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const query = { agent: f.agent, model: f.model, scope: f.scope, label: f.label };
  const { data, error, reload } = useApi("/audit/agents/tokens.json", { query }, { auth: true });
  const [shown, setShown] = useState<Shown | null>(null);
  const [ask, setAsk] = useState<Ask | null>(null);
  const [flash, setFlash] = useState<Flash | null>(null);
  const [busy, setBusy] = useState(false);
  const running = useRef(false);
  const hide = useCallback(() => setShown(null), []);
  const base = window.location.origin;

  /** One write at a time, then the list again. `failed` starts the message when it doesn't go through. */
  const act = async (failed: string, write: () => Promise<string>): Promise<boolean> => {
    if (running.current) return false;
    running.current = true;
    setBusy(true);
    setFlash(null);
    try {
      setFlash({ text: await write(), bad: false });
      void reload();
      return true;
    } catch (e) {
      setFlash({ text: `${failed}: ${e instanceof Error ? e.message : String(e)}`, bad: true });
      return false;
    } finally {
      running.current = false;
      setBusy(false);
    }
  };

  const issue = (body: Issue) => act("Not issued", async () => {
    const r = await send("post", "/audit/agents/tokens", {}, body);
    setShown({ line: r.suite_line, file: r.suite_file, host: r.label, why: `Issued ${r.agent} (${r.scope}), sha256 ${r.sha256}. ${r.shown_once}` });
    return `Issued ${r.agent}, sha256 ${r.sha256}.`;
  });

  const revoke = (body: Revoke, title: string, text: string) => setAsk({
    title, body: text, verb: "Revoke", lines: revokeLines(base, body),
    run: () => void act("Not revoked", async () => {
      const r = await send("post", "/audit/agents/tokens/revoke", {}, body);
      return `Revoked ${plural(r.count, "token")}${r.count ? `: ${r.revoked.join(", ")}` : ""}.`;
    }),
  });

  const rotate = (t: Token) => setAsk({
    title: `Replace ${t.sha256}?`, verb: "Rotate", lines: rotateLines(base, t.sha256),
    body: `A new token for ${t.agent ?? "the same agent"} is issued and shown once. The old one keeps working for ${data?.issue.rotate_grace_hours ?? "a few"} h, then stops.`,
    run: () => void act("Not rotated", async () => {
      const r = await send("post", "/audit/agents/tokens/{sha_prefix}/rotate", { path: { sha_prefix: t.sha256 } }, {});
      setShown({ line: r.suite_line, file: r.suite_file, host: r.label, why: `Replacement ${r.sha256} for ${r.agent} (${r.scope}); ${r.old_sha256} stops ${when(r.old_revoked_at)}. ${r.shown_once}` });
      return `${r.old_sha256} replaced by ${r.sha256}.`;
    }),
  });

  const rows = data?.tokens.filter((t) => f.dead === "1" || live(t)) ?? [];
  const hidden = (data?.tokens.length ?? 0) - rows.length;
  const columns: Column<Token>[] = [
    { key: "agent", label: "Agent", render: (t) => <span className="mono">{t.agent ?? "—"}</span> },
    { key: "scope", label: "Scope", term: "token_scope", render: (t) => t.scope ?? "—" },
    { key: "label", label: "Machine", term: "machine_label", render: (t) => <>{t.label || "—"}{t.note && <div className="muted">{t.note}</div>}</> },
    { key: "created", label: "Created", className: "nowrap", render: (t) => when(t.created) },
    { key: "expires", label: "Expires", className: "nowrap", render: (t) => <span title={when(t.expires)}>{t.expires ? until(t.expires) : "never"}</span> },
    { key: "last_used", label: "Last used", className: "nowrap", info: "Its last write request: the log keeps no reads.",
      render: (t) => <span title={when(t.last_used)}>{t.last_used ? ago(t.last_used) : "never recorded"}</span> },
    { key: "state", label: "State", info: <>Live, rotating, revoked or expired. <b>Rotating</b>: {define("rotating")}</>, sort: (t) => STATES.indexOf(t.state), render: (t) => (
      <>
        <span className={`status ${TONE[t.state]}`}>{t.state}</span>
        {t.state === "rotating" && <div className="muted">stops {until(t.revoke_at)}</div>}
        {t.rotated_to && <div className="muted">now <span className="mono">{t.rotated_to}</span></div>}
      </>
    ) },
    { key: "sha256", label: "sha256", info: "The first characters of the token's hash: enough to name a token, never enough to use it.", render: (t) => <span className="mono">{t.sha256}</span> },
    { key: "actions", label: "Actions", className: "nowrap", sort: false, render: (t) => (
      <>
        {t.state === "live" && <><button type="button" className="secondary" aria-label={`Rotate ${t.sha256}`} disabled={busy || !!shown} onClick={() => rotate(t)}>Rotate</button>{" "}</>}
        {live(t) && <button type="button" className="secondary" aria-label={`Revoke ${t.sha256}`} disabled={busy}
          onClick={() => revoke({ sha_prefix: t.sha256, agent: "", label: "" }, `Revoke ${t.sha256} now?`, `${t.agent ?? "Its agent"}${t.label ? ` on ${t.label}` : ""} is refused from its next request on.`)}>Revoke</button>}
      </>
    ) },
  ];
  return (
    <div className="agents-page">
      <PageHead title="Agent tokens" sub={data
        ? <>{int(data.tokens.length)} of {plural(data.total, "token")} match · store <span className="mono">{data.store}</span> · loaded {ago(data.generated_at)} · <AppLink href="/ui/agents">activity per agent</AppLink></>
        : "The list loads once you give the API token, an auth code or an admin agent token. Issuing, revoking and rotating take a person's, never an agent's."} />
      {shown && <NewToken shown={shown} close={hide} />}
      <p className={`flash ${flash?.bad ? "err" : "muted"}`} role="status">{busy ? "Working…" : flash?.text}</p>
      <Grid>
        <Card title="Tokens" hint="Each by its sha256 prefix: the token itself is shown once, when it is issued.">
          <div className="toolbar" role="group" aria-label="Filters">
            <Pick label="Agent" value={f.agent} onChange={(agent) => set({ agent })} options={choices(data?.facets.agent)} />
            <Pick label="Model" value={f.model} onChange={(model) => set({ model })} options={choices(data?.facets.model)} />
            <Pick label="Scope" value={f.scope} onChange={(scope) => set({ scope })} options={choices(data?.facets.scope)} />
            <Pick label="Machine" value={f.label} onChange={(label) => set({ label })} options={choices(data?.facets.label)} />
            <label><input type="checkbox" checked={f.dead === "1"} onChange={(e) => set({ dead: e.target.checked ? "1" : "0" })} /> show revoked and expired</label>
            <button type="button" className="secondary" onClick={() => void reload()}>{data ? "Refresh" : "Load"}</button>
          </div>
          {data && <StaleNote error={error} />}
          {!data ? <Waiting error={error} /> : !rows.length ? <Empty>No tokens match.{hidden ? ` ${plural(hidden, "revoked or expired one")} not shown.` : ""}</Empty> : (
            <DataTable label="Tokens" filter={false} columns={columns} rows={rows} keyOf={(t) => t.sha256} />
          )}
          <Shell lines={[listLine(`${base}${apiUrl("/audit/agents/tokens.json", { query })}`), "ai-audit agent-token list"]} />
        </Card>
        <IssueForm choices={data?.issue} busy={busy} waiting={!!shown} base={base} issue={issue} />
        <RevokeMany busy={busy} base={base} refuse={(text) => setFlash({ text, bad: true })} revoke={revoke} agents={data?.facets.agent} labels={data?.facets.label} />
      </Grid>
      <div className="trust agents-writes"><Grid><Writes /></Grid></div>
      <Confirm ask={ask} close={() => setAsk(null)} />
    </div>
  );
}

const Shell = ({ lines }: { lines: string[] }) => (
  <details className="commands"><summary>The same from a shell</summary>{lines.map((l) => <p key={l} className="mono">{l}</p>)}</details>
);

function IssueForm({ choices: c, busy, waiting, base, issue }: {
  choices: Report["issue"] | undefined; busy: boolean; waiting: boolean; base: string; issue: (body: Issue) => Promise<boolean>;
}) {
  const [b, setB] = useState(BLANK);
  const put = (patch: Partial<Issue>) => setB((was) => ({ ...was, ...patch }));
  const body: Issue = { ...b, tool: b.tool.trim(), model: b.model.trim(), label: b.label.trim(), note: b.note.trim(), confirm_admin: b.scope === "admin" && b.confirm_admin };
  const policy = Object.entries(c?.max_scope_by_model ?? {}).map(([m, s]) => `${m} at most ${s}`).join("; ");
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (await issue(body)) setB(BLANK);
  };
  return (
    <Card span={6} title="Issue a token">
      <form className="form" aria-label="Issue a token" onSubmit={submit}>
        <label>Tool <input type="text" list="tools" required value={b.tool} onChange={(e) => put({ tool: e.target.value })} /></label>
        <label>Model <input type="text" list="models" placeholder="claude-opus-5.5" value={b.model} onChange={(e) => put({ model: e.target.value })} /></label>
        <label>Scope <select value={b.scope} onChange={(e) => put({ scope: e.target.value as Issue["scope"] })}>
          {(c?.scopes ?? ["read", "work", "admin"] as const).map((s) => <option key={s}>{s}</option>)}
        </select></label>
        <label>Expires in (days) <input type="number" min={1} max={3650} placeholder="never" value={b.expires_days ?? ""} onChange={(e) => put({ expires_days: e.target.value ? Number(e.target.value) : null })} /></label>
        <label>Machine label <input type="text" placeholder="host name" pattern="[A-Za-z0-9][A-Za-z0-9._\-]{0,63}" value={b.label} onChange={(e) => put({ label: e.target.value })} /></label>
        <label>Note <input type="text" maxLength={200} value={b.note} onChange={(e) => put({ note: e.target.value })} /></label>
        {b.scope === "admin" && (
          <label className="check"><input type="checkbox" checked={b.confirm_admin} onChange={(e) => put({ confirm_admin: e.target.checked })} /> I mean to issue an admin token: it can decide and override (never manage tokens)</label>
        )}
        <datalist id="tools">{c?.tools.map((t) => <option key={t} value={t} />)}</datalist>
        <datalist id="models">{c?.models.map((m) => <option key={m} value={m} />)}</datalist>
        <div><button className="primary" disabled={busy || waiting}>Issue</button>{" "}
          <span className="muted">{waiting ? "Copy and close the new token above first." : policy && `Scope policy: ${policy}`}</span></div>
      </form>
      <Shell lines={issueLines(base, body)} />
    </Card>
  );
}

function RevokeMany({ busy, base, refuse, revoke, agents, labels }: {
  busy: boolean; base: string; refuse: (why: string) => void; agents: string[] | undefined; labels: string[] | undefined;
  revoke: (body: Revoke, title: string, text: string) => void;
}) {
  const [agent, setAgent] = useState("");
  const [label, setLabel] = useState("");
  const body = { agent: agent.trim(), label: label.trim(), sha_prefix: "" };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!body.agent && !body.label) { refuse("Name an agent or a machine label."); return; }
    revoke(body, "Revoke many tokens?", `Every live token${body.agent ? ` of ${body.agent}` : ""}${body.label ? ` on ${body.label}` : ""} is refused from its next request on.`);
  };
  return (
    <Card span={6} title="Revoke many" hint="Every live token of an agent, or of a machine; with both given, the tokens matching both. For one token, use its button in the list.">
      <form className="form" aria-label="Revoke many" onSubmit={submit}>
        <label>Agent <input type="text" list="held-agents" placeholder="claude-code:claude-haiku-5.5" value={agent} onChange={(e) => setAgent(e.target.value)} /></label>
        <label>Machine label <input type="text" list="held-labels" value={label} onChange={(e) => setLabel(e.target.value)} /></label>
        <datalist id="held-agents">{agents?.map((a) => <option key={a} value={a} />)}</datalist>
        <datalist id="held-labels">{labels?.map((l) => <option key={l} value={l} />)}</datalist>
        <div><button className="secondary" disabled={busy}>Revoke</button></div>
      </form>
      {(body.agent || body.label) && <Shell lines={revokeLines(base, body)} />}
    </Card>
  );
}
