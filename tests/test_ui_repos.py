from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import ui_repos
from auditor.agent_pack import AgentCodingPack, rebuild_index, update_pack_status, write_pack
from auditor.config import RepoConfig
from auditor.contracts import RuleViolation
from auditor.db import AuditRun, FindingRecord, RepoRun

NOW = datetime.now(timezone.utc)


def _pack(pack_id, *, repo="argus-cortex", severity="MEDIUM", score=0.5, kind="nightly", status="open", title=None):
    return AgentCodingPack(
        work_item_id=pack_id, kind=kind,
        priority={"severity": severity, "score": score},
        repo={"name": repo, "path": "", "base_branch": "dev"},
        location={"file_path": f"/srv/mirrors/{repo}/src/{pack_id}.py", "line": 1, "symbol": "", "code_snippet": "", "evidence": ""},
        narrative={"title": title or f"title {pack_id}", "description": "d", "recommendation": "r", "acceptance_criteria": ["a"]},
        impact={"impacted_repos": [] if kind == "world_model" else [repo]},
        verification={"suggested_test_commands": []},
        status=status,
    )


@pytest.fixture
def packs(tmp_path: Path) -> Path:
    for p in (
        _pack("pack-low", severity="LOW", score=0.3),
        _pack("pack-high-a", severity="HIGH", score=0.8),
        _pack("pack-high-b", severity="HIGH", score=0.9),
        _pack("pack-crit", severity="CRITICAL", score=0.1, repo="argus-studio"),
        _pack("pack-claimed", severity="MEDIUM", status="claimed"),
        _pack("pack-world-argus-cortex", kind="world_model", severity="INFO", score=1.0),
    ):
        write_pack(p, tmp_path)
    rebuild_index(tmp_path)
    return tmp_path


# ── packs board ──────────────────────────────────────────────────────────────

def test_board_groups_by_status_most_severe_then_score(packs: Path) -> None:
    b = ui_repos.packs_board(packs)
    cols = {c["status"]: c for c in b["columns"]}
    assert [c["status"] for c in b["columns"]] == ["open", "claimed", "in_progress", "unverified", "resolved", "wontfix",
                                                   "obsolete"]
    assert [p["id"] for p in cols["open"]["packs"]] == [
        "pack-crit", "pack-high-b", "pack-high-a", "pack-low", "pack-world-argus-cortex"]
    assert cols["claimed"]["total"] == 1 and cols["resolved"]["total"] == 0
    assert cols["open"]["packs"][0]["path"] == "src/pack-crit.py"  # repo-relative
    assert b["facets"]["repos"] == ["argus-cortex", "argus-studio"]
    assert b["facets"]["layers"] == ["specialist", "world_model"]


def test_board_filters_and_column_cap(packs: Path) -> None:
    def ids(**kw):
        return [p["id"] for c in ui_repos.packs_board(packs, **kw)["columns"] for p in c["packs"]]

    assert ids(severity="critical,high") == ["pack-crit", "pack-high-b", "pack-high-a"]
    assert ids(repo="argus-studio") == ["pack-crit"]
    assert ids(layer="world_model") == ["pack-world-argus-cortex"]
    assert ids(q="HIGH-A") == ["pack-high-a"]
    capped = ui_repos.packs_board(packs, per_column=2)
    assert capped["columns"][0]["total"] == 5 and len(capped["columns"][0]["packs"]) == 2
    assert capped["total"] == 6


def test_board_negative_per_column_is_empty_not_a_tail_drop(packs: Path) -> None:
    """A negative cap must not use Python's ``[:-n]`` and drop the last n cards."""
    board = ui_repos.packs_board(packs, per_column=-1)
    cols = {c["status"]: c for c in board["columns"]}
    assert cols["open"]["total"] == 5 and cols["open"]["packs"] == []
    assert cols["claimed"]["total"] == 1 and cols["claimed"]["packs"] == []
    assert board["total"] == 6
    assert board["filters"]["per_column"] == 0


def test_board_without_index_is_empty(tmp_path: Path) -> None:
    b = ui_repos.packs_board(tmp_path)
    assert b["total"] == 0 and all(c["total"] == 0 for c in b["columns"])


