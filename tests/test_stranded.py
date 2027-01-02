"""Stranded agent work (auditor/stranded.py): the Stop hook and the sweep, on real git repos with a bare origin."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from auditor import pack_awareness as pa
from auditor import stranded as st


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
                          ).stdout


def _commit(cwd: Path, name: str, text: str = "x\n") -> None:
    (cwd / name).write_text(text)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-qm", name)


@pytest.fixture(autouse=True)
def holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The hook's own count of its holds, away from the real one."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state" / "ai-audit" / "stop-holds"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout on dev with origin/dev and origin/HEAD -> dev, clean."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "dev", str(origin))
    work = tmp_path / "proj"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", "dev")
    _commit(work, "README.md")
    _git(work, "push", "-q", "-u", "origin", "dev")
    _git(work, "remote", "set-head", "origin", "dev")
    return work


def _wt(repo: Path, name: str) -> Path:
    path = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", f"feat/{name}", str(path), "origin/dev")
    return path


def _session(tmp_path: Path, *calls: dict) -> str:
    """A transcript whose assistant turns made these tool calls (inputs), plus a tool result naming everything."""
    p = tmp_path / "t.jsonl"
    lines = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": c}]}}
             for c in calls]
    # a result is what the session read, not what it did: `git worktree list` names every session's worktree
    lines.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "x",
                                                            "content": f"{tmp_path} everything everywhere"}]}})
    p.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return str(p)


def _stop(tmp_path: Path, cwd: Path, *calls: dict, **kw) -> dict:
    return {"cwd": str(cwd), "transcript_path": _session(tmp_path, *calls), **kw}


def no_pr(_path: Path, _branch: str):
    return None


def open_pr(_path: Path, _branch: str):
    return {"number": 1, "state": "OPEN", "url": "u"}


def test_a_clean_checkout_lets_the_stop_through(repo: Path, tmp_path: Path) -> None:
    assert st.hook(_stop(tmp_path, repo, {"command": f"cd {repo} && ls"}), pr_lookup=no_pr) is None


def test_an_uncommitted_change_this_session_made_blocks_the_stop_once(repo: Path, tmp_path: Path) -> None:
    (repo / "README.md").write_text("changed\n")
    payload = _stop(tmp_path, repo, {"file_path": str(repo / "README.md"), "old_string": "x", "new_string": "y"})
    answer = st.hook(payload, pr_lookup=no_pr)
    assert answer and answer["decision"] == "block" and "README.md" in answer["reason"]
    assert "/audit/house-rules" in answer["reason"] and "waiting on the user" in answer["reason"]
    # the second stop goes through, so a session waiting on its user is never trapped
    assert st.hook({**payload, "stop_hook_active": True}, pr_lookup=no_pr) is None


def test_an_editor_without_stop_hook_active_is_held_once(repo: Path, tmp_path: Path) -> None:
    """2026-12-22: Cursor runs this hook, never sends ``stop_hook_active`` and sets no loop limit. One session was
    held 458 times over a leftover file, through every "stop" its user typed."""
    wt = _wt(repo, "left")
    (wt / "crypto-plain.diff").write_text("a saved diff\n")
    call = {"file_path": str(wt / "crypto-plain.diff")}
    cursor = _stop(tmp_path, repo, call, session_id="s1", cursor_version="3", loop_count=0)
    answer = st.hook(cursor, pr_lookup=no_pr)
    assert answer and "crypto-plain.diff" in answer["reason"] and "delete it" in answer["reason"]
    assert st.hook({**cursor, "loop_count": 1}, pr_lookup=no_pr) is None
    # the user types "stop": Cursor counts from 0 again, and the same leftover must not start it over
    assert st.hook(cursor, pr_lookup=no_pr) is None
    # new work in the same session is still held, and so is another session
    (wt / "fix.py").write_text("x = 1\n")
    assert st.hook(cursor, pr_lookup=no_pr)
    assert st.hook({**cursor, "session_id": "s2"}, pr_lookup=no_pr)
    # loop_count alone lets the second stop through, whatever the first one was held for
    assert st.hook({**cursor, "session_id": "s3", "loop_count": 1}, pr_lookup=no_pr) is None


def test_new_work_that_reads_like_held_work_is_held(repo: Path, tmp_path: Path) -> None:
    """The next unpushed commit is "1 commit(s)" again, and a file edited after its commit is the same path."""
    wt = _wt(repo, "again")
    _commit(wt, "fix.py")
    cursor = _stop(tmp_path, repo, {"command": f"cd {wt}"}, session_id="s", loop_count=0)
    assert st.hook(cursor, pr_lookup=open_pr) and st.hook(cursor, pr_lookup=open_pr) is None
    _git(wt, "push", "-q", "-u", "origin", "feat/again")
    _commit(wt, "more.py")
    assert st.hook(cursor, pr_lookup=open_pr)
    _git(wt, "push", "-q")
    for text in ("a\n", "b\n"):
        (wt / "fix.py").write_text(text)
        assert st.hook(cursor, pr_lookup=open_pr) and st.hook(cursor, pr_lookup=open_pr) is None
        _git(wt, "commit", "-qam", "edit")
        _git(wt, "push", "-q")


def test_a_leftover_already_answered_for_is_not_held_again_when_the_rest_changes(repo: Path, tmp_path: Path) -> None:
    wt = _wt(repo, "kept")
    (wt / "left.diff").write_text("a saved diff\n")
    (wt / "fix.py").write_text("x = 1\n")
    cursor = _stop(tmp_path, repo, {"command": f"cd {wt}"}, session_id="s", loop_count=0)
    assert st.hook(cursor, pr_lookup=open_pr)
    _git(wt, "add", "fix.py")
    _git(wt, "commit", "-qm", "fix")
    _git(wt, "push", "-q", "-u", "origin", "feat/kept")
    assert st.hook(cursor, pr_lookup=open_pr) is None  # only left.diff remains
    (wt / "more.py").write_text("x = 1\n")
    assert st.hook(cursor, pr_lookup=open_pr)


def test_an_untracked_directory_is_counted_by_the_files_in_it(repo: Path, tmp_path: Path) -> None:
    """git names a new directory, not its files, and the directory's own mtime doesn't move with an edit inside it."""
    wt = _wt(repo, "pkg")
    (wt / "pkg" / "sub").mkdir(parents=True)
    for rel in ("a.py", "x.log", "sub/b.py"):
        (wt / "pkg" / rel).write_text("1\n")
    cursor = _stop(tmp_path, repo, {"command": f"cd {wt}"}, session_id="s", loop_count=0)
    assert st.hook(cursor, pr_lookup=open_pr)
    (wt / "pkg" / "x.log").unlink()  # the scratch file the message says to delete: nothing new is left
    assert st.hook(cursor, pr_lookup=open_pr) is None
    (wt / "pkg" / "a.py").write_text("an edit\n")
    assert st.hook(cursor, pr_lookup=open_pr) and st.hook(cursor, pr_lookup=open_pr) is None
    (wt / "pkg" / "sub" / "c.py").write_text("1\n")
    assert st.hook(cursor, pr_lookup=open_pr) and st.hook(cursor, pr_lookup=open_pr) is None


def test_a_directory_containing_only_a_linked_worktree_is_not_stranded(repo: Path, tmp_path: Path, monkeypatch) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/other")
    inner = repo / ".sessions" / "one"
    _git(repo, "worktree", "add", "-q", "-b", "fix/one", str(inner), "origin/dev")
    trees = st.worktrees(repo)
    calls = 0

    def worktrees(path: Path):
        nonlocal calls
        calls += 1
        return trees if calls == 1 else trees[:1]

    monkeypatch.setattr(st, "worktrees", worktrees)
    cursor = _stop(tmp_path, repo, {"command": "ls .sessions"}, session_id="s", loop_count=0)
    assert st.hook(cursor, pr_lookup=no_pr) is None


def test_a_linked_worktree_beside_a_leftover_does_not_make_it_new(repo: Path, tmp_path: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/other")
    inner = repo / ".worktrees" / "one"
    _git(repo, "worktree", "add", "-q", "-b", "fix/one", str(inner), "origin/dev")
    (repo / ".worktrees" / "notes.md").write_text("todo\n")
    cursor = _stop(tmp_path, repo, {"command": "ls .worktrees"}, session_id="s", loop_count=0)
    assert st.hook(cursor, pr_lookup=no_pr)
    (inner / "theirs.py").write_text("x = 1\n")  # another session's work, checked in its own worktree
    assert st.hook(cursor, pr_lookup=no_pr) is None


@pytest.mark.parametrize("status", ["aborted", "error"])
def test_an_interrupted_or_failed_turn_is_not_held_or_counted(repo: Path, tmp_path: Path, status: str) -> None:
    (repo / "README.md").write_text("changed\n")
    cursor = _stop(tmp_path, repo, {"file_path": str(repo / "README.md")}, session_id="s", loop_count=0)
    assert st.hook({**cursor, "status": status}, pr_lookup=no_pr) is None
    assert st.hook({**cursor, "status": "completed"}, pr_lookup=no_pr)


def test_a_link_out_of_the_worktree_is_held_once(repo: Path, tmp_path: Path) -> None:
    """A worktree's ``.venv`` is often a link to the main checkout's: held once by its name, whatever its target does."""
    wt = _wt(repo, "venv")
    (tmp_path / "shared").mkdir()
    (wt / ".venv").symlink_to(tmp_path / "shared")
    payload = _stop(tmp_path, repo, {"command": f"cd {wt} && ls"}, session_id="s", loop_count=0)
    assert st.hook(payload, pr_lookup=no_pr)
    (tmp_path / "shared" / "new.py").write_text("x")
    assert st.hook(payload, pr_lookup=no_pr) is None


@pytest.mark.parametrize("fields", [{}, {"stop_hook_active": False}, {"loop_count": 0}, {"loop_count": None}])
def test_holds_are_capped_whatever_the_editor_sends(repo: Path, tmp_path: Path, fields: dict) -> None:
    """An editor that never says a stop follows a hold, and an agent that leaves something new each time."""
    wt = _wt(repo, "loop")
    (wt / "a.txt").write_text("x\n")
    payload = _stop(tmp_path, repo, {"file_path": str(wt / "a.txt")}, session_id="s", **fields)
    same = sum(bool(st.hook(payload, pr_lookup=no_pr)) for _ in range(8))
    assert same == (st.SAME_HOLDS_FLAGGED if "stop_hook_active" in fields else st.SAME_HOLDS)
    changing = 0
    for n in range(st.SESSION_HOLDS + 5):
        (wt / f"new-{n}.txt").write_text("x\n")
        changing += bool(st.hook(payload, pr_lookup=no_pr))
    assert same + changing == st.SESSION_HOLDS


@pytest.mark.parametrize("broken", ["unwritable", "not json", "[]", "{}"])
def test_a_hold_that_cant_be_counted_is_not_given(repo: Path, tmp_path: Path, holds: Path, broken: str) -> None:
    (repo / "README.md").write_text("changed\n")
    payload = _stop(tmp_path, repo, {"file_path": str(repo / "README.md")}, session_id="s")
    if broken == "unwritable":
        holds.parent.parent.write_text("a file where the directory should be")
    else:
        assert st.hook(payload, pr_lookup=no_pr)
        for f in holds.glob("*.json"):
            f.write_text(broken)
    assert st.hook(payload, pr_lookup=no_pr) is None


def test_a_directory_of_linked_worktrees_is_not_work(repo: Path, tmp_path: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/other")
    inner = repo / ".worktrees" / "one"
    _git(repo, "worktree", "add", "-q", "-b", "fix/one", str(inner), "origin/dev")
    payload = _stop(tmp_path, repo, {"command": f"git worktree add {repo}/.worktrees/ && ls .worktrees"})
    assert "?? .worktrees/" in _git(repo, "status", "--porcelain")
    assert st.hook(payload, pr_lookup=no_pr) is None
    rep = st.sweep([("proj", repo)], pr_lookup=no_pr, open_prs=lambda p: [])
    assert not any(i.kind == "uncommitted" for i in rep.items)
    (repo / ".worktrees" / "notes.md").write_text("todo\n")  # a real file beside them is still work
    answer = st.hook(payload, pr_lookup=no_pr)
    assert answer and ".worktrees/" in answer["reason"]


def test_a_stale_edit_on_a_branch_dev_contains_is_left_out(repo: Path, tmp_path: Path) -> None:
    """An older copy of a file dev has replaced, on a branch dev already contains, is not a PR."""
    _commit(repo, "README.md", "mid\n")
    _git(repo, "push", "-q", "origin", "dev")
    mid = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "README.md", "later\n")
    _git(repo, "push", "-q", "origin", "dev")
    old = repo.parent / "old"
    _git(repo, "worktree", "add", "-q", "-b", "fix/old", str(old), mid)
    (old / "README.md").write_text("x\n")  # the first commit, which dev has since replaced
    assert st.hook(_stop(tmp_path, old, {"file_path": str(old / "README.md")}), pr_lookup=no_pr) is None
    rep = st.sweep([("proj", repo)], pr_lookup=no_pr, open_prs=lambda p: [])
    assert not any(i.kind == "uncommitted" for i in rep.items)
    (old / "README.md").write_text("later\n")  # already what dev has: committing it adds nothing
    assert st.hook(_stop(tmp_path, old, {"file_path": str(old / "README.md")}), pr_lookup=no_pr) is None
    (repo / "README.md").write_text("x\n")  # the same leftover in the shared checkout
    assert st.hook(_stop(tmp_path, repo, {"file_path": str(repo / "README.md")}), pr_lookup=no_pr) is None
    (old / "README.md").write_text("x\n")
    (old / "extra.md").write_text("todo\n")  # new content is still work; the stale file is not listed
    answer = st.hook(_stop(tmp_path, old, {"file_path": str(old / "README.md")}), pr_lookup=no_pr)
    assert answer and answer["decision"] == "block"
    assert "extra.md" in answer["reason"] and "README.md" not in answer["reason"]
    assert "do not commit it or open a PR" in answer["reason"]
    ahead = _wt(repo, "ahead")
    _commit(ahead, "fix.py")  # a branch dev does not contain: restoring an old file is a real change
    (ahead / "README.md").write_text("x\n")
    answer = st.hook(_stop(tmp_path, ahead, {"file_path": str(ahead / "README.md")}), pr_lookup=no_pr)
    assert answer and "README.md" in answer["reason"]


def test_another_sessions_edits_in_the_shared_checkout_are_not_this_sessions(repo: Path, tmp_path: Path) -> None:
    (repo / "README.md").write_text("someone else's\n")
    _commit(repo, "theirs.py")  # and a commit on dev that this session didn't make
    mine = repo / "mine.txt"
    _commit(repo, "mine.txt")
    mine.write_text("edited\n")
    answer = st.hook(_stop(tmp_path, repo, {"file_path": str(mine)}), pr_lookup=no_pr)
    assert answer and "mine.txt" in answer["reason"] and "README.md" not in answer["reason"]
    assert "itself" not in answer["reason"]
    # a relative path counts only in a command run in the main checkout, not one that cd's elsewhere
    other = _wt(repo, "elsewhere")
    assert st.hook(_stop(tmp_path, repo, {"command": f"cd {other} && sed -i s/a/b/ README.md"}),
                   pr_lookup=no_pr) is None
    assert st.hook(_stop(tmp_path, repo, {"command": "sed -i s/a/b/ README.md"}), pr_lookup=no_pr)


def test_untracked_files_count_off_the_default_branch_only(repo: Path, tmp_path: Path) -> None:
    (repo / "run-output.json").write_text("{}")
    assert st.hook(_stop(tmp_path, repo, {"command": "cat run-output.json"}), pr_lookup=no_pr) is None
    wt = _wt(repo, "x")
    (wt / "new_module.py").write_text("x = 1\n")
    answer = st.hook(_stop(tmp_path, repo, {"file_path": str(wt / "new_module.py")}), pr_lookup=no_pr)
    assert answer and "new_module.py" in answer["reason"]


def test_unpushed_commits_and_a_pushed_branch_without_a_pr_block(repo: Path, tmp_path: Path) -> None:
    wt = _wt(repo, "y")
    _commit(wt, "fix.py")
    payload = _stop(tmp_path, repo, {"command": f"git worktree add {wt} -b feat/y origin/dev"})
    answer = st.hook(payload, pr_lookup=no_pr)
    assert answer and "never pushed" in answer["reason"]

    _git(wt, "push", "-q", "-u", "origin", "feat/y")
    answer = st.hook(payload, pr_lookup=no_pr)
    assert answer and "no PR into dev" in answer["reason"]
    assert st.hook(payload, pr_lookup=open_pr) is None


def test_a_worktree_is_this_sessions_by_its_branch_too(repo: Path, tmp_path: Path) -> None:
    wt = _wt(repo, "b")
    _commit(wt, "fix.py")
    assert st.hook(_stop(tmp_path, repo, {"command": "git push -u origin feat/b"}), pr_lookup=no_pr)
    # a longer ref that merely contains the name is a different branch
    assert st.hook(_stop(tmp_path, repo, {"command": "git log feat/b-old"}), pr_lookup=no_pr) is None


def test_a_pr_lookup_that_cant_run_never_blocks(repo: Path, tmp_path: Path) -> None:
    wt = _wt(repo, "z")
    _commit(wt, "fix.py")
    _git(wt, "push", "-q", "-u", "origin", "feat/z")
    assert st.hook(_stop(tmp_path, repo, {"command": f"cd {wt}"}), pr_lookup=lambda p, b: st.UNKNOWN) is None


def test_commits_this_session_made_on_dev_itself_block(repo: Path, tmp_path: Path) -> None:
    _commit(repo, "oops.py")
    answer = st.hook(_stop(tmp_path, repo, {"command": "git commit -qm oops"}), pr_lookup=no_pr)
    assert answer and "on dev itself" in answer["reason"]


@pytest.mark.parametrize("command", [
    "git status\ncd /srv/other\ngit commit -qm there",
    "set -e\n  cd /srv/other\n  git commit -qm there",
    "(cd /srv/other && git commit -qm there)",
    "pushd /srv/other && git commit -qm there",
    "git --git-dir=/srv/other/.git commit -qm there && echo 'git commit'",
    "git --work-tree /srv/other add . && git commit -qm there",
    "git -c core.quotePath=false -C ../other commit -qm there && echo 'git commit'",
])
def test_a_commit_after_a_later_cd_was_not_made_here(repo: Path, tmp_path: Path, command: str) -> None:
    _commit(repo, "someone-elses.py")
    assert st.hook(_stop(tmp_path, repo, {"command": command}), pr_lookup=no_pr) is None


@pytest.mark.parametrize("command", [
    "git --no-pager -C /srv/other diff README.md",
    "git -P --no-optional-locks -C /srv/other diff README.md",
    "git --literal-pathspecs --git-dir /srv/other/.git diff README.md",
    "git -c 'user.name=A B' -C /srv/other diff README.md",
    "GIT_DIR=/srv/other/.git git diff README.md",
    "LANG=C GIT_WORK_TREE=/srv/other git diff README.md",
    "export GIT_DIR=/srv/other/.git\ngit diff README.md",
    "env GIT_DIR=/srv/other/.git git diff README.md",
])
def test_git_pointed_elsewhere_does_not_touch_the_shared_checkouts_files(repo: Path, command: str) -> None:
    (repo / "README.md").write_text("someone else's\n")
    [main_tree] = st.worktrees(repo)
    assert st.attributed(main_tree, repo, [], [command], base="dev") == []


@pytest.mark.parametrize("command", [
    "git --no-pager diff README.md",
    "git -c core.pager=cat log -C -- README.md",
    "echo GIT_DIR=/srv/other && git diff README.md",
])
def test_git_that_stays_here_still_names_the_shared_checkouts_files(repo: Path, command: str) -> None:
    (repo / "README.md").write_text("edited\n")
    [main_tree] = st.worktrees(repo)
    assert st.attributed(main_tree, repo, [], [command], base="dev") == ["README.md"]


def test_a_commit_in_a_multi_line_command_without_a_cd_was_made_here(repo: Path, tmp_path: Path) -> None:
    _commit(repo, "oops.py")
    answer = st.hook(_stop(tmp_path, repo, {"command": "git add oops.py\ngit commit -qm oops"}), pr_lookup=no_pr)
    assert answer is not None and "unpushed" in answer["reason"]


def test_other_sessions_worktrees_never_count_however_recent(repo: Path, tmp_path: Path) -> None:
    """Another session working right now, in a sibling worktree this session only read about."""
    theirs = _wt(repo, "theirs")
    (theirs / "README.md").write_text("in progress\n")
    _commit(theirs, "wip.py")
    payload = _stop(tmp_path, repo, {"command": "git worktree list"})  # the result names it; the call doesn't
    assert st.hook(payload, pr_lookup=no_pr) is None


def test_no_readable_transcript_attributes_nothing(repo: Path, tmp_path: Path) -> None:
    (repo / "README.md").write_text("changed\n")
    assert st.hook({"cwd": str(repo)}, pr_lookup=no_pr) is None
    assert st.hook({"cwd": str(repo), "transcript_path": str(tmp_path / "missing.jsonl")}, pr_lookup=no_pr) is None


def test_bad_input_or_no_git_never_traps_a_session(tmp_path: Path, monkeypatch, capsys) -> None:
    assert st.hook(_stop(tmp_path, tmp_path, {"command": "ls"}), pr_lookup=no_pr) is None  # not a repo
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("not json"))
    assert st.main(["--hook"]) == 0 and capsys.readouterr().out == ""


def test_the_sweep_lists_stuck_prs_and_prunes_only_merged_quiet_clean_worktrees(repo: Path) -> None:
    merged = _wt(repo, "merged")          # nothing ahead of dev, clean: merged
    dirty = _wt(repo, "dirty")
    (dirty / "README.md").write_text("wip\n")
    prs = [{"number": 7, "title": "t", "url": "u7", "headRefName": "feat/a", "mergeable": "CONFLICTING",
            "labels": [{"name": "needs-human"}], "statusCheckRollup": [{"name": "pytest", "conclusion": "FAILURE"},
                                                                       {"name": "ruff", "conclusion": "SUCCESS"}]}]
    rep = st.sweep([("proj", repo)], pr_lookup=no_pr, open_prs=lambda p: prs)
    kinds = {(i.kind, Path(i.path).name if i.kind == "uncommitted" else i.url) for i in rep.items}
    assert {("uncommitted", "dirty"), ("needs_human", "u7"), ("conflicting", "u7"), ("red_ci", "u7")} <= kinds
    assert "pytest" in next(i.detail for i in rep.items if i.kind == "red_ci")

    def merged_pr(_path, branch):
        return {"number": 2, "state": "MERGED", "url": "u2"} if branch == "feat/merged" else None

    # a branch with no commits isn't merged, it is new: a session may be about to work in it
    rep = st.sweep([("proj", repo)], pr_lookup=no_pr, open_prs=lambda p: [])
    assert not any(i.kind == "merged_worktree" for i in rep.items)
    # merged but touched within QUIET_S: a session may still be inside it
    rep = st.sweep([("proj", repo)], prune=True, pr_lookup=merged_pr, open_prs=lambda p: [])
    assert rep.pruned == [] and merged.exists()

    import os
    past = time.time() - st.QUIET_S - 60
    os.utime(Path(_git(merged, "rev-parse", "--absolute-git-dir").strip()) / "logs" / "HEAD", (past, past))
    rep = st.sweep([("proj", repo)], prune=True, pr_lookup=merged_pr, open_prs=lambda p: [])
    assert rep.pruned == [str(merged)] and not merged.exists() and dirty.exists() and repo.exists()


def test_a_failing_gh_is_an_error_in_the_report_not_a_clean_bill(repo: Path) -> None:
    rep = st.sweep([("proj", repo)], pr_lookup=no_pr, open_prs=lambda p: "gh pr list failed: no auth")
    assert rep.errors == ["proj: gh pr list failed: no auth"]


def test_the_install_adds_the_stop_hook_beside_the_guard_hook_and_keeps_others() -> None:
    mine = {"hooks": [{"type": "command", "command": "my-own-stop"}]}
    settings = {"hooks": {"Stop": [mine]}, "model": "x"}
    once = pa.merge_stop_hook(pa.merge_guard_hook(settings, pa.hook_command("py")), pa.stop_hook_command("py"))
    twice = pa.merge_stop_hook(pa.merge_guard_hook(once, pa.hook_command("py")), pa.stop_hook_command("py"))
    assert once == twice and once["model"] == "x" and mine in once["hooks"]["Stop"]
    ours = [e for e in once["hooks"]["Stop"] if e is not mine]
    assert len(ours) == 1 and ours[0]["hooks"][0]["command"] == "py -I -m auditor.stranded --hook"
    assert len(once["hooks"]["PostToolUse"]) == 1


def test_dev_is_the_base_even_where_origin_head_names_main(repo: Path) -> None:
    _git(repo, "push", "-q", "origin", "dev:main")
    _git(repo, "remote", "set-head", "origin", "main")
    (repo / "run-output.json").write_text("{}")  # untracked on dev: still the default branch
    payload = _stop(repo.parent, repo, {"file_path": str(repo / "run-output.json")})
    assert st.default_branch(repo) == "dev" and st.hook(payload, pr_lookup=no_pr) is None


def test_the_installer_names_a_path_by_its_origin_remote_not_its_directory(repo: Path, tmp_path: Path) -> None:
    wt = _wt(repo, "chore-awareness")
    _git(wt, "remote", "set-url", "origin", "git@github.com:someone/argus-cull.git")
    assert pa.repo_name(wt) == "argus-cull"
    _git(wt, "remote", "set-url", "origin", "https://github.com/someone/argus-lens")
    assert pa.repo_name(wt) == "argus-lens"
    assert pa.repo_name(tmp_path) == tmp_path.name  # no remote: the directory


def test_a_path_names_a_worktree_or_file_only_as_a_whole_path(repo: Path, tmp_path: Path) -> None:
    """pack-ai-code-auditor-1a6d472f1d: a raw substring test gave worktree fix-1 to a session that worked in fix-12,
    and dirty README.md to one that touched README.md.bak."""
    one, twelve = _wt(repo, "fix-1"), _wt(repo, "fix-12")
    (one / "README.md").write_text("someone else's\n")
    assert st.hook(_stop(tmp_path, repo, {"file_path": str(twelve / "README.md")}), pr_lookup=no_pr) is None
    (repo / "README.md").write_text("someone else's\n")
    assert st.hook(_stop(tmp_path, repo, {"file_path": str(repo / "README.md.bak")}), pr_lookup=no_pr) is None
    assert st.hook(_stop(tmp_path, repo, {"file_path": str(one / "README.md")}), pr_lookup=no_pr)


@pytest.mark.parametrize("name, text, held", [
    ("fix-1", "ls {wt}", True),
    ("fix-1", "ls {wt}/a.py", True),
    ("fix-1", "git push origin feat/fix-1", True),
    ("fix-1", "ls {wt}2 && ls {wt}", True),  # the longer path first: the whole one after it still counts
    ("fix-1", "ls {wt}2", False),
    ("fix-1", "ls /mnt{wt}", False),
    ("fix-1", "cp -r x {wt}.bak", False),
    ("fix-1", "", False),
    ("fix+1(a)", "ls '{wt}'", True),
    ("fix+1(a)", "ls {up}/fixx1a", False),  # what the name would match read as a pattern
    ("caf\u00e9-\u4e2d", "ls {wt}", True),
    ("caf\u00e9-\u4e2d", "ls {wt}\u00e9", False),
    ("caf\u00e9-\u4e2d", "ls {up}/cafe\u0301-\u4e2d", False),  # the same letters, composed differently: another path
])
def test_which_commands_name_a_worktree(repo: Path, tmp_path: Path, name: str, text: str, held: bool) -> None:
    wt = _wt(repo, name)
    (wt / "README.md").write_text("changed\n")
    call = {"command": text.format(wt=wt, up=wt.parent)}
    assert bool(st.hook(_stop(tmp_path, repo, call), pr_lookup=no_pr)) is held


def test_a_plain_directory_inside_another_repo_is_not_a_suite_checkout(repo: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-ab864f4060: git answered for the enclosing repo (a dotfiles ~) under the suite name."""
    from types import SimpleNamespace

    from auditor import config

    (repo / "sub").mkdir()
    monkeypatch.setattr(config, "load_ecosystem_config", lambda: SimpleNamespace(repos=[SimpleNamespace(name="sub")]))
    assert "sub" not in [name for name, _ in st.suite_checkouts(home=repo)]


