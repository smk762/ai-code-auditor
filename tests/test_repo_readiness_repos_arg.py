"""scripts/repo_readiness.py: --repos strips names and refuses ones that are not enabled, before any work."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_repo_readiness_batch5 import _stub
from tests.test_repo_readiness_packs import _load


def _run(tmp_path: Path, monkeypatch, repos_arg: str, repos=None):
    mod = _load(monkeypatch)
    _stub(mod, monkeypatch, tmp_path, broken=set())
    if repos is not None:
        monkeypatch.setattr(mod, "load_ecosystem_config", lambda: SimpleNamespace(repos=repos))
    snapped: list[str] = []
    real_snapshot = mod.snapshot

    def snapshot(repo, snapdir):
        snapped.append(repo.name)
        return real_snapshot(repo, snapdir)

    monkeypatch.setattr(mod, "snapshot", snapshot)
    monkeypatch.setattr(sys, "argv", ["repo_readiness.py", "--snapshot-dir", str(tmp_path / "snaps"),
                                      "--repos", repos_arg])
    code = mod.main()
    runs = tmp_path / "reports" / "repo_readiness"
    summary = next(runs.iterdir()).joinpath("summary.md").read_text() if runs.is_dir() else None
    return code, summary, snapped


def test_unknown_repo_name_stops_the_run_before_any_work(tmp_path: Path, monkeypatch, capsys) -> None:
    # was exit 0 with no row: a typo looked like a complete audit of the names that did match,
    # and with --llm the matched repos were paid for before anyone saw the typo
    code, summary, snapped = _run(tmp_path, monkeypatch, "argus-good,argus-lenss")
    assert code == 1
    assert "argus-lenss: not a configured repo" in capsys.readouterr().err
    assert snapped == [] and summary is None


def test_repos_list_strips_spaces_and_does_not_invent_blank_names(tmp_path: Path, monkeypatch) -> None:
    # " argus-bad" matched nothing and was dropped; the run still exited 0
    code, summary, snapped = _run(tmp_path, monkeypatch, "argus-good, argus-bad, ,")
    assert code == 0
    assert sorted(snapped) == ["argus-bad", "argus-good"]
    assert "| argus-good |" in summary and "| argus-bad |" in summary


def test_disabled_repo_stops_the_run_before_any_work(tmp_path: Path, monkeypatch, capsys) -> None:
    repos = [SimpleNamespace(name="argus-good", enabled=True),
             SimpleNamespace(name="argus-off", enabled=False)]
    code, summary, snapped = _run(tmp_path, monkeypatch, "argus-off, argus-good", repos=repos)
    assert code == 1
    assert "argus-off: disabled" in capsys.readouterr().err
    assert snapped == [] and summary is None


@pytest.mark.parametrize("spec", ["", ",", " , "])
def test_a_repos_list_naming_nothing_is_refused_not_an_empty_clean_audit(tmp_path: Path, monkeypatch, capsys,
                                                                          spec: str) -> None:
    # was exit 0 with a header-only summary, read by a caller as a complete clean audit
    code, summary, snapped = _run(tmp_path, monkeypatch, spec)
    assert code == 1
    assert "--repos names no repo" in capsys.readouterr().err
    assert snapped == [] and summary is None
