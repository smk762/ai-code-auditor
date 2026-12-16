from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import ui
from auditor.db import AuditRun, FindingRecord
from auditor.routes import moved as moved_routes
from auditor.spend_ledger import get_ledger


# ── no pages here: they are the web app's ────────────────────────────────────

def test_the_api_serves_no_page_and_needs_no_ui_file() -> None:
    """The split of #716: a page in this process would tie the two deploys together again."""
    from fastapi.responses import HTMLResponse
    from fastapi.routing import APIRoute
    from starlette.staticfiles import StaticFiles

    from auditor.audit_api import app

    moved = [r.path for r in app.routes if getattr(r, "endpoint", None) is moved_routes.get_page]
    assert sorted(moved) == sorted(moved_routes.PAGES)
    for r in app.routes:
        assert not isinstance(getattr(r, "app", None), StaticFiles), r.path
        if isinstance(r, APIRoute) and r.path not in moved:
            assert not r.path.startswith("/ui") and r.response_class is not HTMLResponse, r.path
            assert "HTMLResponse" not in str(r.endpoint.__annotations__.get("return")), r.path
    package = Path(ui.__file__).parent
    assert [p.name for p in package.rglob("*") if p.suffix in (".html", ".css", ".js")] == []


@pytest.mark.parametrize("path", ["/", "/ui", "/ui/packs/pack-forge-1?from=brief", "/ui/wiki/forge/overview", "/audit/usage",
                                  "/audit/prs?repo=forge", "/audit/agents/usage", "/audit/agents/tokens"])
def test_an_old_page_address_leads_to_the_web_app(client: TestClient, monkeypatch, path: str) -> None:
    monkeypatch.setenv(moved_routes.WEB_URL_ENV, "https://audit.example/")
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == f"https://audit.example{path}"


def test_an_old_address_never_leads_off_the_web_app(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv(moved_routes.WEB_URL_ENV, "https://audit.example")
    for path in ("/ui//evil.example", "/ui/%2F%2Fevil.example", "/ui/@evil.example"):
        assert client.get(path, follow_redirects=False).headers["location"].startswith("https://audit.example/ui/")
    assert client.get("/ui/a%0d%0aSet-Cookie:x", follow_redirects=False).status_code == 404  # no line break reaches a header


@pytest.mark.parametrize("path", ["/ui/reports/a%23b.md?x=1", "/ui/packs/a%3Fb", "/ui/packs/a%25b"])
def test_an_old_address_keeps_its_ids_encoding(client: TestClient, monkeypatch, path: str) -> None:
    monkeypatch.setenv(moved_routes.WEB_URL_ENV, "https://audit.example")
    assert client.get(path, follow_redirects=False).headers["location"] == f"https://audit.example{path}"


def test_the_apis_own_address_as_the_apps_is_no_redirect_loop(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv(moved_routes.WEB_URL_ENV, "http://testserver")
    assert client.get("/ui/packs/x", follow_redirects=False).status_code == 404


@pytest.mark.parametrize("value", ["", "javascript:alert(1)", "audit.example"])
def test_without_the_apps_address_an_old_link_says_where_the_pages_are(client: TestClient, monkeypatch, value: str) -> None:
    monkeypatch.setenv(moved_routes.WEB_URL_ENV, value)
    r = client.get("/ui/packs/x", follow_redirects=False)
    assert r.status_code == 404 and moved_routes.WEB_URL_ENV in r.json()["detail"]


def test_issuing_a_token_still_reaches_its_own_route() -> None:
    """It is a POST to the address the tokens page had, so only a GET of it may be redirected."""
    from auditor import ui_contract
    from auditor.audit_api import app

    assert all(r.methods <= {"GET", "HEAD"} for r in moved_routes.router.routes)
    route = ui_contract.route_for(app, "POST", "/audit/agents/tokens")
    assert route is not None and route.endpoint is not moved_routes.get_page


# ── caching: a file served under one address is asked for again ──────────────

def test_a_served_html_file_is_asked_for_again_every_time(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    (tmp_path / "service_topology.html").write_text("<html>map</html>")
    r = client.get("/audit/topology/legacy")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"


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


def test_heading_anchors_never_collide_with_a_natural_suffixed_slug() -> None:

    out = ui.render_markdown("# Foo\n\n# Foo\n\n# Foo 1\n\n# Foo 1\n")
    ids = re.findall(r'<h1 id="([^"]+)"', out)
    assert len(ids) == 4 and len(set(ids)) == 4, ids