def _aged(path: Path, age_s: float = 7200) -> None:
    t = time.time() - age_s
    os.utime(path, (t, t))


def test_a_recent_edit_to_a_file_git_would_quote_counts_as_touched(repo: Path) -> None:
    """pack-ai-code-auditor-15e6259cf5: porcelain output without -z names it "caf\\303\\251.py", which is no file,
    so the edit was skipped and the worktree could be pruned as idle."""
    (repo / "café.py").write_text("x\n", encoding="utf-8")
    assert st._dirty(repo, untracked=True) == ["café.py"]
    _aged(repo / ".git/logs/HEAD")
    assert st._touched_since(st.Worktree(repo, "dev", "a" * 40), time.time() - 3600) is True


def test_a_rename_is_reported_by_its_new_path(repo: Path) -> None:
    _git(repo, "mv", "README.md", "READ ME.md")
    assert st._dirty(repo, untracked=False) == ["READ ME.md"]


def test_a_recent_deletion_counts_as_touched(repo: Path) -> None:
    """pack-ai-code-auditor-b8e65a7a08: a deleted file has no mtime, so uncommitted deletions were no evidence of
    work. The directory it was deleted from has one."""
    (repo / "docs").mkdir()
    _commit(repo, "docs/a.md")
    _commit(repo, "docs/b.md")
    for p in (repo / "docs", repo / "docs/a.md", repo / "docs/b.md", repo / ".git/logs/HEAD"):
        _aged(p)
    wt = st.Worktree(repo, "dev", "a" * 40)
    assert st._touched_since(wt, time.time() - 3600) is False  # clean and old
    (repo / "docs/a.md").unlink()
    assert st._dirty(repo, untracked=True) == ["docs/a.md"]
    assert st._touched_since(wt, time.time() - 3600) is True
    _aged(repo / "docs")
    assert st._touched_since(wt, time.time() - 3600) is False  # an old deletion is not recent work


