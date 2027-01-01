"""Regression tests for auditor/trust_metrics.py audit packs (robust loading, ordering, git parsing)."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import trust_metrics as tm
from auditor.db import AuditRun, FindingRecord

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _scan(run: str, hours: float, findings=(), repo: str = "x") -> tm.Scan:
    return tm.Scan(run_id=run, repo=repo, at=T0 + timedelta(hours=hours),
                   findings=[{"path": p, "title": t, "line": ln, "type": "bug"} for p, t, ln in findings])


def _git(cwd: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "HOME": str(cwd), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=True).stdout.decode().strip()


# ── load_history ─────────────────────────────────────────────────────────────

def _history(tmp_path: Path, body: bytes) -> Path:
    (tmp_path / tm.HISTORY_NAME).write_bytes(body)
    return tmp_path


def test_history_skips_non_object_lines(tmp_path: Path) -> None:
    out = _history(tmp_path, b'{"a": 1}\n123\n"x"\nnull\n[1]\n{"b": 2}\n')
    assert tm.load_history(out) == [{"a": 1}, {"b": 2}]


@pytest.mark.parametrize("limit", [0, -1, -5])
def test_history_non_positive_limit_is_empty(tmp_path: Path, limit: int) -> None:
    out = _history(tmp_path, b'{"a": 1}\n{"b": 2}\n{"c": 3}\n')
    assert tm.load_history(out, limit=limit) == []
    assert tm.load_history(out, limit=2) == [{"b": 2}, {"c": 3}]


def test_history_with_undecodable_bytes_keeps_the_good_lines(tmp_path: Path) -> None:
    out = _history(tmp_path, b'{"a": 1}\n{"b": "\xff\xfe"\n{"c": 3}\n\xff\n')
    got = tm.load_history(out)
    assert {"a": 1} in got and {"c": 3} in got


# ── load_packs ───────────────────────────────────────────────────────────────

def test_non_utf8_pack_file_is_skipped_not_fatal(tmp_path: Path) -> None:
    d = tmp_path / "agent_packs"
    d.mkdir()
    (d / "bad.yaml").write_bytes(b"work_item_id: bad\ntitle: caf\xe9\n")
    (d / "good.yaml").write_text("work_item_id: good\nkind: nightly\nstatus: open\n")
    assert [p.id for p in tm.load_packs(tmp_path)] == ["good"]


# ── rel_path ─────────────────────────────────────────────────────────────────

def test_rel_path_keeps_a_subdirectory_named_like_the_repo() -> None:
    assert tm.rel_path("x", "/home/smk/mirrors/x/x/foo.py") == "x/foo.py"
    assert tm.rel_path("x", "/home/smk/mirrors/x/foo.py") == "foo.py"


# ── scan ordering ────────────────────────────────────────────────────────────

def test_persistence_does_not_depend_on_input_order() -> None:
    s1 = _scan("s1", 0, [("a.py", "Race on write", 1), ("a.py", "Gone", 9)])
    s2 = _scan("s2", 10, [("a.py", "Race on write", 1)])
    s3 = _scan("s3", 20, [("a.py", "Race on write", 1)])
    fwd = tm.scan_persistence_metric([s1, s2, s3], [])
    rev = tm.scan_persistence_metric([s3, s2, s1], [])
    assert (rev["findings"], rev["refound"]) == (fwd["findings"], fwd["refound"]) == (3, 2)
    assert tm.flow_metric([s3, s2, s1]) == tm.flow_metric([s1, s2, s3])


def test_pairs_keep_the_most_recent_across_repos() -> None:
    scans = []
    for i in range(70):  # repo "a" scanned recently, repo "z" long ago
        scans.append(_scan(f"z{i}", i, [("f.py", "Bug", 1)], repo="z"))
        scans.append(_scan(f"a{i}", 1000 + i, [("f.py", "Bug", 1)], repo="a"))
    pairs = tm.scan_persistence_metric(scans, [])["pairs"]
    assert len(pairs) == 60 and {p["repo"] for p in pairs} == {"a"}
    assert pairs[-1]["to"] == "a69"


# ── load_scans window ────────────────────────────────────────────────────────

@pytest.mark.parametrize("status", ["failed", "success"])
def test_run_started_before_the_window_is_not_a_scan(memdb, status: str) -> None:
    from auditor import ui

    with memdb() as s:
        s.add(AuditRun(run_id="early", pipeline="repo-audit", status=status, started_at=T0 - timedelta(hours=2),
                       metadata_json={"scanned_repos": ["x"]}))
        s.add(FindingRecord(run_id="early", repo="x", file_path="/home/smk/x/app.py", line=3,
                            finding_type="bug", severity="HIGH", title="t", source="llm",
                            created_at=T0 + timedelta(hours=1)))
    with ui._db_session() as s:
        assert tm.load_scans(s, since=T0) == []


# ── git parsing ──────────────────────────────────────────────────────────────

def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "x"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    return repo


def test_commit_messages_with_unit_separator_and_latin1_are_kept(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "fix: sep\x1fin message\n\nPack: pack-x-0123456789")
    msg = tmp_path / "msg"
    msg.write_bytes(b"fix: caf\xe9 latin-1\n")
    _git(repo, "-c", "i18n.commitEncoding=latin-1", "commit", "-q", "--allow-empty", "-F", str(msg))
    log = tm.mirror_git_log({"x": repo})("x", "2000-01-01")
    assert len(log) == 2
    assert any("Pack: pack-x-0123456789" in m for _s, _d, m in log)
    commits = tm.MirrorCommits(repo).commits("2000-01-01")
    assert len(commits) == 2
    assert any("Pack: pack-x-0123456789" in c["message"] for c in commits)


def test_octopus_merge_attributes_every_merged_parent(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    heads = []
    for b in ("b1", "b2"):
        _git(repo, "checkout", "-q", "-b", b, "dev")
        _git(repo, "commit", "-q", "--allow-empty", "-m", b)
        heads.append(_git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "dev work")
    _git(repo, "merge", "-q", "--no-edit", "b1", "b2")
    mc = tm.MirrorCommits(repo)
    merge = next(c for c in mc.commits("2000-01-01") if len(c["parents"]) == 3)
    assert set(mc.merged_by(merge)) == set(heads)


def test_history_file_round_trip_is_unchanged(tmp_path: Path) -> None:
    entries = [{"at": f"2026-11-0{i}", "run": f"r{i}", "findings": i, "extra": {"k": [i]}} for i in range(1, 4)]
    body = ("\n".join(json.dumps(e) for e in entries) + "\n").encode()
    out = _history(tmp_path, body)
    assert tm.load_history(out) == entries
    assert (out / tm.HISTORY_NAME).read_bytes() == body


# ── refresh commit order ─────────────────────────────────────────────────────

@pytest.mark.parametrize("failing", ["attribution", "outcome_queue", "fidelity_queue", "history"])
def test_refresh_keeps_previous_report_when_side_output_or_history_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str,
) -> None:
    from auditor import outcome_causes, repro_fidelity

    prev = {"generated_at": "2026-11-01T00:00:00+00:00", "headline": {"at": "2026-11-01"}, "marker": "previous"}
    (tmp_path / tm.REPORT_NAME).write_text(json.dumps(prev))
    if failing == "history":
        (tmp_path / tm.HISTORY_NAME).mkdir()  # IsADirectoryError on append, even as root
    else:
        (tmp_path / tm.HISTORY_NAME).write_text(json.dumps(prev["headline"]) + "\n")

    def fake_build(out, *, outcome_items, fidelity_items, attribution_out, **kw):
        outcome_items.append({"pack_id": "p1", "cause": "environment"})
        fidelity_items.append({"pack_id": "p1"})
        attribution_out["https://github.com/o/r/pull/1"] = {"agent": "claude"}
        return {"generated_at": "2026-11-02T00:00:00+00:00", "headline": {"at": "2026-11-02"}, "marker": "new"}

    def boom(*a, **k):
        raise OSError(f"{failing} failed")

    monkeypatch.setattr(tm, "build", fake_build)
    if failing == "attribution":
        monkeypatch.setattr(tm, "write_attribution", boom)
    elif failing == "outcome_queue":
        monkeypatch.setattr(outcome_causes, "write_queue", boom)
    elif failing == "fidelity_queue":
        monkeypatch.setattr(repro_fidelity, "write_queue", boom)

    # Match the injected failure, not any OSError. History is a directory, so append
    # raises IsADirectoryError rather than the boom message used by the other cases.
    expected = "Is a directory" if failing == "history" else f"{failing} failed"
    with pytest.raises(OSError, match=expected):
        tm.refresh(tmp_path)
    assert tm.load_report(tmp_path) == prev
    if failing != "history":
        assert tm.load_history(tmp_path) == [prev["headline"]]


def test_refresh_commits_report_after_side_outputs_and_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from auditor import outcome_causes, repro_fidelity

    def fake_build(out, *, outcome_items, fidelity_items, attribution_out, **kw):
        outcome_items.append({"pack_id": "p1", "cause": "environment"})
        fidelity_items.append({"pack_id": "p1"})
        attribution_out["https://github.com/o/r/pull/1"] = {"agent": "claude"}
        return {"generated_at": "2026-11-02T00:00:00+00:00", "headline": {"at": "2026-11-02"}}

    real_atomic = tm.atomic_write_text
    seen_before_report: dict[str, bool] = {}

    def spy_atomic(path, text, *args, **kwargs):
        if Path(path).name == tm.REPORT_NAME:
            seen_before_report["attribution"] = (tmp_path / tm.ATTRIBUTION_NAME).is_file()
            seen_before_report["outcome_queue"] = (tmp_path / outcome_causes.QUEUE_NAME).is_file()
            seen_before_report["fidelity_queue"] = (tmp_path / repro_fidelity.QUEUE_NAME).is_file()
            seen_before_report["history"] = tm.load_history(tmp_path) == [{"at": "2026-11-02"}]
        return real_atomic(path, text, *args, **kwargs)

    monkeypatch.setattr(tm, "build", fake_build)
    monkeypatch.setattr(tm, "atomic_write_text", spy_atomic)
    tm.refresh(tmp_path)
    assert seen_before_report == {"attribution": True, "outcome_queue": True, "fidelity_queue": True, "history": True}
    assert tm.load_report(tmp_path)["headline"] == {"at": "2026-11-02"}


def test_refresh_makes_the_history_row_durable_before_trust_json_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_build(out, **kw):
        return {"generated_at": "2026-11-02T00:00:00+00:00", "headline": {"at": "2026-11-02"}}

    real_fsync, real_atomic = os.fsync, tm.atomic_write_text
    events: list[str] = []

    def fsync(fd):
        history = tmp_path / tm.HISTORY_NAME
        if history.exists() and os.path.samestat(os.fstat(fd), os.stat(history)):
            events.append("history-fsync")
        real_fsync(fd)

    def spy_atomic(path, text, *args, **kwargs):
        if Path(path).name == tm.REPORT_NAME:
            events.append("report")
        return real_atomic(path, text, *args, **kwargs)

    monkeypatch.setattr(tm, "build", fake_build)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(tm, "atomic_write_text", spy_atomic)
    tm.refresh(tmp_path)
    # a power loss after the rename must not keep the new trust.json and lose its headline row
    assert events[:2] == ["history-fsync", "report"]


def test_refresh_rolls_back_history_when_report_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pack-ai-code-auditor-164e185382: a failed trust.json replace must not leave an uncommitted headline row."""
    prev = {"generated_at": "2026-11-01T00:00:00+00:00", "headline": {"at": "2026-11-01"}, "marker": "previous"}
    (tmp_path / tm.REPORT_NAME).write_text(json.dumps(prev), encoding="utf-8")
    (tmp_path / tm.HISTORY_NAME).write_text(json.dumps(prev["headline"]) + "\n", encoding="utf-8")

    def fake_build(out, **kw):
        return {"generated_at": "2026-11-02T00:00:00+00:00", "headline": {"at": "2026-11-02"}, "marker": "new"}

    real_atomic = tm.atomic_write_text

    def fail_report(path, text, *args, **kwargs):
        if Path(path).name == tm.REPORT_NAME:
            raise OSError("disk full replacing trust.json")
        return real_atomic(path, text, *args, **kwargs)

    monkeypatch.setattr(tm, "build", fake_build)
    monkeypatch.setattr(tm, "atomic_write_text", fail_report)
    with pytest.raises(OSError, match="disk full"):
        tm.refresh(tmp_path)
    assert tm.load_report(tmp_path) == prev
    assert tm.load_history(tmp_path) == [prev["headline"]]


