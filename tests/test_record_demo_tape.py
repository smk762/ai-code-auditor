"""scripts/record_demo_tape.py: a commit id YAML read as a number is refused, and a tape written outside the repo
is reported, not a traceback after the write."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(monkeypatch, tmp_path: Path, run_yaml: str):
    spec = importlib.util.spec_from_file_location("record_demo_tape", ROOT / "scripts" / "record_demo_tape.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (tmp_path / "run.yaml").write_text(run_yaml)
    monkeypatch.setattr(mod, "RUN", tmp_path / "run.yaml")
    monkeypatch.setattr(mod, "github_visibility", lambda repo, token="": "public")
    monkeypatch.setattr(mod, "github_token", lambda: "")
    monkeypatch.setattr(mod, "mirror_of", lambda repo: tmp_path / "mirror")
    monkeypatch.setattr(mod, "load_ecosystem_config", lambda: SimpleNamespace(repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr(mod, "load_denylist", lambda *a, **k: [])
    return mod


def test_an_unquoted_numeric_sha_is_refused_not_resolved(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-25f41bea38: YAML reads 0123456 as octal 42798, and str() of it named another commit
    mod = _load(monkeypatch, tmp_path, "repo: r\npacks:\n  pack-r-1: 0123456\n")
    ran = []
    monkeypatch.setattr(mod, "git", lambda mirror, *args: ran.append(args) or "")
    monkeypatch.setattr(sys, "argv", ["record_demo_tape.py", "--reports", str(tmp_path)])
    with pytest.raises(SystemExit, match=r"quote .*pack-r-1: 42798"):
        mod.main()
    assert ran == []  # nothing looked up under the mangled id


def test_a_falsy_numeric_sha_is_refused_not_dropped(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-3d737b1806: an unquoted 0000000 is YAML int 0, falsy, so the truthiness guard let it
    # through and the set comprehension dropped the fix commit without an error
    mod = _load(monkeypatch, tmp_path, "repo: r\npacks:\n  pack-r-1: 0000000\n")
    ran = []
    monkeypatch.setattr(mod, "git", lambda mirror, *args: ran.append(args) or "")
    monkeypatch.setattr(sys, "argv", ["record_demo_tape.py", "--reports", str(tmp_path)])
    with pytest.raises(SystemExit, match=r"quote .*pack-r-1: 0"):
        mod.main()
    assert ran == []


def test_a_tape_written_outside_the_repo_is_reported(tmp_path: Path, monkeypatch, capsys) -> None:
    # pack-ai-code-auditor-20b4e776f9: --out outside the repo raised ValueError after the tape was written
    mod = _load(monkeypatch, tmp_path, "repo: r\npacks: {}\n")
    counts = {k: 0 for k in ("findings", "resolved", "repro", "test_only", "waiver", "wontfix", "commits")}
    monkeypatch.setattr(mod.demo_tape, "build_tape", lambda *a, **k: {"counts": counts})
    monkeypatch.setattr(mod.demo_tape, "check_public", lambda *a, **k: None)
    out = tmp_path / "tape.json"
    monkeypatch.setattr(sys, "argv", ["record_demo_tape.py", "--reports", str(tmp_path), "--out", str(out)])
    assert mod.main() == 0
    assert json.loads(out.read_text()) == {"counts": counts}
    assert f"wrote {out}: 0 packs" in capsys.readouterr().out


@pytest.mark.parametrize("pid", ["../outside", "ABS", "a/../../outside", ".hidden"])
def test_a_pack_id_that_is_not_a_plain_name_is_refused_before_any_read(pid: str, tmp_path: Path, monkeypatch) -> None:
    # #771 (data-path-join): a pack id from run.yaml becomes a file name under the packs dir
    planted = tmp_path / "outside.yaml"
    planted.write_text("id: planted\n")
    pid = str(tmp_path / "outside") if pid == "ABS" else pid
    mod = _load(monkeypatch, tmp_path, json.dumps({"repo": "r", "packs": {pid: "abc1234"}}))
    original_read_text = Path.read_text

    def refuse_planted_read(path: Path, *args, **kwargs):
        if path.resolve() == planted.resolve():
            pytest.fail("read the traversal target before refusing the pack id")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse_planted_read)
    monkeypatch.setattr(mod, "git", lambda mirror, *args: pytest.fail("looked up a commit for a refused run"))
    monkeypatch.setattr(sys, "argv", ["record_demo_tape.py", "--reports", str(tmp_path)])
    with pytest.raises(SystemExit, match="pack id"):
        mod.main()


def test_git_passes_a_subprocess_timeout(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-6b448379bc: git() must bound subprocess.run with a timeout."""
    import subprocess

    mod = _load(monkeypatch, tmp_path, "repo: r\npacks: {}\n")
    seen: list[float | None] = []

    def fake_run(cmd, **kw):
        seen.append(kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod.git(tmp_path, "status") == "ok\n"
    assert seen and all(t is not None and t > 0 for t in seen)
