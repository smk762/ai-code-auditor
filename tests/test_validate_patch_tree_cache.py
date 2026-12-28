from pathlib import Path
import sys

from auditor import validator
from auditor.validator import validate_patch_tree


class _Repo:
    name = "mono"
    path = ""


def test_default_validation_cache_is_absolute_and_not_cwd(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "svc" / "tests").mkdir(parents=True)
    (root / "svc" / "requirements.txt").write_text("")
    (root / "svc" / "app.py").write_text("def add(a, b): return a + b\n")
    (root / "svc" / "tests" / "test_app.py").write_text("def test_add(): assert True\n")
    seen = []

    def fake(root, cache_dir, extra=None):
        seen.append(cache_dir)
        return Path(sys.executable), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    result = validate_patch_tree(_Repo(), root, ["svc/app.py"])

    assert result.passed, result.raw_output
    assert seen and seen[0].is_absolute()
    assert seen[0] == Path.home() / ".cache" / "ai-code-auditor" / "_validate_venvs"
    assert not (cwd / ".validate_venvs").exists()
