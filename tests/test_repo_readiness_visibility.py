"""scripts/repo_readiness.py: --visibility is checked as a JSON object of repo -> PUBLIC|PRIVATE.

A file that parses to a list or a string used to reach ``vis.get(name)`` once per repo: every repo
became an ERROR row, nothing was audited, and nothing said the file was the cause. A non-string
value read as "not PUBLIC", so a typo silently made a repo private.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tests.test_repo_readiness_batch5 import _stub
from tests.test_repo_readiness_packs import _load


def _run(tmp_path: Path, monkeypatch, visibility: Path):
    mod = _load(monkeypatch)
    _stub(mod, monkeypatch, tmp_path, broken=set())
    snapped: list[str] = []
    real_snapshot = mod.snapshot

    def snapshot(repo, snapdir):
        snapped.append(repo.name)
        return real_snapshot(repo, snapdir)

    monkeypatch.setattr(mod, "snapshot", snapshot)
    monkeypatch.setattr(sys, "argv", ["repo_readiness.py", "--snapshot-dir", str(tmp_path / "snaps"),
                                      "--visibility", str(visibility)])
    code = mod.main()
    return code, snapped, tmp_path / "reports" / "repo_readiness"


@pytest.mark.parametrize("payload", [["argus-good"], "argus-good", 3, None])
def test_a_visibility_file_that_is_not_an_object_stops_the_run_before_any_work(
    tmp_path: Path, monkeypatch, capsys, payload,
) -> None:
    vis = tmp_path / "vis.json"
    vis.write_text(json.dumps(payload))
    code, snapped, runs = _run(tmp_path, monkeypatch, vis)
    err = capsys.readouterr().err
    assert code == 1  # was AttributeError per repo: every repo an ERROR row and no audit at all
    assert str(vis) in err and "expected a JSON object" in err
    assert snapped == [] and not runs.exists()


def test_a_non_string_visibility_value_is_refused_rather_than_read_as_private(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    vis = tmp_path / "vis.json"
    vis.write_text(json.dumps({"argus-good": ["PUBLIC"]}))
    code, snapped, runs = _run(tmp_path, monkeypatch, vis)
    err = capsys.readouterr().err
    assert code == 1
    assert "argus-good" in err and "not a string" in err
    assert snapped == [] and not runs.exists()


@pytest.mark.parametrize("bad_value", ["publc", "Public", "PUBLIC ", "private", ""])
def test_a_string_visibility_value_other_than_public_or_private_is_refused(
    tmp_path: Path, monkeypatch, capsys, bad_value,
) -> None:
    vis = tmp_path / "vis.json"
    vis.write_text(json.dumps({"argus-good": bad_value, "argus-bad": "PRIVATE"}))
    code, snapped, runs = _run(tmp_path, monkeypatch, vis)
    err = capsys.readouterr().err
    assert code == 1
    assert str(vis) in err
    assert f"argus-good={bad_value!r}" in err
    assert "argus-bad" not in err
    assert "PUBLIC|PRIVATE" in err
    assert snapped == [] and not runs.exists()


def test_multiple_invalid_string_visibility_values_are_all_reported(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    vis = tmp_path / "vis.json"
    vis.write_text(json.dumps({"argus-bad": "priv", "argus-good": "publc"}))
    code, snapped, runs = _run(tmp_path, monkeypatch, vis)
    err = capsys.readouterr().err
    assert code == 1
    assert str(vis) in err
    assert "argus-bad='priv', argus-good='publc'" in err
    assert snapped == [] and not runs.exists()


def test_a_valid_visibility_object_still_audits_every_repo(tmp_path: Path, monkeypatch) -> None:
    vis = tmp_path / "vis.json"
    vis.write_text(json.dumps({"argus-good": "PUBLIC", "argus-bad": "PRIVATE"}))
    code, snapped, runs = _run(tmp_path, monkeypatch, vis)
    assert code == 0
    assert sorted(snapped) == ["argus-bad", "argus-good"]
    assert (next(runs.iterdir()) / "summary.md").is_file()
