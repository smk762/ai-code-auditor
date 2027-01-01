from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor.config import RepoConfig
from tests.test_wiki import APP, FakeClient, responder
from wiki import refresh as rf
from wiki.batch import Runner
from wiki.citations import cited_ranges

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin"}
OTHER = "def helper():\n    return 2\n"


def _commit(repo: Path, msg: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=ENV)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", msg], check=True, env=ENV)


def _sha(repo: Path) -> str:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, env=ENV, capture_output=True,
                          text=True).stdout.strip()


def reply(params: dict) -> str:
    """Like tests.test_wiki.responder, but the interfaces page cites other.py, the rest app.py."""
    if params.get("system") and params["system"][0]["text"].startswith("You write pages"):
        if "**interfaces**" in params["messages"][0]["content"]:
            return "# Interfaces\n\n`helper` is here [other.py:L1-L2].\n"
    return responder(params)


@pytest.fixture
def eco(tmp_path: Path, monkeypatch, memdb) -> tuple[Path, Path]:
    repo = tmp_path / "mirrors" / "svc"
    repo.mkdir(parents=True)
    (repo / "app.py").write_text(APP)
    (repo / "other.py").write_text(OTHER)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=ENV)
    _commit(repo, "init")

    class _Cfg:
        repos = [RepoConfig("svc", str(repo))]
        output_dir = str(tmp_path / "reports")

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    return tmp_path / "reports", repo


def _age_index(out: Path, days: int) -> None:
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    idx["built_at"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    p.write_text(json.dumps(idx))


def test_plan_and_incremental_rebuild(eco) -> None:
    out, repo = eco
    fake = FakeClient(reply=reply)
    p = rf.plan(out)
    assert [(i.repo, i.variant, i.pages) for i in p.items] == [("svc", "internal", sorted(["overview", "architecture", "interfaces", "integration"]))]

    rec = rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), publish=False)
    assert sorted(rec["builds"]["internal"]["repos"]["svc"]["pages_written"]) == ["architecture", "integration", "interfaces", "overview"]
    assert rf.plan(out).skipped["svc/internal"] == "up to date with the mirror"

    # a commit that changes the lines the interfaces page cites (other.py L1-L2)
    (repo / "other.py").write_text(OTHER.replace("return 2", "return 20"))
    _commit(repo, "other")
    assert rf.plan(out).skipped["svc/internal"].startswith("built 0d ago")
    before = {p["slug"]: p for p in json.loads((out / "wiki" / "svc" / "INDEX.json").read_text())["pages"]}

    _age_index(out, 8)
    p = rf.plan(out)
    assert [(i.pages, i.reasons) for i in p.items] == [(["interfaces"], {"interfaces": "cited code changed in substance: 1 of 1 cited ranges (100%, over 0%): other.py L1-L2"})]
    calls = len(fake.batches_created)
    rec = rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), publish=False)
    assert rec["builds"]["internal"]["repos"]["svc"]["pages_written"] == ["interfaces"]
    assert len(fake.batches_created) == calls + 3  # the changed file's note, one draft, one check-and-fix
    assert all(len(b) == 1 for b in fake.batches_created[calls:])
    after = {p["slug"]: p for p in json.loads((out / "wiki" / "svc" / "INDEX.json").read_text())["pages"]}
    assert after["overview"] == before["overview"]  # untouched pages keep their entry as is
    assert after["interfaces"]["generated_at"] >= before["interfaces"]["generated_at"]
    assert (out / "wiki" / "svc" / "findings.md").exists()
    assert json.loads((out / "wiki" / "_refresh.json").read_text())["plan"][0]["pages"] == ["interfaces"]


