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
    """Every path, mode and content under *root*, directories and symlink targets too: any write to the mirror
    changes it."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in sorted(os.walk(root)):
        for name in sorted(dirnames + filenames):
            p = Path(dirpath) / name
            h.update(str(p.relative_to(root)).encode() + b"\0" + oct(p.lstat().st_mode).encode() + b"\0")
            if p.is_symlink():
                h.update(os.readlink(p).encode())
            elif p.is_file():
                h.update(p.read_bytes())
            h.update(b"\0")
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

    rec: dict[str, Any] = {"ranges": [], "audits": [], "packs": [], "world": []}
    real_diff = da.get_diff_between_refs

    def diff(path, b, a="HEAD", **kw):
        rec["ranges"].append((b, a))
        return real_diff(path, b, a, **kw)

    rec["blind"] = set()  # file names the model can't review (budget spent, backend down)

    class FakeLLM:  # the real diff audit, with the model call recorded instead of made
        def __init__(self, **_kw: Any) -> None:
            self.unreviewed_files: set[str] = set()

        def analyze_code(self, unit, repo_path: str = ""):
            if Path(unit.file_path).name in rec["blind"]:
                self.unreviewed_files.add(unit.file_path)
                return []
            rec["audits"].append({"file_path": unit.file_path, "code": unit.raw_text, "repo_path": repo_path})
            return [Finding(id="f1", type="bug", severity="MEDIUM", repo="r", file_path=unit.file_path, line=1,
                            title="t", description="d", evidence="e", recommendation="r", source="llm")]

    def emit(findings, **kw):
        rec["packs"].extend(ap.build_pack_from_finding(f, repo_path=kw["repo_path"], code_root=kw.get("code_root", ""))
                            for f in findings)
        rec["code_root"] = Path(kw["code_root"])
        return rec["packs"]

    def world(**kw):
        tree = Path(kw["code_roots"]["r"])
        rec["world"].append({"code": (tree / "f.py").read_text(encoding="utf-8"), "run_id": kw["run_id"]})
        return []

    monkeypatch.setattr(da, "get_diff_between_refs", diff)
    monkeypatch.setattr(da, "LLMClient", FakeLLM)
    monkeypatch.setattr(da, "run_static_checks_on_files", lambda *a, **kw: [])
    monkeypatch.setattr(da, "build_repo_briefing", lambda *a, **kw: "")
    monkeypatch.setattr(ap, "emit_packs_from_findings", emit)
    monkeypatch.setattr(ap, "emit_world_model_packs", world)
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
    audit = world.rec["audits"][0]
    assert "x = 2  # merged" in audit["code"]  # the merge commit, not the mirror's tree
    # named as the nightly scan names it: the prompt and the review cache key never see the export
    assert audit["file_path"] == str(world.mirror / "f.py") and audit["repo_path"] == str(world.mirror)
    pack = world.rec["packs"][0]
    assert pack.location["file_path"] == str(world.mirror / "f.py")
    assert "merged" in pack.location["code_snippet"]  # quoted from the merged code
    assert world.rec["world"] == [{"code": "x = 2  # merged\n", "run_id": out["run_id"]}]  # the merged code
    assert _snapshot(world.mirror) == before
    assert _git(world.mirror, "rev-parse", "HEAD") == world.base
    assert not world.rec["code_root"].exists()  # the export is cleaned up


def test_a_merge_that_cannot_be_reached_is_not_audited(world) -> None:
    missing = "ab" * 20
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=missing), sync_mirror=True)
    assert out["ok"] is False and out["audited"] is False
    assert "not found" in out["error"] and out["findings"] == 0
    assert "not audited" in out["message"]
    assert world.rec["ranges"] == [] and world.rec["audits"] == []
    assert world.rec["world"] == []  # the world pack is not rebuilt from the unsynced mirror


def test_an_audited_merge_runs_its_after_audit_step_and_an_unaudited_one_does_not(world) -> None:
    """A pack a merge fixed by the way closes when the merge is audited, not at the next nightly GC."""
    calls: list[dict] = []

    def after(out, repo, **kw):
        calls.append({"repo": repo, **kw})
        return {"closed": 1}

    merged = _commit(world.upstream, "x = 2  # merged\n")
    out = run_merge_refresh(MergeEvent(repo="r", before="", after=merged), sync_mirror=True, after_audit=after)
    assert out["audited"] is True and out["pack_gc"] == {"closed": 1} and [c["repo"] for c in calls] == ["r"]
    assert calls[0]["sha"] == merged and calls[0]["git_dir"] is not None  # the fetched merge, not the mirror's dev

    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after="ab" * 20), sync_mirror=True,
                            after_audit=after)
    assert out["audited"] is False and out["pack_gc"] == {} and len(calls) == 1
    assert run_merge_refresh(MergeEvent(repo="r", before="", after=merged), sync_mirror=True)["pack_gc"] == {}


def test_the_api_scheduler_runs_pack_gc_after_each_audited_merge() -> None:
    from auditor import audit_api, pack_gc

    assert audit_api.merge_scheduler().after_audit is pack_gc.after_merge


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


def test_no_merge_commit_named_fetches_the_tip_now(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """``merge-refresh --now`` with no SHAs: a cache fetched within the TTL would make an old tip "the merge"."""
    from auditor.validate_base import resolve_base

    monkeypatch.setenv("AI_AUDIT_VALIDATE_FETCH_TTL_S", "3600")
    assert resolve_base(world.mirror).source == "fetched"
    merged = _commit(world.upstream, "x = 6\n")
    out = run_merge_refresh(MergeEvent(repo="r", before="", after=""), sync_mirror=True)
    assert out["ok"] is True and out["after"] == merged, out


def test_no_merge_commit_named_and_no_fetch_is_not_audited(world, tmp_path: Path) -> None:
    import shutil

    _commit(world.upstream, "x = 7\n")
    shutil.move(str(world.upstream), str(tmp_path / "gone"))  # the fetch fails
    out = run_merge_refresh(MergeEvent(repo="r", before="", after=""), sync_mirror=True)
    assert out["ok"] is False and "could not fetch" in out["error"]
    assert world.rec["audits"] == [] and world.rec["world"] == []


def test_a_force_pushed_before_falls_back_to_the_parent(world) -> None:
    """A push's ``before`` after a force-push is the overwritten tip: diffing from it crosses the rewrite."""
    overwritten = _commit(world.upstream, "x = 1  # force-pushed away\n")
    _git(world.mirror, "fetch", "-q")  # the overwritten tip is known locally
    _git(world.upstream, "reset", "-q", "--hard", world.base)
    parent = _commit(world.upstream, "x = 2\n")
    merged = _commit(world.upstream, "x = 3\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=overwritten, after=merged), sync_mirror=True)
    assert world.rec["ranges"] == [(parent, merged)]
    assert out["fetch"]["before_not_ancestor"] == overwritten


def test_a_file_a_scanner_could_not_analyse_is_reported_and_the_merge_is_still_audited(world, monkeypatch) -> None:
    """A per-file scanner warning is listed (named as the mirror names the file) for a person to triage; unlike a
    failed scanner it doesn't make the merge's static scan incomplete."""
    import auditor.diff_auditor as da
    import auditor.static_tools as st

    def static(repo, files, root=None, exclude=()):
        st._warn_files("semgrep", [(str(Path(root) / "f.py"), "Syntax error: could not parse")])
        return []

    monkeypatch.setattr(da, "run_static_checks_on_files", static)
    merged = _commit(world.upstream, "x = 1\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=merged), sync_mirror=True)
    assert out["ok"] is True and out["audited"] is True and out["static_failures"] == [], out
    assert out["static_warnings"] == [{"tool": "semgrep", "file": str(world.mirror / "f.py"),
                                       "message": "Syntax error: could not parse"}]
    assert "1 scanner warning(s) to triage (static_warnings)" in out["message"]
    assert "static scan incomplete" not in out["message"]


def test_a_merge_the_model_reviewed_none_of_is_not_audited(world) -> None:
    """A spent budget or a dead backend reviews nothing: silence, never a clean findings=0."""
    world.rec["blind"] = {"f.py"}
    merged = _commit(world.upstream, "x = 1\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=merged), sync_mirror=True)
    assert out["ok"] is False and "couldn't review 1 of the 1 changed file(s) with code to review" in out["error"]
    assert out["unreviewed_files"] == [str(world.mirror / "f.py")]
    assert world.rec["world"] == [] and world.rec["packs"] == []  # nothing emitted on silence


def test_a_reviewed_importer_does_not_hide_an_unreviewed_change(world) -> None:
    """The importers of a changed file are mostly cached reviews: they must not make the merge look audited."""
    (world.upstream / "g.py").write_text("from f import x\n\n\ndef y():\n    return x\n", encoding="utf-8")
    _git(world.upstream, "add", "g.py")
    start = _commit(world.upstream, "x = 0  # g imports me\n")
    _git(world.mirror, "pull", "-q", "--ff-only")
    world.rec["blind"] = {"f.py"}
    merged = _commit(world.upstream, "x = 1\n\n\ndef z():\n    return 2\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=start, after=merged), sync_mirror=True)
    assert any(a["file_path"].endswith("g.py") for a in world.rec["audits"]), world.rec["audits"]  # importer reviewed
    assert out["ok"] is False and "changed file" in out["error"]
    assert world.rec["packs"] == [] and world.rec["world"] == []


def test_an_ancestry_check_git_cannot_answer_is_not_audited(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A timeout or a missing object is not "not an ancestor": narrowing the range on it audits less, quietly."""
    import auditor.merge_hook as mh

    merged = _commit(world.upstream, "x = 1\n")
    monkeypatch.setattr(mh, "_is_ancestor", lambda *a: None)
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=merged), sync_mirror=True)
    assert out["ok"] is False and "could not check" in out["error"]
    assert world.rec["ranges"] == []


def test_is_ancestor_tells_no_from_unknown(world) -> None:
    from auditor.merge_hook import _is_ancestor

    merged = _commit(world.upstream, "x = 1\n")
    _git(world.mirror, "fetch", "-q")
    git_dir = world.mirror / ".git"
    assert _is_ancestor(git_dir, world.base, merged) is True
    assert _is_ancestor(git_dir, merged, world.base) is False
    # a commit the repository lacks while it holds the newer one's history: a definite no
    assert _is_ancestor(git_dir, "ef" * 20, merged) is False
    assert _is_ancestor(git_dir, "ef" * 20, "fe" * 20) is None  # neither is there: git can't say


def test_a_merge_with_no_parent_to_start_from_is_not_audited(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A parent that doesn't resolve (a git error, a timeout) on a commit that has one: "empty diff" would
    read as a clean merge. (A root commit has none, and is diffed from the empty tree.)"""
    import auditor.merge_hook as mh

    merged = _commit(world.upstream, "x = 1\n")
    real = mh._git_rev
    monkeypatch.setattr(mh, "_git_rev", lambda path, rev="HEAD", **kw: "" if rev.endswith("~1") else real(path, rev, **kw))
    # a redelivered push names the merge itself, so the range must start at its parent
    out = run_merge_refresh(MergeEvent(repo="r", before=merged, after=merged), sync_mirror=True)
    assert out["ok"] is False and "could not find where the merge" in out["error"]
    assert world.rec["world"] == []


def test_a_force_pushed_before_never_fetched_falls_back_to_the_parent(world) -> None:
    """The overwritten tip never reached the cache or the mirror: it is not an ancestor, not an unknown."""
    overwritten = "9" * 40
    parent = _commit(world.upstream, "x = 2\n")
    merged = _commit(world.upstream, "x = 3\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=overwritten, after=merged), sync_mirror=True)
    assert out["ok"] is True, out
    assert world.rec["ranges"] == [(parent, merged)]
    assert out["fetch"]["before_not_ancestor"] == overwritten


def test_a_new_repos_first_push_is_diffed_from_the_empty_tree(world) -> None:
    from auditor.merge_hook import _ZERO_SHA

    out = run_merge_refresh(MergeEvent(repo="r", before=_ZERO_SHA, after=world.base), sync_mirror=True)
    assert out["ok"] is True, out
    assert world.rec["ranges"] == [(_ZERO_SHA, world.base)]
    assert world.rec["audits"]  # the whole first tree is reviewed


def test_a_short_sha_for_the_merge_itself_is_not_an_empty_diff(world) -> None:
    merged = _commit(world.upstream, "x = 1\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=merged[:10].upper(), after=merged), sync_mirror=True)
    assert world.rec["ranges"] == [(world.base, merged)]  # the commit is the merge: its parent starts it
    assert out["ok"] is True


def test_an_import_line_change_reviews_the_units_that_use_it(world) -> None:
    """A change to an import line leaves no changed unit: the file's units naming what it changed are
    reviewed (not every importer of the file), and their going unreviewed means nothing was audited."""
    (world.upstream / "g.py").write_text("from f import x\n\n\ndef y():\n    return x\n", encoding="utf-8")
    _git(world.upstream, "add", "g.py")
    body = "\n\n\n\n\n\n\ndef x():\n    return sys.argv\n"
    start = _commit(world.upstream, "import os" + body)
    world.rec["blind"] = {"f.py"}
    merged = _commit(world.upstream, "import sys" + body)  # an import line, far from any def
    out = run_merge_refresh(MergeEvent(repo="r", before=start, after=merged), sync_mirror=True)
    reviewed = {Path(a["file_path"]).name for a in world.rec["audits"]}
    # f.py's x() (it uses sys) went to the blind model; g.py calls x, which didn't change
    assert reviewed == set(), world.rec["audits"]
    assert out["ok"] is False and "changed file" in out["error"], out
    assert world.rec["packs"] == [] and world.rec["world"] == []


def test_an_ambiguous_short_before_is_unknown_not_a_no(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """An ambiguous short prefix returns None (unknown), not False (no)."""
    from auditor.merge_hook import _is_ancestor

    merged = _commit(world.upstream, "x = 1\n")
    _git(world.mirror, "fetch", "-q")
    git_dir = world.mirror / ".git"
    assert _is_ancestor(git_dir, "ef" * 20, merged) is False

    c1 = _commit(world.upstream, "c1\n")
    prefix = c1[:7]
    import auditor.validate_base
    original_git_fn = auditor.validate_base._git
    def mock_git(*args, **kwargs):
        if "merge-base" in args and "--is-ancestor" in args:
            return SimpleNamespace(returncode=128, stdout="", stderr="ambiguous argument")
        return original_git_fn(*args, **kwargs)

    monkeypatch.setattr(auditor.validate_base, "_git", mock_git)

    assert _is_ancestor(git_dir, prefix, merged) is None


def test_a_not_found_short_before_is_unknown_not_a_no(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A short sha the repository can't find returns None (unknown)."""
    from auditor.merge_hook import _is_ancestor

    merged = _commit(world.upstream, "x = 1\n")
    _git(world.mirror, "fetch", "-q")
    git_dir = world.mirror / ".git"
    assert _is_ancestor(git_dir, "efefefe", merged) is None  # a short sha it can't find: unknown


def test_a_shallow_boundary_is_not_a_root(tmp_path: Path, world) -> None:
    from auditor.merge_hook import _is_root_commit

    merged = _commit(world.upstream, "x = 1\n")
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", "dev", f"file://{world.upstream}", str(shallow)],
                   check=True)
    assert _is_root_commit(shallow / ".git", merged) is False
    assert _is_root_commit(world.upstream / ".git", world.base) is True


def test_a_subdirectory_repo_never_diffs_a_sibling_with_the_same_prefix(tmp_path: Path) -> None:
    """git's --relative is a string prefix: --relative=sub also took subway/b.py, printed as way/b.py."""
    from auditor.diff_auditor import get_diff_between_refs

    repo = tmp_path / "top"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    for d in ("sub", "subway"):
        (repo / d).mkdir()
        (repo / d / "a.py").write_text("x = 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    one = _git(repo, "rev-parse", "HEAD")
    for d in ("sub", "subway"):
        (repo / d / "a.py").write_text(f"x = 1  # {d}\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "two")
    two = _git(repo, "rev-parse", "HEAD")

    for prefix in ("sub", "sub/"):
        diff = get_diff_between_refs(repo, one, two, relative=prefix)
        assert "# sub\n" in diff and "subway" not in diff and "way/" not in diff, diff


def test_a_tar_error_exporting_the_merge_is_not_audited(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """export_tree re-raises tarfile's own errors (a member data_filter refuses); they are not a crash."""
    import tarfile

    import auditor.validate_base as vb

    merged = _commit(world.upstream, "x = 1\n")

    def refuse(*_a, **_kw):
        raise tarfile.TarError("member leaves the tree")

    monkeypatch.setattr(vb, "export_tree", refuse)
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=merged), sync_mirror=True)
    assert out["ok"] is False and out["audited"] is False and "export of" in out["error"], out
    assert world.rec["packs"] == [] and world.rec["world"] == []


def test_a_merge_pack_suggests_the_checks_the_merged_code_declares(tmp_path: Path) -> None:
    """The mirror isn't synced before a refresh: a project the merge adds is read from the export."""
    import json

    from auditor.agent_pack import build_pack_from_finding

    mirror, tree = tmp_path / "mirror", tmp_path / "export"
    mirror.mkdir()
    (tree / "web" / "src").mkdir(parents=True)
    (tree / "web" / "src" / "x.ts").write_text("export const x = 1\n", encoding="utf-8")
    (tree / "web" / "package.json").write_text(json.dumps({"scripts": {"typecheck": "tsc --noEmit"}}),
                                               encoding="utf-8")
    f = Finding(id="f1", type="bug", severity="MEDIUM", repo="r", file_path=str(mirror / "web" / "src" / "x.ts"),
                line=1, title="t", description="d", evidence="e", recommendation="r", source="llm")
    pack = build_pack_from_finding(f, repo_path=mirror, code_root=tree)
    cmds = pack.verification["suggested_test_commands"]
    assert any("npm" in c and "typecheck" in c for c in cmds), cmds


def test_a_merge_pack_reads_the_export_for_a_path_under_a_symlinked_mirror(tmp_path: Path) -> None:
    """The mirror is reached through a symlink (the argus-core alias) but the finding names the real
    path: it still maps into the export, so the snippet is the merged code (#fd207307d1)."""
    from auditor.agent_pack import build_pack_from_finding

    real, tree = tmp_path / "real", tmp_path / "export"
    (real / "pkg").mkdir(parents=True)
    (real / "pkg" / "m.py").write_text("old = 1\n", encoding="utf-8")
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "m.py").write_text("merged = 2\n", encoding="utf-8")
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    f = Finding(id="f1", type="bug", severity="LOW", repo="r", file_path=str(real / "pkg" / "m.py"),
                line=1, title="t", description="d", evidence="e", recommendation="r", source="llm")
    pack = build_pack_from_finding(f, repo_path=alias, code_root=tree)
    assert "merged = 2" in pack.location["code_snippet"], pack.location


def test_a_failed_scanner_names_files_as_the_mirror_does_not_as_the_discarded_copy(world, monkeypatch) -> None:
    """pack-ai-code-auditor-01da88e345: findings and warnings were renamed from the temporary export to the
    mirror, a failure's text (the tool's stderr) was not."""
    import auditor.diff_auditor as da
    import auditor.static_tools as st

    roots = []

    def static(repo, files, root=None, exclude=()):
        roots.append(str(root))
        st.record_failure("semgrep", "exit 2", f"could not read {Path(root) / 'f.py'}")
        return []

    monkeypatch.setattr(da, "run_static_checks_on_files", static)
    merged = _commit(world.upstream, "x = 1\n")
    out = run_merge_refresh(MergeEvent(repo="r", before=world.base, after=merged), sync_mirror=True)
    assert roots and roots[0] != str(world.mirror)
    assert out["static_failures"] == [f"semgrep: exit 2: could not read {world.mirror / 'f.py'}"], out
