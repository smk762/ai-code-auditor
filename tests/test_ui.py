from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import ui
from auditor.db import AuditRun, FindingRecord
from auditor.spend_ledger import get_ledger


# ── nav + pages ──────────────────────────────────────────────────────────────

def test_nav_marks_active_page() -> None:
    nav = ui.nav_html("/audit/usage")
    assert '<a href="/audit/usage" aria-current="page">Usage</a>' in nav
    assert '<a href="/">Overview</a>' in nav


def test_the_menu_is_the_web_apps() -> None:
    web = Path(ui.__file__).resolve().parents[1] / "web" / "src" / "lib" / "nav.json"
    assert json.loads(web.read_text(encoding="utf-8")) == ui.NAV, "copy web/src/lib/nav.json to auditor/static/nav.json"


def _page_routes() -> set[str]:
    """Every address the API answers with a page: an HTMLResponse, or anything under /ui."""
    from fastapi.responses import HTMLResponse
    from fastapi.routing import APIRoute

    from auditor.audit_api import app

    return {r.path for r in app.routes if isinstance(r, APIRoute) and "GET" in r.methods and (
        r.path.startswith("/ui") or r.response_class is HTMLResponse
        or "HTMLResponse" in str(r.endpoint.__annotations__.get("return")))}


def test_every_page_is_in_the_menu_or_listed_as_left_out() -> None:
    """A page nobody can reach: harm labels, agent tokens, cost and the PR page were opened only by typing the URL."""
    pages = _page_routes()
    menu = {path for path, _ in ui.NAV_ITEMS}
    out = {e["path"]: e["why"] for e in ui.NAV["leftOut"]}
    assert len(pages) > 30 and {"/", "/audit/prs", "/audit/agents/tokens", "/ui/cost"} <= menu
    assert sorted(pages - menu - set(out)) == []
    assert sorted(menu & set(out)) == [] and all(out.values())


# Files under auditor/static/ that are not full pages, each with the reason. Every other *.html there
# must use the shared shell. Empty today: every .html file is a whole page.
NOT_PAGES: dict[str, str] = {}