def test_an_unresolvable_base_ref_is_not_an_absent_path(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-c9461edfaa: a failed ``origin/<base>:<path>`` lookup used to return "", the same
    as a path the tip lacks. A local deletion then compared equal and was dropped, with no error, instead of
    signalling that the tip could not be resolved."""
    (repo / "README.md").unlink()
    real = st._git

    def git(path: Path, *args: str) -> str:
        # merge-base still sees the ref (the checkout is contained); resolving the tip does not.
        if args[:3] == ("rev-parse", "--verify", "--quiet") and args[-1].split(":", 1)[0] == "origin/dev":
            raise subprocess.CalledProcessError(128, ["git", *args])
        return real(path, *args)

    monkeypatch.setattr(st, "_git", git)
    rep = st.sweep([("proj", repo)], pr_lookup=no_pr, open_prs=lambda p: [])
    assert rep.errors
    assert not any("already matching" in e for e in rep.errors)


def test_ahead_raises_when_the_base_cannot_be_compared(repo: Path) -> None:
    # pack-ai-code-auditor-132a5b54ec: a failed rev-list used to read as zero commits ahead
    wt = st.Worktree(repo, "dev", _git(repo, "rev-parse", "HEAD").strip())
    with pytest.raises(subprocess.CalledProcessError):
        st.check_worktree("proj", wt, base="no-such-base", pr_lookup=no_pr)


def test_uncommitted_work_is_kept_when_the_base_cannot_be_compared(repo: Path, tmp_path: Path) -> None:
    # a failed origin/<base> comparison used to abort the worktree check and hide a dirty tree
    (repo / "README.md").write_text("changed\n")
    wt = st.Worktree(repo, "dev", _git(repo, "rev-parse", "HEAD").strip())
    items = st.check_worktree("proj", wt, base="no-such-base", pr_lookup=no_pr)
    assert [i.kind for i in items] == ["uncommitted"]
    _git(repo, "update-ref", "-d", "refs/remotes/origin/dev")
    payload = _stop(tmp_path, repo, {"file_path": str(repo / "README.md")})
    answer = st.hook(payload, pr_lookup=no_pr)
    assert answer and answer["decision"] == "block" and "README.md" in answer["reason"]
    rep = st.sweep([("proj", repo)], pr_lookup=no_pr, open_prs=lambda p: [])
    assert any(i.kind == "uncommitted" for i in rep.items)


def test_escaping_symlink_matching_tip_content_is_not_dropped_as_stale(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text((repo / "README.md").read_text(encoding="utf-8"), encoding="utf-8")
    (repo / "README.md").unlink()
    (repo / "README.md").symlink_to(outside)
    wt = st.Worktree(repo, "dev", _git(repo, "rev-parse", "HEAD").strip())
    items = st.check_worktree("proj", wt, base="dev", pr_lookup=no_pr)
    assert [i.kind for i in items] == ["uncommitted"]


def test_attribution_answers_a_list_for_both_kinds_of_worktree(repo: Path, tmp_path: Path) -> None:
    """One return type, never a bool on one branch: a linked worktree is marked by its whole path."""
    wt = _wt(repo, "linked")
    trees = st.worktrees(repo)
    main_tree = next(t for t in trees if t.path.resolve() == repo.resolve())
    linked_tree = next(t for t in trees if t.path.resolve() == wt.resolve())
    others = [wt]
    named = st.attributed(linked_tree, repo, others, [f"cd {wt} && ls"], base="dev")
    assert named == [str(wt)]  # the whole worktree, by its path
    assert st.attributed(linked_tree, repo, others, ["git status"], base="dev") == []  # not this session's
    assert st.attributed(main_tree, repo, others, ["git status"], base="dev") == []  # nothing touched
    (repo / "README.md").write_text("changed\n")
    touched = st.attributed(main_tree, repo, others, [str(repo / "README.md")], base="dev")
    assert touched == ["README.md"]
    assert all(isinstance(r, list) for r in (named, touched))


def test_commits_and_branches_without_a_pr_in_the_primary_checkout_block(repo: Path, tmp_path: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/in-main")
    _commit(repo, "fix.py")
    payload = _stop(tmp_path, repo, {"command": "git checkout -b feat/in-main && git commit -qm fix"})
    answer = st.hook(payload, pr_lookup=no_pr)
    assert answer and "branch feat/in-main were never pushed" in answer["reason"]

    _git(repo, "push", "-q", "-u", "origin", "feat/in-main")
    answer = st.hook(payload, pr_lookup=no_pr)
    assert answer and "no PR into dev" in answer["reason"]
    assert st.hook(payload, pr_lookup=open_pr) is None

    # Another session's clean feature branch in the primary checkout does not block an unrelated session.
    assert st.hook(_stop(tmp_path, repo, {"command": "git status"}, session_id="other"), pr_lookup=no_pr) is None

    # Detached HEAD in the primary checkout with this session's unpushed commit also blocks.
    _git(repo, "checkout", "-q", "--detach", "origin/dev")
    _commit(repo, "detached.py")
    det = st.hook(_stop(tmp_path, repo, {"command": "git commit -qm detached"}, session_id="det"), pr_lookup=no_pr)
    assert det and "detached HEAD were never pushed" in det["reason"]


def test_a_dangling_symlink_is_uncommitted_work_not_a_stale_copy(repo: Path) -> None:
    # pack-ai-code-auditor-682310939e: a present but dangling link reads as "" (gone), and a tip without the path reads
    # "" too, so it was taken for a stale copy and dropped. Git holds the link itself, so it is work.
    path = _wt(repo, "dangle")
    (path / "link").symlink_to("nowhere")
    wt = st.Worktree(path, "feat/dangle", _git(path, "rev-parse", "HEAD").strip())
    items = st.check_worktree("proj", wt, base="dev", pr_lookup=no_pr)
    assert [(i.kind, i.files) for i in items] == [("uncommitted", ["link"])]


def test_the_hold_count_is_read_and_written_under_one_exclusive_lock(repo: Path, tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Two stops at once must not both read the same count: the count is taken under an exclusive lock, and it is
    released after the write."""
    import fcntl

    calls: list[int] = []
    real = fcntl.flock

    def spy(fh: Any, op: int) -> None:
        calls.append(op)
        real(fh, op)
    monkeypatch.setattr(fcntl, "flock", spy)
    wt = _wt(repo, "locked")
    _commit(wt, "fix.py")
    cursor = _stop(tmp_path, repo, {"command": f"cd {wt}"}, session_id="s", loop_count=0)
    assert st.hook(cursor, pr_lookup=open_pr)
    assert calls[:2] == [fcntl.LOCK_EX, fcntl.LOCK_UN]


@pytest.mark.parametrize("cmd", [
    "(cd /tmp/other && git commit -qm x)",
    "$(cd /tmp/other && git commit -qm x)",
    "{ cd /tmp/other; git commit -qm x; }",
    "`cd /tmp/other && git commit -qm x`",
])
def test_a_cd_in_a_subshell_or_group_is_not_work_in_the_main_checkout(tmp_path: Path, repo: Path, cmd: str) -> None:
    _git(repo, "checkout", "-q", "-b", "feat/other-session")
    _commit(repo, "other.py")
    assert st.hook(_stop(tmp_path, repo, {"command": cmd}, session_id="sub"), pr_lookup=no_pr) is None
