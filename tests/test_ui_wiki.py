from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import ui_wiki
from auditor.config import RepoConfig

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin"}


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=ENV)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", name], check=True, env=ENV)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, env=ENV,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def wiki(tmp_path: Path, monkeypatch) -> Path:
    out = tmp_path / "reports"
    svc = tmp_path / "mirrors" / "svc"
    svc.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(svc)], check=True, env=ENV)
    built = _commit(svc, "a.py")
    _commit(svc, "b.py")
    tip = _commit(svc, "c.py")
    yamlonly = tmp_path / "mirrors" / "ci"
    yamlonly.mkdir()
    (yamlonly / "ci.yml").write_text("on: push\n")

    class _Cfg:
        repos = [RepoConfig("svc", str(svc), subpath=""), RepoConfig("other", str(svc)),
                 RepoConfig("ci", str(yamlonly)), RepoConfig("off", "/x", enabled=False)]
        output_dir = str(out)

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.delenv("AI_AUDIT_MERGE_POLL_STATE", raising=False)
    d = out / "wiki" / "svc"
    d.mkdir(parents=True)
    (d / "overview.md").write_text(
        "# svc overview\n\nThe app is built by `create_app` [app.py:L9-L11] and [app.py:L3].\n\n"
        "```mermaid\ngraph TD; A-->B [app.py:L1]\n```\n")
    (d / "findings.md").write_text("# Notable findings\n\nNone.\n")
    (d / "INDEX.json").write_text(json.dumps({
        "repo": "svc", "branch": "dev", "source_sha": built, "built_at": "2026-11-14T05:00:00+00:00",
        "pages": [
            {"slug": "overview", "title": "Overview", "file": "overview.md", "generator": "llm", "model": "claude-opus-5-5",
             "generated_at": "2026-11-14T05:00:00+00:00", "source_sha": built,
             "citations": {"total": 3, "valid": 3, "named": 1, "matched": 1, "failed": []},
             "dropped_claims": [{"claim": "It uses `ghost` [app.py:L1].", "reason": "symbol", "citation": "[app.py:L1]"}]},
            {"slug": "findings", "title": "Notable findings", "file": "findings.md", "generator": "data",
             "citations": {"total": 0}, "stale": False},
            {"slug": "evil", "title": "Evil", "file": "../../../etc/passwd", "generator": "llm"},
        ]}))
    (out / "wiki" / "INDEX.json").write_text(json.dumps({"updated_at": "2026-11-14T05:00:00+00:00",
                                                          "repos": {"svc": {}, "gone": {}}}))
    (out / "merge_poll_state.json").write_text(json.dumps({"repos": {
        "svc": {"sha": tip, "slug": "o/svc"}}}))
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    return out


def test_link_citations_outside_code_fences() -> None:
    md = "x [a/b.py:L3-L9] y [c.py:L4]\n```\nkeep [a/b.py:L1]\n```\n"
    out = ui_wiki.link_citations(md, "o/r", "abc", "pkg")
    assert "[`a/b.py:L3-L9`](https://github.com/o/r/blob/abc/pkg/a/b.py#L3-L9)" in out
    assert "[`c.py:L4`](https://github.com/o/r/blob/abc/pkg/c.py#L4)" in out
    assert "keep [a/b.py:L1]" in out
    assert ui_wiki.link_citations("[c.py:L4]", None, "abc") == "`c.py:L4`"  # no slug: plain code


def test_a_citation_written_as_a_link_is_the_same_citation() -> None:
    """The model often writes ``[a.py:L3](a.py)``: the address is taken with it, not left as text after the link."""
    out = ui_wiki.link_citations("a [`x`](y) [a.py:L3](src/a.py) and [a.py:L4](#).", "o/r", "abc")
    assert out == ("a [`x`](y) [`a.py:L3`](https://github.com/o/r/blob/abc/a.py#L3) and "
                   "[`a.py:L4`](https://github.com/o/r/blob/abc/a.py#L4).")


