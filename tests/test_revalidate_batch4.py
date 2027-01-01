"""revalidate: rebase merges, the fix_patch contract, malformed packs, since filtering (batch 4)."""
from __future__ import annotations

from pathlib import Path

import yaml

from auditor import revalidate as rv
from tests.test_revalidate import _commit, _git, _pack, _repo


# --- cc69cbad7b: a rebase-merged PR's patch covers all of its commits ----------------------------

def _rebase_merged(tmp_path: Path, *, squash_subject: bool = False):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n", "app/other.py": "X = 1\n"}, "init")
    base = _git(repo, "rev-parse", "HEAD")
    # What GitHub's "rebase and merge" leaves on dev: the PR's commits replayed in a line.
    c1 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix calc")
    c2 = _commit(repo, {"tests/test_calc.py": "def test_add():\n    pass\n"},
                 "Fix calc (#7)" if squash_subject else "add test")
    pr = {"merge_sha": c2, "commit_shas": ["a" * 40, "b" * 40], "number": 7, "url": "u",
          "pack_ids": ["pack-a"], "merged_at": "2026-11-17T10:00:00Z"}
    return repo, pr, base, c1


def test_rebase_merge_takes_the_base_before_every_pr_commit(tmp_path) -> None:
    repo, pr, base, _ = _rebase_merged(tmp_path)
    got_base, patch, files = rv.fix_patch(repo / ".git", pr, "app/calc.py")
    assert got_base == base
    assert "+    return a + b" in patch
    # The original shas aren't in the cache; the rebased commits that touched the file are used.
    assert files == ["app/calc.py"]


def test_squash_subject_keeps_the_first_parent_base(tmp_path) -> None:
    repo, pr, _, c1 = _rebase_merged(tmp_path, squash_subject=True)
    got_base, _, _ = rv.fix_patch(repo / ".git", pr, "tests/test_calc.py")
    assert got_base == c1


