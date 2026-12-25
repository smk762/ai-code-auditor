"""Regression tests for auditor/suite_rules.py robustness (export cleanup, malformed scan output)."""
from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from auditor import static_tools, suite_rules


def _catalogue(tmp_path: Path, stdout: object) -> Path:
    d = tmp_path / "suite-rules"
    d.mkdir()
    (d / "catalogue.toml").write_text("version = 1\n")
    (d / "check.py").write_text(textwrap.dedent(f"""
        print({json.dumps(json.dumps(stdout))})
    """))
    return d


@pytest.mark.parametrize("stdout", [
    [], "oops", None, 3,
    {"rules": [], "hits": [{"rule": "r", "path": "a.py", "line": 1}]},
    {"rules": {"r": "not-a-dict"}, "hits": [{"rule": "r", "path": "a.py", "line": 1}]},
    {"rules": {"r": {"kind": "guard"}}, "hits": ["x", None, 5]},
    {"rules": {"r": {"kind": "guard"}}, "hits": "nope"},
])
def test_malformed_scan_output_never_raises(tmp_path: Path, stdout) -> None:
    assert suite_rules.scan("repo", tmp_path, cdir=_catalogue(tmp_path, stdout)) == []


def test_good_hits_survive_next_to_malformed_ones(tmp_path: Path) -> None:
    out = {"rules": {"r": {"kind": "guard", "class": "injection", "message": "Bad. More."}},
           "hits": ["x", {"rule": "r", "path": "a.py", "line": "seven"}, {"rule": "r", "path": "b.py", "line": 4}]}
    got = suite_rules.scan("repo", tmp_path, cdir=_catalogue(tmp_path, out))
    assert [(Path(f.file_path).name, f.line) for f in got] == [("a.py", 0), ("b.py", 4)]


def test_failed_extraction_leaves_no_tmp_dir(tmp_path: Path, monkeypatch) -> None:
    m = tmp_path / "argus-ci"
    m.mkdir()
    real_run = subprocess.run

    def run(*a: str) -> None:
        real_run(["git", *a], cwd=m, check=True, capture_output=True)

    run("init", "-q", "-b", "dev")
    (m / "suite-rules").mkdir()
    (m / "suite-rules" / "check.py").write_text("print('v1')\n")
    run("add", ".")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "rules")

    def corrupt_archive(cmd, *a, **kw):
        out = real_run(cmd, *a, **kw)
        if "archive" in cmd:
            out = subprocess.CompletedProcess(cmd, 0, stdout=b"not a tarball" * 100, stderr=b"")
        return out

    monkeypatch.setattr(suite_rules.subprocess, "run", corrupt_archive)
    cache = tmp_path / "cache"
    assert suite_rules.export_catalogue(m, cache) is None
    assert not [p for p in cache.iterdir() if p.name.startswith(".tmp-")]


def _recorded(repo: Path, cdir: Path | None = None) -> tuple[list, list[str]]:
    with static_tools.recording_failures() as failed:
        found = suite_rules.scan("repo", repo, cdir=cdir)
    return found, failed


@pytest.mark.parametrize(("body", "why"), [
    ("import sys; sys.exit('semgrep failed (2)')", "exit 1: semgrep failed (2)"),
    ("", "gave no JSON"),
    ("print('{}')", "gave no hit list"),
], ids=["bad_exit", "no_output", "no_hit_list"])
def test_a_failed_scan_is_recorded_so_its_silence_proves_nothing(tmp_path: Path, body: str, why: str) -> None:
    cdir = _catalogue(tmp_path, {})
    (cdir / "check.py").write_text(body)
    found, failed = _recorded(tmp_path, cdir)
    assert found == [] and len(failed) == 1
    assert failed[0].startswith("suite rules: ") and why in failed[0], failed


def test_a_scan_that_times_out_is_recorded(tmp_path: Path, monkeypatch) -> None:
    def slow(*a, **kw):
        raise subprocess.TimeoutExpired("check.py", 900)

    monkeypatch.setattr(suite_rules, "_run", slow)
    assert _recorded(tmp_path, tmp_path) == ([], ["suite rules: timed out after 900s"])


def test_a_catalogue_that_exists_but_cannot_be_exported_is_recorded(tmp_path: Path, monkeypatch) -> None:
    def git(cmd, **kw):
        bad = cmd[1] == "archive"
        return subprocess.CompletedProcess(cmd, 128 if bad else 0, b"" if bad else "ab" * 20, b"fatal: bad object")

    monkeypatch.setattr(suite_rules.subprocess, "run", git)
    monkeypatch.setattr(suite_rules, "catalogue_dir",
                        lambda *a, **kw: suite_rules.export_catalogue(tmp_path, tmp_path / "cache"))
    assert _recorded(tmp_path) == ([], ["suite rules: catalogue export failed: fatal: bad object"])


def test_a_clean_scan_and_a_setup_with_no_catalogue_record_no_failure(tmp_path: Path, monkeypatch) -> None:
    assert _recorded(tmp_path, _catalogue(tmp_path, {"rules": {}, "hits": []})) == ([], [])
    monkeypatch.setattr(suite_rules, "catalogue_dir", lambda *a, **kw: None)  # what an audit profile gets
    assert _recorded(tmp_path) == ([], [])


def test_the_nightly_static_run_carries_the_failure(tmp_path: Path, monkeypatch) -> None:
    cdir = _catalogue(tmp_path, {})
    (cdir / "check.py").write_text("raise SystemExit(1)")
    monkeypatch.setattr(suite_rules, "catalogue_dir", lambda *a, **kw: cdir)
    monkeypatch.setattr(static_tools, "_run_bandit", lambda *a, **kw: [])
    monkeypatch.setattr(static_tools, "_run_semgrep", lambda *a, **kw: [])
    with static_tools.recording_failures() as failed:
        static_tools.run_static_checks("repo", str(tmp_path))
    assert [f.split(":")[0] for f in failed] == ["suite rules"]
