"use client";
// One search box for everything, opened with Ctrl/Cmd-K or "/". Three sources, shown as each answers: the menu (no
// request), quick jump (/audit/jump.json: files and the database) and meaning-based search (/audit/search, through
// rag-chat). The last can be slow or down without holding up the others.
import { Search } from "lucide-react";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { get, type Json } from "@/lib/api";
import { useKeys } from "@/lib/keys";
import { isAppPage } from "@/lib/links";
import { idParts } from "@/lib/location";
import { locate } from "@/lib/nav";
import { updatePref, usePref } from "@/lib/prefs";
import { completed, fitting, type Hit, hitRows, meaningQuery, menuRows, readRecent, RECENT_KEY, type Row, withRecent } from "@/lib/search";
import { words } from "@/lib/format";
import { Severity } from "./ui";

const KINDS = { repo: "Repos", pack: "Packs", run: "Runs", wiki: "Wiki" } as const;
const OPEN = "ui:search";

/** Open the search box from anywhere. */
export const openSearch = () => document.dispatchEvent(new Event(OPEN));

/** The answer to the latest query, after a pause in typing. An older query's answer is dropped when it comes late;
 *  one already here stays in `data` until the next (`fresh` says which it is). `scope` is what else `ask` sends: a
 *  change in it asks again. */
function useAnswer<T>(q: string, scope: string, wait: number, min: number, ask: (q: string, signal: AbortSignal) => Promise<T>) {
  const key = `${scope}\n${q}`;
  const [got, setGot] = useState<{ key: string; data?: T; error?: string }>({ key: "" });
  const asker = useRef(ask);
  useEffect(() => { asker.current = ask; });
  useEffect(() => {
    if (q.trim().length < min) return;
    const stop = new AbortController();
    const timer = setTimeout(() => {
      asker.current(q, stop.signal).then(
        (data) => { if (!stop.signal.aborted) setGot({ key, data }); },
        (e: unknown) => { if (!stop.signal.aborted) setGot({ key, error: e instanceof Error ? e.message : String(e) }); });
    }, wait);
    return () => { clearTimeout(timer); stop.abort(); };
  }, [q, key, wait, min]);
  const asked = q.trim().length >= min;
  const fresh = asked && got.key === key;
  return { data: asked ? got.data : undefined, error: fresh ? got.error : undefined, busy: asked && !fresh, fresh };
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
  useEffect(() => {
    const real = window.location.pathname;
    const place = locate(real);
    if (!place || isAppPage(real) || real === "/") return;
    const title = idParts(real, place.item.href).join(" › ");
    if (title) updatePref(RECENT_KEY, (was) => withRecent(was, { title, note: place.item.label, url: real }));
  }, [path]);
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
  const [at, setAt] = useState<number | null>(null); // null until the person moves: see `first`
  const [recent, setRecent] = usePref(RECENT_KEY);
  useLayoutEffect(() => {
    const d = dialog.current;
    d?.showModal();
    input.current?.focus();
    return () => d?.close(); // gives the focus back to what had it; just taking the dialog away doesn't
  }, []);

  const jump = useAnswer<Json<"/audit/jump.json">>(q, "", 60, 1, (s, signal) => get("/audit/jump.json", { query: { q: s } }, { signal }));
  // the other filters are the jump's alone
  const { words: plain, repo } = meaningQuery(q);
  const meaning = useAnswer(plain, repo, 350, 3, (s, signal) => get("/audit/search", { query: { q: s, top_k: 8, ...(repo ? { repo } : {}) } }, { signal }));
  // This one can take seconds, too long to show the hits of other words meanwhile.
  const hits = meaning.fresh ? meaning.data?.hits : undefined;

  const { rows, fills, named } = useMemo(() => {
    if (!q.trim()) {
      return { fills: [] as string[], named: 0, rows: readRecent(recent).map((r): Row => ({ key: `recent:${r.url}`, kind: "Recent", ...r })) };
    }
    const jumped = (jump.data?.items ?? []).map((i): Row => ({
      key: `${i.kind}:${i.id}`, kind: KINDS[i.kind], title: i.title, note: i.kind === "pack" ? `${i.note} · ${i.id}` : i.note,
      url: i.url, severity: i.severity, status: i.status,
    }));
    const first = [...menuRows(q), ...jumped];
    return {
      fills: fitting(q, jump.data?.complete ?? []), named: first.length,
      rows: [...first, ...hitRows((hits ?? []) as Hit[], new Set(first.map((r) => r.url)))],
    };
  }, [q, recent, jump.data, hits]);

  const total = fills.length + rows.length;
  // Enter opens the first row: a word such as "repo" could start a filter, and Tab is the key for that. Once the
  // filter's value is being typed, Enter completes it.
  const first = rows.length && !/:\S*$/.test(q) ? fills.length : 0;
  const now = Math.min(at ?? first, Math.max(0, total - 1));
  useEffect(() => { document.getElementById(`${list}-${now}`)?.scrollIntoView({ block: "nearest" }); }, [list, now]);

  const entered = useRef(false); // Enter was pressed before the jump answered
  const type = (v: string) => { setQ(v); setAt(null); entered.current = false; };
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
  // Not only when there are no rows: the meaning search nearly always has some, typo or not.
  const guess = jump.fresh && !named ? jump.data?.did_you_mean : "";
  const enter = () => {
    // The rows may still be those of the query before. Wait, unless the row was picked or is a menu page (never old).
    if (at === null && jump.busy && now >= fills.length && rows[now - fills.length]?.kind !== "Pages") { entered.current = true; return; }
    entered.current = false;
    if (total) choose(now); else if (guess) type(guess);
  };
  const enterNow = useRef(enter);
  useEffect(() => { enterNow.current = enter; });
  useEffect(() => { if (jump.fresh && entered.current) enterNow.current(); }, [jump.fresh]);

  return (
    <dialog ref={dialog} className="palette" aria-label="Search" onCancel={(e) => { e.preventDefault(); close(); }}
      onClick={(e) => { if (e.target === dialog.current) close(); }}>
      <div className="palette-box">
        <div className="palette-input">
          <Search size={16} aria-hidden="true" />
          <input ref={input} type="text" value={q} role="combobox" aria-expanded={total > 0} aria-controls={list} aria-autocomplete="list"
            aria-activedescendant={total ? `${list}-${now}` : undefined} aria-label="Search pages, repos, packs, runs and the wiki"
            placeholder="A page, pack id, repo, or words from a title" maxLength={200} autoComplete="off" spellCheck={false}
            onChange={(e) => type(e.target.value)}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing) return;
              if (e.key === "ArrowDown") { e.preventDefault(); if (total) setAt((now + 1) % total); }
              else if (e.key === "ArrowUp") { e.preventDefault(); if (total) setAt((now - 1 + total) % total); }
              else if (e.key === "Enter") { e.preventDefault(); enter(); }
              else if (e.key === "Tab" && fills.length && !e.shiftKey) { e.preventDefault(); choose(now < fills.length ? now : 0); }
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
              {jump.fresh && !jump.error && !total && !meaning.busy && <span>Nothing found.</span>}
              {guess && <span>Nearest: <button type="button" onClick={() => { type(guess); input.current?.focus(); }}>{guess}</button></span>}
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