def test_index_entries_carry_status_time_and_draft_pr(tmp_path: Path) -> None:
    p = _pack("pack-pr")
    p.repair["draft_pr_url"] = "https://github.com/o/r/pull/9"
    write_pack(p, tmp_path)
    update_pack_status(tmp_path, "pack-pr", "in_progress", "agent B")
    entry = json.loads((tmp_path / "agent_packs" / "INDEX.json").read_text())["packs"][0]
    assert entry["draft_pr_url"] == "https://github.com/o/r/pull/9"
    assert entry["status"] == "in_progress" and entry["status_updated_at"]


# ── pack page ────────────────────────────────────────────────────────────────


# ── violations ───────────────────────────────────────────────────────────────

def test_reporter_writes_violations_sidecar(tmp_path: Path) -> None:
    from auditor.reporter import write_architecture_violations

    write_architecture_violations([
        RuleViolation("ui_in_worker", "agent-composer: app.py:4", ["agent-composer"], "e", "MEDIUM"),
        RuleViolation("call_graph_violation", "argus-cortex → svc", ["argus-cortex", "svc"], "e"),
    ], output_dir=str(tmp_path))
    side = json.loads((tmp_path / "architecture_violations.json").read_text())
    assert side["total"] == 2
    assert [v["repo"] for v in side["violations"]] == ["agent-composer", "argus-cortex"]
    assert ui_repos._violations_by_repo(tmp_path, []) == {"agent-composer": 1, "argus-cortex": 1}


def test_violations_fall_back_to_markdown_headings(tmp_path: Path) -> None:
    (tmp_path / "architecture_violations.md").write_text(
        "# Architecture Violations\n\n## UI in Worker Violations\n\n"
        "### argus-cortex: a.py:1\n- x\n\n### argus-cortex-extra: b.py:2\n\n"
        "### argus contains 'auth' logic (cluster: c1)\n\n### argus-studio → gateway\n")
    counts = ui_repos._violations_by_repo(tmp_path, ["argus", "argus-cortex", "argus-cortex-extra", "argus-studio"])
    assert counts == {"argus-cortex": 1, "argus-cortex-extra": 1, "argus": 1, "argus-studio": 1}
    assert ui_repos._violations_by_repo(tmp_path / "missing", ["x"]) is None


# ── repo cards ───────────────────────────────────────────────────────────────

def _git_repo(path: Path) -> str:
    path.mkdir()
    env = {"GIT_AUTHOR_DATE": "2026-11-10T12:00:00+00:00", "GIT_COMMITTER_DATE": "2026-11-10T12:00:00+00:00",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=env)
    (path / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "c"], check=True, env=env)
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