def test_mirror_moved_without_cited_change_and_force(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    (repo / "README.md").write_text("# svc\n")
    _commit(repo, "readme")
    _age_index(out, 8)
    assert rf.plan(out).skipped["svc/internal"] == "mirror moved, but no page has a critical change"
    assert rf.plan(out, force=True).items[0].pages == sorted(["overview", "architecture", "interfaces", "integration"])


def test_failed_pages_are_retried(eco) -> None:
    out, _repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    idx["pages"][1]["stale"] = True
    p.write_text(json.dumps(idx))
    # inside the interval a retry waits; it does not rebuild the repo every night
    assert rf.plan(out).skipped["svc/internal"].startswith("built 0d ago")
    _age_index(out, 8)
    plan = rf.plan(out)
    assert plan.items[0].pages == [idx["pages"][1]["slug"]] and "last build failed" in plan.items[0].reasons.values()


def test_a_failed_page_retry_waits_out_the_interval(eco) -> None:
    """A page that never succeeds must not rebuild the repo every run.

    A page missing after a recorded attempt waits out ``min_interval()``. A page that was never
    attempted still skips the gate.
    """
    out, _repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    missing = next(e for e in idx["pages"] if e["slug"] != "findings")
    slug = missing["slug"]
    idx["pages"] = [e for e in idx["pages"] if e["slug"] != slug]
    idx["attempted_at"] = {slug: idx["built_at"]}
    p.write_text(json.dumps(idx))
    # attempted and still missing: a retry, so the weekly gate holds even though the page is incomplete
    assert rf.plan(out).skipped["svc/internal"].startswith("built 0d ago")
    _age_index(out, 8)
    plan = rf.plan(out)
    assert slug in plan.items[0].pages and plan.items[0].reasons[slug] == "no page yet"

    # no attempt stamp: never attempted, so it is planned even inside the interval
    idx = json.loads(p.read_text())
    idx.pop("attempted_at", None)
    idx["built_at"] = datetime.now(timezone.utc).isoformat()
    p.write_text(json.dumps(idx))
    plan = rf.plan(out)
    assert slug in plan.items[0].pages and plan.items[0].reasons[slug] == "no page yet"


def test_one_refresh_at_a_time(eco) -> None:
    out, _repo = eco
    assert not rf.is_running(out)
    with rf._lock(out):
        assert rf.is_running(out)
        with pytest.raises(RuntimeError, match="already running"):
            rf.refresh(out, publish=False, dry_run=True)
    assert not rf.is_running(out)


def test_dry_run_prices_without_writing(eco) -> None:
    out, _repo = eco
    fake = FakeClient(reply=reply)
    rec = rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), dry_run=True)
    assert rec["estimate_usd"] > 0 and not fake.batches_created
    assert not (out / "wiki" / "_refresh.json").exists()


def test_regenerate_endpoint(client: TestClient, eco, monkeypatch) -> None:
    out, _repo = eco
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    started = []
    monkeypatch.setattr("wiki.refresh.refresh", lambda o, repos, force=False: started.append((repos, force)))
    assert client.post("/audit/wiki/nope/regenerate").status_code == 404
    r = client.post("/audit/wiki/svc/regenerate?force=true")
    assert r.status_code == 202 and r.json()["status"] == "started"
    import time
    for _ in range(50):
        if started:
            break
        time.sleep(0.02)
    assert started == [(["svc"], True)]
    with rf._lock(out):
        assert client.post("/audit/wiki/svc/regenerate").status_code == 409
        assert client.get("/audit/wiki/refresh").json()["running"] is True
    s = client.get("/audit/wiki/refresh").json()
    assert s["running"] is False


def test_public_variant_only_where_needed(eco, monkeypatch, tmp_path) -> None:
    out, repo = eco

    class _Cfg:
        repos = [RepoConfig("argus-svc", str(repo))]
        output_dir = str(out)

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    p = rf.plan(out)
    assert p.skipped["argus-svc/public"] == "internal pages pass the gate (no public variant needed)"
    assert [i.variant for i in p.items] == ["internal"]
    out.mkdir(parents=True, exist_ok=True)
    (out / "wiki_public_report.json").write_text(json.dumps({"refused": [{"repo": "argus-svc", "page": "overview"}]}))
    assert [i.variant for i in rf.plan(out).items] == ["internal", "public"]  # refused last time: build it
    (out / "wiki_public_report.json").unlink()
    assert [i.variant for i in rf.plan(out, all_public=True).items] == ["internal", "public"]


