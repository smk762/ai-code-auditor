"""Merge trust is derived on the server (auditor/merge_trust.py): /audit/autonomy/decide reads the PR from GitHub and
validate_patch's record, never the caller's class, paths or agent, nor the commit trailers."""
from __future__ import annotations

import importlib
import json
import re
import subprocess
import zlib
from pathlib import Path

import pytest

from auditor import action_log, api_evidence, autonomy, trust_metrics
from auditor.agent_pack import AgentCodingPack, write_pack

CC = "claude-code:claude-opus-5.5"


class _MergeTrust:
    """``auditor.merge_trust``, imported on first use, so this file still collects on a tree without it and
    validate_patch's run on dev (all the patch's tests together) isn't stopped by a collection error. Patch it by
    its dotted path (``monkeypatch.setattr("auditor.merge_trust.x", ...)``), never through this object."""

    def __getattr__(self, name: str):
        return getattr(importlib.import_module("auditor.merge_trust"), name)


merge_trust = _MergeTrust()


def _diff(*files: str, line: str = "b") -> str:
    return "".join(f"diff --git a/{f} b/{f}\nindex 1111111..2222222 100644\n--- a/{f}\n+++ b/{f}\n"
                   f"@@ -1,2 +1,2 @@\n ctx\n-a\n+{line}\n" for f in files)


FIX = _diff("app/x.py")
TRAILERS = f"Fix x\n\nPack: pack-demo-1\nClass: style\nAgent: {CC}\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"


@pytest.fixture
def merge_ceiling(monkeypatch: pytest.MonkeyPatch) -> autonomy.Config:
    cfg = autonomy.Config(**{**autonomy.load_config().__dict__, "ceiling": "merge"})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: cfg)
    return cfg


