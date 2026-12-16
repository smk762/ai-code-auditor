"use client";
// One search box for everything, opened with Ctrl/Cmd-K or "/". Three sources, shown as each answers: the menu (no
// request), quick jump (/audit/jump.json: files and the database) and meaning-based search (/audit/search, through
// rag-chat). The last can be slow or down without holding up the others.
import { Search } from "lucide-react";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { get, type Json } from "@/lib/api";
import { useKeys } from "@/lib/keys";
import { isAppPage } from "@/lib/links";
import { locate } from "@/lib/nav";
import { usePref } from "@/lib/prefs";
import { completed, type Hit, hitRows, menuRows, readRecent, RECENT_KEY, type Row, withRecent } from "@/lib/search";
import { words } from "@/lib/format";
import { Severity } from "./ui";

const KINDS = { repo: "Repos", pack: "Packs", run: "Runs", wiki: "Wiki" } as const;
const OPEN = "ui:search";

/** Open the search box from anywhere. */
export const openSearch = () => document.dispatchEvent(new Event(OPEN));

/** The answer to the latest query, after a pause in typing. An older query's answer is dropped. */
function useAnswer<T>(q: string, wait: number, min: number, ask: (q: string, signal: AbortSignal) => Promise<T>) {
  const [got, setGot] = useState<{ q: string; data?: T; error?: string }>({ q: "" });
  const asker = useRef(ask);
  useEffect(() => { asker.current = ask; });
  useEffect(() => {
    if (q.trim().length < min) return;
    const stop = new AbortController();
    const timer = setTimeout(() => {
      asker.current(q, stop.signal).then(
        (data) => { if (!stop.signal.aborted) setGot({ q, data }); },
        (e: unknown) => { if (!stop.signal.aborted) setGot({ q, error: e instanceof Error ? e.message : String(e) }); });
    }, wait);
    return () => { clearTimeout(timer); stop.abort(); };
  }, [q, wait, min]);
  const asked = q.trim().length >= min;
  return { data: asked ? got.data : undefined, error: asked && got.q === q ? got.error : undefined, busy: asked && got.q !== q, fresh: asked && got.q === q };
}

export function SearchButton({ onGo }: { onGo: () => void }) {
  return (
    <button type="button" className="side-tool side-search" title="Search (Ctrl K)" onClick={() => { onGo(); openSearch(); }}>
      <Search size={16} aria-hidden="true" /><span className="side-text">Search</span><kbd className="side-text">Ctrl K</kbd>
    </button>
  );
}

/** Remember a detail page as it is opened, so the empty box offers the way back to it. */
function useRecordVisits() {
  const path = usePathname();
  const [raw, setRaw] = usePref(RECENT_KEY);
  const latest = useRef(raw);
  useEffect(() => { latest.current = raw; }, [raw]);
  useEffect(() => {
    const real = window.location.pathname;
    const place = locate(real);
    if (!place || isAppPage(real) || real === "/") return;
    const id = real.split("/").filter(Boolean).slice(place.item.href.split("/").filter(Boolean).length).join(" › ");
    if (id) setRaw(withRecent(latest.current, { title: decodeURIComponent(id), note: place.item.label, url: real }));
  }, [path, setRaw]);
}

export function Palette() {
  const [open, setOpen] = useState(false);
  useRecordVisits();
  useEffect(() => {
    const show = () => setOpen(true);
    // Ctrl/Cmd-K works while typing in a field too, unlike the page's other keys (useKeys)
    const key = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "k") { e.preventDefault(); setOpen((o) => !o); }
    };
    document.addEventListener(OPEN, show);
    document.addEventListener("keydown", key);
    return () => { document.removeEventListener(OPEN, show); document.removeEventListener("keydown", key); };
  }, []);
  useKeys({ "/": open ? undefined : () => setOpen(true) });
  return open ? <Box close={() => setOpen(false)} /> : null;
}