def test_only_cited_lines_count(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    # appending code after the cited lines: the mirror moves, but no page is stale
    (repo / "other.py").write_text(OTHER + "\n\ndef more():\n    return 3\n")
    _commit(repo, "append")
    _age_index(out, 8)
    assert rf.plan(out).skipped["svc/internal"] == "mirror moved, but no page has a critical change"
    # inserting lines above them moves the cited code: not rebuilt, the page's citation follows it for free
    (repo / "other.py").write_text("# header\n" + (repo / "other.py").read_text())
    _commit(repo, "shift")
    p = rf.plan(out)
    assert not p.items and p.moves == {"svc/internal": {"interfaces": {"other.py": {(1, 2): (2, 3)}}}}
    assert "moved 1 range(s)" in p.kept["svc/internal"]["interfaces"]
    rec = rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    assert rec["renumbered"] == {"svc/internal": ["interfaces"]} and not rec["builds"]
    assert "[other.py:L2-L3]" in (out / "wiki" / "svc" / "interfaces.md").read_text()
    assert rf.plan(out).skipped["svc/internal"] == "mirror moved, but no page has a critical change"
    assert rf.plan(out).kept["svc/internal"]["interfaces"] == "no critical change: cited lines as built"


@pytest.mark.parametrize("cites, after, rebuilt", [
    ([(1, 2), (6, 7)], [(6, 7), (11, 12)], False),       # untouched: renumbered now
    ([(6, 7), (11, 12)], [(6, 7), (11, 12)], False),     # the run died after the page: not renumbered twice
    ([(3, 4), (8, 9)], [(3, 4), (8, 9)], True),          # neither: left alone, and rebuilt by the next run
])
def test_a_run_that_died_between_a_page_and_its_index_is_picked_up(eco, cites, after, rebuilt) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    d = out / "wiki" / "svc"
    idx = json.loads((d / "INDEX.json").read_text())
    (entry,) = [e for e in idx["pages"] if e["slug"] == "interfaces"]

    def page(ranges: list[tuple[int, int]]) -> str:
        return "# Interfaces\n\n" + "\n".join(f"A claim [other.py:L{a}-L{b}]." for a, b in ranges) + "\n"

    # five lines added on top move both cited functions, the first to where the second was
    code = "def a():\n    return 1\n\n\n\ndef b():\n    return 2\n"
    (repo / "other.py").write_text(code)
    entry |= {"cited_ranges": cited_ranges(page([(1, 2), (6, 7)]), repo)}
    _commit(repo, "as built")
    entry["source_sha"] = _sha(repo)
    (repo / "other.py").write_text("# one\n# two\n# three\n# four\n# five\n" + code)
    _commit(repo, "shift")
    (d / "INDEX.json").write_text(json.dumps(idx))
    (d / entry["file"]).write_text(page(cites))
    _age_index(out, 8)

    rec = rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    assert rec["renumbered"] == ({} if rebuilt else {"svc/internal": ["interfaces"]})
    assert (d / entry["file"]).read_text() == page(after)
    (entry,) = [e for e in json.loads((d / "INDEX.json").read_text())["pages"] if e["slug"] == "interfaces"]
    assert bool(entry.get("stale")) is rebuilt
    if not rebuilt:
        assert entry["source_sha"] == _sha(repo) and entry["cited_ranges"]["other.py"]["ranges"] == [list(r) for r in after]


def test_renumber_handles_unsorted_or_duplicate_ranges_in_index(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    d = out / "wiki" / "svc"
    idx = json.loads((d / "INDEX.json").read_text())
    (entry,) = [e for e in idx["pages"] if e["slug"] == "interfaces"]

    def page(ranges: list[tuple[int, int]]) -> str:
        return "# Interfaces\n\n" + "\n".join(f"A claim [other.py:L{a}-L{b}]." for a, b in ranges) + "\n"

    from wiki.citations import range_hash
    code = "def a():\n    return 1\n\n\n\ndef b():\n    return 2\n"
    (repo / "other.py").write_text(code)
    cr = cited_ranges(page([(1, 2), (6, 7)]), repo)
    cr["other.py"]["ranges"] = [[6, 7], [1, 2], [6, 7]]
    cr["other.py"]["hash"] = range_hash(code.splitlines(), cr["other.py"]["ranges"])
    entry |= {"cited_ranges": cr}
    _commit(repo, "as built")
    entry["source_sha"] = _sha(repo)
    (repo / "other.py").write_text("# one\n# two\n# three\n# four\n# five\n" + code)
    _commit(repo, "shift")
    (d / "INDEX.json").write_text(json.dumps(idx))
    (d / entry["file"]).write_text(page([(1, 2), (6, 7)]))
    _age_index(out, 8)

    rec = rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    assert rec["renumbered"] == {"svc/internal": ["interfaces"]}
    (entry,) = [e for e in json.loads((d / "INDEX.json").read_text())["pages"] if e["slug"] == "interfaces"]
    assert not entry.get("stale")
    assert entry["cited_ranges"]["other.py"]["ranges"] == [[6, 7], [11, 12]]


def test_old_entries_get_ranges_from_git_history(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    for page in idx["pages"]:
        page.pop("cited_ranges", None)  # as written before ranges were recorded
        page["source_sha"] = head
    p.write_text(json.dumps(idx))
    (repo / "other.py").write_text(OTHER + "\n\ndef more():\n    return 3\n")  # outside the cited lines
    _commit(repo, "append")
    _age_index(out, 8)
    assert rf.plan(out).skipped["svc/internal"] == "mirror moved, but no page has a critical change"
    (repo / "other.py").write_text(OTHER.replace("return 2", "return 20"))
    _commit(repo, "edit")
    assert rf.plan(out).items[0].reasons == {"interfaces": "cited code changed in substance: 1 of 1 cited ranges (100%, over 0%): other.py L1-L2"}


def test_old_entries_fall_back_to_file_hashes(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    for page in idx["pages"]:
        page.pop("cited_ranges", None)
        page["source_sha"] = "0" * 40  # history unavailable: whole-file hashes are all there is
    p.write_text(json.dumps(idx))
    (repo / "other.py").write_text(OTHER + "\n\ndef more():\n    return 3\n")
    _commit(repo, "append")
    _age_index(out, 8)
    assert rf.plan(out).items[0].reasons == {"interfaces": "cited file changed: other.py"}


def test_select_within_budget_prefers_what_reaches_the_site() -> None:
    I = rf.PlanItem
    items = [I("argus-a", "internal", ["overview"], {}), I("argus-b", "internal", ["overview"], {}),
             I("argus-c", "public", ["overview"], {}), I("argus-c", "internal", ["overview"], {}),
             I("composer", "internal", ["overview"], {})]
    est = {(i.repo, i.variant): 1.0 for i in items}
    built = {("argus-a", "internal"): "2026-11-01", ("argus-b", "internal"): "2026-10-01",
             ("argus-c", "public"): "2026-11-02", ("argus-c", "internal"): "2026-09-01", ("composer", "internal"): "2026-08-01"}
    live = {"argus-a", "argus-b", "argus-c"}
    chosen, deferred = rf.select_within_budget(items, est, 3.0, live, built)
    # tier 0: argus-c public (live via its variant), argus-a/b internal (live, no public variant): oldest first
    assert [(i.repo, i.variant) for i in chosen] == [("argus-b", "internal"), ("argus-a", "internal"), ("argus-c", "public")]
    assert [(i.repo, i.variant) for i in deferred] == [("composer", "internal"), ("argus-c", "internal")]  # oldest first
    # a big item is skipped, a smaller one after it still fits
    est[("argus-b", "internal")] = 5.0
    chosen, _ = rf.select_within_budget(items, est, 3.0, live, built)
    assert ("argus-b", "internal") not in [(i.repo, i.variant) for i in chosen] and len(chosen) == 3


def test_refresh_defers_instead_of_failing_when_over_budget(eco, monkeypatch, set_limits) -> None:
    out, _repo = eco
    set_limits({"spend.lanes.wiki_usd": 0.0001})
    fake = FakeClient(reply=reply)
    rec = rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), publish=False)
    assert [d["repo"] for d in rec["deferred"]] == ["svc"] and rec["builds"] == {}
    assert not fake.batches_created
    assert json.loads((out / "wiki" / "_refresh.json").read_text())["deferred"][0]["estimate_usd"] > 0


def test_refresh_ingests_rebuilt_internal_pages(eco, monkeypatch) -> None:
    out, repo = eco
    sent = []
    monkeypatch.setattr("wiki.rag.ingest", lambda o, repos: sent.append(repos) or {"ingested": True, "count": 1})
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    assert sent == [{"svc": {"overview", "architecture", "interfaces", "integration"}}]
    (repo / "other.py").write_text(OTHER.replace("return 2", "return 20"))
    _commit(repo, "edit")
    _age_index(out, 8)
    rec = rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    assert sent[-1] == {"svc": {"interfaces"}} and rec["rag"]["ingested"] is True


def test_failed_page_retry_also_rebuilds_stale_pages(eco) -> None:
    """A retry of a failed page must not hide a page whose cited lines changed: the build stamps
    the repo with the mirror's HEAD, so a stale page left out would look up to date for good."""
    out, repo = eco
    fake = FakeClient(reply=reply)
    rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), publish=False)
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    for e in idx["pages"]:
        if e["slug"] == "overview":
            e["stale"] = True  # its last build failed
    p.write_text(json.dumps(idx))
    (repo / "other.py").write_text(OTHER.replace("return 2", "return 20"))  # interfaces cites it
    _commit(repo, "other")

    # past the interval, so the retry is due (inside it the weekly gate holds the stale page back)
    _age_index(out, 8)
    item, = rf.plan(out).items
    assert item.pages == ["interfaces", "overview"]
    assert item.reasons == {"overview": "last build failed", "interfaces": "cited code changed in substance: 1 of 1 cited ranges (100%, over 0%): other.py L1-L2"}
    rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), publish=False)
    assert rf.plan(out).skipped["svc/internal"] == "up to date with the mirror"


