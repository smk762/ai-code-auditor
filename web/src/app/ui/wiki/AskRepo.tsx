"use client";
import { Bug, X } from "lucide-react";
import { type MouseEvent, useRef, useState } from "react";
import { Markdown } from "@/components/Markdown";
import { send } from "@/lib/api";
import { money, plural } from "@/lib/format";
import { packUrl } from "@/lib/links";

type Answer = { question: string; html: string; md: string; sha: string; note: string };
const text = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** File a bug the answer revealed, as an open pack. */
function ReportBug({ repo, of }: { repo: string; of: Answer }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [filed, setFiled] = useState<{ id: string; status: string; created: boolean } | null>(null);
  const file = async (note: string) => {
    setBusy(true);
    setError("");
    try {
      setFiled(await send("post", "/audit/wiki/{repo}/report", { path: { repo } }, { question: of.question, answer_md: of.md, source_sha: of.sha, note }));
      setOpen(false);
    } catch (e) {
      setError(text(e));
    }
    setBusy(false);
  };
  return (
    <div>
      <div className="row">
        {!open && !filed && <button type="button" className="secondary" onClick={() => setOpen(true)}><Bug size={13} aria-hidden="true" /> Report a bug this answer revealed</button>}
        <span role="status">{filed && <>{filed.created ? "Filed" : "Already filed"} as <a href={packUrl(filed.id)}>{filed.id}</a> ({filed.status})</>}</span>
      </div>
      {open && (
        <form onSubmit={(e) => { e.preventDefault(); void file(String(new FormData(e.currentTarget).get("note") ?? "")); }}>
          <label className="hint" htmlFor="bug-note">What is the bug? It is filed as an open pack for {repo}.</label>
          <textarea id="bug-note" name="note" rows={2} maxLength={2000} autoFocus />
          <div className="row">
            <button className="primary" disabled={busy}>File it</button>
            <button type="button" className="secondary" disabled={busy} onClick={() => setOpen(false)}>Cancel</button>
            {error && <span className="err" role="alert">{error}</span>}
          </div>
        </form>
      )}
    </div>
  );
}

/** Whether a press on the dialog was beside its box, on the backdrop: the box's own padding is the dialog too. */
const outside = (e: MouseEvent<HTMLDialogElement>) => {
  if (e.target !== e.currentTarget) return false;
  const b = e.currentTarget.getBoundingClientRect();
  return e.clientX < b.left || e.clientX > b.right || e.clientY < b.top || e.clientY > b.bottom;
};

/** "Ask this repo". The dialog keeps the last question and answer, so opening it again picks up where it was left. */
export function AskRepo({ repo }: { repo: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [answer, setAnswer] = useState<Answer | null>(null);
  const ask = async (question: string) => {
    if (!question || busy) return;
    setBusy(true);
    setError("");
    try {
      const r = await send("post", "/audit/wiki/{repo}/ask", { path: { repo } }, { question });
      if (r.status === "refused") setError(r.error);
      else {
        const dropped = r.dropped_claims.length;
        setAnswer({
          question, html: r.answer_html, md: r.answer_md, sha: r.source_sha ?? "",
          note: [r.model, money(r.cost_usd), dropped ? `${plural(dropped, "claim")} removed by the citation check` : "", r.truncated ? "answer cut short" : ""].filter(Boolean).join(" · "),
        });
      }
    } catch (e) {
      setError(text(e));
    }
    setBusy(false);
  };
  return (
    <>
      <button type="button" className="secondary" aria-haspopup="dialog" onClick={() => dialog.current?.showModal()}>Ask this repo…</button>
      <dialog ref={dialog} className="wiki-ask" aria-labelledby="ask-title" onMouseDown={(e) => { if (outside(e)) e.currentTarget.close(); }}>
        <header>
          <h2 id="ask-title">Ask {repo}</h2>
          <button type="button" className="btn" aria-label="Close" onClick={() => dialog.current?.close()}><X size={14} aria-hidden="true" /></button>
        </header>
        <p className="hint">Answered from this repo&apos;s wiki, file notes and structure facts by the auditor&apos;s model. Claims whose citations don&apos;t check out are removed. Costs a fraction of a cent.</p>
        <form onSubmit={(e) => { e.preventDefault(); void ask(String(new FormData(e.currentTarget).get("question") ?? "").trim()); }}>
          <textarea name="question" rows={3} maxLength={2000} required autoFocus aria-label="Question"
            placeholder="e.g. Where are uploads validated, and what limits apply?"
            onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); e.currentTarget.form?.requestSubmit(); } }} />
          <div className="row">
            <button className="primary" disabled={busy}>Ask</button>
            <span role="status">{busy ? "Thinking…" : error ? <span className="err">{error}</span> : answer?.note}</span>
            <span className="muted">Ctrl+Enter to ask · Esc to close</span>
          </div>
        </form>
        {answer && <div className="answer"><Markdown html={answer.html} /><ReportBug key={answer.md} repo={repo} of={answer} /></div>}
      </dialog>
    </>
  );
}
