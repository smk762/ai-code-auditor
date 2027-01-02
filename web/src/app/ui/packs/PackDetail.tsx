"use client";
import "./packs.css";
import { type FormEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { AppLink, ExtLink } from "@/components/AppLink";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { Markdown } from "@/components/Markdown";
import { Badge, Card, Grid, InfoTip, Severity, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, send, useApi } from "@/lib/api";
import { ago, int, when, words } from "@/lib/format";
import type { Term } from "@/lib/glossary";
import { findingUrl, packsUrl, packUrl, repoUrl, runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { css, neutral } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { GROUP_TOKEN, groupOf } from "../work/show";
import { ACTIVE, BlockedNote, PackPrs, PackStatus, type Status, STATUS_TERM, STATUSES, WikiLinks } from "./parts";

type Detail = Json<"/audit/packs/{pack_id}/detail.json">;

export function hashTarget(rawHash: string): string {
  try { return decodeURIComponent(rawHash); } catch { return rawHash; }
}

export function statusFormKey(packId: string): string { return packId; }

const PackLink = ({ id, children }: { id: string; children?: React.ReactNode }) => <a href={packUrl(id)}>{children ?? id}</a>;

/** Saves one change at a time; the button is off until the answer is back. */
function StatusForm({ pack, onSaved }: { pack: Detail; onSaved: (status: string) => void }) {
  const [choice, setChoice] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<{ ok: boolean; text: string } | null>(null);
  const status = (choice ?? pack.status) as Status;
  const save = async (e: FormEvent) => {
    e.preventDefault();
    if (busy) return;
    const why = note.trim();
    if (status === "resolved" && why.length < 20) {
      setSaid({ ok: false, text: "Resolving here is an override: say why in the note (at least 20 characters), or resolve it through validate_patch." });
      return;
    }
    setBusy(true);
    setSaid(null);
    try {
      const out = await send("post", "/audit/packs/{pack_id}/status", { path: { pack_id: pack.id } },
        { status, force: false, take_reserved: false, take_past_cap: false, fixes_dev: false, note: status === "resolved" ? "" : why, override_reason: status === "resolved" ? why : "" });
      setNote("");
      setChoice(null);
      setSaid({ ok: true, text: `Saved: ${words(out.status)}` });
      onSaved(out.status);
    } catch (err) {
      setSaid({ ok: false, text: `Not saved: ${err instanceof Error ? err.message : String(err)}` });
    } finally {
      setBusy(false);
    }
  };
  return (
    <form onSubmit={save}>
      <div className="row">
        <select aria-label="Status" value={status} disabled={busy} onChange={(e) => setChoice(e.target.value)}>
          {STATUSES.map((s) => <option key={s} value={s}>{words(s)}</option>)}
        </select>
        <button type="submit" className="primary" disabled={busy}>{busy ? "Saving…" : "Save status"}</button>
        <span role="status" className={said ? (said.ok ? "status ok" : "err") : ""}>{said?.text}</span>
      </div>
      <textarea aria-label="Note" placeholder={status === "resolved" ? "Why this is resolved without validate_patch (at least 20 characters)" : "Note (optional)"}
        value={note} disabled={busy} onChange={(e) => setNote(e.target.value)} />
      <p className="hint">
        Needs the API token or auth code. The note is kept in the history. A pack resolves through{" "}
        <span className="mono">validate_patch</span> with evidence<InfoTip term="evidence" />; resolving it here is your
        override<InfoTip term="direct_resolve" label="About resolving by override" />.
      </p>
    </form>
  );
}

type Step = Detail["history"][number];
const STEP: Column<Step>[] = [
  { key: "at", label: "When", render: (h) => when(h.at) },
  { key: "status", label: "Status", render: (h) => words(h.status) },
  { key: "agent", label: "By", info: "The agent whose token made the change, when one did." },
  { key: "note", label: "Note", wide: true },
];

const HISTORY = "history"; // the table's window, as `?data=` names it
const DATA = { data: "" };

/** The pack's path as a timeline, the newest step first; the same steps are a table behind the link. */
function History({ rows }: { rows: Detail["history"] }) {
  const list = useRef<HTMLOListElement>(null);
  const { state } = useUrlState(DATA);
  // In the side panel this sits in a fold that starts closed, and a window inside a closed fold holds the page while
  // showing nothing. One opened by the address (a reload, a shared link) opens the fold first.
  useLayoutEffect(() => { if (state.data === HISTORY) list.current?.closest("details")?.setAttribute("open", ""); }, [state.data]);
  if (!rows.length) return <p className="muted">No status changes yet.</p>;
  const newest = [...rows].reverse();
  return (
    <>
      <ol className="timeline" aria-label="Status history" ref={list}>
        {newest.map((h, i) => {
          const group = groupOf(h.status);
          return (
            <li key={`${h.at}:${i}`}>
              <i aria-hidden="true" style={{ background: css(group ? GROUP_TOKEN[group] : neutral()) }} />
              <div><b>{words(h.status)}</b> <span className="muted" title={when(h.at)}>{ago(h.at)}</span>{h.agent && <span className="muted mono"> · {h.agent}</span>}</div>
              {h.note && <div className="note">{h.note}</div>}
            </li>
          );
        })}
      </ol>
      <div className="chart-foot"><div /><ViewData id={HISTORY} title="Status history" columns={STEP} rows={newest} note="Every status change, the newest first" /></div>
    </>
  );
}

const PROOF: Record<string, string> = {
  repro: "fails on dev, passes with the fix", tests: "tests ran", test_only: "test-only change", non_code: "docs/config only",
  structure: "violation gone, tests ran", waiver: "waived", none: "missing",
};
const PROOF_TERM: Record<string, Term> = {
  repro: "repro", tests: "evidence_tests", test_only: "evidence_test_only", non_code: "evidence_non_code", structure: "evidence_structure",
  waiver: "waiver", none: "unverified",
};

const TESTS_FROM: Record<string, string> = {
  named: "named by the agent", matched: "matched by module name", whole_run: "the whole run", not_recorded: "not recorded",
};

/** What validate_patch saw when it last judged this pack: why it resolved, or what's missing. */
function EvidenceCard({ ev }: { ev: NonNullable<Detail["evidence"]> }) {
  const term = PROOF_TERM[ev.kind];
  return (
    <Card title="Evidence" term="evidence">
      <p><span className={`status ${ev.kind === "none" ? "warn" : "ok"}`}>{PROOF[ev.kind] ?? words(ev.kind)}</span>
        {term && <InfoTip term={term} label={`About ${PROOF[ev.kind] ?? words(ev.kind)}`} />}{" "}
        <span className="muted" title={ev.at}>{ago(ev.at)}</span></p>
      {ev.reason && <p>{ev.reason}</p>}
      {ev.waiver && <p><b>Waiver:</b> {ev.waiver}</p>}
      {ev.tests_from && <p className="muted">How the tests were chosen: {TESTS_FROM[ev.tests_from] ?? words(ev.tests_from)}</p>}
      {!!ev.repro.length && <><p><b>Tests that prove it</b></p><ul>{ev.repro.map((t) => <li key={t} className="mono">{t}</li>)}</ul></>}
      {!!ev.others.length && (
        <details><summary>Other tests in the patch ({int(ev.others.length)})</summary>
          <ul>{ev.others.map((t) => <li key={t.test} className="mono">{t.test} (patched {t.patched}, dev {t.base})</li>)}</ul></details>
      )}
      {!!ev.notes.length && <details><summary>Notes</summary><ul>{ev.notes.map((n, i) => <li key={i}>{n}</li>)}</ul></details>}
      {(ev.tool || ev.base_sha) && (
        <p className="muted">{ev.tool && <>tool <span className="mono">{ev.tool}</span></>}{ev.base_sha && <> · dev <span className="mono">{ev.base_sha.slice(0, 10)}</span></>}</p>
      )}
    </Card>
  );
}

/** A class pack's guards, one per repo, and the findings it stands for. */
function GuardCard({ guard }: { guard: NonNullable<Detail["guard"]> }) {
  const open = guard.children.filter((c) => ACTIVE.includes(c.status)).length;
  return (
    <Card title={`Guard for ${words(guard.class_id)} (${guard.guard_type})`} term="guard">
      <p><b>Guards</b></p>
      {!guard.guards.length ? <p className="muted">None recorded yet.</p> : (
        <ul>{guard.guards.map((g) => (
          <li key={g.repo}>
            <b>{g.repo}</b> <span className="mono">{g.commit.slice(0, 10)}</span>{" "}
            <span className={`status ${g.status === "proven" ? "ok" : g.status === "failed" ? "warn" : ""}`}>{words(g.status)}</span>
            {g.status === "proven" && <InfoTip term="guard_proven" label="About proven" />}
            {g.note && <div className="muted">{g.note}</div>}
          </li>
        ))}</ul>
      )}
      <details open={guard.children.length <= 10}>
        <summary>Findings: {int(open)} open of {int(guard.children.length)}</summary>
        <ul className="plain">{guard.children.map((c) => (
          <li key={c.id}><Severity value={c.severity} /> <PackLink id={c.id}>{c.title || c.id}</PackLink>
            <div className="muted">{c.repo} · {c.path}:{c.line} · {words(c.status)}{c.exception && <> · guard can&apos;t express it<InfoTip term="class_exception" label="About guard can't express it" /></>}</div></li>
        ))}</ul>
      </details>
    </Card>
  );
}

/** Resolved packs in this repo close in meaning. Nothing shows when the database has no embeddings, when nothing is
 *  near, or when this read fails: the pack stands without it. */
function Similar({ id }: { id: string }) {
  const { data } = useApi("/audit/packs/{pack_id}/similar", { path: { pack_id: id } });
  if (!data?.matches.length) return null;
  const area = data.area_recurrence;
  return (
    <details>
      <summary>Similar past findings ({int(data.matches.length)}){area?.any && <> <Badge>area came back</Badge></>}</summary>
      <p className="hint">Packs resolved in this repo before this one was found, close in meaning (cosine distance<InfoTip term="cosine_distance" />). Candidates only: they change no status or metric.</p>
      {area?.any && (
        <p className="hint">
          Area came back<InfoTip term="came_back" label="About area came back" />: this file had a close finding resolved before this one was found, so the fix may need a sweep, not a patch.
          Same file within distance {area.threshold}: {area.precision == null ? "?" : Math.round(area.precision * 100)}% of {int(area.n)} labelled
          pairs were the same issue or area, on the labels this threshold was chosen from, not a held-out set. Evidence only.
        </p>
      )}
      <ul className="plain">{data.matches.map((m) => (
        <li key={m.pack_id}><Severity value={m.severity} /> {m.area_recurrence && <Badge>area came back</Badge>} <PackLink id={m.pack_id}>{m.title || m.pack_id}</PackLink>
          <div className="muted"><span className="mono">{m.distance.toFixed(3)}</span> · {m.same_file ? "same file" : <span className="mono">{m.file_path}</span>} · {words(m.status)}{" "}
            <span title={m.resolved_at ?? ""}>{m.resolved_at ? ago(m.resolved_at) : ""}</span></div></li>
      ))}</ul>
    </details>
  );
}

/** One pack. `compact` is the side panel's version: the same parts in one column. `onSaved` hears of a new status.
 *  `gone` shows in its place when the pack's file is gone (a 404) though a list still has its row. */
export function PackDetail({ id, compact = false, onSaved, gone }: {
  id: string; compact?: boolean; onSaved?: (id: string, status: string) => void; gone?: ReactNode;
}) {
  const { data: pack, error, reload } = useApi("/audit/packs/{pack_id}/detail.json", { path: { pack_id: id } }, { skip: !id });
  const { state: handoff, handOff, close } = useHandoff();
  const title = pack?.title;
  useEffect(() => {
    if (compact || !title) return;
    document.title = `${title} · ai-code-auditor`;
    // a link to a heading of the brief: the brief wasn't there when the browser looked for it
    if (location.hash) {
      const rawHash = location.hash.slice(1);
      const target = hashTarget(rawHash);
      document.getElementById(target)?.scrollIntoView();
    }
  }, [compact, title]);
  if (!pack && gone && error.startsWith("404")) return gone;
  if (!pack) return <Waiting error={error} />;
  const api = `/audit/packs/${encodeURIComponent(pack.id)}`;
  const where = pack.path ? `${pack.path}${pack.line ? `:${pack.line}` : ""}` : "";

  const work = (
    <Card title={<>Status: <PackStatus value={pack.status} /></>} term={STATUS_TERM[pack.status as Status]}>
      {pack.blocked && <BlockedNote blocked={pack.blocked} />}
      {pack.status === "open" && !pack.blocked && pack.layer !== "world_model" && (
        <p><button type="button" className="primary" disabled={handoff.busy} onClick={() => void handOff([pack.id])}>Copy agent instruction</button></p>
      )}
      <HandoffBox state={handoff} close={close} />
      <StatusForm key={statusFormKey(pack.id)} pack={pack} onSaved={(s) => { void reload(); onSaved?.(pack.id, s); }} />
      <details open={!compact}><summary>History ({int(pack.history.length)})</summary><History rows={pack.history} /></details>
    </Card>
  );
  const related = (
    <Card title="Related">
      <dl>
        <dt>Finding</dt>
        <dd>{pack.finding ? <a href={findingUrl(pack.finding.id)}>as run {pack.finding.run_id} reported it</a> : <span className="muted">not in a stored run</span>}</dd>
        <dt>Pull requests</dt><dd><PackPrs draft={pack.draft_pr_url} merged={pack.merged_prs} /></dd>
        {pack.run_id && pack.finding?.run_id !== pack.run_id && <><dt>Found by</dt><dd className="mono">{pack.run_id}</dd></>}
        {pack.finding && <><dt>Run</dt><dd><a href={runUrl(pack.finding.run_id)} className="mono">{pack.finding.run_id}</a></dd></>}
        {pack.finding_class && (
          <><dt>Class<InfoTip term="finding_class" label="About class" /></dt><dd>
            <AppLink href={packsUrl({ cls: pack.finding_class })}>{words(pack.finding_class)}</AppLink>
            {pack.class_unverified && <><span className="muted"> (model-given, unverified)</span><InfoTip term="class_unverified" label="About model-given classes" /></>}
            {pack.class_parent && <> · guard task<InfoTip term="guard" />: <PackLink id={pack.class_parent} /></>}
            {pack.class_exception && <div className="muted">Still reported after the guard merged, so it stays open: {pack.class_exception}</div>}
          </dd></>
        )}
        {pack.duplicate_of && <><dt>Duplicate of<InfoTip term="duplicate_pack" label="About duplicates" /></dt><dd><PackLink id={pack.duplicate_of} /></dd></>}
        {pack.recurrence_of && <><dt>Came back after<InfoTip term="recurrence" label="About coming back" /></dt><dd><PackLink id={pack.recurrence_of} /></dd></>}
        <dt>Wiki</dt><dd><WikiLinks repo={pack.repo} pages={pack.wiki} /></dd>
      </dl>
      <Similar id={pack.id} />
    </Card>
  );
  const feedback = !!pack.feedback.length && (
    <Card title="Agent feedback" hint="What agents reported when they couldn't fix this pack. It never changes the status.">
      <ul className="plain">{[...pack.feedback].reverse().map((f, i) => (
        <li key={`${f.at}:${i}`}><b>{words(f.category || "other")}</b> {f.agent && <span className="mono">{f.agent}</span>} <span className="muted" title={f.at}>{ago(f.at)}</span>
          {f.copied_from && <> · copies <span className="mono">{f.copied_from}</span></>}
          {f.blocked_on && <> · unblocked by <ExtLink href={f.blocked_on}>{f.blocked_on}</ExtLink></>}<div>{f.message}</div></li>
      ))}</ul>
    </Card>
  );
  const brief = <section className={`card ${compact ? "" : "span-8"}`} aria-label="Brief"><Markdown html={pack.brief_html} /></section>;
  const rest = <>{pack.guard && <GuardCard guard={pack.guard} />}{pack.evidence && <EvidenceCard ev={pack.evidence} />}{feedback}</>;

  return (
    <div className="item-detail">
      <header className="page">
        <h1>{pack.title}</h1>
        <div className="sub">
          <Severity value={pack.severity} /> · <AppLink href={repoUrl(pack.repo)}>{pack.repo}</AppLink>
          {where && <> · <span className="mono">{where}</span></>} · {words(pack.kind)}<InfoTip term="kind" /> · score {pack.score.toFixed(2)}<InfoTip term="score" />
          {pack.detected_at && <> · <span title={when(pack.detected_at)}>found {ago(pack.detected_at)}</span></>}
          <div><span className="mono">{pack.id}</span> · <a href={api}>JSON</a> · <a href={`${api}/brief`}>brief (markdown)</a></div>
        </div>
      </header>
      <StaleNote error={error} />
      {compact ? <div className="stack">{work}{brief}{related}{rest}</div>
        : <Grid>{brief}<div className="stack span-4">{work}{related}{rest}</div></Grid>}
    </div>
  );
}