def test_text_at_survives_a_file_that_is_not_utf8(tmp_path: Path) -> None:
    # a Latin-1 or binary file at the source SHA must give text (decoded as read_text does), not raise
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=ENV)
    (repo / "latin.py").write_bytes(b"name = 'caf\xe9'\n\xff\xfe\x00\n")
    _commit(repo, "init")
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                         check=True).stdout.strip()
    text = rf._text_at(RepoConfig("r", str(repo)), sha, "latin.py")
    assert text is not None and text.splitlines()[0] == "name = 'caf�'"
    assert rf._text_at(RepoConfig("r", str(repo)), sha, "missing.py") is None


def test_cited_paths_outside_the_repo_are_not_read(tmp_path: Path) -> None:
    # an index entry citing ../secret or an absolute path must not read it: the page is stale instead
    from wiki.sources import content_hash

    repo = tmp_path / "r"
    repo.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("token=hunter2\n")
    h = content_hash(secret.read_text())
    pages = list(rf.pages_mod.PAGES)
    idx = {"pages": [{"slug": p, "cited_files": {}} for p in pages]}
    idx["pages"][0]["cited_files"] = {"../secret.txt": h}
    idx["pages"][1]["cited_files"] = {str(secret): h}
    why = rf.stale_pages(RepoConfig("r", str(repo)), idx).why
    assert why == {pages[0]: "cited path outside the repo: ../secret.txt",
                   pages[1]: f"cited path outside the repo: {secret}"}