@pytest.mark.parametrize("existed", [True, False])
def test_refresh_rolls_back_a_history_row_that_could_not_be_made_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existed: bool,
) -> None:
    """The row is in the file when its fsync fails; left there, it says a report was made that never was."""
    history = tmp_path / tm.HISTORY_NAME
    before = b'{"at": "2026-11-01"}\n'
    if existed:
        history.write_bytes(before)
    monkeypatch.setattr(tm, "build", lambda out, **kw: {"generated_at": "2026-11-02T00:00:00+00:00",
                                                        "headline": {"at": "2026-11-02"}})
    real, failed = os.fsync, []

    def fsync(fd: int) -> None:
        if not failed and history.exists() and os.path.samestat(os.fstat(fd), history.stat()):
            failed.append(history.read_bytes())
            raise OSError(28, "No space left on device")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(OSError, match="No space left"):
        tm.refresh(tmp_path)
    assert failed and b"2026-11-02" in failed[0]
    assert (history.read_bytes() if history.exists() else None) == (before if existed else None)
    assert tm.load_report(tmp_path) is None


def test_refresh_removes_new_history_file_when_first_report_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If no history existed yet and trust.json replace fails, no orphan history file is left behind."""
    monkeypatch.setattr(
        tm, "build",
        lambda out, **kw: {"generated_at": "2026-11-02T00:00:00+00:00", "headline": {"at": "2026-11-02"}},
    )
    real_atomic = tm.atomic_write_text

    def fail_report(path, text, *args, **kwargs):
        if Path(path).name == tm.REPORT_NAME:
            raise OSError("replace failed")
        return real_atomic(path, text, *args, **kwargs)

    monkeypatch.setattr(tm, "atomic_write_text", fail_report)
    with pytest.raises(OSError, match="replace failed"):
        tm.refresh(tmp_path)
    assert not (tmp_path / tm.HISTORY_NAME).exists()
    assert tm.load_report(tmp_path) is None


def test_refresh_history_append_is_idempotent_on_retry_with_same_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry for the same generated_at (e.g. after a crash right after history fsync) does not duplicate the row."""
    fixed_at = "2026-11-02T00:00:00+00:00"
    monkeypatch.setattr(
        tm, "build",
        lambda out, **kw: {"generated_at": fixed_at, "headline": {"at": fixed_at, "false_resolve_rate": 0.0}},
    )
    # Simulate a crash that persisted the history row before trust.json was replaced
    (tmp_path / tm.HISTORY_NAME).write_text(
        json.dumps({"at": fixed_at, "false_resolve_rate": 0.0}) + "\n", encoding="utf-8",
    )
    tm.refresh(tmp_path)
    assert tm.load_history(tmp_path) == [{"at": fixed_at, "false_resolve_rate": 0.0}]
    assert tm.load_report(tmp_path)["generated_at"] == fixed_at


def test_fix_landings_picks_earliest_commit_regardless_of_changes_order() -> None:
    t0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    early = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    late = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    pack = tm.pack_view({
        "work_item_id": "pack-demo-1",
        "kind": "nightly",
        "status": "resolved",
        "repo": {"name": "demo"},
        "location": {"file_path": "/m/demo/app/a.py", "line": 1},
        "narrative": {"title": "Bug"},
        "status_history": [
            {"status": "resolved", "at": t0.isoformat(), "note": "validate_patch passed (repo=demo, tool=pytest)"},
        ],
    })
    # Newest-first ordering (as git log produces) must still pick `early`, not `late`.
    changes = {"demo": [(late, {"app/a.py"}), (early, {"app/a.py"})]}
    assert tm.fix_landings([pack], changes) == {"pack-demo-1": early}