def test_the_rendered_page_the_app_reads(wiki: Path, monkeypatch) -> None:
    from auditor.audit_api import app

    client = TestClient(app)
    page = wiki / "wiki" / "svc" / "overview.md"
    page.write_text(page.read_text() + "\n<script>x</script> [code](pkg/b.py#L2) [up](../../x) [here](#svc-overview) [own](/ui/packs)"
                    " [next](findings.md#top)\n")
    d = client.get("/audit/wiki/svc/overview/view.json").json()
    assert d["title"] == "Overview" and [p["slug"] for p in d["pages"]] == ["overview", "findings", "evil"]
    assert "&lt;script&gt;" in d["html"] and "<script" not in d["html"]
    # a relative link is to the repo's own file, which only GitHub serves
    assert f'href="https://github.com/o/svc/blob/{d["source_sha"]}/pkg/b.py#L2"' in d["html"]
    assert 'href="#svc-overview"' in d["html"] and 'href="/ui/packs"' in d["html"]
    assert 'href="/ui/wiki/svc/findings#top"' in d["html"]  # another page of this wiki, not a file of the repo
    assert (d["citations"], d["named"], d["dropped"][0]["reason"], d["from_data"]) == (3, 1, "symbol", False)
    assert d["behind"] is True and d["commits"] == 2
    assert client.get("/audit/wiki/svc/findings/view.json").json()["from_data"] is True
    for path in ("svc/evil", "svc/nope", "nope/overview", "..%2Fsvc/overview"):
        assert client.get(f"/audit/wiki/{path}/view.json").status_code == 404, path


def test_the_refresh_status_is_only_about_this_repo(wiki: Path, monkeypatch) -> None:
    from auditor.audit_api import app

    client = TestClient(app)
    last = {"repos": ["svc"], "finished_at": "2026-11-14T05:00:00+00:00", "cost_usd": 0.5,
            "builds": {"internal": {"repos": {"svc": {"pages_written": ["overview"]}, "other": {"pages_written": ["x"]}}},
                       "public": {"repos": {"svc": {"pages_written": ["overview", "interfaces"]}}}}}
    monkeypatch.setattr("wiki.refresh.last_run", lambda out: last)
    got = client.get("/audit/wiki/svc/refresh.json").json()
    assert got["last"] == {"finished_at": last["finished_at"], "pages_written": ["overview", "interfaces"],
                           "not_rebuilt": [], "cost_usd": 0.5}
    assert client.get("/audit/wiki/other/refresh.json").json()["last"] is None
    last["repos"] = None  # the weekly refresh: its cost is every repo's
    assert client.get("/audit/wiki/svc/refresh.json").json()["last"] is None


def test_a_regenerate_that_left_pages_stale_says_why() -> None:
    """Failed, over budget or inside the interval: none of these is "nothing was stale"."""
    def why(**record) -> list[str]:
        got = ui_wiki.last_regenerate({"repos": ["svc"], "finished_at": "2026-11-14T05:00:00+00:00", **record}, "svc")
        assert got is not None
        return got["not_rebuilt"]

    assert why() == []
    assert why(skipped={"svc/internal": "built 2d ago (every 7d at most)", "svc/public": "not needed"}) == [
        "built 2d ago (every 7d at most)"]
    assert why(builds={"internal": {"stopped": "wiki budget spent", "repos": {"svc": {"pages_written": ["overview"],
               "pages_failed": {"interfaces": "draft: refusal"}}}}},
               deferred=[{"repo": "svc", "pages": ["integration"]}, {"repo": "other", "pages": ["x"]}],
               skipped={"svc/public": "not needed"}) == [
        "failed: interfaces", "left for a later run, over the wiki budget: integration", "stopped early: wiki budget spent"]


def test_search_links_stay_on_this_site(monkeypatch) -> None:
    from auditor import rag_client
    from auditor.audit_api import app

    hit = {"score": 0.5, "title": "svc — Overview", "text": "x" * 900, "tags": ["kind:wiki", "repo:svc"], "path": None}
    asked = {}

    def search(q, **kw):
        asked.update(kw)
        return {"hits": [{**hit, "url": "http://192.0.2.10:8765/ui/wiki/svc/overview#a"}, {**hit, "url": "https://example.org/x"},
                         {**hit, "url": None}]}

    monkeypatch.setattr(rag_client, "search", search)
    client = TestClient(app)
    hits = client.get("/audit/wiki/search.json?q=x&repo=svc").json()["hits"]
    assert [(h["url"], h["repo"], len(h["text"])) for h in hits] == [("/ui/wiki/svc/overview#a", "svc", 600)]
    assert asked["repo"] == "svc" and asked["kind"] == "wiki"
    monkeypatch.setattr(rag_client, "search", lambda q, **kw: (_ for _ in ()).throw(RuntimeError("down")))
    assert client.get("/audit/wiki/search.json?q=x").status_code == 502