function Box({ close }: { close: () => void }) {
  const router = useRouter();
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const list = useId();
  const [q, setQ] = useState("");
  const [at, setAt] = useState(0);
  const [recent, setRecent] = usePref(RECENT_KEY);
  useEffect(() => { dialog.current?.showModal(); input.current?.focus(); }, []);

  const jump = useAnswer<Json<"/audit/jump.json">>(q, 60, 1, (s, signal) => get("/audit/jump.json", { query: { q: s } }, { signal }));
  // filters are the jump's: the meaning search gets the words, and the repo if one is named
  const plain = q.replace(/\b(severity|status|repo):\S*/gi, " ").replace(/\s+/g, " ").trim();
  const repo = /\brepo:(\S+)/i.exec(q)?.[1];
  const meaning = useAnswer(plain, 350, 3, (s, signal) => get("/audit/search", { query: { q: s, top_k: 8, ...(repo ? { repo } : {}) } }, { signal }));

  const { rows, fills } = useMemo(() => {
    if (!q.trim()) {
      return { fills: [] as string[], rows: readRecent(recent).map((r): Row => ({ key: `recent:${r.url}`, kind: "Recent", ...r })) };
    }
    const jumped = (jump.data?.items ?? []).map((i): Row => ({
      key: `${i.kind}:${i.id}`, kind: KINDS[i.kind], title: i.title, note: i.kind === "pack" ? `${i.note} · ${i.id}` : i.note,
      url: i.url, severity: i.severity, status: i.status,
    }));
    const first = [...menuRows(q), ...jumped];
    return { fills: jump.data?.complete ?? [], rows: [...first, ...hitRows((meaning.data?.hits ?? []) as Hit[], new Set(first.map((r) => r.url)))] };
  }, [q, recent, jump.data, meaning.data]);

  const total = fills.length + rows.length;
  const now = Math.min(at, Math.max(0, total - 1));
  useEffect(() => { document.getElementById(`${list}-${now}`)?.scrollIntoView({ block: "nearest" }); }, [list, now]);

  const type = (v: string) => { setQ(v); setAt(0); };
  const fill = (f: string) => { type(completed(q, f)); input.current?.focus(); };
  const go = (r: Row) => {
    setRecent(withRecent(recent, r));
    close();
    if (isAppPage(r.url)) router.push(r.url); else window.location.assign(r.url);
  };
  const choose = (i: number) => {
    const f = fills[i];
    if (f !== undefined) { fill(f); return; }
    const r = rows[i - fills.length];
    if (r) go(r);
  };
  const guess = jump.fresh && !rows.length ? jump.data?.did_you_mean : "";

  return (
    <dialog ref={dialog} className="palette" aria-label="Search" onCancel={(e) => { e.preventDefault(); close(); }}
      onClick={(e) => { if (e.target === dialog.current) close(); }}>
      <div className="palette-box">
        <div className="palette-input">
          <Search size={16} aria-hidden="true" />
          <input ref={input} type="text" value={q} role="combobox" aria-expanded={total > 0} aria-controls={list} aria-autocomplete="list"
            aria-activedescendant={total ? `${list}-${now}` : undefined} aria-label="Search pages, repos, packs, runs and the wiki"
            placeholder="A page, pack id, repo, or words from a title" autoComplete="off" spellCheck={false}
            onChange={(e) => type(e.target.value)}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing) return;
              if (e.key === "ArrowDown") { e.preventDefault(); if (total) setAt((now + 1) % total); }
              else if (e.key === "ArrowUp") { e.preventDefault(); if (total) setAt((now - 1 + total) % total); }
              else if (e.key === "Enter") { e.preventDefault(); if (total) choose(now); else if (guess) type(guess); }
              else if (e.key === "Tab" && fills.length && !e.shiftKey) { e.preventDefault(); choose(Math.min(now, fills.length - 1)); }
            }} />
        </div>
        <div className="palette-list" id={list} role="listbox" aria-label="Results">
          {fills.length > 0 && (
            <div className="palette-fills" role="group" aria-label="Filters">
              {fills.map((f, i) => (
                <div key={f} id={`${list}-${i}`} role="option" aria-selected={now === i} onMouseMove={() => setAt(i)} onClick={() => choose(i)}>{f}</div>
              ))}
            </div>
          )}
          {rows.map((r, n) => {
            const i = n + fills.length;
            return (
              <div key={r.key} role="presentation">
                {rows[n - 1]?.kind !== r.kind && <h3 aria-hidden="true">{r.kind}</h3>}
                <div id={`${list}-${i}`} role="option" className="palette-row" aria-selected={now === i} aria-label={`${r.kind}: ${r.title}`}
                  onMouseMove={() => setAt(i)} onClick={() => choose(i)}>
                  {r.severity ? <Severity value={r.severity} /> : null}
                  <span className="palette-title">{r.title}</span>
                  <span className="muted">{[r.note, r.status ? words(r.status) : ""].filter(Boolean).join(" · ")}</span>
                </div>
              </div>
            );
          })}
        </div>
        <div className="palette-foot" role="status">
          {!q.trim() ? <span>{rows.length ? "Recently opened. " : ""}Narrow with <code>repo:</code>, <code>severity:</code> and <code>status:</code>.</span> : (
            <>
              {jump.fresh && !rows.length && !meaning.busy && (
                <span>Nothing found.{guess && <> Nearest: <button type="button" onClick={() => { type(guess); input.current?.focus(); }}>{guess}</button></>}</span>
              )}
              {jump.error && <span className="err">Quick jump failed: {jump.error}</span>}
              {jump.data?.errors.map((e) => <span key={e} className="err">Left out: {e}</span>)}
              {meaning.busy && !meaning.error && <span>Searching the wiki and packs…</span>}
              {meaning.error && <span title={meaning.error}>Search by meaning is unavailable; the matches above don&apos;t need it.</span>}
            </>
          )}
          <span className="palette-keys">↑↓ choose · Enter open · Esc close</span>
        </div>
      </div>
    </dialog>
  );
}
