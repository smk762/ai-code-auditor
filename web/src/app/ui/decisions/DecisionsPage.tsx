"use client";
// The packs that wait for a person, one at a time: refused by agents, or closed by a person and asked about again (GET /audit/decisions.json, auditor/pack_decisions.py).
import "../labelling/labelling.css";
import "./decisions.css";
import { type KeyboardEvent as KeyPress, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { AppLink } from "@/components/AppLink";
import { Markdown } from "@/components/Markdown";
import { Empty, FoldCard, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, send, useApi } from "@/lib/api";
import { ago, int, plural, when, words } from "@/lib/format";
import { useKeys } from "@/lib/keys";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { Meta, PackLink } from "../labelling/LabelPage";
import { LabelStore } from "../labelling/queue";
import { REPORTED } from "../work/reported";
import { beside, following, shown } from "./order";

type Queue = Json<"/audit/decisions.json">;
type Item = Json<"/audit/packs/{pack_id}/decision">;
type Answer = Queue["answered"][number]["answer"];
type Kind = Item["kind"];
type Option = Item["options"][number];

const MIN_NOTE = 10; // pack_feedback.MIN_MESSAGE
const MAX_NOTE = 2000;
type Choice = { id: Answer; text: string; does: string; ask: string };
const CHOICES: Record<Kind, readonly Choice[]> = { refused: [
  { id: "fix", text: "Fix it", ask: "Which way?", does: "The pack goes back to the agents, with your note in its brief." },
  { id: "not_a_defect", text: "Not a defect here", ask: "Why is the finding wrong?", does: "The pack closes as wontfix, and the report counts against the rule that made it." },
  { id: "leave", text: "Real, but leave it", ask: "Why is it not worth fixing?", does: "The pack closes as wontfix." },
], reconsider: [
  { id: "reopen", text: "Reopen", ask: "What should be done differently now?", does: "The pack goes back to the agents, with your note in its brief." },
  { id: "keep_closed", text: "Keep it closed", ask: "Why does it stay closed?", does: "The request ends. Only evidence newer than this answer can raise another." },
] };
const SAID = Object.fromEntries([...CHOICES.refused, ...CHOICES.reconsider].map((c) => [c.id, c.text])) as Record<Answer, string>;

// Notes being typed and the one save that may be running outlive the page, as on the labelling pages.
const store = new LabelStore("decisions");

export function DecisionsPage() {
  const { state: url, set } = useUrlState({ item: "", repo: "" });
  const queue = useApi("/audit/decisions.json", { query: { repo: url.repo } });
  const { data } = queue;
  const [later, setLater] = useState<ReadonlySet<string>>(new Set()); // put off for this visit only: nothing is stored
  // Answered since the queue was read: gone from it here until the next reading says so itself.
  const [gone, setGone] = useState<{ of: Queue | undefined; ids: ReadonlySet<string> }>({ of: undefined, ids: new Set() });
  const rows = data?.rows.filter((r) => gone.of !== data || !gone.ids.has(r.id));
  const id = rows ? shown(rows, url.item, later) : "";
  const next = rows ? following(rows, id, later) : "";
  useApi("/audit/packs/{pack_id}/decision", { path: { pack_id: next } }, { skip: !next });

  return (
    <div className="labelling decisions">
      <PageHead title="Decisions" sub={data && rows?.length ? <>
        {plural(rows.length, "pack")} left{data.repo && <> in {data.repo}</>}: {Object.entries(data.by_severity).map(([s, n]) => `${int(n)} ${s.toLowerCase()}`).join(", ")}.
        {data.long_wait > 0 && <> {int(data.long_wait)} waiting for more than {data.long_wait_days} days.</>}
      </> : undefined}>
        {data && (data.repos.length > 1 || url.repo) && (
          <Pick label="Repo" value={url.repo} all="all repos" names={Object.fromEntries(data.repos.map((r) => [r.repo, r.repo]))}
            options={Object.fromEntries(data.repos.map((r) => [r.repo, r.waiting]))} onChange={(repo) => set({ repo, item: "" })} />
        )}
      </PageHead>
      {!data || !rows ? <Waiting error={queue.error} /> : (
        <>
          <StaleNote error={queue.error} />
          <FoldCard panel="how" title="What this is" startClosed><How /></FoldCard>
          {id ? (
            <Desk id={id} rows={rows} later={later} set={set} reload={queue.reload}
              putOff={() => setLater(new Set([...later, id]))}
              answered={(was) => setGone({ of: data, ids: new Set([...(gone.of === data ? gone.ids : []), was]) })} />
          ) : rows.length ? (
            <Empty>You put off the {plural(rows.length, "pack")} left. They still wait. <button type="button" className="link" onClick={() => setLater(new Set())}>Go through them again</button></Empty>
          ) : <Empty>No pack waits for a decision{data.repo && <> in {data.repo}</>}.</Empty>}
          {!!data.held.length && (
            <FoldCard panel="held" title={`Held for a model comparison (${int(data.held.length)})`}>
              <p className="muted">Agents refused these too. A comparison of models keeps them until its model has had one try, so they take no answer yet.</p>
              <ul className="packs">{data.held.map((h) => (
                <li key={h.id}><Severity value={h.severity} /> <AppLink href={packUrl(h.id)}>{h.title}</AppLink> <span className="muted">{h.repo} · {h.comparison}</span></li>
              ))}</ul>
            </FoldCard>
          )}
          {!!data.answered.length && (
            <FoldCard panel="answered" title="Answered lately">
              <ul className="packs">{data.answered.map((a) => (
                <li key={a.id}><button type="button" className="link" onClick={() => { set({ item: a.id }); window.scrollTo(0, 0); }}>{a.title}</button>{" "}
                  <span className="muted">{a.repo} · {SAID[a.answer]} · by {a.by} {ago(a.at)}{!a.can_undo && " · acted on since"}</span></li>
              ))}</ul>
            </FoldCard>
          )}
        </>
      )}
    </div>
  );
}

const How = () => (
  <div className="how">
    <p>Agents tried each of these packs and refused it: they judged the finding wrong, or what to do is your choice. No agent is offered it again until you decide. The most severe come first, and among those the ones that waited longest.</p>
    <p>Packs a person closed are here too, when an agent asks to look again, or a later scan or a change to the code gives a reason to. Only a person reopens those.</p>
    <dl>{[...CHOICES.refused, ...CHOICES.reconsider].map((c) => [<dt key={c.id}>{c.text}</dt>, <dd key={`${c.id}-does`}>{c.does}</dd>])}
      <dt>Decide later</dt><dd>Passes over the pack until you load this page again. Nothing is stored.</dd></dl>
    <p>Where the recommendation or an agent&apos;s question offers ways to go, each has its own button. One click saves it as your answer, with that way as the note, and opens the next pack.</p>
    <p>An answer can be taken back until something acts on it. Only a person&apos;s token is accepted here, never an agent&apos;s. Without the page: <code>ai-audit decide list</code>, which shows each pack&apos;s version, and <code>ai-audit decide answer &lt;pack&gt; fix --version &lt;version&gt; --note &quot;...&quot;</code>.</p>
  </div>
);

type DeskProps = {
  id: string; rows: readonly Queue["rows"][number][]; later: ReadonlySet<string>;
  set: (patch: { item: string }) => void; reload: () => Promise<void>; putOff: () => void; answered: (id: string) => void;
};

function Desk({ id, rows, later, set, reload, putOff, answered }: DeskProps) {
  const state = useSyncExternalStore(store.subscribe, store.get, store.get);
  const one = useApi("/audit/packs/{pack_id}/decision", { path: { pack_id: id } });
  const p = one.data?.id === id ? one.data : undefined;
  const [picked, setPicked] = useState<{ id: string; answer: Answer } | null>(null);
  const [reread, setReread] = useState<unknown>(null); // the failure the person has read the pack again after
  const panel = useRef<HTMLElement>(null);
  const note = useRef<HTMLTextAreaElement>(null);
  const heading = useRef(id); // the address follows a moment after a key: steps go from here
  const arriving = useRef("");
  useLayoutEffect(() => {
    heading.current = id;
    if (arriving.current !== id) return;
    arriving.current = "";
    panel.current?.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }, [id]);
  useLayoutEffect(() => () => { heading.current = ""; }, []); // left while a save runs: it must not write the next page's address

  const failed = state.failed[id] === reread ? undefined : state.failed[id];
  const choices = CHOICES[p?.kind ?? "refused"];
  const choice = choices.find((c) => c.id === (picked?.id === id ? picked.answer : failed?.label));
  const text = state.drafts[id] ?? store.draft(id);
  const short = text.trim().length < MIN_NOTE;
  const at = rows.findIndex((r) => r.id === id);
  const go = (to: string) => { if (to) { heading.current = to; set({ item: to }); } };
  const moveOn = (to: string) => { arriving.current = to; heading.current = to; set({ item: to }); };

  const choose = (answer: Answer) => {
    if (!p?.waiting || heading.current !== id || state.saving) return;
    set({ item: id }); // in the address from here on: a new reading of the queue can't move the page
    setPicked({ id, answer });
    requestAnimationFrame(() => note.current?.focus());
  };
  const save = async () => {
    if (choice && !short) await give(choice.id, text);
  };
  const give = async (chosen: Answer, said: string) => {
    if (!p?.waiting || state.saving || heading.current !== id) return;
    const to = following(rows, id, later);
    set({ item: id }); // as in choose: a new reading of the queue can't move the page while this saves
    setReread(null);
    if (!await store.pick(id, chosen, async (_, answer) => {
      await send("post", "/audit/packs/{pack_id}/decision", { path: { pack_id: id } }, { answer: answer as Answer, note: said, version: p.version });
    })) return;
    answered(id);
    if (heading.current === id) moveOn(to);
    void reload();
  };
  const takeBack = async () => {
    const was = p?.answered;
    if (!was) return;
    setReread(null);
    if (!await store.pick(id, "", async () => { await send("delete", "/audit/packs/{pack_id}/decision", { path: { pack_id: id } }); })) return;
    store.write(id, was.note); // to correct it, instead of typing it again
    await Promise.all([one.reload(), reload()]);
  };
  const skip = () => {
    if (heading.current !== id) return;
    const to = following(rows, id, later);
    putOff();
    moveOn(to);
  };
  const step = (by: 1 | -1) => go(beside(rows, heading.current, by));
  useKeys({
    ...Object.fromEntries(choices.map((c, k) => [String(k + 1), (e: KeyboardEvent) => { if (!e.repeat) choose(c.id); }])),
    ArrowLeft: () => step(-1), ArrowRight: () => step(1), n: (e) => { if (!e.repeat) skip(); },
  });
  const inNote = (e: KeyPress) => {
    if (e.key === "Escape") { e.preventDefault(); panel.current?.focus(); }
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.repeat) { e.preventDefault(); void save(); }
  };
  const last = state.last;
  const reason = p?.reports.findLast((r) => !r.by)?.message ?? "";

  return (
    <div className="desk">
      <section ref={panel} className="card evidence" tabIndex={-1} aria-label="Pack" aria-busy={!p && !one.error}>
        {p ? <Pack p={p} /> : <><Waiting error={one.error} />
          {one.error && <p><button type="button" className="secondary" onClick={() => void one.reload()}>Try again</button></p>}</>}
      </section>
      <section className="card answer" aria-label="Your decision">
        <p className="place">
          <strong>{at < 0 ? "Not in the list" : `${int(at + 1)} of ${int(rows.length)}`}</strong>
          {later.size > 0 && <span className="muted">{int(rows.filter((r) => later.has(r.id)).length)} put off</span>}
        </p>
        {p?.waiting && (
          <>
            <Options options={p.options} keptOff={p.kept_off} typed={text.trim()} saving={!!state.saving}
              take={(o) => void give(o.answer, withNote(o.note, text))} />
            <div className="choices" role="group" aria-label="Answer">
              {choices.map((c, k) => (
                <button key={c.id} type="button" className={`choice${choice?.id === c.id ? " picked" : ""}`} aria-pressed={choice?.id === c.id}
                  aria-disabled={!!state.saving} onClick={() => choose(c.id)}><kbd>{k + 1}</kbd><span>{c.text}</span></button>
              ))}
            </div>
            {choice && (
              <div className="note">
                <label htmlFor="decision-note">{choice.ask}</label>
                <textarea ref={note} id="decision-note" rows={5} maxLength={MAX_NOTE} value={text} onChange={(e) => store.write(id, e.target.value)}
                  onKeyDown={inNote} aria-describedby="decision-does" />
                {(choice.id === "not_a_defect" || choice.id === "leave") && reason && !text && (
                  <p><button type="button" className="link" onClick={() => { store.write(id, reason.slice(0, MAX_NOTE)); note.current?.focus(); }}>Start from the agent&apos;s reason</button></p>
                )}
                <p className="hint" id="decision-does">{choice.does} {short && `At least ${MIN_NOTE} characters.`}</p>
                {choice.id === "fix" && p.kept_off && <p className="warn">No agent will be offered it all the same: {p.kept_off}. You can still record the decision, or hand the pack to a session yourself.</p>}
                <button type="button" className="primary" disabled={short || !!state.saving} onClick={() => void save()}>Save and go on</button>
              </div>
            )}
          </>
        )}
        {p && !p.waiting && (
          <div className="closed">
            {p.answered ? (
              <>
                <p><strong>{SAID[p.answered.answer]}</strong> <span className="muted">by {p.answered.by} {ago(p.answered.at)}</span></p>
                <p className="said">{p.answered.note}</p>
                {p.kept_off && <p className="warn">No agent is offered it yet: {p.kept_off}.</p>}
                {p.answered.can_undo
                  ? <button type="button" className="secondary" disabled={!!state.saving} onClick={() => void takeBack()}>Take it back</button>
                  : <p className="muted">It has been acted on since, so it can&apos;t be taken back.</p>}
              </>
            ) : <p>This pack takes no answer: {p.why_not}.</p>}
          </div>
        )}
        <div className="status" role="status">
          {state.saving ? <span className="muted">Saving…</span>
            : last ? <span>{last.label ? <>Saved: {SAID[last.label as Answer]}.</> : "Taken back: the pack waits again."}
              {last.id !== id && <> <button type="button" className="link" onClick={() => go(last.id)}>Back to it</button></>}</span> : null}
        </div>
        {failed && !state.saving && (
          <div className="err" role="alert">
            <p>{failed.why}</p>
            {failed.why.startsWith("409 ") && <button type="button" className="secondary" onClick={() => { setReread(state.failed[id]); void Promise.all([one.reload(), reload()]); }}>Read it again</button>}
          </div>
        )}
        <div className="moves">
          <button type="button" className="secondary" disabled={!beside(rows, id, -1)} onClick={() => step(-1)}>← Previous</button>
          <button type="button" className="secondary" disabled={!beside(rows, id, 1)} onClick={() => step(1)}>Next →</button>
          <button type="button" className="secondary" onClick={skip}>{p && !p.waiting ? "Go on" : "Decide later"}</button>
        </div>
        <p className="keys muted">Keys: {choices.map((c, k) => <span key={c.id}><kbd>{k + 1}</kbd> </span>)}answer, <kbd>Ctrl</kbd> <kbd>Enter</kbd> save, <kbd>Esc</kbd> leave the note, <kbd>←</kbd> <kbd>→</kbd> move, <kbd>n</kbd> decide later.</p>
      </section>
    </div>
  );
}

