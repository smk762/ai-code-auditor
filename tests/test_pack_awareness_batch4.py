"""An orphaned start marker must never let a later splice delete user text (e36fd0dfc0, ac86d8c708)."""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import pack_awareness as pa

CASES = [
    (pa._splice_section, pa.MARKER_START, pa.MARKER_END),
    (pa._splice_pr, pa.PR_MARKER_START, pa.PR_MARKER_END),
]


def _section(start: str, end: str, body: str) -> str:
    return f"{start}\n{body}\n{end}\n"


@pytest.mark.parametrize("splice,start,end", CASES, ids=["section", "pr"])
def test_orphaned_start_marker_never_eats_user_text(splice, start, end) -> None:
    doc = f"intro\n{start}\nuser kept writing here\nmore user text\n"  # end marker was deleted
    once = splice(doc, _section(start, end, "v1"))
    twice = splice(once, _section(start, end, "v2"))
    for text in (once, twice):
        assert "user kept writing here" in text
        assert "more user text" in text
        assert text.count(end) == 1
    assert "v2" in twice and "v1" not in twice


@pytest.mark.parametrize("splice,start,end", CASES, ids=["section", "pr"])
def test_stale_start_above_a_block_does_not_widen_the_replacement(splice, start, end) -> None:
    # What an earlier run left behind: an orphan start, user text, then a managed block
    doc = f"intro\n{start}\nuser text\n\n{_section(start, end, 'old')}"
    out = splice(doc, _section(start, end, "new"))
    assert "user text" in out
    assert "new" in out and "old" not in out


@pytest.mark.parametrize("splice,start,end", CASES, ids=["section", "pr"])
def test_a_well_formed_block_is_replaced_in_place(splice, start, end) -> None:
    doc = f"intro\n\n{_section(start, end, 'old')}\noutro\n"
    out = splice(doc, _section(start, end, "new"))
    assert out.startswith("intro") and "outro" in out
    assert "new" in out and "old" not in out
    assert out.count(start) == 1


def test_replacing_our_hooks_keeps_a_users_hook_in_the_same_entry() -> None:
    """Only our hook leaves an entry it shares with the user's own (#1b60f36a2d)."""
    mine = {"type": "command", "command": "notify-me"}
    settings = {"hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": f"py -m {pa.STOP_HOOK_MODULE} --hook"}, mine]}],
        "PostToolUse": [{"matcher": pa.HOOK_MATCHER,
                         "hooks": [{"type": "command", "command": f"py -m {pa.HOOK_MODULE}"}, mine]}]}}
    out = pa.merge_stop_hook(pa.merge_guard_hook(settings, "new-guard"), "new-stop")
    for event, ours in (("Stop", "new-stop"), ("PostToolUse", "new-guard")):
        commands = [h["command"] for e in out["hooks"][event] for h in e["hooks"]]
        assert commands == ["notify-me", ours], (event, commands)


def test_repo_name_of_a_dot_path_is_the_directory_it_names(tmp_path, monkeypatch) -> None:
    """A "." or ".." path names its directory, not "" or ".." (#3f006f7acc)."""
    work = tmp_path / "argus-thing"
    (work / "sub").mkdir(parents=True)
    monkeypatch.chdir(work)
    assert pa.repo_name(Path(".")) == "argus-thing"
    monkeypatch.chdir(work / "sub")
    assert pa.repo_name(Path("..")) == "argus-thing"


def test_repo_name_ignores_a_dots_only_remote_tail(tmp_path) -> None:
    """A remote ending in ".." names no repo: the directory's name is used (#2d3ce5ad6f)."""
    import subprocess

    work = tmp_path / "argus-thing"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", "https://example.invalid/x/.."], check=True)
    assert pa.repo_name(work) == "argus-thing"


def test_a_non_utf8_exclude_file_is_appended_to_not_a_crash(tmp_path) -> None:
    """The local exclude is appended as bytes: a non-UTF-8 line in it stays and the install goes on
    (#bc92897830)."""
    (tmp_path / ".git" / "info").mkdir(parents=True)
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.write_bytes(b"caf\xe9/\n")
    pa._install_guard_hook(tmp_path, python="py", dry_run=False)
    assert exclude.read_bytes() == b"caf\xe9/\n/" + pa.CLAUDE_SETTINGS_RELPATH.as_posix().encode() + b"\n"
    assert (tmp_path / pa.CLAUDE_SETTINGS_RELPATH).exists()