def _state(tmp_path: Path, agent: str, rank: str = "merge", tiers: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH")) -> None:
    """*agent* at *rank* in *tiers*, added to what the state already holds."""
    path = tmp_path / autonomy.STATE_NAME
    units = json.loads(path.read_text())["units"] if path.exists() else {}
    units.update({autonomy.unit_key(agent, t): {"rank": rank, "reason": "test"} for t in tiers})
    path.write_text(json.dumps({"units": units}))


def _pr(monkeypatch: pytest.MonkeyPatch, diff: str = FIX, *, title: str = "Fix x", draft: bool = False,
        messages: tuple[str, ...] = (TRAILERS,)) -> None:
    monkeypatch.setattr("auditor.merge_trust.fetch_pr", lambda repo, n: {
        "title": title, "draft": draft, "head": "abc123", "messages": list(messages), "diff": diff})


def _validated(tmp_path: Path, diff: str = FIX, agent: str = CC, cls: str = "") -> None:
    assert merge_trust.record(tmp_path, repo="demo", patch=diff, agent=agent, base_sha="0123456789abcdef",
                              packs=[{"id": "pack-demo-1", "class": cls}])


def _ask(client, **params) -> dict:
    return client.get("/audit/autonomy/decide", params={"repo": "demo", "pr": 7, **params}).json()


# ── the fingerprint ──────────────────────────────────────────────────────────

def test_the_fingerprint_matches_a_moved_change_and_nothing_else() -> None:
    moved = FIX.replace("@@ -1,2 +1,2 @@\n ctx\n", "@@ -40,3 +40,3 @@\n other\n context\n").replace(
        "index 1111111..2222222", "index 3333333..4444444")
    assert merge_trust.fingerprint(moved) == merge_trust.fingerprint(FIX)
    assert merge_trust.fingerprint(_diff("app/x.py", line="c")) != merge_trust.fingerprint(FIX)
    assert merge_trust.fingerprint(_diff("app/x.py", "app/y.py")) != merge_trust.fingerprint(FIX)
    assert merge_trust.fingerprint(_diff("app/y.py")) != merge_trust.fingerprint(FIX)


def test_a_pr_matches_a_run_only_with_the_same_lines_around_the_change(tmp_path: Path) -> None:
    tree = _Tree(tmp_path / "t")
    lines = [f"v{i} = {i}" for i in range(40)]

    def body(at: int) -> bytes:
        return "\n".join([*lines[:at], "check = off", *lines[at:], ""]).encode()

    tree.write("x.py", "\n".join([*lines, ""]).encode())
    tree.git("commit", "-q", "-am", "lines")
    run = tree.change(x__py=body(10))
    _validated(tmp_path, tree.recorded(run))

    def agent(diff: str) -> str:
        return merge_trust.derive("demo", 7, tmp_path, fetch=lambda r, n: {"diff": diff, "title": "t", "head": "h"}).agent

    assert agent(tree.change(x__py=body(10))) == CC
    elsewhere = tree.change(x__py=body(30))
    assert merge_trust.fingerprint(elsewhere) == merge_trust.fingerprint(run) and agent(elsewhere) == ""
    tree.write("x.py", "\n".join(["top = 1", *lines, ""]).encode())  # dev moved, away from the change
    tree.git("commit", "-q", "-am", "dev")
    assert agent(tree.change(x__py=b"top = 1\n" + body(10))) == CC


def test_the_end_of_file_newline_and_where_a_hunk_ends_are_context() -> None:
    def diff(body: str) -> str:
        return f"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n{body}"

    plain = merge_trust.context_fingerprint(diff("@@ -1 +1,2 @@\n a\n+b\n"))
    assert plain != merge_trust.context_fingerprint(diff("@@ -1 +1,2 @@\n a\n+b\n\\ No newline at end of file\n"))
    assert plain == merge_trust.context_fingerprint(diff("@@ -9 +9,2 @@ def f():\n a\n+b\n"))
    one, two = "@@ -1,2 +1,4 @@\n+b\n a\n c\n+d\n", "@@ -1 +1,2 @@\n+b\n a\n@@ -8 +9,2 @@\n c\n+d\n"
    assert merge_trust.context_fingerprint(diff(one)) != merge_trust.context_fingerprint(diff(two))


def test_diff_paths_name_every_file_and_a_nameless_one_is_refused() -> None:
    rename = "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n"
    binary = "diff --git a/img.png b/img.png\nindex 1..2 100644\nBinary files a/img.png and b/img.png differ\n"
    assert merge_trust.diff_paths(_diff("app/x.py") + rename + binary) == ["app/x.py", "old.py", "new.py", "img.png"]
    with pytest.raises(merge_trust.DiffError):
        merge_trust.diff_paths("diff --git garbled\n+x\n")


# Shapes a patch or a GitHub diff can take, each with the paths it changes. diff_paths decides which paths decide
# checks against the irreversible list and the merge policy, and fingerprint ties a PR to a validate_patch run: a
# path dropped or misread here is a change decide doesn't see. Added for the surviving mutants of #527's mutmut run.
@pytest.mark.parametrize("diff, paths", [
    # a bare `diff -u`: no git header, no a/ b/ prefix, a tab-separated timestamp
    ("--- app/x.py\t2026-12-01 10:00:00\n+++ app/x.py\t2026-12-02 10:00:00\n@@ -1 +1 @@\n-a\n+b\n", ["app/x.py"]),
    # a new file and a deleted one: /dev/null is no path
    ("diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x\n", ["new.py"]),
    ("diff --git a/old.py b/old.py\ndeleted file mode 100644\n--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n",
     ["old.py"]),
    # git quotes a path with a space or a tab in it
    ('diff --git "a/sp ace.py" "b/sp ace.py"\n--- "a/sp ace.py"\n+++ "b/sp ace.py"\n@@ -1 +1 @@\n-a\n+b\n',
     ["sp ace.py"]),
    ('diff --git "a/x y.py" "b/z w.py"\nsimilarity index 90%\nrename from "x y.py"\nrename to "z w.py"\n', ["x y.py", "z w.py"]),
    # a copy names both files
    ("diff --git a/a.py b/b.py\nsimilarity index 100%\ncopy from a.py\ncopy to b.py\n", ["a.py", "b.py"]),
    # only the header names the file: a mode change, or a rename with nothing else in the section
    ("diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n", ["run.sh"]),
    ("diff --git a/auditor/merge_trust.py b/elsewhere.py\nsimilarity index 100%\n", ["auditor/merge_trust.py", "elsewhere.py"]),
    # a hunk line whose content starts "-- " or "++ " (a SQL or Lua comment) is content, not a file header
    ("diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n--- old note\n++++ new note\n select 1;\n",
     ["q.sql"]),
    ("--- a/q.sql\n+++ b/q.sql\n@@ -1 +1 @@\n--- x\n++++ y\n--- a/r.sql\n+++ b/r.sql\n@@ -1 +1 @@\n-a\n+b\n",
     ["q.sql", "r.sql"]),
])
def test_diff_paths_name_the_files_of_every_diff_shape(diff: str, paths: list[str]) -> None:
    assert merge_trust.diff_paths(diff) == paths
    assert merge_trust.fingerprint(diff)


def test_a_trailing_space_in_an_unquoted_path_is_kept_before_the_tab() -> None:
    # git ends an unquoted name that has a space with a TAB; the name's own trailing space is part of the path
    diff = "--- a/foo \t\n+++ b/foo \t\n@@ -1 +1 @@\n-a\n+b\n"
    assert merge_trust.diff_paths(diff) == ["foo "]


# pack-ai-code-auditor-e25c5a1e8d: a suffix test on the raw ---/+++ line treated any path ending in /dev/null as
# the null device, so a plain diff never named it (and a one-sided match hid it even when a git header was present).
def test_a_real_path_ending_in_dev_null_is_named() -> None:
    plain = "--- a/safe.txt\n+++ b/protected/dev/null\n@@ -1 +1 @@\n-a\n+b\n"
    assert merge_trust.diff_paths(plain) == ["safe.txt", "protected/dev/null"]
    both = "--- a/tools/dev/null\n+++ b/tools/dev/null\n@@ -1 +1 @@\n-a\n+b\n"
    assert merge_trust.diff_paths(both) == ["tools/dev/null"]
    headed = ("diff --git a/safe.txt b/protected/dev/null\n--- a/safe.txt\n+++ b/protected/dev/null\n"
              "@@ -1 +1 @@\n-a\n+b\n")
    assert merge_trust.diff_paths(headed) == ["safe.txt", "protected/dev/null"]
    # the null device itself is still no path, including when a tab and a timestamp follow it
    created = "--- /dev/null\t2026-12-01 10:00:00\n+++ b/new.py\t2026-12-02 10:00:00\n@@ -0,0 +1 @@\n+x\n"
    assert merge_trust.diff_paths(created) == ["new.py"]


# pack-ai-code-auditor-7046fceeb5: git C-quotes a path with special bytes and `git apply` decodes it; read raw, the
# escapes hid the file git writes (auditor/\155erge_trust.py is auditor/merge_trust.py, a merge-policy path).
@pytest.mark.parametrize("diff, paths", [
    ('diff --git "a/auditor/\\155erge_trust.py" "b/auditor/\\155erge_trust.py"\n'
     '--- "a/auditor/\\155erge_trust.py"\n+++ "b/auditor/\\155erge_trust.py"\n@@ -1 +1 @@\n-a\n+b\n',
     ["auditor/merge_trust.py"]),
    # a quoted name, then a tab and a timestamp: the closing quote isn't part of the name
    ('--- "a/x\\ty.py"\t2026-12-01 10:00:00\n+++ "b/x\\ty.py"\t2026-12-02 10:00:00\n@@ -1 +1 @@\n-a\n+b\n',
     ["x\ty.py"]),
    # octal bytes are UTF-8
    ('diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n'
     '@@ -1 +1 @@\n-a\n+b\n', ["café.py"]),
    ('diff --git "a/\\141.py" "b/\\142 \\"q\\".py"\nsimilarity index 90%\nrename from "\\141.py"\n'
     'rename to "\\142 \\"q\\".py"\n', ["a.py", 'b "q".py']),
    # only the header names the file
    ('diff --git "a/auditor/\\155erge_trust.py" "b/auditor/\\155erge_trust.py"\nold mode 100644\nnew mode 100755\n',
     ["auditor/merge_trust.py"]),
    ('diff --git a/plain.py "b/n\\145w.py"\nsimilarity index 100%\n', ["plain.py", "new.py"]),
])
def test_diff_paths_decode_c_quoted_paths_as_git_does(diff: str, paths: list[str]) -> None:
    assert merge_trust.diff_paths(diff) == paths


@pytest.mark.parametrize("diff", [
    '--- "a/x\\q.py"\n+++ "b/x\\q.py"\n@@ -1 +1 @@\n-a\n+b\n',            # an escape git never writes
    '--- "a/x\\377.py"\n+++ "b/x\\377.py"\n@@ -1 +1 @@\n-a\n+b\n',        # a byte that isn't UTF-8
    '--- "a/x.py\n+++ "b/x.py\n@@ -1 +1 @@\n-a\n+b\n',                   # no closing quote
])
def test_a_quoted_path_git_wouldnt_read_the_same_way_is_refused(diff: str) -> None:
    with pytest.raises(merge_trust.DiffError):
        merge_trust.diff_paths(diff)


def test_a_hunk_line_that_looks_like_a_file_header_stays_in_the_fingerprint() -> None:
    def diff(hunk: str) -> str:
        return f"diff --git a/f.lua b/f.lua\n--- a/f.lua\n+++ b/f.lua\n{hunk}"

    dropped = diff("@@ -1 +0,0 @@\n--- note\n")
    other = diff("@@ -1 +0,0 @@\n--- other\n")
    added = diff("@@ -0,0 +1 @@\n+++ flag\n")
    context = diff("@@ -1 +1 @@\n context\n")
    assert merge_trust.fingerprint(dropped) != merge_trust.fingerprint(context)
    assert merge_trust.fingerprint(dropped) != merge_trust.fingerprint(other)
    assert merge_trust.fingerprint(added) != merge_trust.fingerprint(context)


class _Tree:
    """A git checkout of one commit, to apply patches to."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "dev")
        self.write("x.py", b"a\nb\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

    def git(self, *args: str) -> bytes:
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "core.autocrlf=false", *args],
                              cwd=self.path, check=True, capture_output=True, timeout=60).stdout

    def write(self, name: str, body: bytes) -> None:
        (self.path / name).write_bytes(body)

    def change(self, *flags: str, **files: bytes) -> str:
        """The PR diff of writing *files*, with the tree put back."""
        for name, body in files.items():
            self.write(name.replace("__", "."), body)
        self.git("add", "-A")
        out = self.git("diff", "--cached", *flags, "HEAD").decode()
        self.git("reset", "-q", "--hard")
        return out

    def recorded(self, patch: str) -> str:
        """What validate_patch fingerprints for *patch* sent to it."""
        f = self.path.parent / "changes.patch"
        f.write_bytes(patch.encode())
        mode, error = merge_trust.apply_patch(self.path, f)
        assert mode, error
        return merge_trust.applied_diff(self.path, f, mode, self.path.parent / "applied.index")


@pytest.mark.parametrize("flags", [(), ("-U9",), ("--binary", "--full-index"), ("--no-prefix",)])
def test_the_record_is_the_change_however_the_patch_was_written(tmp_path: Path, flags: tuple[str, ...]) -> None:
    tree = _Tree(tmp_path / "t")
    files = {"x__py": b"a\nc\r d\n", "new__py": b"n = 1  \n"}  # trailing blanks and a lone \\r survive
    pr = tree.change(**files)
    sent = tree.change(*flags, **files)
    if flags == ("--no-prefix",):  # a bare diff: no git headers at all
        sent = "\n".join(ln for ln in sent.split("\n") if not ln.startswith(("diff --git", "index ", "new file")))
        sent = sent.replace("--- a/", "--- ").replace("+++ b/", "+++ ")
    assert merge_trust.fingerprint(tree.recorded(sent)) == merge_trust.fingerprint(pr)
    assert (tree.path / "new.py").read_bytes() == b"n = 1  \n"  # tested as sent


def test_text_git_skips_is_not_in_the_record(tmp_path: Path) -> None:
    tree = _Tree(tmp_path / "t")
    fix = tree.change(x__py=b"a\nc\n")
    both = tree.change(x__py=b"a\nc\n", y__py=b"y\n")
    skipped = both.split("diff --git a/y.py")[1]
    sent = fix + "diff --git a/y.py" + skipped.split("new file mode")[0] + "not a diff\n@@ -0,0 +\u0661 @@\n+y\n"
    got = tree.recorded(sent)
    assert not (tree.path / "y.py").exists()
    assert merge_trust.fingerprint(got) == merge_trust.fingerprint(fix) != merge_trust.fingerprint(both)


def test_nothing_is_recorded_for_a_tree_without_a_commit(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "app").mkdir()
    patch = tmp_path / "p"
    patch.write_text("--- /dev/null\n+++ b/app/n.py\n@@ -0,0 +1 @@\n+n\n")
    mode, _ = merge_trust.apply_patch(plain, patch)
    assert mode and merge_trust.applied_diff(plain, patch, mode, tmp_path / "i") == ""
    assert not merge_trust.record(tmp_path, repo="demo", patch="", agent=CC, base_sha="abc", packs=[{"id": "p"}])


def test_a_nul_inside_a_line_is_not_a_line_break() -> None:
    def diff(body: str, n: int) -> str:
        return f"diff --git a/x.sh b/x.sh\n--- a/x.sh\n+++ b/x.sh\n@@ -0,0 +1,{n} @@\n{body}"

    assert merge_trust.fingerprint(diff("+# a\0+b\n", 1)) != merge_trust.fingerprint(diff("+# a\n+b\n", 2))


@pytest.mark.parametrize("char", ["\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_only_a_newline_ends_a_diff_line(char: str) -> None:
    def diff(last: str, end: str = "\n") -> str:
        return end.join(["diff --git a/x.py b/x.py", "--- a/x.py", "+++ b/x.py", "@@ -1 +1,4 @@", " a",
                         f"+b{char} c", "+d = 1", f"+{last}", ""])

    assert merge_trust.fingerprint(diff("e = 1")) != merge_trust.fingerprint(diff("e = 2"))
    assert merge_trust.fingerprint(diff("e = 1")) == merge_trust.fingerprint(diff("e = 1", end="\r\n"))
    two = diff("e = 1") + diff("e = 1").replace("x.py", "y.py")
    assert merge_trust.diff_paths(two) == ["x.py", "y.py"]


def test_a_mirrors_diff_keeps_a_carriage_return_inside_a_line(tmp_path: Path) -> None:
    def git(*args: str) -> bytes:
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=tmp_path, check=True,
                              capture_output=True, timeout=60).stdout

    git("init", "-q", "-b", "dev")
    git("config", "core.autocrlf", "false")
    (tmp_path / "x.py").write_bytes(b"a\n")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    (tmp_path / "x.py").write_bytes(b"a\nb\r c\nd\n")
    git("commit", "-qam", "change")
    served = git("diff", "HEAD~1", "HEAD").decode()
    merged = trust_metrics.merged_fingerprints(tmp_path, git("rev-parse", "HEAD").decode().strip())
    assert merged == {"fingerprint": merge_trust.fingerprint(served),
                      "context_fingerprint": merge_trust.context_fingerprint(served)}


def test_a_mode_change_on_another_file_is_another_change() -> None:
    mode = "diff --git a/{0} b/{0}\nold mode 100644\nnew mode 100755\n"
    assert merge_trust.fingerprint(mode.format("run.sh")) != merge_trust.fingerprint(mode.format("deploy.sh"))


def test_the_same_change_as_a_bare_diff_or_a_git_diff_has_one_fingerprint() -> None:
    """An agent's patch and GitHub's diff of the PR can differ in form, not in the change."""
    bare = "--- app/x.py\t2026-12-01\n+++ app/x.py\t2026-12-02\n@@ -1,2 +1,2 @@\n ctx\n-a\n+b\n"
    assert merge_trust.fingerprint(bare) == merge_trust.fingerprint(FIX)


def test_an_empty_diff_has_no_fingerprint_and_an_undecodable_one_still_has_one() -> None:
    assert merge_trust.fingerprint("") == "" and merge_trust.fingerprint("\n\n") == ""
    raw = FIX.replace("+b", "+caf\udce9")  # a patch read from bytes with surrogateescape
    assert merge_trust.fingerprint(raw) not in ("", merge_trust.fingerprint(FIX))


def test_a_malformed_record_entry_is_skipped_not_fatal(tmp_path: Path) -> None:
    fp = merge_trust.fingerprint(FIX)
    (tmp_path / merge_trust.RECORD_NAME).write_text(json.dumps({
        "repo": "demo", "fingerprint": fp, "context_fingerprint": merge_trust.context_fingerprint(FIX), "agent": CC,
        "packs": ["junk", {"class": "x"}, {"id": "pack-demo-1"}]}) + "\n")
    got = merge_trust.derive("demo", 7, tmp_path, fetch=lambda r, n: {"diff": FIX, "title": "t", "head": "abc123"})
    assert got.packs == ["pack-demo-1"] and got.agent == CC and not got.problem
    assert got.head == "abc123"  # returned so the agent can merge with --match-head-commit


def test_a_corrupt_record_line_hides_no_later_run(tmp_path: Path) -> None:
    _validated(tmp_path)
    good = (tmp_path / merge_trust.RECORD_NAME).read_text()
    (tmp_path / merge_trust.RECORD_NAME).write_text("{not json\n" + good)
    assert [r["agent"] for r in merge_trust.matching(tmp_path, "demo", merge_trust.fingerprint(FIX), merge_trust.context_fingerprint(FIX))] == [CC]


# ── decide ───────────────────────────────────────────────────────────────────

def test_a_validated_pr_by_a_token_agent_at_auto_merge_may_merge(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _validated(tmp_path)
    _state(tmp_path, CC)
    body = _ask(client)
    assert body["may_merge"] is True, body
    assert body["derived"]["agent"] == CC and body["derived"]["packs"] == ["pack-demo-1"]
    assert body["derived"]["paths"] == ["app/x.py"]


def test_a_trailer_claiming_a_pack_or_agent_validate_never_recorded_cant_reach_auto_merge(
        client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _state(tmp_path, CC)
    _pr(monkeypatch)  # the PR's commit says Pack: pack-demo-1, Agent: claude-code:claude-opus-5.5
    # no validate_patch run at all
    body = _ask(client, agent=CC)
    assert body["may_merge"] is False and body["level"] != "auto_merge", body
    assert body["derived"]["unverified_claims"] == {"packs": ["pack-demo-1"], "agents": [CC]}
    assert "agent" in body["ignored"]["params"]
    # validated, but with the shared token: the run names no agent, so the trailer's agent counts for nothing
    _validated(tmp_path, agent="")
    body = _ask(client, agent=CC)
    assert body["may_merge"] is False and body["unit"] == "unknown/HIGH", body
    # validated by the agent, but a different change from the one the PR carries
    (tmp_path / merge_trust.RECORD_NAME).unlink()
    _validated(tmp_path, diff=_diff("app/x.py", line="harmless"))
    body = _ask(client, agent=CC)
    assert body["may_merge"] is False and "no validate_patch run" in body["reason"], body


def test_caller_supplied_paths_and_class_cant_hide_an_irreversible_path(client, tmp_path: Path, merge_ceiling,
                                                                          monkeypatch) -> None:
    real = _diff("app/x.py", "alembic/versions/0042_drop.py")
    _pr(monkeypatch, real)
    _validated(tmp_path, real)
    _state(tmp_path, CC)
    body = _ask(client, paths="app/x.py", **{"class": "style"}, title="Tidy")
    assert (body["rank"], body["level"]) == ("pr", "ready_pr") and body["sensitive"] and body["irreversible"], body
    assert body["may_merge"] is False and body["eligible_for"] == "merge", body
    assert set(body["ignored"]["params"]) == {"paths", "class", "title"}
    assert "alembic/versions/0042_drop.py" in body["derived"]["paths"]


def test_the_class_is_the_validated_packs_not_the_callers(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _validated(tmp_path, cls="injection")  # a security class: a person signs it off at every rank
    _state(tmp_path, CC)
    body = _ask(client, **{"class": "style"})  # the class the caller would like to be judged in
    assert body["sensitive"] and "security class injection" in body["reason"] and body["may_merge"] is False, body


@pytest.mark.parametrize("recorded", [("", "ssrf"), ("ssrf", ""), ("style", "ssrf"), ("ssrf", "style")])
def test_a_class_any_run_on_the_diff_gave_the_pack_counts(client, tmp_path: Path, merge_ceiling, monkeypatch,
                                                          recorded: tuple[str, str]) -> None:
    # a pack validated before it had its class, then again on the same diff: the first run's answer hid the second's
    _pr(monkeypatch)
    for cls in recorded:
        _validated(tmp_path, cls=cls)
    _state(tmp_path, CC)
    body = _ask(client)
    assert body["sensitive"] and "security class ssrf" in body["reason"] and body["may_merge"] is False, body
    assert body["derived"]["classes"] == sorted({*recorded} - {""})


def test_a_github_failure_fails_closed(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _validated(tmp_path)
    _state(tmp_path, CC)
    _state(tmp_path, "unknown")  # even a unit at merge

    def down(repo: str, n: int) -> dict:
        raise merge_trust.PrUnavailable("GitHub: URLError: timed out")

    monkeypatch.setattr("auditor.merge_trust.fetch_pr", down)
    body = _ask(client)
    assert body["rank"] == "pr" and body["may_merge"] is False and "fail closed" in body["reason"], body
    assert body["sensitive"]  # nothing is known about the change, so it is treated as sensitive
    assert body["derived"]["paths"] is None
    # an old-style call with no PR number can't be derived either
    old = client.get("/audit/autonomy/decide", params={"repo": "demo", "agent": CC, "paths": "app/x.py"}).json()
    assert old["rank"] == "pr" and old["may_merge"] is False and "no pr=" in old["reason"], old
    assert set(old["ignored"]["params"]) == {"agent", "paths"}


def test_a_github_error_inside_the_client_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "o/demo")
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def boom(self, slug, number):
        raise OSError("connection refused")

    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub.pull", boom)
    with pytest.raises(merge_trust.PrUnavailable):
        merge_trust.fetch_pr("demo", 7)


def test_fetch_pr_no_github_mirror_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    with pytest.raises(merge_trust.PrUnavailable):
        merge_trust.fetch_pr("demo", 7)


def test_the_tier_is_the_highest_of_the_validated_packs(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    """A PR counts in its highest pack's tier: the agent at merge in LOW only may merge a PR whose packs are all LOW,
    and an unreadable pack counts as HIGH."""
    def pack(pid: str, sev: str) -> None:
        write_pack(AgentCodingPack.from_dict({"work_item_id": pid, "kind": "nightly", "repo": {"name": "demo"},
                                              "priority": {"severity": sev}, "narrative": {"title": "Off by one"}}),
                   tmp_path)

    _pr(monkeypatch)
    _state(tmp_path, CC, tiers=("LOW",))
    pack("pack-demo-1", "LOW")
    _validated(tmp_path)
    body = _ask(client)
    assert (body["unit"], body["may_merge"]) == (f"{CC}/LOW", True), body
    # every run on this diff counts: the MEDIUM pack is neither the first nor the last of the three
    pack("pack-demo-2", "MEDIUM")
    pack("pack-demo-3", "LOW")
    assert merge_trust.record(tmp_path, repo="demo", patch=FIX, agent=CC, base_sha="0123456789abcdef",
                              packs=[{"id": "pack-demo-2", "class": ""}, {"id": "pack-demo-3", "class": ""}])
    body = _ask(client)
    assert (body["unit"], body["may_merge"]) == (f"{CC}/MEDIUM", False), body
    # a pack with no file to read its severity from
    assert merge_trust.record(tmp_path, repo="demo", patch=FIX, agent=CC, base_sha="0123456789abcdef",
                              packs=[{"id": "pack-demo-gone", "class": ""}])
    body = _ask(client)
    assert (body["unit"], body["may_merge"]) == (f"{CC}/HIGH", False), body


def test_a_pr_merges_only_where_the_agent_may_merge_in_every_tier_present(client, tmp_path: Path, merge_ceiling,
                                                                           monkeypatch) -> None:
    """A HIGH pack with a LOW one: the unit is HIGH, but the LOW tier must permit merge as well (#546 rule 5)."""
    def pack(pid: str, sev: str) -> None:
        write_pack(AgentCodingPack.from_dict({"work_item_id": pid, "kind": "nightly", "repo": {"name": "demo"},
                                              "priority": {"severity": sev}, "narrative": {"title": "Off by one"}}),
                   tmp_path)

    _pr(monkeypatch)
    pack("pack-demo-1", "LOW")
    pack("pack-demo-2", "HIGH")
    assert merge_trust.record(tmp_path, repo="demo", patch=FIX, agent=CC, base_sha="0123456789abcdef",
                              packs=[{"id": "pack-demo-1", "class": ""}, {"id": "pack-demo-2", "class": ""}])
    _state(tmp_path, CC, tiers=("HIGH",))
    _state(tmp_path, CC, rank="pr", tiers=("LOW",))
    body = _ask(client)
    assert (body["unit"], body["rank"], body["may_merge"]) == (f"{CC}/HIGH", "pr", False), body
    assert body["tiers"] == {"LOW": "pr", "HIGH": "merge"} and "held by LOW" in body["reason"], body
    _state(tmp_path, CC, tiers=("LOW",))
    assert _ask(client)["may_merge"] is True


def test_a_draft_pr_never_gets_auto_merge(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch, draft=True)
    _validated(tmp_path)
    _state(tmp_path, CC)
    body = _ask(client)
    assert body["level"] == "ready_pr" and body["may_merge"] is False and "draft" in body["reason"], body


# ── what validate_patch records ──────────────────────────────────────────────

def _resolved_pack(tmp_path: Path) -> None:
    write_pack(AgentCodingPack.from_dict({"work_item_id": "pack-demo-1", "kind": "nightly", "repo": {"name": "demo"},
                                          "narrative": {"title": "t"},
                                          "governance": {"finding_class": {"id": "ssrf"}}}), tmp_path)


@pytest.mark.parametrize("token_agent", [CC, ""])
def test_validate_patch_records_the_tokens_agent_never_the_requests(tmp_path: Path, monkeypatch,
                                                                    token_agent: str) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    _resolved_pack(tmp_path)
    req = api_evidence._ValidatePatchRequest(repo="demo", patch=FIX, pack_id="pack-demo-1", agent="spoofed:x")
    _, tok = action_log.new_request()
    try:
        action_log.set_caller("agent" if token_agent else "token", agent=token_agent, scope="work")
        api_evidence._record_validated_change(req, {"passed": True, "base_sha": "abc"},
                                           [{"pack": {"id": "pack-demo-1", "updated": True, "status": "resolved"}}],
                                           FIX)
    finally:
        action_log.end_request(tok)
    [run] = merge_trust.matching(tmp_path, "demo", merge_trust.fingerprint(FIX), merge_trust.context_fingerprint(FIX))
    assert run["agent"] == token_agent and "spoofed" not in json.dumps(run)
    assert run["packs"] == [{"id": "pack-demo-1", "class": "ssrf"}]


def test_a_run_that_resolved_nothing_is_not_recorded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    _resolved_pack(tmp_path)
    req = api_evidence._ValidatePatchRequest(repo="demo", patch=FIX, pack_id="pack-demo-1")
    for response, status in (({"passed": True}, "unverified"), ({"passed": False}, "resolved")):
        api_evidence._record_validated_change(req, response,
                                           [{"pack": {"id": "pack-demo-1", "updated": True, "status": status}}], FIX)
    assert not (tmp_path / merge_trust.RECORD_NAME).exists()


# ── shared-token runs (#503) ─────────────────────────────────────────────────

def test_an_agents_run_isnt_cancelled_by_a_shared_token_run_on_the_same_diff(
        client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    # #503: pack-loop PRs validated through an MCP connection that carried the shared token were "unknown", and
    # re-validating the same diff with the agent's token still was: the empty-agent run counted as a second agent.
    _pr(monkeypatch)
    _state(tmp_path, CC)
    _validated(tmp_path, agent="")
    _validated(tmp_path, agent=CC)
    body = _ask(client)
    assert body["derived"]["agent"] == CC and body["derived"]["problem"] == "", body
    assert body["may_merge"] is True, body


def test_a_pr_validated_only_with_the_shared_token_says_so(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _state(tmp_path, CC)
    _validated(tmp_path, agent="")
    body = _ask(client)
    assert body["derived"]["agent"] == "unknown" and body["may_merge"] is False, body
    assert body["derived"]["problem"] == merge_trust.SHARED_TOKEN_ONLY
    assert "AI_AUDIT_AGENT_TOKEN" in body["reason"]


def test_two_agents_on_one_diff_still_credit_neither(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _state(tmp_path, CC)
    _validated(tmp_path, agent=CC)
    _validated(tmp_path, agent="cursor")
    body = _ask(client)
    assert body["derived"]["agent"] == "unknown" and body["may_merge"] is False, body
    assert "2 different agents" in body["derived"]["problem"]


# ── a binary file, written two ways (#546) ───────────────────────────────────

BLOB, OTHER_BLOB = "4" * 40, "5" * 40


def _bin_diff(text_line: str, *, binary_patch: bool, blob: str = BLOB) -> str:
    """A PR changing app/x.py and a binary file: as ``git diff --binary`` writes it (full index line, the data), or
    as GitHub's PR diff does (abbreviated index, "Binary files ... differ")."""
    if binary_patch:
        # the blocks ``git diff --binary --full-index`` writes for a 10-byte file grown to 13 bytes (NULs in both)
        section = (f"index {'3' * 40}..{blob} 100644\nGIT binary patch\nliteral 13\nUcmZ>CVsLhGb#wRd^z!xr02O=#PXGV_\n\n"
                   "literal 10\nRcmZ>CVsLhGb#wRd1ON<j0&V~R\n\n")
    else:
        section = f"index 3333333..{blob[:7]} 100644\nBinary files a/img/logo.png and b/img/logo.png differ\n"
    return _diff("app/x.py", line=text_line) + f"diff --git a/img/logo.png b/img/logo.png\n{section}"


def _github(diff: str, files: list[dict] | None) -> object:
    return lambda repo, n: {"diff": diff, "messages": [], "files": files}


FILES = [{"filename": "app/x.py", "status": "modified", "sha": "1" * 40},
         {"filename": "img/logo.png", "status": "modified", "sha": BLOB}]


_B85 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!#$%&()*+-;<=>?@^_`{|}~"


def _git_base85(line: str) -> tuple[int, int, bytes]:
    """A ``GIT binary patch`` data line: its length char (the deflated byte count), its char count, and the bytes
    it decodes to (git's base85, 5 chars per 4 bytes, the last group padded)."""
    n = ord(line[0]) - ord("A") + 1 if line[0] <= "Z" else ord(line[0]) - ord("a") + 27
    data, out = line[1:], bytearray()
    for i in range(0, len(data), 5):
        v = 0
        for c in data[i:i + 5].ljust(5, _B85[0]):
            v = v * 85 + _B85.index(c)
        out += (v & 0xFFFFFFFF).to_bytes(4, "big")
    return n, len(data), bytes(out[:n])


def test_git_base85_zero_pads_a_partial_group() -> None:
    # Git pads the encoded zero bytes with the zero-value base85 digit.
    assert _git_base85("A1") == (1, 1, b"\x03")


def test_the_binary_fixture_is_git_base85_that_inflates_to_its_literal_size() -> None:
    """The fixture models ``git diff --binary``: each block's length char is the byte count its data decodes to, the
    data has 5 chars per 4 bytes, and it inflates (zlib) to the block's declared ``literal`` size."""
    blocks = re.findall(r"^literal (\d+)\n(\S+)$", _bin_diff("b", binary_patch=True), re.MULTILINE)
    assert len(blocks) == 2
    for declared, line in blocks:
        n, chars, raw = _git_base85(line)
        assert chars == -(-n // 4) * 5, f"literal {declared}: {chars} chars for {n} bytes"
        assert len(raw) == n and len(zlib.decompress(raw)) == int(declared)


def test_a_binary_run_matches_githubs_diff_only_with_the_same_blob(tmp_path: Path) -> None:
    """The PR-254 shape: the agent validated a --binary patch, GitHub serves "Binary files ... differ". It matches
    when GitHub's file list gives the binary file the blob the run made, and not when the bytes differ."""
    patch, github = _bin_diff("b", binary_patch=True), _bin_diff("b", binary_patch=False)
    assert merge_trust.fingerprint(patch) != merge_trust.fingerprint(github)  # why it never matched before
    _validated(tmp_path, patch)
    assert json.loads((tmp_path / merge_trust.RECORD_NAME).read_text())["binary_blobs"] == {"img/logo.png": BLOB}
    d = merge_trust.derive("demo", 7, tmp_path, fetch=_github(github, FILES))
    assert (d.agent, d.problem, d.packs) == (CC, "", ["pack-demo-1"])
    # same text, other bytes in the binary file: GitHub's diff reads the same, the blob doesn't
    other = [FILES[0], {**FILES[1], "sha": OTHER_BLOB}]
    other_diff = _bin_diff("b", binary_patch=False, blob=OTHER_BLOB)
    d = merge_trust.derive("demo", 7, tmp_path, fetch=_github(other_diff, other))
    assert d.agent == "" and d.packs == []


def test_a_changed_binary_with_a_different_text_change_does_not_match(tmp_path: Path) -> None:
    _validated(tmp_path, _bin_diff("b", binary_patch=True))
    for other in (_bin_diff("c", binary_patch=False), _bin_diff("c", binary_patch=True)):
        d = merge_trust.derive("demo", 7, tmp_path, fetch=_github(other, FILES))
        assert d.agent == "" and d.packs == [] and "fingerprint matches none" in d.problem


@pytest.mark.parametrize("files", [None, [FILES[0]], [FILES[0], {**FILES[1], "sha": ""}],
                                   [FILES[0], {**FILES[1], "status": "removed"}]],
                         ids=["no-file-list", "path-missing", "no-sha", "removed-on-one-side"])
def test_a_binary_blob_that_cant_be_established_fails_closed(tmp_path: Path, files: list[dict] | None) -> None:
    _validated(tmp_path, _bin_diff("b", binary_patch=True))
    d = merge_trust.derive("demo", 7, tmp_path, fetch=_github(_bin_diff("b", binary_patch=False), files))
    assert d.agent == "" and d.packs == [] and "binary file" in d.problem


def test_a_binary_run_recorded_without_shas_matches_nothing(tmp_path: Path) -> None:
    """A patch whose binary file has no full index line, or a record from before blob shas, can't show the bytes."""
    abbreviated = _bin_diff("b", binary_patch=True).replace(f"{'3' * 40}..{BLOB}", "3333333..4444444")
    assert merge_trust.binary_blobs(abbreviated) is None
    _validated(tmp_path, abbreviated)
    rec = json.loads((tmp_path / merge_trust.RECORD_NAME).read_text())
    assert "binary_blobs" not in rec and rec["binary_fingerprint"]
    d = merge_trust.derive("demo", 7, tmp_path, fetch=_github(_bin_diff("b", binary_patch=False), FILES))
    assert d.agent == "" and d.packs == []


def test_a_record_from_553_matches_no_binary_pr_on_the_marker_alone(tmp_path: Path) -> None:
    """Records written between #553 and the exact match have a binary_fingerprint and no blob shas: they fail
    closed, whatever GitHub says the blobs are."""
    patch = _bin_diff("b", binary_patch=True)
    rec = {"at": "2026-12-08T12:30:00+00:00", "repo": "demo", "fingerprint": merge_trust.fingerprint(patch),
           "context_fingerprint": merge_trust.context_fingerprint(patch),
           "binary_fingerprint": merge_trust.binary_fingerprint(patch), "agent": CC, "base_sha": "0" * 12,
           "packs": [{"id": "pack-demo-1", "class": ""}]}
    (tmp_path / merge_trust.RECORD_NAME).write_text(json.dumps(rec) + "\n")
    for diff in (_bin_diff("b", binary_patch=False), patch):
        d = merge_trust.derive("demo", 7, tmp_path, fetch=_github(diff, FILES))
        assert d.agent == "" and d.packs == []


def test_a_text_only_diff_needs_no_file_list_and_a_run_kept_without_context_matches_no_pr(tmp_path: Path) -> None:
    assert merge_trust.binary_fingerprint(FIX) == "" and merge_trust.binary_blobs(FIX) == {}
    _validated(tmp_path, FIX)
    rec = json.loads((tmp_path / merge_trust.RECORD_NAME).read_text())
    assert "binary_fingerprint" not in rec and "binary_blobs" not in rec
    # a record written before any of this: its plain fingerprint, nothing else
    old = {"at": "2026-12-07T06:00:00+00:00", "repo": "demo", "fingerprint": merge_trust.fingerprint(_diff("app/y.py")),
           "agent": CC, "base_sha": "0" * 12, "packs": [{"id": "pack-demo-2", "class": ""}]}
    with (tmp_path / merge_trust.RECORD_NAME).open("a") as fh:
        fh.write(json.dumps(old) + "\n")
    for diff, agent, packs in ((FIX, CC, ["pack-demo-1"]), (_diff("app/y.py"), "", [])):
        for files in (None, FILES):  # a text-only PR never needs GitHub's file list
            d = merge_trust.derive("demo", 9, tmp_path, fetch=_github(diff, files))
            assert (d.agent, d.packs) == (agent, packs)


def test_apply_patch_timeout_returns_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TimeoutExpired from subprocess.run is caught, recorded as error, and all modes are tried before returning ("", error)."""
    plain = tmp_path / "plain"
    plain.mkdir()
    patch = tmp_path / "p"
    patch.write_text("--- /dev/null\n+++ b/app/n.py\n@@ -0,0 +1 @@\n+n\n")

    def mock_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 120)

    monkeypatch.setattr(subprocess, "run", mock_run)
    mode, error = merge_trust.apply_patch(plain, patch)
    assert mode == ""
    assert "timed out after 120 seconds" in error

