"""scripts/repo_readiness.py: snapshot exports its recorded sha; typed `__all__` counts."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(monkeypatch):
    spec = importlib.util.spec_from_file_location("repo_readiness_script", ROOT / "scripts" / "repo_readiness.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, text: str) -> None:
    (repo / "file.txt").write_text(text)
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", text)


def test_walk_prunes_ignored_directories_before_descending(tmp_path: Path, monkeypatch) -> None:
    mod = _load(monkeypatch)
    (tmp_path / "main.py").write_text("main")
    (tmp_path / "keep").mkdir()
    (tmp_path / "keep" / "module.py").write_text("module")
    seen: list[tuple[str, ...]] = []

    def fake_walk(root):
        dirnames = [".git", "vendor", "keep"]
        yield root, dirnames, ["main.py"]
        seen.append(tuple(dirnames))
        if ".git" in dirnames:
            yield root / ".git", [], ["history.py"]
        if "vendor" in dirnames:
            yield root / "vendor", [], ["dependency.py"]
        if "keep" in dirnames:
            yield root / "keep", [], ["module.py"]

    monkeypatch.setattr(mod.os, "walk", fake_walk)
    src, docs, oversize = mod.walk(tmp_path)

    assert [p.relative_to(tmp_path).as_posix() for p in src] == ["main.py", "keep/module.py"]
    assert seen == [("keep",)]
    assert docs == []
    assert oversize == []


def test_snapshot_exports_the_sha_it_records(tmp_path: Path, monkeypatch) -> None:
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@x", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    mod = _load(monkeypatch)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "dev")
    _commit(upstream, "first")
    src = tmp_path / "src"
    _git(tmp_path, "clone", "-q", str(upstream), str(src))
    monkeypatch.setattr(mod, "resolve_repo_path", lambda repo: src)

    real_sh = mod.sh

    def racing_sh(args, cwd=None, check=True):
        out = real_sh(args, cwd=cwd, check=check)
        if args[:2] == ["git", "rev-parse"]:
            # Another snapshot fetches a newer dev between rev-parse and archive.
            _commit(upstream, "second")
            _git(src, "fetch", "-q", "origin", "dev")
        return out

    monkeypatch.setattr(mod, "sh", racing_sh)
    snap = mod.snapshot(SimpleNamespace(name="r", branch="dev"), tmp_path / "snaps")
    assert snap["sha"] == _git(upstream, "rev-parse", "dev~1")
    assert (snap["path"] / "file.txt").read_text() == "first"


def test_a_symlink_that_leads_out_of_the_tree_is_not_collected(tmp_path: Path, monkeypatch) -> None:
    mod = _load(monkeypatch)
    outside = tmp_path / "outside.txt"
    outside.write_text("CANARY")
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "main.py").write_text("x = 1\n")
    (root / "docs" / "guide.md").write_text("guide\n")
    (root / "alias.py").symlink_to("main.py")
    (root / "README.md").symlink_to("docs/guide.md")
    (root / "leak.py").symlink_to(outside)
    (root / "docs" / "leak.md").symlink_to("../../outside.txt")

    src, docs, oversize = mod.walk(root)

    assert [p.relative_to(root).as_posix() for p in src] == ["alias.py", "main.py"]
    assert [p.relative_to(root).as_posix() for p in docs] == ["README.md", "docs/guide.md"]
    assert oversize == []


def test_a_committed_dangling_link_does_not_abort_the_repos_audit(tmp_path: Path, monkeypatch) -> None:
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@x", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    mod = _load(monkeypatch)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "dev")
    (upstream / "main.py").write_text("x = 1\n")
    (upstream / "dangling.py").symlink_to("gone.py")
    (upstream / "README.md").symlink_to("docs/gone.md")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-q", "-m", "links")
    src = tmp_path / "src"
    _git(tmp_path, "clone", "-q", str(upstream), str(src))
    monkeypatch.setattr(mod, "resolve_repo_path", lambda repo: src)

    snap = mod.snapshot(SimpleNamespace(name="r", branch="dev"), tmp_path / "snaps")

    assert mod.prechecks(snap["path"])["source_files"] == 1


def test_typed_and_augmented_all_count_as_defined(tmp_path: Path, monkeypatch) -> None:
    mod = _load(monkeypatch)
    for pkg, body in {
        "plain": "__all__ = ['a']\n",
        "typed": "__all__: list[str] = ['a']\n",
        "augmented": "from .x import __all__\n__all__ += ['b']\n",
        "none": "x = 1\n",
    }.items():
        (tmp_path / "src" / pkg).mkdir(parents=True)
        (tmp_path / "src" / pkg / "__init__.py").write_text(body)
    pre = mod.prechecks(tmp_path)
    assert pre["package_init_without_all"] == ["src/none/__init__.py"]


def test_snapshot_archive_passes_a_subprocess_timeout(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-ff1287002c: git archive in snapshot() must pass a timeout."""
    import io
    import tarfile

    mod = _load(monkeypatch)
    monkeypatch.setattr(mod, "resolve_repo_path", lambda repo: tmp_path / "src")
    monkeypatch.setattr(mod, "sh", lambda args, cwd=None, check=True: "deadbeef")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w"):
        pass
    seen: list[float | None] = []

    def fake_run(cmd, **kw):
        seen.append(kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, stdout=buf.getvalue(), stderr=b"")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    mod.snapshot(SimpleNamespace(name="r", branch="dev"), tmp_path / "snaps")
    assert seen and all(t is not None and t > 0 for t in seen)


def test_a_branch_that_looks_like_an_option_is_not_one(tmp_path: Path, monkeypatch) -> None:
    mod = _load(monkeypatch)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "dev")
    src = tmp_path / "src"
    _git(tmp_path, "clone", "-q", str(upstream), str(src))
    monkeypatch.setattr(mod, "resolve_repo_path", lambda repo: src)
    ran = tmp_path / "ran"
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):  # git: no such branch
        mod.snapshot(SimpleNamespace(name="r", branch=f"--upload-pack=touch {ran};"), tmp_path / "snaps")
    assert not ran.exists()
