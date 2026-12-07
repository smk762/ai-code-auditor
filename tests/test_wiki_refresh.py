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

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin"}
OTHER = "def helper():\n    return 2\n"


def _commit(repo: Path, msg: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=ENV)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", msg], check=True, env=ENV)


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
    assert [(i.pages, i.reasons) for i in p.items] == [(["interfaces"], {"interfaces": "cited lines changed: other.py"})]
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
    assert rf.plan(out).skipped["svc/internal"] == "mirror moved, but no cited file changed"
    assert rf.plan(out, force=True).items[0].pages == sorted(["overview", "architecture", "interfaces", "integration"])


def test_failed_pages_are_retried(eco) -> None:
    out, _repo = eco
    rf.refresh(out, runner=Runner(out, client=FakeClient(reply=reply), poll_s=0), publish=False)
    p = out / "wiki" / "svc" / "INDEX.json"
    idx = json.loads(p.read_text())
    idx["pages"][1]["stale"] = True
    p.write_text(json.dumps(idx))
    plan = rf.plan(out)
    assert plan.items[0].pages == [idx["pages"][1]["slug"]] and "last build failed" in plan.items[0].reasons.values()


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
    monkeypatch.setattr("auditor.audit_api._output_dir", lambda: str(out))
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
    assert rf.plan(out).skipped["svc/internal"] == "mirror moved, but no cited file changed"
    # inserting lines above them shifts the cited range: stale, or the line numbers would be wrong
    (repo / "other.py").write_text("# header\n" + (repo / "other.py").read_text())
    _commit(repo, "shift")
    assert rf.plan(out).items[0].reasons == {"interfaces": "cited lines changed: other.py"}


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
    assert rf.plan(out).skipped["svc/internal"] == "mirror moved, but no cited file changed"
    (repo / "other.py").write_text(OTHER.replace("return 2", "return 20"))
    _commit(repo, "edit")
    assert rf.plan(out).items[0].reasons == {"interfaces": "cited lines changed: other.py"}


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

    # built today, so the weekly gate would hold back the stale page on its own
    item, = rf.plan(out).items
    assert item.pages == ["interfaces", "overview"]
    assert item.reasons == {"overview": "last build failed", "interfaces": "cited lines changed: other.py"}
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
    stale, why = rf.stale_pages(RepoConfig("r", str(repo)), idx)
    assert why == {pages[0]: "cited path outside the repo: ../secret.txt",
                   pages[1]: f"cited path outside the repo: {secret}"}