_SCRIPT = re.compile(r"<script\b[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_STYLE_ATTR = re.compile(r"""\sstyle\s*=\s*["']([^"']*)""", re.IGNORECASE)


def shell_violations(raw: str) -> list[str]:
    """What keeps a page from using the shared shell. Markup may carry no style="" and no <style>;
    a style="" built in a script is allowed only for a runtime value (one containing ${...})."""
    problems = []
    if ui.NAV_MARKER not in raw:
        problems.append("no nav marker")
    for asset in ("/audit/static/ui.css", "/audit/static/ui.js"):
        if asset not in raw:
            problems.append(f"does not link {asset}")
    if "--surface-0:" in raw:
        problems.append("defines tokens (they live only in ui.css)")
    markup = _SCRIPT.sub("", raw)
    if re.search(r"<style\b", markup, re.IGNORECASE):
        problems.append("<style> block")
    problems += [f"inline style={s!r}" for s in _STYLE_ATTR.findall(markup)]
    for script in _SCRIPT.findall(raw):
        problems += [f"static inline style={s!r} in a script" for s in _STYLE_ATTR.findall(script) if "${" not in s]
    return problems


def _pages() -> list[str]:
    return sorted(p.name for p in ui.STATIC_DIR.glob("*.html") if p.name not in NOT_PAGES)


def test_page_list_covers_every_static_html() -> None:
    assert len(_pages()) >= 15  # the glob found the pages, not an empty or moved dir
    assert set(NOT_PAGES) <= {p.name for p in ui.STATIC_DIR.glob("*.html")}


@pytest.mark.parametrize("page", _pages())
def test_every_page_uses_shared_shell(page: str) -> None:
    raw = (ui.STATIC_DIR / page).read_text(encoding="utf-8")
    assert shell_violations(raw) == []
    rendered = ui.render_page(page, "/")
    assert ui.NAV_MARKER not in rendered and 'class="ui-nav"' in rendered


@pytest.mark.parametrize("seeded, expected", [
    ('<div style="margin-top:12px">', "inline style='margin-top:12px'"),
    ("<style>.x { color: red; }</style>", "<style> block"),
    ('<script>el.innerHTML = `<span style="margin:0">`;</script>', "static inline style='margin:0' in a script"),
])
def test_shell_check_catches_a_seeded_violation(seeded: str, expected: str) -> None:
    clean = (ui.STATIC_DIR / "runs.html").read_text(encoding="utf-8")
    assert shell_violations(clean) == []
    assert expected in shell_violations(clean.replace("</main>", seeded + "</main>", 1))


def test_shell_check_allows_runtime_style_values_in_scripts() -> None:
    clean = (ui.STATIC_DIR / "runs.html").read_text(encoding="utf-8")
    seeded = clean.replace("</body>", '<script>x = `<i style="width:${w}%">`;</script></body>', 1)
    assert shell_violations(seeded) == []
    assert "no nav marker" in shell_violations(clean.replace(ui.NAV_MARKER, ""))
    assert "does not link /audit/static/ui.css" in shell_violations(clean.replace("/audit/static/ui.css", "/x.css"))


def test_landing_and_static_routes(client: TestClient) -> None:
    for path in ("/", "/ui"):
        r = client.get(path)
        assert r.status_code == 200 and "Ecosystem overview" in r.text
        assert '<a href="/" aria-current="page">Overview</a>' in r.text
    usage = client.get("/audit/usage")
    assert 'aria-current="page">Usage</a>' in usage.text
    css = client.get("/audit/static/ui.css")
    assert css.status_code == 200 and "--surface-0" in css.text
    assert client.get("/audit/static/ui.js").status_code == 200


# ── caching: a deploy never leaves a page on an old ui.js ────────────────────
# The assets' URLs carry no version, so a heuristically cached ui.js outlived a deploy ("UI.until is not a
# function"). Every asset and page must be revalidated; the etag keeps an unchanged asset a 304.

def test_static_assets_and_pages_are_revalidated_every_time(client: TestClient, memdb) -> None:
    for asset in sorted(p.name for p in ui.STATIC_DIR.iterdir() if p.is_file()):
        r = client.get(f"{ui.STATIC_URL}/{asset}")
        assert r.status_code == 200 and r.headers.get("cache-control") == "no-cache", asset
    for path, _label in ui.NAV_ITEMS:
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), path
        assert r.headers.get("cache-control") == "no-cache", path


def test_an_unchanged_static_asset_is_a_304(client: TestClient) -> None:
    for asset in ("ui.js", "ui.css"):
        first = client.get(f"{ui.STATIC_URL}/{asset}")
        etag = first.headers["etag"]
        again = client.get(f"{ui.STATIC_URL}/{asset}", headers={"If-None-Match": etag})
        assert again.status_code == 304 and again.content == b"", asset
        assert again.headers.get("cache-control") == "no-cache", asset
        changed = client.get(f"{ui.STATIC_URL}/{asset}", headers={"If-None-Match": '"stale"'})
        assert changed.status_code == 200 and changed.content == first.content, asset


def test_a_routes_own_cache_control_is_kept(client: TestClient, monkeypatch) -> None:
    from auditor import brand

    svg = '<svg xmlns="http://www.w3.org/2000/svg"></svg>'
    monkeypatch.setattr(brand, "mark_svg", lambda out, pkg, variant: svg)
    r = client.get("/audit/brand/packages/forge.svg")
    assert r.status_code == 200 and r.headers["cache-control"] == "public, max-age=86400"
    assert "cache-control" not in client.get("/audit/health").headers


# ── markdown ─────────────────────────────────────────────────────────────────

def test_markdown_escapes_html_and_unsafe_links() -> None:
    out = ui.render_markdown("<script>alert(1)</script>\n\n[x](javascript:alert(1)) [ok](https://example.com)")
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert 'href="javascript:' not in out
    assert '<a href="https://example.com">ok</a>' in out


def test_markdown_tables_use_classes_not_inline_style() -> None:
    out = ui.render_markdown("| a | b | c |\n|:-|:-:|-|\n| 1 | 2 | 3 |\n")
    assert "style=" not in out
    assert '<th class="align-left">a</th>' in out
    assert '<td class="align-center">2</td>' in out
    assert "<td>3</td>" in out


def test_markdown_heading_ids_are_unique() -> None:
    out = ui.render_markdown("# Key entry points\n\n## Setup\n\n## Setup\n")
    assert '<h1 id="key-entry-points">' in out
    assert '<h2 id="setup">' in out and '<h2 id="setup-1">' in out


# ── summary ──────────────────────────────────────────────────────────────────

def test_summary_reads_runs_findings_packs_and_spend(tmp_path: Path, memdb, monkeypatch, set_limits) -> None:
    set_limits({"spend.total_usd": 100})
    now = datetime.now(timezone.utc)
    with memdb() as s:
        # ecosystem runs store no findings rows; repo audits do
        s.add(AuditRun(run_id="eco-1", pipeline="ecosystem-audit", status="success",
                       started_at=now - timedelta(hours=1), metadata_json={"scanned_repos": ["a", "b"]}))
        s.add(AuditRun(run_id="repo-old", pipeline="repo-audit", status="success",
                       started_at=now - timedelta(days=2), metadata_json={}))
        s.add(AuditRun(run_id="repo-1", pipeline="repo-audit", status="completed",  # API-started run
                       started_at=now - timedelta(hours=3),
                       metadata_json={"findings": 3, "duration_ms": 5000, "scanned_repos": ["a", "b"]}))
        s.add(AuditRun(run_id="repo-live", pipeline="repo-audit", status="running", started_at=now))
        for sev in ("HIGH", "HIGH", "low"):
            s.add(FindingRecord(run_id="repo-1", repo="a", file_path="x.py", line=1, finding_type="t",
                                severity=sev, title="t", source="bandit", created_at=now))
        for run_id in ("repo-old", "repo-live"):
            s.add(FindingRecord(run_id=run_id, repo="a", file_path="x.py", line=1, finding_type="t",
                                severity="CRITICAL", title="t", source="bandit", created_at=now))
    packs = tmp_path / "agent_packs"
    packs.mkdir()
    (packs / "INDEX.json").write_text(json.dumps(
        {"count": 4, "updated_at": "2026-11-14T00:00:00Z", "status_counts": {"open": 3, "resolved": 1}, "packs": []}))
    get_ledger().record_manual("eval", 12.5, note="evals")

    d = ui.summary_data(tmp_path)
    assert d["errors"] == []
    assert d["last_run"]["run_id"] == "repo-live"  # newest run of any pipeline
    # newest *finished* run with findings stored, counting the API's "completed" status
    assert d["findings"]["run_id"] == "repo-1" and d["findings"]["pipeline"] == "repo-audit"
    assert d["findings"]["repos"] == 2
    assert d["findings"]["total"] == 3
    assert d["findings"]["by_severity"] == {"CRITICAL": 0, "HIGH": 2, "MEDIUM": 0, "LOW": 1, "INFO": 0}
    assert d["packs"]["total"] == 4
    assert d["packs"]["status_counts"]["open"] == 3 and d["packs"]["status_counts"]["claimed"] == 0
    assert d["spend"]["spent"] == pytest.approx(12.5) and d["spend"]["cap"] == 100


def test_summary_degrades_per_section(tmp_path: Path, monkeypatch) -> None:
    def broken():
        raise RuntimeError("db down")

    monkeypatch.setattr(ui, "_db_session", broken)
    d = ui.summary_data(tmp_path)
    assert d["last_run"] is None and d["findings"] is None
    assert d["packs"]["total"] == 0  # no pack index yet is not an error
    assert d["spend"] is not None
    assert [e.split(":")[0] for e in d["errors"]] == ["runs", "findings"]
    assert d["errors"][0].startswith("runs: RuntimeError")


def test_summary_endpoint(client: TestClient, memdb) -> None:
    r = client.get("/audit/summary.json")
    assert r.status_code == 200
    body = r.json()
    assert set(body) >= {"last_run", "findings", "packs", "spend", "errors"}
    assert body["errors"] == []


def test_pack_savings_page_in_shell(client: TestClient) -> None:
    r = client.get("/ui/pack-savings")
    assert r.status_code == 200
    assert 'aria-current="page">Pack savings</a>' in r.text
    assert "/audit/pack-savings.json" in r.text


def test_heading_anchors_never_collide_with_a_natural_suffixed_slug() -> None:
    import re

    out = ui.render_markdown("# Foo\n\n# Foo\n\n# Foo 1\n\n# Foo 1\n")
    ids = re.findall(r'<h1 id="([^"]+)"', out)
    assert len(ids) == 4 and len(set(ids)) == 4, ids
