"""scripts/repo_readiness.py: --repos strips names and refuses ones that are not enabled."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

from tests.test_repo_readiness_batch5 import _stub
from tests.test_repo_readiness_packs import _load


def _run(tmp_path: Path, monkeypatch, repos_arg: str, repos=None):
    mod = _load(monkeypatch)
    _stub(mod, monkeypatch, tmp_path, broken=set())
    if repos is not None:
        monkeypatch.setattr(mod, "load_ecosystem_config", lambda: SimpleNamespace(repos=repos))
    monkeypatch.setattr(sys, "argv", ["repo_readiness.py", "--snapshot-dir", str(tmp_path / "snaps"),
                                      "--repos", repos_arg])
    code = mod.main()
    [run] = (tmp_path / "reports" / "repo_readiness").iterdir()
    return code, (run / "summary.md").read_text()


def test_unknown_repo_name_is_recorded_and_exits_nonzero(tmp_path: Path, monkeypatch, capsys) -> None:
    # was exit 0 with no row: a typo looked like a complete audit of the names that did match
    code, summary = _run(tmp_path, monkeypatch, "argus-good,argus-lenss")
    assert code == 1
    assert "argus-lenss: not a configured repo" in capsys.readouterr().out
    assert "| argus-lenss | ERROR: unknown name |" in summary
    assert "argus-lenss (unknown)" in summary
    assert "| argus-good |" in summary


def test_repos_list_strips_spaces_and_does_not_invent_blank_names(tmp_path: Path, monkeypatch) -> None:
    # " argus-bad" matched nothing and was dropped; the run still exited 0
    code, summary = _run(tmp_path, monkeypatch, "argus-good, argus-bad, ,")
    assert code == 0
    assert "| argus-good |" in summary
    assert "| argus-bad |" in summary
    assert "did not match an enabled repo" not in summary


def test_disabled_repo_is_not_silently_skipped(tmp_path: Path, monkeypatch, capsys) -> None:
    repos = [SimpleNamespace(name="argus-good", enabled=True),
             SimpleNamespace(name="argus-off", enabled=False)]
    code, summary = _run(tmp_path, monkeypatch, "argus-off, argus-good", repos=repos)
    assert code == 1
    assert "argus-off: disabled" in capsys.readouterr().out
    assert "| argus-off | ERROR: disabled |" in summary
    assert "argus-off (disabled)" in summary
    assert "| argus-good |" in summary