/** An option's note, and what the person typed beside it. When both don't fit, the option's text gives way: the brief has it. */
function withNote(note: string, typed: string) {
  const also = typed.trim() && `\n\nAlso: ${typed.trim()}`;
  return note.slice(0, Math.max(200, MAX_NOTE - also.length)) + also;
}

/** The ways to go that the pack's own text offers, each saved with one click. */
function Options({ options, keptOff, typed, saving, take }: { options: readonly Option[]; keptOff: string; typed: string; saving: boolean; take: (o: Option) => void }) {
  if (!options.length) return null;
  const groups = ([["agent", "An agent's options"], ["recommendation", "The recommendation"]] as const)
    .map(([source, title]) => ({ source, title, its: options.filter((o) => o.source === source) })).filter((g) => g.its.length);
  return (
    <div className="options">
      {groups.map((g) => (
        <div key={g.source} role="group" aria-label={g.title}>
          <h3>{g.title}{g.its.length > 1 && ": pick one"}</h3>
          {g.its.map((o, k) => (
            <button key={k} type="button" className="choice" aria-disabled={saving} onClick={() => take(o)}>
              <span><strong>{o.answer === "leave" ? "Close the pack" : g.source === "recommendation" && g.its.length === 1 ? "Apply recommendation" : "Do this"}</strong>
                {o.preferred && <span className="muted"> · the agent&apos;s pick</span>}<span className="way">{o.text}</span></span>
            </button>
          ))}
        </div>
      ))}
      <p className="hint">One click saves it and goes on.{typed && <> Your note goes with it: “{typed}”</>}</p>
      {keptOff && <p className="warn">No agent will be offered it all the same: {keptOff}.</p>}
      <h3>Or answer yourself</h3>
    </div>
  );
}