def test_repos_data_builds_one_card_per_enabled_repo(packs: Path, memdb, monkeypatch) -> None:
    sha = _git_repo(packs / "argus-cortex")

    class _Cfg:
        repos = [RepoConfig("argus-cortex", str(packs / "argus-cortex")),
                 RepoConfig("argus-studio", str(packs / "nowhere")),
                 RepoConfig("disabled", "/x", enabled=False)]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.delenv("AI_AUDIT_MERGE_POLL_STATE", raising=False)
    (packs / "merge_poll_state.json").write_text(json.dumps({
        "branch": "dev", "updated_at": "2026-11-14T04:00:00+00:00",
        "repos": {"argus-cortex": {"branch": "dev", "sha": sha, "slug": "o/argus-cortex", "checked_at": "2026-11-14T04:00:00+00:00"},
                  "argus-studio": {"branch": "dev", "sha": "deadbeef", "slug": "o/argus-studio", "checked_at": "2026-11-14T04:00:00+00:00"}}}))
    (packs / "architecture_violations.json").write_text(json.dumps({"violations": [{"repo": "argus-studio"}] * 2}))
    with memdb() as s:
        # distinct wording, so the reworded-finding pass can't pair them
        names = {"a": "token leaks into logs", "b": "retry loop never backs off",
                 "c": "path traversal in export", "d": "cache key ignores locale"}
        for run_id, hours, titles in (("r-old", 30, ["a", "b"]), ("r-new", 2, ["a", "c", "d"])):
            s.add(AuditRun(run_id=run_id, pipeline="repo-audit", status="success",
                           started_at=NOW - timedelta(hours=hours), metadata_json={"scanned_repos": ["argus-cortex"]}))
            s.add(RepoRun(run_id=run_id, repo_name="argus-cortex", status="completed", attempts=1,
                          error_message="", updated_at=NOW - timedelta(hours=hours)))
            for t in titles:
                s.add(FindingRecord(run_id=run_id, repo="argus-cortex", file_path="f.py", line=1, finding_type="bug",
                                    severity="HIGH" if t == "c" else "LOW", title=names[t],
                                    source="llm", created_at=NOW))

    d = ui_repos.repos_data(packs)
    assert d["errors"] == []
    assert [c["name"] for c in d["repos"]] == ["argus-cortex", "argus-studio"]
    cortex, studio = d["repos"]
    assert cortex["github_url"] == "https://github.com/o/argus-cortex"
    assert cortex["tip"]["sha"] == sha and cortex["tip"]["committed_at"].startswith("2026-11-10T12:00:00")
    assert studio["tip"]["committed_at"] is None  # mirror missing: fall back to "seen"
    assert cortex["tip"]["mirror_sha"] == sha and cortex["tip"]["mirror_behind"] is False
    assert studio["tip"]["mirror_sha"] is None and studio["tip"]["mirror_behind"] is False
    assert cortex["last_audit"]["run_id"] == "r-new" and cortex["last_audit"]["pipeline"] == "repo-audit"
    run = cortex["findings"].pop("run")
    assert run["run_id"] == "r-new" and run["pipeline"] == "repo-audit" and run["started_at"]
    assert cortex["findings"] == {"by_severity": {"LOW": 2, "HIGH": 1}, "total": 3, "new": 2, "latest": True,
                                  "has_baseline": True}
    assert studio["findings"] is None  # no run has scanned it: unknown, not zero
    # world-model packs aren't work; claimed counts separately
    assert cortex["packs"] == {"open": 3, "claimed": 1, "in_progress": 0, "unverified": 0, "resolved": 0, "wontfix": 0,
                              "obsolete": 0, "open_high": 2}
    assert studio["packs"]["open_high"] == 1
    assert cortex["violations"] == 0 and studio["violations"] == 2
    assert d["findings_run"]["run_id"] == "r-new" and d["findings_has_baseline"] is True


def test_a_repo_the_newest_run_left_out_keeps_its_last_numbers_and_their_run(client: TestClient, packs: Path, memdb,
                                                                             monkeypatch) -> None:
    names = ["forge", "harbour", "lantern", "quill"]

    class _Cfg:
        repos = [RepoConfig(n, "/nowhere") for n in names]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    runs = [("r-1", "repo-audit", "success", 72, ["forge", "harbour", "lantern"], [("harbour", "old"), ("lantern", "gone")]),
            ("r-2", "repo-audit", "partial_success", 48, ["forge", "harbour", "lantern"], [("harbour", "old"), ("harbour", "added")]),
            # neither says anything about harbour's findings: one failed, the other's pipeline stores none
            ("r-bad", "repo-audit", "failed", 24, ["harbour"], []),
            ("r-eco", "ecosystem-audit", "success", 12, names, []),
            ("r-3", "repo-audit", "success", 2, ["forge"], [("forge", "fresh")])]
    with memdb() as s:
        for run_id, pipeline, status, hours, scanned, found in runs:
            s.add(AuditRun(run_id=run_id, pipeline=pipeline, status=status, started_at=NOW - timedelta(hours=hours),
                           metadata_json={"scanned_repos": scanned}))
            for repo, title in found:
                s.add(FindingRecord(run_id=run_id, repo=repo, file_path=f"{title}.py", line=1, finding_type="bug",
                                    severity="HIGH", title=title, source="llm", created_at=NOW))

    cards = {c["name"]: c["findings"] for c in ui_repos.repos_data(packs)["repos"]}
    got = {n: f and (f["total"], f["new"], f["run"]["run_id"], f["latest"]) for n, f in cards.items()}
    assert got == {"forge": (1, 1, "r-3", True), "harbour": (2, 1, "r-2", False),
                   "lantern": (0, 0, "r-2", False),  # scanned and clean, as of that run
                   "quill": None}
    d = client.get("/audit/repos/harbour/page.json").json()
    assert d["repo"]["findings"] == cards["harbour"]
    assert sorted(f["title"] for f in d["top_findings"]) == ["added", "old"]


