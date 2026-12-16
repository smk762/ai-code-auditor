"""Web UI shell for audit-api: shared nav partial, page rendering, markdown, landing summary.

Pages are static HTML under ``auditor/static/`` that link ``/audit/static/ui.css`` and
``ui.js``. The server injects the nav at the ``<!--#nav-->`` marker so every page shares one
header, and each page fetches its own JSON endpoint. Markdown is rendered here, in Python,
so the internal UI and the public wiki export share one renderer (no client-side markdown).
There is no build step. Pages carry no ``<style>`` or ``style=""``: a page's own rules sit at the end of
``ui.css`` under ``:where(.page-<name>)`` on its ``<body>``, and ``:where`` adds no specificity, so they
cascade as the page-local block they replaced did.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from markdown_it import MarkdownIt
from markdown_it.token import Token


STATIC_DIR = Path(__file__).parent / "static"
STATIC_URL = "/audit/static"
NAV_MARKER = "<!--#nav-->"

# The menu of the pages served here, in the web app's groups. The app has its own (web/src/lib/nav.json), which also
# holds the sub-pages only it has; this one goes when the last page here has moved.
NAV: dict[str, Any] = json.loads((STATIC_DIR / "nav.json").read_text(encoding="utf-8"))
# (path, label) of every entry, sub-menus included, in menu order.
NAV_ITEMS: list[tuple[str, str]] = list(dict.fromkeys(
    (e["href"], e["label"]) for g in NAV["groups"] for i in g["items"] for e in (i.get("children") or [i])))

SEVERITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]
PACK_STATUSES = ["open", "claimed", "in_progress", "unverified", "resolved", "wontfix", "obsolete"]


# ── nav + pages ──────────────────────────────────────────────────────────────

def nav_html(active: str) -> str:
    """The sidebar, grouped as in the web app. ``active`` is the menu address the page belongs to: it is marked, and
    its sub-menu is open."""

    def link(entry: dict[str, Any], current: bool) -> str:
        mark = ' aria-current="page"' if current else ""
        return f'<a href="{html.escape(entry["href"])}"{mark}>{html.escape(entry["label"])}</a>'

    groups = []
    for group in NAV["groups"]:
        items = []
        for item in group["items"]:
            kids = item.get("children") or []
            at_child = any(k["href"] == active for k in kids)
            sub = "".join(f"<li>{link(k, k['href'] == active)}</li>" for k in kids)
            opened = " open" if at_child else ""
            items.append(f"<li>{link(item, item['href'] == active and not at_child)}</li>" if not kids else
                         f"<li><details{opened}><summary>{html.escape(item['label'])}</summary><ul>{sub}</ul></details></li>")
        groups.append(f'<details class="group" data-group="{html.escape(group["label"])}" open>'
                      f'<summary>{html.escape(group["label"])}</summary><ul>{"".join(items)}</ul></details>')
    return (
        '<div class="ui-bar"><button id="ui-menu" type="button" aria-expanded="false" aria-controls="ui-nav">Menu</button></div>'
        '<nav class="ui-nav" id="ui-nav" aria-label="Main"><a class="brand" href="/">ai-code-auditor</a>'
        f'<div class="links">{"".join(groups)}</div>'
        '<button class="theme" id="ui-theme" type="button">Theme: auto</button></nav>'
    )


def render_page(filename: str, active: str, slots: dict[str, str] | None = None) -> str:
    """Read ``auditor/static/<filename>``, inject the shared nav at ``<!--#nav-->`` and fill
    any ``<!--#name-->`` slots with the given (already-escaped) HTML."""
    text = (STATIC_DIR / filename).read_text(encoding="utf-8")
    text = text.replace(NAV_MARKER, nav_html(active), 1)
    for name, value in (slots or {}).items():
        text = text.replace(f"<!--#{name}-->", value)
    return text


def report_names(output_dir: str | Path) -> list[str]:
    """Markdown reports directly under output_dir (the only files the report viewer serves)."""
    return sorted(p.name for p in Path(output_dir).glob("*.md") if p.is_file())


def report_view(name: str, output_dir: str | Path) -> dict[str, Any] | None:
    """A report from output_dir, rendered; None if it isn't one."""
    if name not in report_names(output_dir):  # whitelist, so no path tricks
        return None
    path = Path(output_dir) / name
    stat = path.stat()
    return {"name": name, "bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
            "html": render_markdown(path.read_text(encoding="utf-8", errors="replace"))}


def render_report_page(name: str, output_dir: str | Path) -> str | None:
    """A report from output_dir rendered to HTML inside the shell; None if it isn't one."""
    d = report_view(name, output_dir)
    if d is None:
        return None
    written = d["modified_at"][:16].replace("T", " ")
    return render_page("report.html", "/ui/runs", {
        "title": html.escape(name),
        "meta": html.escape(f"{d['bytes']:,} bytes · written {written} · overwritten by each run"),
        "content": d["html"],
    })


# ── markdown ─────────────────────────────────────────────────────────────────

