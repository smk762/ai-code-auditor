"""Mirror sync: fast-forward, reset after an upstream rewrite, never lose unique local work."""
from __future__ import annotations

import subprocess
from pathlib import Path

from conductor.mirrors import _sync_mirror_item, checkout_scan_branch, fetch_repo

ENV_CFG = ["-c", "user.email=t@example.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *ENV_CFG, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).write_text(text)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-qm", msg)
    return _git(cwd, "rev-parse", "HEAD")


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    """origin (bare) with dev: base → a → b; a mirror clone at b; a second clone to rewrite upstream."""
    remote, mirror, other = tmp_path / "remote.git", tmp_path / "mirror", tmp_path / "other"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "dev", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True, capture_output=True)
    _git(other, "checkout", "-q", "-b", "dev")
    _commit(other, "base.txt", "base\n", "base")
    _commit(other, "a.txt", "a\n", "a")
    _commit(other, "b.txt", "b\n", "b")
    _git(other, "push", "-q", "origin", "dev")
    subprocess.run(["git", "clone", "-q", "-b", "dev", str(remote), str(mirror)], check=True, capture_output=True)
    return mirror, other


def _rewrite_upstream(other: Path) -> None:
    """Squash a+b into one commit and add a new one: same work, new hashes."""
    _git(other, "reset", "-q", "--soft", "HEAD~2")
    _git(other, "commit", "-qm", "a+b squashed")
    _commit(other, "c.txt", "c\n", "c")
    _git(other, "push", "-q", "-f", "origin", "dev")


def test_rewritten_upstream_resets_and_keeps_backup_and_stash(tmp_path: Path) -> None:
    mirror, other = _setup(tmp_path)
    old = _git(mirror, "rev-parse", "--short=12", "HEAD")
    (mirror / "base.txt").write_text("local edit\n")  # uncommitted, like a generated AGENTS.md section
    _rewrite_upstream(other)

    res = _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev")
    assert res.ok and res.action == "fetch+reset" and res.error == ""
    assert _git(mirror, "rev-parse", "HEAD") == _git(mirror, "rev-parse", "origin/dev")
    assert (mirror / "c.txt").exists()
    assert _git(mirror, "rev-parse", "--short=12", f"backup/pre-sync-{old}") == old
    assert "before reset of dev" in _git(mirror, "stash", "list")
    _git(mirror, "stash", "pop", "-q")
    assert (mirror / "base.txt").read_text() == "local edit\n"


def test_unique_local_commit_is_never_reset(tmp_path: Path) -> None:
    mirror, other = _setup(tmp_path)
    mine = _commit(mirror, "mine.txt", "mine\n", "unpushed work")
    _rewrite_upstream(other)

    rep: dict[str, str] = {}
    assert checkout_scan_branch(mirror, "dev", report=rep) == "dev"
    assert rep == {"update": "diverged"}
    assert _git(mirror, "rev-parse", "HEAD") == mine
    assert "backup/" not in _git(mirror, "branch", "--list")
    res = _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev")
    assert res.ok and res.action == "fetch+diverged" and "left as-is" in res.error


def test_plain_fast_forward(tmp_path: Path) -> None:
    mirror, other = _setup(tmp_path)
    _commit(other, "c.txt", "c\n", "c")
    _git(other, "push", "-q", "origin", "dev")
    res = _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev")
    assert res.action == "fetch+ff" and (mirror / "c.txt").exists()


def test_failed_checkout_never_resets_the_current_branch(tmp_path: Path) -> None:
    mirror, other = _setup(tmp_path)
    _git(mirror, "checkout", "-q", "-b", "work", "HEAD~1")
    work = _commit(mirror, "b.txt", "different b\n", "work b")
    (mirror / "b.txt").write_text("dirty\n")  # blocks `git checkout dev`
    _rewrite_upstream(other)

    rep: dict[str, str] = {}
    assert checkout_scan_branch(mirror, "dev", report=rep) == "work"  # the branch still checked out, not "dev"
    assert rep["update"] == "checkout-failed" and "checkout" in rep and rep["checkout"]
    assert _git(mirror, "rev-parse", "HEAD") == work and (mirror / "b.txt").read_text() == "dirty\n"