def test_repos_data_degrades_per_source(tmp_path: Path, monkeypatch) -> None:
    class _Cfg:
        repos = [RepoConfig("argus-cortex", "/nowhere")]

    def broken():
        raise RuntimeError("db down")

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    monkeypatch.setattr("auditor.ui._db_session", broken)
    d = ui_repos.repos_data(tmp_path)
    card = d["repos"][0]
    assert card["tip"] is None and card["last_audit"] is None and card["findings"] is None
    assert card["violations"] is None
    assert [e.split(":")[0] for e in d["errors"]] == ["audits", "findings"]


def test_a_repos_page_holds_its_own_work_worst_first(client: TestClient, packs: Path, memdb, monkeypatch) -> None:
    class _Cfg:
        repos = [RepoConfig("argus-cortex", "/nowhere"), RepoConfig("argus-studio", "/nowhere"),
                 RepoConfig("off", "/x", enabled=False)]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    with memdb() as s:
        s.add(AuditRun(run_id="r-1", pipeline="repo-audit", status="success", started_at=NOW,
                       metadata_json={"scanned_repos": ["argus-cortex", "argus-studio"]}))
        s.add(RepoRun(run_id="r-1", repo_name="argus-cortex", status="completed", attempts=1, error_message="",
                      updated_at=NOW))
        for repo, sev, title in (("argus-cortex", "LOW", "small"), ("argus-cortex", "HIGH", "big"),
                                 ("argus-studio", "CRITICAL", "elsewhere")):
            s.add(FindingRecord(run_id="r-1", repo=repo, file_path="f.py", line=1, finding_type="bug", severity=sev,
                                title=title, source="llm", created_at=NOW))
    r = client.get("/audit/repos/argus-cortex/page.json")
    assert r.status_code == 200
    d = r.json()
    assert d["repo"]["name"] == "argus-cortex" and d["repo"]["findings"]["total"] == 2
    assert [f["title"] for f in d["top_findings"]] == ["big", "small"]
    assert [a["run_id"] for a in d["audits"]] == ["r-1"]
    ranks = [ui_repos.SEVERITIES.index(p["severity"]) for p in d["top_packs"]]
    assert d["top_packs"] and ranks == sorted(ranks)
    assert all(p["status"] in ("open", "claimed", "in_progress", "unverified") for p in d["top_packs"])
    assert len(d["top_packs"]) == sum(d["repo"]["packs"][s] for s in ("open", "claimed", "in_progress", "unverified"))
    for name in ("off", "nope"):
        assert client.get(f"/audit/repos/{name}/page.json").status_code == 404


# ── routes ───────────────────────────────────────────────────────────────────

def test_json_routes(client: TestClient, packs: Path) -> None:
    b = client.get("/audit/packs/board.json?severity=HIGH")  # not swallowed by /audit/packs/{pack_id}
    assert b.status_code == 200 and b.json()["total"] == 2


def test_status_change_accepts_the_headers_the_ui_sends(client: TestClient, packs: Path, monkeypatch) -> None:
    """ui.js sends the secret as both X-API-Token and X-Auth-Code; the API takes either."""
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret")
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    url = "/audit/packs/pack-low/status"
    assert client.post(url, json={"status": "claimed"}).status_code == 401
    assert client.post(url, json={"status": "claimed"}, headers={"X-API-Token": "nope", "X-Auth-Code": "nope"}).status_code == 401
    r = client.post(url, json={"status": "wontfix", "note": "board"}, headers={"X-API-Token": "s3cret", "X-Auth-Code": "s3cret"})
    assert r.status_code == 200 and r.json()["status"] == "wontfix"


def test_github_work_counts_open_and_blocked_prs_and_issues(tmp_path: Path) -> None:
    import json

    from auditor.ui_repos import _github_work

    assert _github_work(tmp_path) is None  # PR intel hasn't run: unknown, not zero
    (tmp_path / "pr_intel.json").write_text(json.dumps({
        "generated_at": "2026-11-17T09:00:00Z",
        "prs": [
            {"repo": "a", "ref": "a#1", "state": "blocked", "closes": []},
            {"repo": "a", "ref": "a#2", "state": "ready", "closes": [{"slug": "o/a", "number": 10}]},
        ],
        "issues": [
            {"repo": "a", "ref": "a#10", "waits_on": ["a#2"]},   # waits on the PR that fixes it: progress
            {"repo": "a", "ref": "a#11", "waits_on": ["a#10"]},  # waits on another issue: blocked
            {"repo": "b", "ref": "b#1", "waits_on": []},
        ],
        "errors": [{"repo": "c", "error": "timeout"}],
        "issues_unread": ["d"],
    }))
    w = _github_work(tmp_path)
    assert w["by_repo"]["a"] == {"prs": {"open": 2, "blocked": 1}, "issues": {"open": 2, "blocked": 1}}
    assert w["by_repo"]["b"]["issues"] == {"open": 1, "blocked": 0}
    assert w["failed"] == {"c"}
    assert w["by_repo"]["d"] == {"prs": {"open": 0, "blocked": 0}, "issues": None}  # unknown, not zero


