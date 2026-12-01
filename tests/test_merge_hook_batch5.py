"""merge_hook (#285): a merge refresh fetches into the validate cache and never writes the mirror, audits the
merged code, and reports a merge it couldn't reach as not audited. Range edge cases: a mirror that already
had the merge, or sits on rewritten history, is not where the merge started."""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor.contracts import Finding
from auditor.merge_hook import MergeEvent, run_merge_refresh


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, text: str) -> str:
    (repo / "f.py").write_text(text, encoding="utf-8")
    _git(repo, "add", "f.py")
    _git(repo, "commit", "-q", "-m", text.strip())
    return _git(repo, "rev-parse", "HEAD")


def _snapshot(root: Path) -> str:
    """Every path, mode and content under *root*: any write to the mirror changes it."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in sorted(os.walk(root)):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            h.update(str(p.relative_to(root)).encode())
            h.update(oct(p.lstat().st_mode).encode())
            if p.is_file() and not p.is_symlink():
                h.update(p.read_bytes())
    return h.hexdigest()


def _set_writable(root: Path, writable: bool) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        for p in [Path(dirpath), *(Path(dirpath) / n for n in [*dirnames, *filenames])]:
            if p.is_symlink():
                continue
            mode = p.stat().st_mode
            p.chmod(mode | stat.S_IWUSR if writable else mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An upstream repo on ``dev``, a mirror cloned from it (made read-only, as in the audit-api container),
    and the merge hook's collaborators recorded instead of run."""
    import auditor.agent_pack as ap
    import auditor.config as config
    import auditor.diff_auditor as da
    import auditor.repo_resolver as rr

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "dev")
    _git(upstream, "config", "user.email", "t@example.com")
    _git(upstream, "config", "user.name", "t")
    base = _commit(upstream, "x = 0\n")
    mirror = tmp_path / "mirrors" / "r"
    subprocess.run(["git", "clone", "-q", "-b", "dev", str(upstream), str(mirror)], check=True)

    monkeypatch.setenv("AI_AUDIT_MERGE_BRANCH", "dev")
    monkeypatch.setenv("AI_AUDIT_VALIDATE_GIT_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="r", path=str(mirror), provider="local",
                                                                       subpath="")],
                                                output_dir=str(tmp_path / "out")))
    monkeypatch.setattr(rr, "resolve_repo_path", lambda cfg: Path(cfg.path))
    monkeypatch.setattr(ap, "pack_rag_ingest_enabled", lambda _x=None: False)
    monkeypatch.setattr(ap, "emit_world_model_packs", lambda **kw: [])

    rec: dict[str, Any] = {"ranges": [], "audits": [], "packs": []}
    real_diff = da.get_diff_between_refs

    def diff(path, b, a="HEAD", **kw):
        rec["ranges"].append((b, a))
        return real_diff(path, b, a, **kw)

    def audit(cfg, diff_text):
        tree = Path(cfg.path)
        rec["audits"].append({"tree": tree, "code": (tree / "f.py").read_text(encoding="utf-8"), "diff": diff_text})
        finding = Finding(id="f1", type="bug", severity="MEDIUM", repo="r", file_path=str(tree / "f.py"), line=1,
                          title="t", description="d", evidence="e", recommendation="r", source="llm")
        return SimpleNamespace(findings=[finding], impact=SimpleNamespace(directly_changed=frozenset({"f.py"}),
                                                                          transitively_affected=frozenset()))

    def emit(findings, **kw):
        rec["packs"].extend(ap.build_pack_from_finding(f, repo_path=kw["repo_path"], code_root=kw.get("code_root", ""))
                            for f in findings)
        return rec["packs"]

    monkeypatch.setattr(da, "get_diff_between_refs", diff)
    monkeypatch.setattr(da, "run_diff_audit", audit)
    monkeypatch.setattr(ap, "emit_packs_from_findings", emit)
    yield SimpleNamespace(upstream=upstream, mirror=mirror, base=base, rec=rec)
    _set_writable(mirror, True)


def test_a_merge_is_audited_from_the_cache_and_the_mirror_is_never_written(world) -> None:
    """#285: the refresh synced the read-only mirror, failed, and audited nothing. Now the merge is fetched
    into the cache, its whole range is diffed there, and the code audited is the merged code."""
    _commit(world.upstream, "x = 1\n")
    merged = _commit(world.upstream, "x = 2  # merged\n")
    _set_writable(world.mirror, False)
    before = _snapshot(world.mirror)

    out = run_merge_refresh(MergeEvent(repo="r", before="", after=merged), sync_mirror=True)

    assert out["ok"] is True and out["audited"] is True, out
    assert out["fetch"]["source"] == "fetched"
    assert world.rec["ranges"] == [(world.base, merged)]  # from the mirror's tip: both merged commits
    assert "+x = 2  # merged" in world.rec["audits"][0]["diff"]
    assert world.rec["audits"][0]["code"] == "x = 2  # merged\n"  # the merge commit, not the mirror's tree
    pack = world.rec["packs"][0]
    assert pack.location["file_path"] == str(world.mirror / "f.py")  # named in the mirror, like nightly packs
    assert "merged" in pack.location["code_snippet"]  # quoted from the merged code
    assert _snapshot(world.mirror) == before
    assert _git(world.mirror, "rev-parse", "HEAD") == world.base
    assert not world.rec["audits"][0]["tree"].exists()  # the export is cleaned up


def test_a_merge_that_cannot_be_reached_is_not_audited(world) -> None:
    missing = "ab" * 20
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=missing), sync_mirror=True)
    assert out["ok"] is False and out["audited"] is False
    assert "not found" in out["error"] and out["findings"] == 0
    assert "not audited" in out["message"]
    assert world.rec["ranges"] == [] and world.rec["audits"] == []


def test_a_fetch_within_the_ttl_is_redone_for_a_newer_merge(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A validate_patch fetch a few seconds before the merge leaves a cached dev without it."""
    from auditor.validate_base import resolve_base

    monkeypatch.setenv("AI_AUDIT_VALIDATE_FETCH_TTL_S", "3600")
    assert resolve_base(world.mirror).source == "fetched"
    merged = _commit(world.upstream, "x = 5\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=merged), sync_mirror=True)
    assert out["ok"] is True, out
    assert world.rec["ranges"] == [(world.base, merged)]


def test_a_mirror_that_already_has_the_merge_falls_back_to_the_parent(world) -> None:
    merged = _commit(world.upstream, "x = 1\n")
    _git(world.mirror, "pull", "-q", "--ff-only")  # the nightly sync got there first
    out = run_merge_refresh(MergeEvent(repo="r", before="", after=merged), sync_mirror=True)
    assert world.rec["ranges"] == [(world.base, merged)]
    assert out["ok"] is True


def test_a_mirror_tip_off_the_new_history_falls_back_to_the_parent(world) -> None:
    """An upstream rewrite since the nightly sync: the mirror's tip is not an ancestor of the merge, and a diff
    from it would audit the rewritten history, code the merge never touched."""
    old_tip = _commit(world.upstream, "x = 1  # later rewritten away\n")
    _git(world.mirror, "pull", "-q", "--ff-only")
    _git(world.upstream, "reset", "-q", "--hard", world.base)
    parent = _commit(world.upstream, "x = 2\n")
    merged = _commit(world.upstream, "x = 3\n")
    out = run_merge_refresh(MergeEvent(repo="r", before="", after=""), sync_mirror=True)
    assert world.rec["ranges"] == [(parent, merged)]  # not (old_tip, merged)
    assert out["fetch"]["mirror_tip_not_ancestor"] == old_tip