function Pack({ p }: { p: Item }) {
  return (
    <>
      <h2>{p.title}</h2>
      <Meta>
        <Severity value={p.severity} />
        <span className="mono">{p.repo}</span>
        {p.path && <span className="mono">{p.path}{p.line > 0 && `:${p.line}`}</span>}
        <PackLink id={p.id} />
      </Meta>
      {p.waiting && <p className="muted">Waiting {p.days ? `for ${plural(p.days, "day")}` : "since today"}, since {when(p.since)}.</p>}
      {p.person_only && <p className="muted">Only a person may change this: {p.person_only}.</p>}
      {p.closed && <>
        <h3>A person closed it</h3>
        <p><strong>{p.closed.answer ? SAID[p.closed.answer] : `Closed as ${p.status}`}</strong> <span className="muted">by {p.closed.by} · {when(p.closed.at)}</span></p>
        <p className="said">{p.closed.note || "No reason was given."}</p>
      </>}
      {!!p.requests.length && <>
        <h3>Asked to look again</h3>
        {p.requests_total > p.requests.length && <p className="muted">The latest {int(p.requests.length)} of {int(p.requests_total)}.</p>}
        <p className="muted">Nobody has checked these. They change nothing by themselves.</p>
        <ol className="reports" aria-label="Requests">{p.requests.map((r, i) => (
          <li key={`${r.at}-${i}`}>
            <p><strong>{r.who === "chancellor" ? "The chancellor" : r.who}</strong> <span className="muted">asked {when(r.at)}</span></p>
            <Markdown html={r.message_html} />
            {r.evidence && <p className="said">Evidence: {r.evidence}{r.evidence_at && <span className="muted"> · from {when(r.evidence_at)}</span>}</p>}
          </li>
        ))}</ol>
      </>}
      <h3>What was said about it</h3>
      {!p.reports.length && <p className="muted">Nothing.</p>}
      <ol className="reports">{p.reports.map((r, i) => (
        <li key={`${r.at}-${i}`}>
          <p><strong>{REPORTED[r.category] ?? words(r.category)}</strong> <span className="muted">{r.by ? `${r.by} (a person)` : r.who || "an agent"} · {when(r.at)}</span></p>
          <Markdown html={r.message_html} />
        </li>
      ))}</ol>
      {!!p.related.length && <>
        <h3>Packs near it</h3>
        <ul className="packs">{p.related.map((r) => (
          <li key={r.id}><Severity value={r.severity} /> <PackLink id={r.id}>{r.title}</PackLink>{" "}
            <span className="muted">{r.same_file ? "same file" : "same title"}{r.refused && ", refused too"}</span></li>
        ))}</ul>
      </>}
      <h3>The brief</h3>
      <p className="muted">What an agent reads. Blocks marked untrusted hold the repo&apos;s own text.</p>
      <Markdown html={p.brief_html} />
    </>
  );
}
