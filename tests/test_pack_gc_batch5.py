"""Pack GC: git failures read as unknown, literal paths, and the architecture hold's denominator."""
from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from auditor import pack_gc
from auditor.pack_gc import Mirror
from auditor.trust_metrics import PackView


def _git(cwd: Path, *args: str, date: str = "") -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    if date:
        env |= {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def _commit(repo: Path, name: str, date: str) -> None:
    (repo / name).write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", name, date=date)


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired(["git"], 60), FileNotFoundError("git")],
                         ids=["timeout", "no_git"])
def test_a_git_that_hangs_or_is_missing_reads_as_unknown(tmp_path: Path, monkeypatch, exc) -> None:
    repo = tmp_path / "m"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "a.py", "2026-11-01T00:00:00+00:00")
    m = Mirror(repo)
    assert m.ok

    def run(*a, **kw):
        raise exc

    monkeypatch.setattr(subprocess, "run", run)
    assert m.lines("a.py") is None
    assert m.last_change("a.py") is None
    assert m.files() is None  # unknown: never "every file is gone"


def test_a_listing_that_fails_never_closes_a_pack_as_file_gone(tmp_path: Path) -> None:
    repo = tmp_path / "m"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "a.py", "2026-11-01T00:00:00+00:00")
    m = Mirror(repo)
    m.ref = "refs/heads/no-such-branch"  # ls-tree fails; the mirror still looks usable
    assert m.files() is None
    p = PackView(id="p1", kind="nightly", repo="r", path="a.py", line=1, title="t", status="open",
                 detected_at=None, run_id="")
    assert pack_gc._file_gone(p, m.files()) is False


def test_last_change_reads_a_glob_looking_path_literally(tmp_path: Path) -> None:
    repo = tmp_path / "m"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "a[b].py", "2026-10-01T00:00:00+00:00")
    _commit(repo, "ab.py", "2026-11-01T00:00:00+00:00")  # matched by the glob a[b].py
    m = Mirror(repo)
    assert m.last_change("a[b].py") == datetime(2026, 10, 1, tzinfo=UTC)


def _arch(i: int, repo: str) -> dict:
    return {"id": f"pack-arch-{repo}-{i}", "kind": "architecture", "status": "open", "repo": repo,
            "title": f"rule in {repo} m{i}.py", "file_path": f"m{i}.py"}


def test_the_hold_counts_only_packs_that_could_close_as_not_reported() -> None:
    entries = [_arch(i, "unread") for i in range(20)] + [_arch(i, "read") for i in range(12)]
    p = pack_gc.plan_architecture(entries, [], {"unread", "read"}, unread_repos={"unread"})
    assert len(p["unknown"]) == 20
    assert "rerun with force" in p["held"] and "of 12 " in p["held"]
    assert p["closures"] == []
    forced = pack_gc.plan_architecture(entries, [], {"unread", "read"}, unread_repos={"unread"}, force=True)
    assert len(forced["closures"]) == 12


@pytest.mark.parametrize("where", ["no_git_dir", "no_ref"])
def test_an_unreadable_mirror_lists_as_unknown_not_empty(tmp_path: Path, where: str) -> None:
    repo = tmp_path / "m"
    repo.mkdir()
    if where == "no_ref":
        _git(repo, "init", "-q")  # a .git with no commit: neither origin/dev nor HEAD resolves
    m = Mirror(repo)
    assert not m.ok
    assert m.files() is None  # unknown: never the empty listing of a repo with no files


@pytest.mark.parametrize(("note", "reopens"), [
    ("Already handled: `check_value` in controls.py refuses it", True),
    ("Already handled: app/controls.py:1-2 refuses it", True),
    ("Not caller-supplied: controls.py builds it", False),  # a bare file citation counts for nothing
    ("Already handled: `other_name` in controls.py refuses it", False),  # a name the file never had
], ids=["name", "lines", "bare", "absent_name"])
def test_deleting_the_file_a_wontfix_rests_on_reopens_it(tmp_path: Path, note: str, reopens: bool) -> None:
    """pack-ai-code-auditor-c4f517c554: a deleted file was dropped before its text was read, and its names were
    looked for only in the text it no longer has."""
    repo = tmp_path / "m"
    (repo / "app").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "app" / "controls.py").write_text("def check_value(v):\n    return v > 0\n", encoding="utf-8")
    _commit(repo, "calc.py", "2026-11-01T00:00:00+00:00")
    p = PackView(id="w", kind="nightly", repo="x", path="calc.py", line=1, title="t", status="wontfix",
                 detected_at=datetime(2026, 11, 1, tzinfo=UTC), run_id="",
                 history=[{"status": "wontfix", "note": note, "at": "2026-11-02T00:00:00+00:00"}])
    now = datetime(2026, 11, 5, tzinfo=UTC)
    assert pack_gc.plan([p], [], {"x": Mirror(repo)}, now=now)["closures"] == []  # the file is still there
    _git(repo, "rm", "-q", "app/controls.py")
    _git(repo, "commit", "-q", "-m", "drop controls", date="2026-11-03T00:00:00+00:00")
    closures = pack_gc.plan([p], [], {"x": Mirror(repo)}, now=now)["closures"]
    assert [(c.rule, c.to_status) for c in closures] == ([("wontfix_reason_changed", "open")] if reopens else [])
    assert all("app/controls.py (deleted)" in c.reason for c in closures)


def test_a_cited_file_whose_text_now_cannot_be_read_is_checked_by_its_text_at_the_decision(
        tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "m"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "calc.py", "2026-11-01T00:00:00+00:00")
    (repo / "controls.py").write_text("def check_value(v):\n    return v > 0\n", encoding="utf-8")
    _commit(repo, "a.py", "2026-11-01T01:00:00+00:00")
    (repo / "controls.py").write_text("def check_value(v):\n    return True\n", encoding="utf-8")
    _commit(repo, "b.py", "2026-11-03T00:00:00+00:00")
    p = PackView(id="w", kind="nightly", repo="x", path="calc.py", line=1, title="t", status="wontfix",
                 detected_at=datetime(2026, 11, 1, tzinfo=UTC), run_id="",
                 history=[{"status": "wontfix", "note": "Already handled: `check_value` in controls.py",
                           "at": "2026-11-02T00:00:00+00:00"}])
    m = Mirror(repo)
    real = m.lines
    monkeypatch.setattr(m, "lines", lambda path: None if path == "controls.py" else real(path))
    [c] = pack_gc.plan([p], [], {"x": m}, now=datetime(2026, 11, 5, tzinfo=UTC))["closures"]
    assert c.rule == "wontfix_reason_changed" and "controls.py (its text now is unreadable)" in c.reason