_md = MarkdownIt("commonmark", {"html": False}).enable("table")
_ALIGN = re.compile(r"text-align:\s*(left|center|right)")


def _slug(text: str) -> str:
    s = re.sub(r"[^\w\s-]", "", text.lower()).strip()
    return re.sub(r"[\s_]+", "-", s) or "section"


def render_markdown(text: str, *, id_prefix: str = "", link: Callable[[str], str] | None = None) -> str:
    """Render markdown to HTML that is safe to embed and CSP-neutral.

    Raw HTML in the source is escaped, unsafe link schemes are refused (markdown-it's
    ``validateLink``), table alignment becomes ``align-*`` classes instead of inline
    ``style`` attributes, and headings get stable, de-duplicated ``id`` anchors, under *id_prefix* on a page
    whose own ids a heading could match. *link* maps each link's address, for text whose relative links mean
    something other than this site's pages.
    """
    tokens: list[Token] = _md.parse(text or "")
    used: set[str] = set()  # ids emitted so far, so "Foo", "Foo", "Foo 1" can't collide
    for i, tok in enumerate(tokens):
        if tok.type in ("th_open", "td_open"):
            style = tok.attrGet("style")
            if style is not None:
                tok.attrs.pop("style", None)
                m = _ALIGN.search(str(style))
                if m:
                    tok.attrSet("class", f"align-{m.group(1)}")
        elif tok.type == "heading_open" and i + 1 < len(tokens):
            base = cand = id_prefix + _slug(tokens[i + 1].content)
            n = 0
            while cand in used:
                n += 1
                cand = f"{base}-{n}"
            used.add(cand)
            tok.attrSet("id", cand)
        if link is not None:
            for child in tok.children or []:
                if child.type == "link_open":
                    child.attrSet("href", link(str(child.attrGet("href") or "")))
    return _md.renderer.render(tokens, _md.options, {})


# ── landing summary (/audit/summary.json) ────────────────────────────────────

def _db_session():
    from auditor.db import db_session

    return db_session()


def _latest_run() -> dict[str, Any] | None:
    from sqlalchemy import select

    from auditor.db import AuditRun
    from auditor.run_views import run_to_dict

    with _db_session() as s:
        row = s.execute(select(AuditRun).order_by(AuditRun.started_at.desc()).limit(1)).scalar_one_or_none()
        return run_to_dict(row) if row else None


def _latest_findings() -> dict[str, Any] | None:
    """Severity counts for the newest finished-ok run that has findings stored.

    Ecosystem runs store no findings rows (only repo audits do), so "the last ecosystem
    run" would always read zero.
    """
    from sqlalchemy import func, select

    from auditor.db import FindingRecord
    from auditor.run_views import resolve_run, run_to_dict

    with _db_session() as s:
        row = resolve_run(s, None)
        if row is None:
            return None
        rows = s.execute(
            select(FindingRecord.severity, func.count())
            .where(FindingRecord.run_id == row.run_id)
            .group_by(FindingRecord.severity)
        ).all()
        run = run_to_dict(row)
    counts = {sev: 0 for sev in SEVERITIES}
    for sev, n in rows:
        key = str(sev or "INFO").upper()
        counts[key] = counts.get(key, 0) + int(n)
    return {"run_id": run["run_id"], "pipeline": run["pipeline"], "started_at": run["started_at"],
            "repos": len(run["scanned_repos"]), "by_severity": counts, "total": sum(counts.values())}


def _pack_counts(output_dir: str | Path) -> dict[str, Any]:
    from auditor.agent_pack import index_path

    path = index_path(output_dir)
    if not path.exists():
        return {"total": 0, "status_counts": {s: 0 for s in PACK_STATUSES}, "updated_at": None}
    idx = json.loads(path.read_text(encoding="utf-8"))
    counts = {s: 0 for s in PACK_STATUSES}
    counts.update({str(k): int(v) for k, v in (idx.get("status_counts") or {}).items()})
    return {"total": int(idx.get("count") or 0), "status_counts": counts, "updated_at": idx.get("updated_at")}


def _month_spend() -> dict[str, Any]:
    from auditor.spend_ledger import budget_month_start, get_ledger

    led = get_ledger()
    return {
        "spent": round(led.spent_toward_total(), 4),
        "cap": led.caps().get("total"),
        "month_start": budget_month_start().isoformat(),
    }


def summary_data(output_dir: str | Path) -> dict[str, Any]:
    """Headline numbers for the landing page.

    Each section is loaded independently: a missing DB or pack index degrades that
    section to ``None`` and is listed in ``errors`` rather than failing the page.
    """
    out: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "last_run": None,
        "findings": None,
        "packs": None,
        "spend": None,
        "errors": [],
    }

    from auditor.page_section import section

    errors: list[str] = out["errors"]
    out["last_run"] = section("runs", _latest_run, None, errors, page="summary")
    out["findings"] = section("findings", _latest_findings, None, errors, page="summary")
    out["packs"] = section("packs", lambda: _pack_counts(output_dir), None, errors, page="summary")
    out["spend"] = section("spend", _month_spend, None, errors, page="summary")
    return out