# ── rebuild only for a critical change (wiki/critical.py) ─────────────────────

def _age_pages(out: Path, days: int) -> None:
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    then = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    idx["built_at"] = then
    for e in idx["pages"]:
        e["generated_at"] = then
    p.write_text(json.dumps(idx))


def test_a_change_to_a_file_no_page_cites_marks_no_page_stale(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    (repo / "util.py").write_text("def unrelated():\n    return 1\n")
    (repo / "README.md").write_text("# svc\nNow with a readme.\n")
    _commit(repo, "uncited")
    _age_index(out, 60)
    p = rf.plan(out)
    assert not p.items and p.skipped["svc/internal"] == "mirror moved, but no page has a critical change"
    assert p.kept["svc/internal"] == {page: "no critical change: cited lines as built" for page in rf.pages_mod.PAGES}


def test_formatting_comments_and_moves_in_cited_lines_are_not_critical_but_substance_is(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    app = (repo / "app.py").read_text()
    # a comment inside create_app (so load_settings moves down a line) and reformatted whitespace
    (repo / "app.py").write_text(app.replace("    app = FastAPI()\n", "    # the factory\n    app  =  FastAPI( )\n"))
    _commit(repo, "cosmetic")
    _age_index(out, 60)
    p = rf.plan(out)
    assert not p.items, p.items
    app_reasons = [why for why in p.kept["svc/internal"].values() if "app.py" in why]
    assert app_reasons
    assert all("moved" in why for why in app_reasons)
    assert p.moves["svc/internal"]["overview"]["app.py"] == {(9, 11): (9, 12), (14, 16): (15, 17)}
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    assert "[app.py:L15-L17]" in (out / "wiki" / "svc" / "overview.md").read_text()  # renumbered, not rebuilt
    (repo / "app.py").write_text((repo / "app.py").read_text().replace("return app", "return None"))
    _commit(repo, "substance")
    _age_index(out, 60)
    item, = rf.plan(out).items
    assert item.reasons["overview"] == "cited code changed in substance: 1 of 2 cited ranges (50%, over 0%): app.py L9-L12"


def test_a_page_with_few_of_its_cited_ranges_changed_is_kept_until_enough_have(eco, set_limits) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    set_limits({"wiki.critical_share": 0.5})
    app = (repo / "app.py").read_text()
    (repo / "app.py").write_text(app.replace("return app", "return None"))  # 1 of the 2 ranges the page cites
    _commit(repo, "one range")
    _age_index(out, 60)
    p = rf.plan(out)
    assert not p.items and p.kept["svc/internal"]["overview"].startswith(
        "no critical change (cited code changed in substance: 1 of 2 cited ranges (50%, at most 50% keeps the page)")
    assert "svc/internal" not in p.moves  # never re-baselined while changed code is pending
    (repo / "app.py").write_text((repo / "app.py").read_text().replace('"{}"', '"[]"'))  # the second range
    _commit(repo, "two ranges")
    item, = rf.plan(out).items  # the changes add up against the text the page was built from
    assert item.reasons["overview"].startswith("cited code changed in substance: 2 of 2 cited ranges (100%, over 50%)")


def test_import_order_and_comment_only_changes_are_classified_cosmetic() -> None:
    from wiki import critical

    old = ["import os", "import sys", "x = 1  # one"]
    assert critical.classify_range(old, ["import sys", "import os", "x = 1"], 1, 3, "py").kind == "imports"
    assert critical.classify_range(old, ["import os", "import sys", "x = 1  # uno"], 1, 3, "py").kind == "cosmetic"
    assert critical.classify_range(old, ["import os", "import sys", "x = 2"], 1, 3, "py").critical
    js = ["const a = 1; // one", "/* block", " * doc */", "export const b = a;"]
    v = critical.classify_range(js, ["const a = 1;", "", "export const b = a;"], 1, 4, "ts")
    assert not v.critical and v.new == (1, 3)  # the comments went: the citation shrinks to the code
    assert critical.classify_range(["return 2"], ["return 20"], 1, 1, "py").critical  # not a prefix match


def test_changes_that_alter_what_code_does_are_never_read_as_cosmetic() -> None:
    from wiki import critical

    # a statement dedented out of an if: same characters, different program
    old = ["def f(user):", "    if user.admin:", "        grant()", "        audit()", "    return 1"]
    new = ["def f(user):", "    if user.admin:", "        grant()", "    audit()", "    return 1"]
    assert critical.classify_range(old, new, 1, 5, "py").critical
    # a formatter re-indenting a continuation line inside brackets is still cosmetic
    call = ["x = run(", "    a,", "    b,", ")"]
    assert not critical.classify_range(call, ["x = run(", "        a,", "        b,", ")"], 1, 4, "py").critical
    # a Go dereference is code, not a JSDoc line
    assert critical.classify_range(["*p = 1"], ["*p = 2"], 1, 1, "go").critical
    # "/*" inside a string opens no comment, so the lines after it still count
    js = ['app.get("/static/*", serve);', "const limit = 10;"]
    assert critical.classify_range(js, [js[0], "const limit = 99;"], 1, 2, "ts").critical
    quoted = ['const g = "dir /* files";', "const limit = 10;"]
    assert critical.classify_range(quoted, [quoted[0], "const limit = 99;"], 1, 2, "ts").critical
    # a "/*" after "//" is inside the line comment, not the start of a block
    noted = ["bar(); // TODO /* revisit", "const limit = 10;"]
    assert critical.classify_range(noted, [noted[0], "const limit = 99;"], 1, 2, "ts").critical
    # an edited line whose old text is still elsewhere in the file changed; it didn't move there
    dup = ["def a():", "    return None", "", "def b():", "    return None"]
    assert critical.classify_range(dup, [*dup[:4], "    return user"], 5, 5, "py").critical
    # a line continuing a product starts with "*" but is code, not a JSDoc line
    product = ["const total = price", "    * rate;"]
    assert critical.classify_range(product, [product[0], "    * discount;"], 1, 2, "js").critical
    # a bracket inside a string (or a docstring) opens nothing: the dedent after it still counts
    for head in (['s = "("'], ['"""See (above', '"""']):
        old = [*head, "if a:", "    go()", "    stop()"]
        new = [*old[:-1], "stop()"]
        assert critical.classify_range(old, new, len(old) - 2, len(old), "py").critical, head
    # a cited range of comments only, now past the file's end, is gone
    assert critical.classify_range(["x = 1", "# a", "# b"], ["x = 1"], 2, 3, "py").kind == "gone"


def test_a_backtick_template_literal_is_a_string_not_code() -> None:
    # pack-ai-code-auditor-9f4756a6df: "//" or "/*" inside a JS template literal is text, not a comment
    from wiki import critical

    # "//" in a template literal doesn't end the line: the code after it is still substance
    tpl = ["const url = `${base}//api`; const limit = 10;"]
    assert critical.classify_range(tpl, ["const url = `${base}//api`; const limit = 99;"], 1, 1, "ts").critical
    # "/*" in a template literal opens no block, so the lines after it still count
    glob = ["const files = `glob /*`;", "const limit = 10;"]
    assert critical.classify_range(glob, [glob[0], "const limit = 99;"], 1, 2, "ts").critical


def test_a_citation_keeps_the_comment_lines_it_opens_or_closes_with() -> None:
    from wiki import critical

    old = ["x = 0", "# explain", "def f():", "    return 1", "y = 2"]
    # a whitespace edit in place: cosmetic, the citation unchanged
    assert critical.classify_range(old, ["x = 0", "# explain", "def f( ):", "    return 1", "y = 2"],
                                   2, 4, "py") == critical.RangeVerdict((2, 4), "cosmetic", (2, 4))
    # moved down a line: the citation moves whole, its comment line included
    assert critical.classify_range(old, ["import os", *old], 2, 4, "py").new == (3, 5)
    # the comment went with the move: only the code is cited
    assert critical.classify_range(old, ["import os", "x = 0", "def f():", "    return 1"], 2, 4, "py").new == (3, 4)


def test_a_dockerfile_variants_comment_only_edit_is_cosmetic() -> None:
    # pack-ai-code-auditor-1700a8f51c: "Dockerfile.dev" and "app.Dockerfile" are dockerfiles, not .dev or .app
    # files, so their "#" lines are comments; a dotfile (.bashrc) has no extension: its leading dot is not one
    from wiki import critical

    # a whole-line comment is cosmetic: "#" starts a Dockerfile comment only at the start of a line
    old, noted = "FROM scratch\nCOPY app /app\n# note\n", "FROM scratch\nCOPY app /app\n# newer\n"
    for path in ("images/Dockerfile.dev", "scripts/app.Dockerfile", "Dockerfile"):
        assert critical.classify_file(path, old, noted, [[3, 3]]) == [
            critical.RangeVerdict((3, 3), "cosmetic", (3, 3))], path
    # "# newer" after an instruction is not a comment in a Dockerfile: COPY's arguments change, so it's a change
    assert critical.classify_file("Dockerfile", "FROM scratch\nCOPY app /app\n",
                                  "FROM scratch\nCOPY app /app  # newer\n", [[2, 2]]) == [
        critical.RangeVerdict((2, 2), "changed")]
    # a dotfile has no language: its "#" line is code on both sides, so a whitespace-only edit is cosmetic
    assert critical.classify_file("home/.bashrc", "alias ll='ls -l'\n# a comment\n",
                                  "alias ll='ls -l'\n# a comment  \n", [[2, 2]]) == [
        critical.RangeVerdict((2, 2), "cosmetic", (2, 2))]


def test_a_dockerfile_inline_hash_is_an_argument_not_a_comment() -> None:
    # Docker reads "#" as a comment only at the start of a line: "COPY app /app  # newer" copies into "/app"
    # with "#" and "newer" as extra arguments, so the edit is code, not cosmetic
    from wiki import critical

    old, noted = "FROM scratch\nCOPY app /app\n", "FROM scratch\nCOPY app /app  # newer\n"
    for path in ("images/Dockerfile.dev", "scripts/app.Dockerfile", "Dockerfile"):
        (verdict,) = critical.classify_file(path, old, noted, [[2, 2]])
        assert verdict.kind != "cosmetic", path


def test_a_new_env_var_rebuilds_only_the_page_that_documents_it(eco) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    (repo / "util.py").write_text("import os\n\nTOKEN = os.environ.get('NEW_TOKEN')\n")
    _commit(repo, "env")
    _age_index(out, 60)
    item, = rf.plan(out).items
    assert item.pages == ["interfaces"] and item.reasons["interfaces"].startswith('env changed: +os.environ.get("NEW_TOKEN"')
    assert set(item.kept) == {"overview", "architecture", "integration"}


def test_a_page_past_the_max_age_is_rebuilt_whatever_changed(eco, set_limits) -> None:
    out, repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    (repo / "util.py").write_text("x = 1\n")
    _commit(repo, "uncited")
    _age_pages(out, 31)
    assert not rf.plan(out).items  # no backstop by default
    set_limits({"wiki.max_page_age_days": 30})
    item, = rf.plan(out).items
    assert item.pages == sorted(rf.pages_mod.PAGES)
    assert set(item.reasons.values()) == {"older than 30d (max-age backstop; built 31d ago)"}
    # a mirror that hasn't moved since the last build doesn't hold the backstop back either
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    _age_pages(out, 31)
    assert rf.plan(out).items[0].pages == sorted(rf.pages_mod.PAGES)


# ── the pause (wiki.refresh_paused) ───────────────────────────────────────────

def test_a_paused_refresh_spends_nothing_unless_a_person_overrides_it(eco, set_limits, client: TestClient,
                                                                      monkeypatch) -> None:
    from auditor.spend_ledger import get_ledger

    out, _repo = eco
    set_limits({"wiki.refresh_paused": True})
    fake = FakeClient(reply=reply)
    left = get_ledger().remaining("wiki")
    rec = rf.refresh(out, runner=Runner(out, client=fake, poll_s=0))
    assert rec["paused"].startswith("paused on purpose") and rec["cost_usd"] == 0 and not rec["plan"]
    assert not fake.batches_created and get_ledger().remaining("wiki") == left
    assert not (out / "wiki").exists()  # no lock, no record, no page: the timer's run touched nothing
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    r = client.post("/audit/wiki/svc/regenerate")
    assert r.status_code == 409 and "paused" in r.json()["detail"]
    assert client.get("/audit/wiki/refresh").json()["paused"].startswith("paused on purpose")
    dry = rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), dry_run=True)  # pricing spends nothing
    assert "paused" not in dry and dry["estimate_usd"] > 0 and not fake.batches_created
    ran = rf.refresh(out, runner=Runner(out, client=fake, poll_s=0), publish=False, ignore_pause=True)
    assert ran["builds"]["internal"]["repos"]["svc"]["pages_written"] and fake.batches_created


def test_plan_never_reads_a_wiki_index_outside_the_wiki_dir(eco, monkeypatch) -> None:
    # pack-ai-code-auditor-6d3d3defce
    out, repo = eco
    (out / "wiki").mkdir(parents=True, exist_ok=True)
    leaked = out / "leaked"
    leaked.mkdir()
    (leaked / "INDEX.json").write_text(json.dumps({
        "built_at": datetime.now(timezone.utc).isoformat(),
        "pages": [{"slug": s, "file": f"{s}.md"} for s in ("overview", "architecture", "interfaces", "integration")],
    }))

    class _Cfg:
        repos = [RepoConfig("../leaked", str(repo))]
        output_dir = str(out)

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    p = rf.plan(out)
    assert "../leaked/internal" not in p.skipped
    assert any(i.repo == "../leaked" for i in p.items)