def test_commit_time_never_passes_an_option_to_git(tmp_path) -> None:
    import subprocess

    from auditor.ui_repos import _commit_time

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    target = tmp_path / "clobbered"
    assert _commit_time(tmp_path, f"--output={target}") is None
    assert not target.exists()
    head = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert _commit_time(tmp_path, head)


def test_github_slugs_need_a_github_host_and_skip_bad_entries(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-bbcc0d8b06 (github.com only as the host) and pack-ai-code-auditor-890023e220 (a
    non-mapping entry or file is skipped, not an AttributeError)."""
    from auditor import profile, ui_repos

    cfg = tmp_path / "repo_mirrors.yaml"
    monkeypatch.setattr(profile, "config_path", lambda name, default=None: cfg)
    cfg.write_text("mirrors:\n"
                   "  - {name: a, url: 'https://github.com/o/a.git'}\n"
                   "  - {name: b, url: 'git@github.com:o/b.git'}\n"
                   "  - {name: c, url: 'https://gitlab.example/github.com/o/c'}\n"
                   "  - {name: d, url: 'https://notgithub.com/o/d'}\n"
                   "  - just-a-string\n")
    assert ui_repos._github_slugs() == {"a": "o/a", "b": "o/b"}
    cfg.write_text("- a list, not a mapping\n")
    assert ui_repos._github_slugs() == {}


def test_repo_page_tolerates_pr_records_with_missing_optional_fields(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-1ccf293750: missing keys in pr_intel.json must not raise KeyError."""
    from auditor import config, ui_repos

    (tmp_path / "pr_intel.json").write_text(json.dumps({
        "generated_at": "2026-12-21T00:00:00Z",
        "prs": [{"repo": "argus-cortex", "ref": "argus-cortex#1", "number": 1, "title": "Fix",
                 "url": "https://github.com/o/argus-cortex/pull/1", "state": "open"}],
    }))

    class _Cfg:
        repos = [config.RepoConfig(name="argus-cortex", path="")]

    monkeypatch.setattr(config, "load_ecosystem_config", lambda: _Cfg())
    page = ui_repos.repo_page(tmp_path, "argus-cortex")
    assert page is not None
    assert page["prs"] == [{
        "ref": "argus-cortex#1", "number": 1, "title": "Fix",
        "url": "https://github.com/o/argus-cortex/pull/1", "state": "open",
        "next_action": None, "idle_days": None,
    }]


def test_repos_data_refuses_symlinked_wiki_dir_outside_output_dir(tmp_path: Path, memdb, monkeypatch) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "INDEX.json").write_text("{}", encoding="utf-8")
    out_dir = tmp_path / "reports"
    (out_dir / "wiki").mkdir(parents=True)
    (out_dir / "wiki" / "argus-cortex").symlink_to(outside)

    class _Cfg:
        repos = [RepoConfig("argus-cortex", "", enabled=True)]

    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: _Cfg())
    data = ui_repos.repos_data(out_dir)
    cards = {c["name"]: c for c in data["repos"]}
    assert cards["argus-cortex"]["wiki"] is False


def test_repos_data_does_not_probe_wiki_outside_wiki_dir(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-b24a9bd659: repo.name must be validated before checking wiki/<repo>/INDEX.json."""
    from auditor import config, ui_repos

    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "INDEX.json").write_text("{}")
    (tmp_path / "wiki").mkdir()

    class _Cfg:
        repos = [config.RepoConfig(name="../outside", path="")]

    monkeypatch.setattr(config, "load_ecosystem_config", lambda: _Cfg())
    data = ui_repos.repos_data(tmp_path)
    assert data["repos"][0]["wiki"] is False