def test_a_failed_dev_checkout_does_not_switch_to_main(tmp_path: Path) -> None:
    """main can be checked out when dev cannot. The scan must stay put, not read main."""
    mirror, other = _setup(tmp_path)
    _git(other, "branch", "main", "HEAD~1")  # before b.txt, so the untracked file does not block it
    _git(other, "push", "-q", "origin", "main")
    _git(mirror, "fetch", "-q")
    _git(mirror, "checkout", "-q", "-b", "work", "origin/main")
    (mirror / "b.txt").write_text("dirty\n")

    rep: dict[str, str] = {}
    assert checkout_scan_branch(mirror, "dev", report=rep) == "work"
    assert _git(mirror, "rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert (mirror / "b.txt").read_text() == "dirty\n"
    assert rep["update"] == "checkout-failed"


def test_rebased_upstream_is_matched_commit_by_commit(tmp_path: Path) -> None:
    """The argus-atlas case: upstream replayed the same commits with new hashes."""
    mirror, other = _setup(tmp_path)
    _git(other, "checkout", "-q", "--orphan", "new")
    _git(other, "rm", "-rqf", ".")
    _commit(other, "base.txt", "base\n", "base (new root)")
    _git(other, "cherry-pick", "dev~1", "dev")
    _git(other, "push", "-q", "-f", "origin", "new:dev")
    res = _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev")
    assert res.action == "fetch+reset"
    assert _git(mirror, "rev-parse", "HEAD") == _git(mirror, "rev-parse", "origin/dev")


def test_fast_forward_blocked_by_local_changes_is_not_a_rewrite(tmp_path: Path) -> None:
    """Upstream only moved ahead, but a local edit to a file it changes blocks `merge --ff-only`.

    That is a fast-forward (stash, then fast-forward), not an upstream rewrite: no backup branch,
    no reset, no "rewritten" log."""
    mirror, other = _setup(tmp_path)
    _commit(other, "base.txt", "upstream edit\n", "edit base")
    _git(other, "push", "-q", "origin", "dev")
    (mirror / "base.txt").write_text("local edit\n")  # like install_agent_pack_awareness.sh's AGENTS.md

    res = _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev")
    assert res.ok and res.action == "fetch+ff-stashed" and res.error == ""
    assert _git(mirror, "rev-parse", "HEAD") == _git(mirror, "rev-parse", "origin/dev")
    assert (mirror / "base.txt").read_text() == "upstream edit\n"
    assert "backup/" not in _git(mirror, "branch", "--list")
    assert "before fast-forward of dev" in _git(mirror, "stash", "list")


def _remote_moves_on(other: Path) -> str:
    """Upstream gets a new dev commit, a release tag on it, and a tag on a commit no branch holds."""
    tip = _commit(other, "c.txt", "c\n", "c")
    _git(other, "tag", "v0.2.0")
    _git(other, "checkout", "-q", "--detach")
    _commit(other, "d.txt", "d\n", "off every branch")
    _git(other, "tag", "orphan-tag")
    _git(other, "push", "-q", "origin", "dev", "v0.2.0", "orphan-tag")
    _git(other, "checkout", "-q", "dev")
    return tip


def test_fetch_repo_brings_origin_dev_and_tags_to_the_forge_and_leaves_the_work_tree(tmp_path: Path) -> None:
    """The pack loop's fetch before a repo's first session: origin/dev at the forge tip, every tag fetched, and the
    files a scan may be reading at that moment (work tree, index, local dev) exactly as they were."""
    mirror, other = _setup(tmp_path)
    head = _git(mirror, "rev-parse", "HEAD")
    (mirror / "a.txt").write_text("someone's uncommitted edit\n")
    tip = _remote_moves_on(other)
    cfg = tmp_path / "repo_mirrors.yaml"
    cfg.write_text(f"default_branch: dev\nmirrors:\n  - name: m\n    path: {mirror}\n")

    res = fetch_repo("m", cfg)
    assert res.ok and res.action == "fetch", res.error
    assert _git(mirror, "rev-parse", "origin/dev") == tip
    assert {"v0.2.0", "orphan-tag"} <= set(_git(mirror, "tag", "--list").split())
    assert _git(mirror, "rev-parse", "HEAD") == _git(mirror, "rev-parse", "dev") == head
    assert not (mirror / "c.txt").exists() and (mirror / "a.txt").read_text() == "someone's uncommitted edit\n"
    assert _git(mirror, "stash", "list") == ""

    unknown = fetch_repo("not-a-mirror", cfg)
    assert unknown.ok and unknown.action == "none"  # nothing to sync: the pre-flight has no mirror to read there


def test_fetch_repo_failing_is_a_failed_sync_and_a_left_lock_says_so(tmp_path: Path) -> None:
    mirror, other = _setup(tmp_path)
    cfg = tmp_path / "repo_mirrors.yaml"
    cfg.write_text(f"mirrors:\n  - name: m\n    path: {mirror}\n")
    _remote_moves_on(other)
    (mirror / ".git" / "refs" / "remotes" / "origin" / "dev.lock").write_text("")  # a killed fetch's leftover
    res = fetch_repo("m", cfg)
    assert not res.ok and res.action == "fetch-failed" and "lock file is left" in res.error
    assert res.cause == "lock_file"
    (mirror / ".git" / "refs" / "remotes" / "origin" / "dev.lock").unlink()
    _git(mirror, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    res = fetch_repo("m", cfg)
    assert not res.ok and res.action == "fetch-failed" and res.error and res.cause == "no_repo"


def test_a_moved_tag_moves_in_the_mirror_too(tmp_path: Path) -> None:
    mirror, other = _setup(tmp_path)
    _git(other, "tag", "nightly")
    _git(other, "push", "-q", "origin", "nightly")
    assert _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev").ok
    tip = _commit(other, "c.txt", "c\n", "c")
    _git(other, "tag", "-f", "nightly")
    _git(other, "push", "-q", "-f", "origin", "dev", "nightly")
    res = _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev")
    assert res.ok, res.error
    assert _git(mirror, "rev-parse", "nightly^{commit}") == tip


def test_a_failed_fetch_is_a_failed_sync_never_a_stale_ok(tmp_path: Path) -> None:
    mirror, _ = _setup(tmp_path)
    _git(mirror, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    res = _sync_mirror_item({"name": "m", "path": str(mirror)}, preferred="dev")
    assert not res.ok and res.action == "fetch-failed" and res.error