def test_wiki_repos_freshness_and_missing_reasons(wiki: Path) -> None:
    d = ui_wiki.wiki_repos(wiki)
    assert [r["repo"] for r in d["repos"]] == ["svc"]  # "gone" has no INDEX: skipped
    r = d["repos"][0]
    assert r["behind"] is True and r["commits"] == 2 and r["github_url"] == "https://github.com/o/svc"
    assert r["citations"] == 3 and r["dropped_claims"] == 1
    reasons = {m["repo"]: m["reason"] for m in d["missing"]}
    assert set(reasons) == {"other", "ci"}  # disabled repos are not listed
    assert reasons["ci"].startswith("no Python, JS or TS source") and reasons["other"] == "not built yet"


def test_one_repos_unexpected_scan_error_leaves_the_others_listed(wiki: Path, monkeypatch) -> None:
    import wiki.sources as sources

    real = sources.source_files

    def scan(cfg):
        if cfg.name == "other":
            raise TypeError("a bug while scanning one mirror")
        return real(cfg)

    monkeypatch.setattr(sources, "source_files", scan)
    reasons = {m["repo"]: m["reason"] for m in ui_wiki.wiki_repos(wiki)["missing"]}
    assert reasons["other"] == "mirror not available"
    assert reasons["ci"].startswith("no Python, JS or TS source")


def test_behind_states(tmp_path: Path) -> None:
    assert ui_wiki._behind(None, "a", "a") == {"behind": False, "commits": 0, "tip_sha": "a"}
    assert ui_wiki._behind(None, "a", None)["behind"] is None
    assert ui_wiki._behind(RepoConfig("x", str(tmp_path)), "a", "b") == {"behind": True, "commits": None, "tip_sha": "b"}


def test_not_behind_when_git_counts_zero_commits(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=ENV)
    old = _commit(repo, "a")
    new = _commit(repo, "b")
    cfg = RepoConfig("r", str(repo))
    assert ui_wiki._behind(cfg, new, new[:10]) == {"behind": False, "commits": 0, "tip_sha": new[:10]}
    assert ui_wiki._behind(cfg, new, old)["behind"] is False  # built from a commit newer than the tip
    assert ui_wiki._behind(cfg, old, new) == {"behind": True, "commits": 1, "tip_sha": new}


def test_page_render(wiki: Path) -> None:
    page = ui_wiki.render_wiki_page(wiki, "svc", "overview")
    assert '<a href="/ui/wiki/svc/overview" aria-current="page">Overview</a>' in page
    assert 'aria-current="page">Wiki</a>' in page  # top nav
    assert "/blob/" in page and "app.py#L9-L11" in page
    assert "2 commits behind dev" in page and ">GitHub</a>" in page
    assert '<code class="language-mermaid">' in page and "[app.py:L1]" in page  # fenced: unlinked
    assert "1 claim dropped by the citation check" in page and "ghost" in page
    # "Ask this repo" lives in a modal opened from the sidebar, not in the page body
    aside = page[page.index('<aside'):page.index('</aside>')]
    assert 'id="ask-open"' in aside and 'aria-haspopup="dialog"' in aside
    assert '<dialog class="ask" id="ask-dlg"' in page and "<h2 id=\"ask-h\">Ask svc</h2>" in page
    assert page.index('id="ask-form"') > page.index('<dialog class="ask"') and "<!--#repo-->" not in page
    data = ui_wiki.render_wiki_page(wiki, "svc", "findings")
    assert "Built from the audit data" in data
    assert ui_wiki.render_wiki_page(wiki, "svc", "nope") is None
    assert ui_wiki.render_wiki_page(wiki, "svc", "evil") is None  # file outside the repo dir
    assert ui_wiki.render_wiki_page(wiki, "nope", "overview") is None


def test_home_render(wiki: Path) -> None:
    home = ui_wiki.render_wiki_home(wiki)
    assert '<a href="/ui/wiki/svc/overview">svc</a>' in home
    assert "Without a wiki" in home and "no Python, JS or TS source" in home


def test_routes(client: TestClient, wiki: Path) -> None:
    assert client.get("/ui/wiki").status_code == 200
    r = client.get("/ui/wiki/svc", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/ui/wiki/svc/overview"
    assert client.get("/ui/wiki/svc/overview").status_code == 200
    assert client.get("/ui/wiki/svc/evil").status_code == 404
    assert client.get("/ui/wiki/nope").status_code == 404
    assert client.get("/audit/wiki").json()["repos"][0]["repo"] == "svc"
    assert client.get("/audit/wiki/svc").json()["github_slug"] == "o/svc"
    p = client.get("/audit/wiki/svc/overview").json()
    assert p["markdown"].startswith("# svc overview") and "[app.py:L9-L11]" in p["markdown"]
    assert client.get("/audit/wiki/svc/nope").status_code == 404