def test_edited_squash_subject_is_not_read_as_a_rebase(tmp_path) -> None:
    """A multi-commit PR squashed under a custom subject (the ``(#N)`` suffix edited away) is not a
    rebase. The N first-parent commits behind the squash are unrelated dev history."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n"}, "init")
    _commit(repo, {"app/other.py": "X = 1\n"}, "unrelated")
    _git(repo, "checkout", "-qb", "fix")
    c1 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix calc")
    c2 = _commit(repo, {"tests/test_calc.py": "def test_add():\n    pass\n"}, "add test")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "-q", "--squash", "fix")
    _git(repo, "commit", "-qm", "Fix calc")  # title edited: GitHub's (#7) suffix is gone
    pr = {"merge_sha": _git(repo, "rev-parse", "HEAD"), "commit_shas": [c1, c2], "number": 7, "url": "u",
          "pack_ids": ["pack-a"], "merged_at": "2026-11-17T10:00:00Z"}

    # unknown, not a base walked back into "init" with the unrelated commit taken as the PR's
    assert rv.fix_patch(repo / ".git", pr, "app/calc.py") == ("", "", [])


def test_rebase_with_cached_originals_still_takes_the_replayed_base(tmp_path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n"}, "init")
    _git(repo, "checkout", "-qb", "fix")
    c1 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix calc")
    c2 = _commit(repo, {"tests/test_calc.py": "def test_add():\n    pass\n"}, "add test")
    _git(repo, "checkout", "-q", "dev")
    base = _commit(repo, {"app/other.py": "X = 1\n"}, "dev moves")
    _git(repo, "cherry-pick", c1, c2)
    pr = {"merge_sha": _git(repo, "rev-parse", "HEAD"), "commit_shas": [c1, c2], "number": 7, "url": "u"}

    got_base, patch, files = rv.fix_patch(repo / ".git", pr, "app/calc.py")
    assert got_base == base and files == ["app/calc.py"]
    assert "+    return a + b" in patch and "other.py" not in patch


# --- 02f35c92bf: a PR that doesn't touch the path returns ("", "", []) ---------------------------

def test_untouched_path_returns_the_documented_empty_triple(tmp_path) -> None:
    repo, pr, _ = _repo(tmp_path)
    assert rv.fix_patch(repo / ".git", pr, "app/missing.py") == ("", "", [])


# --- 2569495239 / 082c040f53: one bad pack never aborts the scan ---------------------------------

def test_an_undecodable_pack_is_skipped(tmp_path) -> None:
    out = tmp_path / "reports"
    _pack(out, "pack-good", "unverified")
    (out / "agent_packs" / "pack-latin1.yaml").write_bytes(b"status: unverified\nnote: caf\xe9\n")
    assert [c.pack_id for c in rv.candidates(out)] == ["pack-good"]


def test_non_mapping_packs_and_fields_are_skipped(tmp_path) -> None:
    out = tmp_path / "reports"
    _pack(out, "pack-good", "unverified")
    d = out / "agent_packs"
    (d / "pack-list.yaml").write_text(yaml.safe_dump(["a", "b"]))
    (d / "pack-scalar.yaml").write_text("just a string\n")
    (d / "pack-nested.yaml").write_text(yaml.safe_dump({
        "work_item_id": "pack-nested", "kind": "nightly", "status": "unverified", "repo": "r",
        "verification": "x", "location": {"file_path": "/m/r/app/calc.py"},
        "status_history": ["oops", {"at": "2026-11-01T00:00:00Z"}]}))
    got = {c.pack_id: c for c in rv.candidates(out)}
    assert set(got) == {"pack-good", "pack-nested"}
    assert got["pack-nested"].since == "2026-11-01T00:00:00Z"


# --- 5330583458: since honours its offset and separator ------------------------------------------

def _prs():
    return [{"repo": "r", "merge_sha": "m1", "url": "early", "merged_at": "2026-11-17T09:30:00Z"},
            {"repo": "r", "merge_sha": "m2", "url": "late", "merged_at": "2026-11-17T10:30:00Z"}]


def test_since_with_an_offset_is_compared_in_utc() -> None:
    # 12:00+02:00 is 10:00Z: only the 10:30Z PR follows it.
    c = rv.Candidate("p", "r", "app/calc.py", "unverified", "", since="2026-11-17T12:00:00+02:00")
    assert [pr["url"] for _, pr in rv.prs_for(c, {}, _prs())] == ["late"]
    c.since = "2026-11-17T08:00:00-02:00"  # 10:00Z
    assert [pr["url"] for _, pr in rv.prs_for(c, {}, _prs())] == ["late"]


def test_since_with_a_space_separator() -> None:
    c = rv.Candidate("p", "r", "app/calc.py", "unverified", "", since="2026-11-17 10:00:00+00:00")
    assert [pr["url"] for _, pr in rv.prs_for(c, {}, _prs())] == ["late"]


def test_unparseable_since_disables_agent_prs() -> None:
    c = rv.Candidate("p", "r", "app/calc.py", "unverified", "", since="not-a-timestamp")
    # Named PRs should still be returned, but unparseable since should treat it as error (no agent PRs / no candidates matching time filter)
    named_pr = {"repo": "r", "merge_sha": "m1", "url": "named-url", "merged_at": "2026-11-17T09:30:00Z"}
    named = {"p": [named_pr]}
    assert rv.prs_for(c, named, _prs()) == [("named", named_pr)]
    assert rv.prs_for(c, {}, _prs()) == []


# --- eb8f1ff150: a file name is a literal path, never a glob over others -------------------------

def test_a_glob_character_in_a_file_name_matches_only_that_file(tmp_path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/x1.py": "A = 1\n"}, "init")
    merge = _commit(repo, {"app/x1.py": "A = 2\n", "app/x[12].py": "B = 1\n"}, "fix")
    pr = {"merge_sha": merge, "commit_shas": [], "number": 3, "url": "u", "pack_ids": ["pack-a"]}
    _, patch, files = rv.fix_patch(repo / ".git", pr, "app/x[12].py")
    assert files == ["app/x[12].py"]
    assert "B = 1" in patch and "A = 2" not in patch  # x1.py isn't in the fix: the glob didn't reach it


# --- 2cd3d36867: a chain holding the PR's commits in another order is not a replay -----------------

def test_rebase_chain_in_another_order_is_not_a_replay(tmp_path) -> None:
    """A rebase merge replays the PR's commits in their order. The same commits landed in the
    reverse order are a different series, so the walk back is unknown, not the PR's base."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n"}, "init")
    _git(repo, "checkout", "-qb", "fix")
    c1 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix calc")
    c2 = _commit(repo, {"tests/test_calc.py": "def test_add():\n    pass\n"}, "add test")
    _git(repo, "checkout", "-q", "dev")
    _commit(repo, {"app/other.py": "X = 1\n"}, "dev moves")
    _git(repo, "cherry-pick", c2, c1)  # the PR's commits, landed newest first
    pr = {"merge_sha": _git(repo, "rev-parse", "HEAD"), "commit_shas": [c1, c2], "number": 7, "url": "u"}

    assert rv.fix_patch(repo / ".git", pr, "app/calc.py") == ("", "", [])
