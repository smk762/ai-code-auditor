// Shared helpers for audit-api pages: fetch/render, formatting, theme toggle.
// Loaded as a plain script (no build step); exposes window.UI.
(function () {
  const THEME_KEY = "ai-audit-theme";

  function storedTheme() {
    try { return localStorage.getItem(THEME_KEY); } catch (_) { return null; }
  }
  function applyTheme(t) {
    if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
    else document.documentElement.removeAttribute("data-theme");
  }
  applyTheme(storedTheme());

  const TOKEN_KEY = "ai-audit-token";
  let memToken = null;  // fallback when sessionStorage is blocked
  function authToken() {
    try { return sessionStorage.getItem(TOKEN_KEY) || memToken; } catch (_) { return memToken; }
  }
  function forgetToken() {
    memToken = null;
    try { sessionStorage.removeItem(TOKEN_KEY); } catch (_) {}
  }
  // Small modal asking for the token; resolves to the string, or null when cancelled.
  function askToken(message) {
    return new Promise((resolve) => {
      const dlg = document.createElement("dialog");
      dlg.className = "ui-auth";
      dlg.innerHTML = `<form method="dialog">
        <h2>Sign in for actions</h2><p></p>
        <input type="password" name="token" autocomplete="current-password" aria-label="API token or auth code" required>
        <div class="row"><button value="cancel" type="button" class="secondary">Cancel</button><button value="ok" class="primary">Continue</button></div>
        <p class="hint">Kept for this browser tab only.</p></form>`;
      dlg.querySelector("p").textContent = message;
      const input = dlg.querySelector("input");
      const done = (v) => { dlg.close(); dlg.remove(); resolve(v); };
      dlg.querySelector("button.secondary").addEventListener("click", () => done(null));
      dlg.querySelector("form").addEventListener("submit", (e) => { e.preventDefault(); done(input.value.trim() || null); });
      dlg.addEventListener("cancel", (e) => { e.preventDefault(); done(null); });
      document.body.appendChild(dlg);
      dlg.showModal();
      input.focus();
    });
  }

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const UI = {
    esc,
    css: (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim(),
    money: (x) => x == null ? "—" : (x >= 100 ? "$" + x.toFixed(0) : (x === 0 || x >= 0.01) ? "$" + x.toFixed(2) : "$" + x.toFixed(3)),
    int: (x) => (x || 0).toLocaleString(),
    plural: (n, word) => `${(n || 0).toLocaleString()} ${word}${n === 1 ? "" : "s"}`,
    ago(iso) {
      if (!iso) return "—";
      const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
      if (s < -60) return UI.until(iso);  // a future time is not "just now"
      if (s < 60) return "just now";
      if (s < 3600) return `${Math.floor(s / 60)} min ago`;
      if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
      return `${Math.floor(s / 86400)} d ago`;
    },
    // A future time (an expiry, a next run): "in 23 h", "in 6 d"; "expired" once it has passed.
    until(iso) {
      if (!iso) return "—";
      const s = Math.round((new Date(iso).getTime() - Date.now()) / 1000);
      if (s <= 0) return "expired";
      if (s < 3600) return `in ${Math.max(1, Math.floor(s / 60))} min`;
      if (s < 86400) return `in ${Math.floor(s / 3600)} h`;
      return `in ${Math.floor(s / 86400)} d`;
    },
    duration(ms) {
      if (ms == null) return "—";
      if (ms < 1000) return `${Math.round(ms)}ms`;
      const s = Math.round(ms / 1000);
      if (s < 60) return `${s}s`;
      if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
      return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
    },
    async getJSON(url) {
      const r = await fetch(url, { headers: { Accept: "application/json" } });
      if (!r.ok) throw new Error(`${r.status} ${(await r.text()).slice(0, 200)}`);
      return r.json();
    },
    // Fetch JSON and hand it to render(); on failure, show the error in errEl.
    async load(url, render, errEl) {
      try {
        render(await UI.getJSON(url));
      } catch (e) {
        if (errEl) errEl.innerHTML = `<span class="err">Could not load ${esc(url)}: ${esc(e.message)}</span>`;
        else console.error(e);
      }
    },
    SEVERITIES: ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"],
    sevBadge: (sev) => `<span class="sev sev-${esc(String(sev || "INFO").toLowerCase())}">${esc(String(sev || "INFO").toLowerCase())}</span>`,
    runStatus(st) {
      const cls = { success: "ok", completed: "ok", failed: "critical", partial_success: "warn", running: "warn", pending: "warn" }[st] || "";
      return `<span class="status ${cls}">${esc(String(st || "").replace("_", " "))}</span>`;
    },
    // Query-string state, so filtered views are deep-linkable.
    params: () => Object.fromEntries(new URLSearchParams(location.search)),
    setParams(obj) {
      const qs = new URLSearchParams(Object.entries(obj).filter(([, v]) => v !== "" && v != null)).toString();
      history.replaceState(null, "", qs ? `?${qs}` : location.pathname);
      return qs;
    },
    // Mutating request (POST etc.). Read-only pages never need this. On 401 it asks once for
    // the API token or auth code, keeps it in sessionStorage (this tab only) and retries.
    // The secret goes in both X-API-Token and X-Auth-Code; the server accepts whichever matches.
    async send(method, url, body) {
      const attempt = async () => {
        const headers = { Accept: "application/json", "Content-Type": "application/json" };
        const tok = authToken();
        if (tok) { headers["X-API-Token"] = tok; headers["X-Auth-Code"] = tok; }
        return fetch(url, { method, headers, body: body == null ? undefined : JSON.stringify(body) });
      };
      let r = await attempt();
      if (r.status === 401) {
        const given = await askToken(authToken() ? "That token was not accepted. Try again:" : "This action needs the API token or auth code.");
        if (!given) throw new Error("cancelled: no token given");
        try { sessionStorage.setItem(TOKEN_KEY, given); } catch (_) { memToken = given; }
        r = await attempt();
        if (r.status === 401) { forgetToken(); }
      }
      if (!r.ok) throw new Error(`${r.status} ${(await r.text()).slice(0, 300)}`);
      return r.json();
    },
    forgetToken: () => forgetToken(),
    // Agent hand-off: the instructions come from GET /audit/work/handoff, so a page and an agent calling the
    // API get the same text. Without repo, ids may span repos (one part each, the 25 most severe per repo).
    async handoff(ids, repo = "") {
      const qs = new URLSearchParams({ ids: ids.join(",") });
      if (repo) qs.set("repo", repo);
      const r = await fetch(`/audit/work/handoff?${qs}`);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail ? JSON.stringify(j.detail).slice(0, 200) : `HTTP ${r.status}`);
      return j;
    },
    // Fetch a hand-off and copy its instruction from one click. Safari and Firefox drop the click's user
    // activation across an await, so the clipboard write starts here, before the fetch is awaited, with a
    // ClipboardItem whose text is still on its way (#283). Returns {res, copied}: the hand-off promise and a
    // promise of whether that write landed (false where ClipboardItem is missing; then use copyText).
    handoffCopy(ids, repo = "") {
      const res = UI.handoff(ids, repo);
      let copied = Promise.resolve(false);
      if (window.ClipboardItem && navigator.clipboard && navigator.clipboard.write) {
        const blob = res.then((j) => new Blob([j.instruction || j.prompt], { type: "text/plain" }));
        blob.catch(() => {});
        try {
          copied = navigator.clipboard.write([new ClipboardItem({ "text/plain": blob })]).then(() => true, () => false);
        } catch (_) { /* no secure context or no promise support: copyText falls back */ }
      }
      return { res, copied };
    },
    // Copy a textarea's text. The clipboard API needs a secure context (https or localhost); over plain http
    // on the LAN it falls back to selecting the text and execCommand. True when copied.
    async copyText(ta) {
      ta.focus(); ta.select();
      try { await navigator.clipboard.writeText(ta.value); return true; }
      catch (_) { try { return document.execCommand("copy"); } catch (_) { return false; } }
    },
    // "3 left out (why; why)" for a hand-off's skipped list, or "".
    skippedNote(skipped) {
      if (!skipped || !skipped.length) return "";
      const whys = [...new Set(skipped.map((s) => String(s.why).split(":")[0]))];
      return `${skipped.length.toLocaleString()} left out (${esc(whys.join("; "))})`;
    },
    // Called on OS or manual theme change, so canvas charts can re-read tokens.
    onThemeChange(fn) {
      matchMedia("(prefers-color-scheme: dark)").addEventListener("change", fn);
      document.addEventListener("ui:themechange", fn);
    },
  };

  // Collapsible panels: a `.card[data-panel="<name>"]` gets a toggle in its corner, and a click on its
  // first child (the heading) toggles it too. Collapsed, only that heading shows. The state is kept
  // per page in localStorage, and each toggle fires `ui:panel` ({name, open}) so a page can redraw a
  // chart that was laid out while hidden.
  const PANEL_KEY = (name) => `ai-audit-panel:${location.pathname}:${name}`;
  function setPanel(card, open, store) {
    card.classList.toggle("collapsed", !open);
    const btn = card.querySelector(":scope > .panel-toggle");
    btn.setAttribute("aria-expanded", String(open));
    btn.title = open ? "Collapse" : "Expand";
    if (store) {
      try { open ? localStorage.removeItem(PANEL_KEY(card.dataset.panel)) : localStorage.setItem(PANEL_KEY(card.dataset.panel), "0"); } catch (_) {}
      document.dispatchEvent(new CustomEvent("ui:panel", { detail: { name: card.dataset.panel, open } }));
    }
  }
  function initPanels() {
    document.querySelectorAll(".card[data-panel]").forEach((card) => {
      if (card.querySelector(":scope > .panel-toggle")) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "panel-toggle";
      btn.setAttribute("aria-label", `Toggle ${card.dataset.panel.replace(/-/g, " ")}`);
      btn.innerHTML = `<svg viewBox="0 0 12 12" width="12" height="12" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
      card.prepend(btn);
      const toggle = () => setPanel(card, card.classList.contains("collapsed"), true);
      btn.addEventListener("click", toggle);
      const head = btn.nextElementSibling;
      if (head) {
        head.classList.add("panel-head");
        head.addEventListener("click", (e) => { if (!e.target.closest("a, button, input, select, textarea, label, summary")) toggle(); });
      }
      let stored = null;
      try { stored = localStorage.getItem(PANEL_KEY(card.dataset.panel)); } catch (_) {}
      setPanel(card, stored !== "0" && !card.hasAttribute("data-collapsed"), false);
    });
  }
  UI.initPanels = initPanels;
  UI.panelOpen = (name) => !document.querySelector(`.card[data-panel="${name}"]`)?.classList.contains("collapsed");
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initPanels);
  else initPanels();

  // Menu: a folded group stays folded (the web app keeps the same keys), and on a narrow screen the menu is a drawer.
  document.addEventListener("DOMContentLoaded", () => {
    const nav = document.getElementById("ui-nav"), btn = document.getElementById("ui-menu");
    if (!nav || !btn) return;
    nav.querySelectorAll("details[data-group]").forEach((g) => {
      const key = `ai-audit-nav-folded:${g.dataset.group}`;
      try { if (localStorage.getItem(key) === "1" && !g.querySelector("[aria-current]")) g.open = false; } catch (_) {}
      g.querySelector("summary").addEventListener("click", () => {  // before the toggle: open is the old state
        try { g.open ? localStorage.setItem(key, "1") : localStorage.removeItem(key); } catch (_) {}
      });
    });
    const show = (open) => { nav.toggleAttribute("data-open", open); btn.setAttribute("aria-expanded", String(open)); };
    btn.addEventListener("click", (e) => { e.stopPropagation(); show(!nav.hasAttribute("data-open")); });
    document.addEventListener("click", (e) => { if (!nav.contains(e.target)) show(false); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") show(false); });
  });

  // Theme button (rendered by the server-side nav partial): auto → light → dark → auto.
  document.addEventListener("DOMContentLoaded", () => {
    const btn = document.getElementById("ui-theme");
    if (!btn) return;
    const label = () => { btn.textContent = `Theme: ${storedTheme() || "auto"}`; };
    label();
    btn.addEventListener("click", () => {
      const order = [null, "light", "dark"];
      const next = order[(order.indexOf(storedTheme()) + 1) % order.length];
      try { next ? localStorage.setItem(THEME_KEY, next) : localStorage.removeItem(THEME_KEY); } catch (_) {}
      applyTheme(next);
      label();
      document.dispatchEvent(new Event("ui:themechange"));
    });
  });

  window.UI = UI;
})();
