"""suite_rules: malformed hits are skipped, never raised, and an export never prunes a catalogue
another run may still be using."""
from __future__ import annotations

import json
import os
import subprocess
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from auditor import dropped_findings, suite_rules
from auditor.scan_failures import recording_failures


def _catalogue(tmp_path: Path, stdout: object) -> Path:
    d = tmp_path / "suite-rules"
    d.mkdir()
    (d / "catalogue.toml").write_text("version = 1\n")
    (d / "check.py").write_text(textwrap.dedent(f"""
        print({json.dumps(json.dumps(stdout))})
    """))
    return d


@pytest.mark.parametrize("bad", [
    {"rule": ["r"], "path": "a.py"},
    {"rule": {"r": 1}, "path": "a.py"},
    {"rule": "r", "path": 7},
    {"rule": "r", "path": ["a.py"]},
    {"rule": "r", "path": {"p": 1}},
])
def test_wrongly_typed_hits_are_skipped_not_raised(tmp_path: Path, bad: dict) -> None:
    out = {"rules": {"r": {"kind": "guard", "class": "injection", "message": "Bad."}},
           "hits": [bad, {"rule": "r", "path": "b.py", "line": 2}]}
    got = suite_rules.scan("repo", tmp_path, cdir=_catalogue(tmp_path, out))
    assert [(Path(f.file_path).name, f.line) for f in got] == [("b.py", 2)]


def _mirror(tmp_path: Path) -> tuple[Path, Callable[..., str]]:
    m = tmp_path / "argus-ci"
    m.mkdir()

    def run(*a: str) -> str:
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=m, check=True,
                              capture_output=True, text=True).stdout.strip()

    run("init", "-q", "-b", "dev")
    (m / "suite-rules").mkdir()
    (m / "suite-rules" / "check.py").write_text("print('v1')\n")
    run("add", ".")
    run("commit", "-qm", "v1")
    return m, run


def test_export_keeps_a_catalogue_another_run_is_using(tmp_path: Path) -> None:
    m, run = _mirror(tmp_path)
    cache = tmp_path / "cache"
    a = suite_rules.export_catalogue(m, cache)  # run A, still using tree X
    assert a is not None
    (m / "suite-rules" / "check.py").write_text("print('v2')\n")
    run("commit", "-qam", "v2")  # a fetch moves dev before run B exports
    b = suite_rules.export_catalogue(m, cache)
    assert b is not None and b != a
    assert (a / "check.py").is_file(), "run B pruned the catalogue run A is executing"


def test_export_prunes_catalogues_unused_past_the_grace(tmp_path: Path) -> None:
    m, run = _mirror(tmp_path)
    cache = tmp_path / "cache"
    a = suite_rules.export_catalogue(m, cache)
    assert a is not None
    old = time.time() - suite_rules.PRUNE_GRACE_S - 60
    os.utime(a.parent, (old, old))
    (m / "suite-rules" / "check.py").write_text("print('v2')\n")
    run("commit", "-qam", "v2")
    b = suite_rules.export_catalogue(m, cache)
    assert b is not None and (b / "check.py").is_file()
    assert not a.parent.exists()


def test_a_cached_hit_counts_as_use(tmp_path: Path) -> None:
    m, _run = _mirror(tmp_path)
    cache = tmp_path / "cache"
    a = suite_rules.export_catalogue(m, cache)
    old = time.time() - suite_rules.PRUNE_GRACE_S - 60
    os.utime(a.parent, (old, old))
    assert suite_rules.export_catalogue(m, cache) == a
    assert a.parent.stat().st_mtime > old + 60


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired("git", 60), FileNotFoundError("git")],
                         ids=["hangs", "missing"])
@pytest.mark.parametrize("verb", ["rev-parse", "archive"])
def test_a_git_that_cannot_answer_is_a_recorded_failed_export(tmp_path: Path, monkeypatch, verb: str, exc) -> None:
    # pack-ai-code-auditor-e7cc2436eb: raw_hits, fixtures and the guard hook ask for the catalogue outside any try
    m, _run = _mirror(tmp_path)
    real = subprocess.run

    def run(cmd, **kw):
        if cmd[1] == verb:
            raise exc
        return real(cmd, **kw)

    monkeypatch.setattr(suite_rules.subprocess, "run", run)
    with recording_failures() as failed:
        assert suite_rules.export_catalogue(m, tmp_path / "cache") is None
    assert len(failed) == 1 and failed[0].startswith("suite rules: catalogue export failed: ")


def test_a_half_removed_export_is_replaced(tmp_path: Path) -> None:
    # pack-ai-code-auditor-767dc36320: the leftover folder blocked the rename, so every later run had no rules
    m, _run = _mirror(tmp_path)
    cache = tmp_path / "cache"
    a = suite_rules.export_catalogue(m, cache)
    assert a is not None
    (a / "check.py").unlink()
    (a / "left-over").write_text("x")
    assert suite_rules.export_catalogue(m, cache) == a
    assert [p.name for p in a.iterdir()] == ["check.py"]
    assert [p.name for p in cache.iterdir()] == [a.parent.name]  # no temp folder left


def test_an_infinite_line_is_no_line(tmp_path: Path) -> None:
    # pack-ai-code-auditor-aa0219531c: json.loads reads Infinity as a float, and int() of it is an OverflowError
    out = {"rules": {"r": {"kind": "guard", "class": "injection", "message": "Bad."}},
           "hits": [{"rule": "r", "path": "a.py", "line": float("inf")}, {"rule": "r", "path": "b.py", "line": 2}]}
    got = suite_rules.scan("repo", tmp_path, cdir=_catalogue(tmp_path, out))
    assert [(Path(f.file_path).name, f.line) for f in got] == [("a.py", 0), ("b.py", 2)]


def test_a_dropped_hit_with_an_infinite_line_does_not_stop_the_scan(tmp_path: Path) -> None:
    # pack-ai-code-auditor-d84da6208b: the record of what was dropped reads the line too
    out = {"rules": {"r": {"kind": "guard", "class": "injection", "message": "Bad."}},
           "hits": [{"rule": "gone", "path": "a.py", "line": float("inf")}, {"rule": "r", "path": "b.py", "line": 2}]}
    with dropped_findings.recording(dropped_findings.Record(run_id="t")) as rec:
        got = suite_rules.scan("repo", tmp_path, cdir=_catalogue(tmp_path, out))
    assert [Path(f.file_path).name for f in got] == ["b.py"]
    [row] = rec.to_dict()["drops"]
    assert (row["reason"], row["examples"][0]["line"]) == ("unknown_rule", 0)
