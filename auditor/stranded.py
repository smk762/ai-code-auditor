"""Stranded agent work: changes done but left outside a PR, and PRs left stuck (auditor/house_rules.md).

Two entry points share one check of a git worktree:

* **Stop hook** (``python -I -m auditor.stranded --hook``, installed by ``scripts/install_agent_pack_awareness.sh``
  into each repo's ``.claude/settings.local.json``). When a Claude Code session is about to stop, it looks at the
  worktrees of the session's repo that the session's own tool calls named (a worktree's path or branch; in the
  shared main checkout, a dirty file's path) and blocks the stop once if any of them has uncommitted changes,
  commits on no remote, or a pushed branch with no PR. A stale or obsolete edit is not one of those: an older
  copy of a file ``origin/<base>`` has already replaced, on a branch that base already contains (house rules
  §2). Other sessions' work, however recent, is never counted. The second stop goes through, so an agent that is waiting on the user says so and stops.
  Claude Code marks that stop with ``stop_hook_active``. Cursor runs the same hook without that field and with no
  loop limit of its own: it sends ``loop_count``. So the hook also keeps its own count of what it held, per session
  (``_may_hold``), and no editor's payload can make it hold a session forever. A check that can't run (no git, no gh, bad input) lets the stop through: a broken hook
  never traps a session.
* **Sweep** (``ai-audit stranded``, daily timer). Every worktree of every suite working checkout, plus the
  open PRs that are red, conflicting or labelled ``needs-human``. ``--prune`` removes worktrees whose branch is
  merged and whose tree is clean: never one with changes, never the main checkout.

Untracked files count only off the default branch: the shared main checkout keeps untracked run output. A PR
lookup that fails is ``unknown``, never "no PR", so a missing ``gh`` login can't block a session. Nothing here
fetches, writes a mirror, or reads anything that gates packs or autonomy.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex.fs import PathRefused, is_within, safe_join

from auditor import check_runs

logger = logging.getLogger(__name__)

REPORT_NAME = "stranded.json"
NEEDS_HUMAN = "needs-human"
_GIT_TIMEOUT_S = 10
_GH_TIMEOUT_S = 15
QUIET_S = 6 * 3600  # a merged worktree is pruned only after this long untouched

SAME_HOLDS = 1  # holds for the same work in one session, where the editor doesn't say a stop follows a hold
SAME_HOLDS_FLAGGED = 3  # the same where it does (``stop_hook_active``): a later turn may be held again
SESSION_HOLDS = 10  # holds in one session, whatever they found
HOLDS_KEPT_S = 30 * 86400

UNKNOWN = "unknown"  # a PR lookup that couldn't run
PrLookup = Callable[[Path, str], "dict[str, Any] | None | str"]


@dataclass
class Item:
    kind: str  # uncommitted | unpushed | no_pr | red_ci | conflicting | needs_human | merged_worktree
    repo: str
    path: str
    branch: str
    detail: str
    url: str = ""
    files: list[str] = field(default_factory=list)  # every uncommitted path; ``detail`` shows the first five


@dataclass
class Worktree:
    path: Path
    branch: str  # "" when detached
    head: str


@dataclass
class Report:
    generated_at: str
    items: list[Item] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _git(path: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                       timeout=_GIT_TIMEOUT_S, check=True)
    return r.stdout


def worktrees(repo: Path) -> list[Worktree]:
    out, cur = [], {}
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines() + [""]:
        if not line:
            if cur.get("worktree") and "bare" not in cur and "prunable" not in cur:
                out.append(Worktree(Path(cur["worktree"]), cur.get("branch", "").removeprefix("refs/heads/"),
                                    cur.get("HEAD", "")))
            cur = {}
            continue
        k, _, v = line.partition(" ")
        cur[k] = v
    return out


def default_branch(path: Path) -> str:
    """The PR base: ``dev`` wherever ``origin/dev`` exists (the suite's rule, whatever GitHub's default says),
    else ``origin/HEAD``'s branch, else ``dev``."""
    try:
        _git(path, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/dev")
        return "dev"
    except (subprocess.SubprocessError, OSError):
        pass
    try:
        ref = _git(path, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD").strip()
        return ref.removeprefix("refs/remotes/origin/") or "dev"
    except (subprocess.SubprocessError, OSError):
        return "dev"


def _dirty(path: Path, *, untracked: bool) -> list[str]:
    """The paths ``git status`` reports in *path*, as they are on disk (a rename's new path). ``-z``: without it
    git C-quotes a non-ASCII or odd name (``"caf\\303\\251.py"``), which names no file."""
    r = subprocess.run(["git", "-C", str(path), "status", "--porcelain", "-z",
                        f"--untracked-files={'normal' if untracked else 'no'}"], capture_output=True,
                       encoding="utf-8", errors="surrogateescape", timeout=_GIT_TIMEOUT_S, check=True)
    fields = r.stdout.split("\0")
    out, i = [], 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        out.append(entry[3:])
        if entry[0] in "RC" or entry[1] in "RC":  # a rename or copy: its source is the next field
            i += 1
    return out


def _unpushed(path: Path) -> int:
    """Commits at HEAD on no remote-tracking branch."""
    return int(_git(path, "rev-list", "--count", "HEAD", "--not", "--remotes").strip() or 0)


def _ahead(path: Path, base: str) -> int:
    """Commits on HEAD that ``origin/<base>`` does not have. A failed comparison raises: 0 would hide stranded work."""
    return int(_git(path, "rev-list", "--count", f"origin/{base}..HEAD").strip() or 0)


def _contained(path: Path, base: str) -> bool:
    """HEAD is already in ``origin/<base>``: this branch has no commit of its own."""
    try:
        _git(path, "merge-base", "--is-ancestor", "HEAD", f"origin/{base}")
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def _tip_blob(path: Path, base: str, rel: str) -> str:
    """The blob of *rel* at ``origin/<base>``, or "" when that tip has no such path.

    A missing ``origin/<base>`` raises: "" would look like the path is absent, and a caller
    could treat the whole tip as empty instead of an unresolvable ref."""
    ref = f"origin/{base}"
    _git(path, "rev-parse", "--verify", "--quiet", ref)
    try:
        return _git(path, "rev-parse", "--verify", "--quiet", f"{ref}:{rel}").strip()
    except subprocess.CalledProcessError:
        return ""


def _work_blob(path: Path, rel: str) -> str | None:
    """The working-tree blob of *rel*, "" when it is gone, None when it isn't a file we can hash."""
    try:
        file = safe_join(path, rel, label="working-tree file")
    except PathRefused:
        return None
    if file.is_file():
        try:
            return _git(path, "hash-object", "--", rel).strip()
        except (subprocess.SubprocessError, OSError):
            return None
    # a dangling link is present (git holds the link itself): not gone, and no blob to compare
    return None if os.path.lexists(path / rel) else ""  # the link itself, not the path it resolves to


def _history_blobs(path: Path, base: str, rel: str) -> set[str]:
    """Blobs of *rel* in ``origin/<base>``'s history. Empty when git can't say, so nothing looks stale."""
    try:
        out = _git(path, "rev-list", "--objects", f"origin/{base}", "--", rel)
    except (subprocess.SubprocessError, OSError):
        return set()
    blobs = set()
    for line in out.splitlines():
        oid, _, name = line.partition(" ")
        if name == rel and oid:
            blobs.add(oid)
    return blobs


def _stale_file(path: Path, base: str, rel: str) -> bool:
    """*rel* is an older copy of a file ``origin/<base>`` already replaced, or it already matches that tip."""
    work = _work_blob(path, rel)
    if work is None:
        return False
    tip = _tip_blob(path, base, rel)
    if work == tip:
        return True
    if not work:
        return False  # deleted locally while the tip still has the file
    return work in _history_blobs(path, base, rel)


def _untracked_in(path: Path, rel: str) -> list[str]:
    """The untracked files in the directory *rel*, which ``git status`` names alone; a repo inside is ``dir/``."""
    return [f for f in _git(path, "ls-files", "--others", "--exclude-standard", "-z", "--", rel).split("\0") if f]


def _holds_only_worktrees(path: Path, rel: str) -> bool:
    """*rel* is an untracked directory with nothing in it but this repo's own linked worktrees (``.worktrees/``).
    Each of those is checked by itself; the directory around them is not work. False when git can't say."""
    if not rel.endswith("/"):
        return False
    try:
        inside = _untracked_in(path, rel)
        linked = {w.path.resolve() for w in worktrees(path)}
    except (subprocess.SubprocessError, OSError, ValueError):
        return False
    return bool(inside) and all((path / f).resolve() in linked for f in inside)


def _live_files(path: Path, base: str, files: list[str]) -> list[str]:
    """Drop directories that only hold linked worktrees, and stale or obsolete edits on a branch ``origin/<base>`` already contains (house rules §2). A checkout
    that isn't contained, or a file whose blob ``dev`` has never had, stays: that is still work."""
    files = [f for f in files if not _holds_only_worktrees(path, f)]
    if not files or not _contained(path, base):
        return files
    return [f for f in files if not _stale_file(path, base, f)]


def gh_pr(path: Path, branch: str) -> dict[str, Any] | None | str:
    """The newest PR whose head is *branch* (any state), None when there is none, ``UNKNOWN`` when gh can't say."""
    try:
        r = subprocess.run(["gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "1",
                            "--json", "number,state,url"], cwd=path, capture_output=True, text=True,
                           timeout=_GH_TIMEOUT_S, check=True)
        rows = json.loads(r.stdout or "[]")
    except (subprocess.SubprocessError, OSError, ValueError):
        return UNKNOWN
    return rows[0] if rows else None


def check_worktree(repo: str, wt: Worktree, *, base: str, pr_lookup: PrLookup = gh_pr) -> list[Item]:
    """What is stranded in one worktree: changes outside a commit, commits outside a remote, a branch outside a PR."""
    on_default = wt.branch in (base, "main", "master")
    items = []
    if files := _live_files(wt.path, base, _dirty(wt.path, untracked=not on_default)):
        shown = ", ".join(files[:5]) + (f" (+{len(files) - 5} more)" if len(files) > 5 else "")
        items.append(Item("uncommitted", repo, str(wt.path), wt.branch, f"{len(files)} file(s): {shown}", files=files))
    try:
        if on_default:
            if (n := _ahead(wt.path, base)) and _unpushed(wt.path):
                items.append(Item("unpushed", repo, str(wt.path), wt.branch,
                                  f"{n} commit(s) on {wt.branch} itself: move them to a branch and a PR"))
            return items
        if n := _unpushed(wt.path):
            what = f"branch {wt.branch}" if wt.branch else "a detached HEAD"
            items.append(Item("unpushed", repo, str(wt.path), wt.branch, f"{n} commit(s) on {what} were never pushed"))
        elif wt.branch and _ahead(wt.path, base):
            pr = pr_lookup(wt.path, wt.branch)
            if pr is None:
                items.append(Item("no_pr", repo, str(wt.path), wt.branch, f"pushed, but no PR into {base}"))
        return items
    except (subprocess.SubprocessError, OSError):
        # A failed ahead comparison must not hide uncommitted work already found. A clean tree still
        # raises: reporting 0 commits ahead would hide stranded commits.
        if items:
            return items
        raise


def session_inputs(transcript_path: str) -> list[str] | None:
    """Every string in the inputs of this session's own tool calls (commands, file paths, patterns), from its
    transcript; None when the transcript can't be read. Tool *results* are left out: a ``git worktree list``
    output names every session's worktrees, and reading one doesn't make them this session's."""
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    try:
        # errors="replace": a transcript still being appended can end mid-character; keep the intact lines
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"tool_use"' not in line:
                    continue
                try:
                    msg = (json.loads(line) or {}).get("message") or {}
                except (ValueError, AttributeError):
                    continue
                for c in msg.get("content") or [] if isinstance(msg, dict) else []:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        walk(c.get("input"))
    except OSError:
        return None
    return out


def _names(text: str, token: str) -> bool:
    """*token* in *text* as a whole path or ref, not inside a longer one. The substring check only saves time: a
    stop asks this for every worktree and every tool-call string, and the pattern can't match without the token."""
    return token in text and bool(re.search(rf"(?<![\w./-]){re.escape(token)}(?![\w-]|\.\w)", text))


_VALUE = r"""(?:"[^"]*"|'[^']*'|[^\s"'])+"""  # one shell word, quoted parts and all
# git's options before its subcommand: the ones whose value is the next word, else any other flag but -c and -C
_GIT_OPTION = (rf"(?:(?:-c|--namespace|--config-env)\s+{_VALUE}"
               rf"|(?!-[cC]\s|--(?:namespace|config-env)\s)--?[A-Za-z][\w-]*(?:={_VALUE})?)\s+")
_MOVES = re.compile(
    r"(?:^|[;&|({`\n])\s*(?:cd|pushd)\s"
    rf"|\bgit\s+(?:{_GIT_OPTION})*(?:-C\s|--(?:git-dir|work-tree)[=\s])"
    # the same through the environment: an assignment before a command, or an export
    rf"|(?:^|[;&|(\n]|\bexport\s|\benv\s)\s*(?:\w+={_VALUE}[ \t]+)*GIT_(?:DIR|WORK_TREE)=")


def _runs_in_main(text: str, main: Path, others: list[Path]) -> bool:
    """A command that works in the main checkout itself: it neither changes directory (``cd``, ``pushd``), points git
    at another one (``-C``, ``--git-dir``, ``--work-tree``, ``GIT_DIR``, ``GIT_WORK_TREE``) nor names another worktree."""
    return not _MOVES.search(text) and not any(str(o) in text for o in others)


def attributed(wt: Worktree, main: Path, others: list[Path], inputs: list[str], *, base: str) -> list[str]:
    """The paths this session is responsible for in *wt*, always as a list. A linked worktree is the session's
    when its tool calls named its path or its branch, and the whole worktree is then marked by its own path;
    nothing otherwise. The shared main checkout holds other sessions' edits too, so there it answers with the
    dirty files the session itself touched (by absolute path, or by relative path in a command run there)."""
    if wt.path.resolve() != main.resolve():
        named = any(_names(t, str(wt.path)) for t in inputs)
        return [str(wt.path)] if named or bool(wt.branch and wt.branch not in (base, "main", "master")
                                                and any(_names(t, wt.branch) for t in inputs)) else []
    mine = []
    for rel in _dirty(wt.path, untracked=wt.branch not in (base, "main", "master")):
        absolute = str(wt.path / rel)
        if any(_names(t, absolute.rstrip("/")) or (_names(t, rel.rstrip("/")) and _runs_in_main(t, main, others))
               for t in inputs):
            mine.append(rel)
    return mine


def _touched_since(wt: Worktree, since: float) -> bool:
    """A dirty file or a HEAD move in *wt* newer than *since*. A probe that fails (a locked index, git missing,
    an I/O error) answers True: a worktree we can't read may hold work, so it is never taken for idle and pruned."""
    try:
        for rel in _dirty(wt.path, untracked=True):
            p = wt.path / rel
            if not is_within(wt.path, p):  # a link out of the worktree (a shared .venv): adding it stamped its folder
                p = safe_join(wt.path, Path(rel).parent, allow_root=True, label="dirty path")
            # A deleted path has no mtime of its own: deleting it stamped the directory it was in (or, when
            # that went too, the nearest one left).
            while not os.path.lexists(p) and p != wt.path:
                p = p.parent
            if p.lstat().st_mtime >= since:
                return True
        git_dir = Path(_git(wt.path, "rev-parse", "--absolute-git-dir").strip())
        log = git_dir / "logs" / "HEAD"
        return log.exists() and log.stat().st_mtime >= since
    except (subprocess.SubprocessError, OSError, PathRefused) as exc:
        logger.warning("can't tell whether %s was touched (%s); keeping it", wt.path, exc)
        return True


def _holds_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "ai-audit" / "stop-holds"


def _follows_a_hold(payload: dict[str, Any]) -> bool:
    """The editor says this stop comes after a hook already sent the agent back: Claude Code's
    ``stop_hook_active``, or Cursor's ``loop_count`` above 0."""
    count = payload.get("loop_count")
    return bool(payload.get("stop_hook_active")) or (isinstance(count, int | float) and count > 0)


def _files_in(item: Item, heads: dict[str, str]) -> list[str]:
    """*item*'s files, each untracked directory replaced by the files in it, less any linked worktree (*heads*)."""
    out = []
    for rel in item.files:
        inside: list[str] = []
        git_failed = False
        if rel.endswith("/"):
            try:
                inside = [f for f in _untracked_in(Path(item.path), rel) if str(Path(item.path) / f) not in heads]
            except (subprocess.SubprocessError, OSError, ValueError):
                git_failed = True
                # git can't say: the directory stands for itself
            out += inside or ([rel] if git_failed else [])
        else:
            out.append(rel)
    return out


def _marks(item: Item, heads: dict[str, str]) -> list[str]:
    """What the hold count knows *item* by, one hash per piece of work, so a leftover already answered for stays
    answered when something else is found beside it. An uncommitted file is its path and last write; an untracked
    directory is the files in it, since its own mtime misses an edit inside and moves when one is deleted. Commits
    are the HEAD of their linked worktree (*heads*): the next unpushed commit reads "1 commit(s)" again. The main
    checkout is in no *heads*, since other sessions move its HEAD; there the detail stands."""
    if not item.files:
        marks = [heads.get(item.path, item.detail)]
    else:
        marks = []
        for rel in _files_in(item, heads):
            try:
                st = safe_join(item.path, rel, label="uncommitted file").lstat()
                marks.append(f"{rel}\0{st.st_mtime_ns}\0{st.st_size}")
            except (OSError, PathRefused):  # deleted, or a link out of the worktree (a shared .venv): known by name
                marks.append(rel)
    work = f"{item.path}\0{item.branch}\0{item.kind}\0"
    return [hashlib.sha256((work + m).encode("utf-8", "surrogateescape")).hexdigest() for m in marks]


def _may_hold(payload: dict[str, Any], found: list[Item], heads: dict[str, str]) -> bool:
    """Count this hold against the session's limits; False when nothing in *found* is new or the session's holds are
    used up. The count is read, checked and written under one exclusive lock, so two stops that run at once can't both
    pass the limits, and is written before the hold is given. A count that can't be read or written means no hold: a
    hold nobody counts can repeat."""
    from auditor.fsutil import atomic_write_text

    session = str(payload.get("session_id") or payload.get("conversation_id") or payload.get("transcript_path"))
    marks = {m for i in found for m in _marks(i, heads)}
    same = SAME_HOLDS_FLAGGED if "stop_hook_active" in payload else SAME_HOLDS
    folder = _holds_dir()
    file = folder / f"{hashlib.sha256(session.encode('utf-8', 'surrogateescape')).hexdigest()}.json"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / ".holds.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                held = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"holds": 0, "marks": {}}
                if held["holds"] >= SESSION_HOLDS or all(held["marks"].get(m, 0) >= same for m in marks):
                    return False
                held["holds"] += 1
                held["marks"].update({m: held["marks"].get(m, 0) + 1 for m in marks})
                atomic_write_text(file, json.dumps(held))
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("can't count this hold (%s); letting the stop through", exc)
        return False
    for old in folder.glob("*.json"):
        try:
            if old.stat().st_mtime < time.time() - HOLDS_KEPT_S:
                old.unlink()
        except OSError:
            continue
    return True


def hook(payload: dict[str, Any], *, pr_lookup: PrLookup = gh_pr) -> dict[str, Any] | None:
    """The Stop hook's answer: a block with the reason, or None to let the stop through. Only work this session
    did counts (``attributed``); without a readable transcript nothing can be attributed, and the stop goes through."""
    # Cursor also runs this hook for a turn the user interrupted or that failed, and would send the agent back to work
    if _follows_a_hold(payload) or payload.get("status") in ("aborted", "error"):
        return None
    inputs = session_inputs(str(payload.get("transcript_path") or ""))
    if not inputs:
        return None
    cwd = Path(str(payload.get("cwd") or os.getcwd()))
    try:
        top = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
        trees = worktrees(top)
        main = trees[0].path if trees else top  # git lists the main worktree first
    except (subprocess.SubprocessError, OSError):
        return None
    base = default_branch(top)
    others = [w.path for w in trees if w.path.resolve() != main.resolve()]
    found: list[Item] = []
    for wt in trees:
        try:
            mine = attributed(wt, main, others, inputs, base=base)
            if wt.path.resolve() == main.resolve():  # the shared main checkout: only work this session touched
                on_default = wt.branch in (base, "main", "master")
                committed_here = any("git commit" in t and _runs_in_main(t, main, others) for t in inputs)
                named_branch = bool(wt.branch and not on_default and any(_names(t, wt.branch) for t in inputs))
                if live := _live_files(wt.path, base, mine):
                    shown = ", ".join(live[:5]) + (f" (+{len(live) - 5} more)" if len(live) > 5 else "")
                    found.append(Item("uncommitted", main.name, str(wt.path), wt.branch, f"{len(live)} file(s): {shown}",
                                      files=live))
                if on_default:
                    try:
                        n = _ahead(wt.path, base)
                    except (subprocess.SubprocessError, OSError):
                        n = None  # unknown: do not treat a failed comparison as zero commits ahead
                    if n and _unpushed(wt.path) and committed_here:
                        found.append(Item("unpushed", main.name, str(wt.path), wt.branch,
                                          f"{n} commit(s) on {wt.branch} itself: move them to a branch and a PR"))
                elif committed_here or named_branch:
                    try:
                        if n := _unpushed(wt.path):
                            what = f"branch {wt.branch}" if wt.branch else "a detached HEAD"
                            found.append(Item("unpushed", main.name, str(wt.path), wt.branch,
                                              f"{n} commit(s) on {what} were never pushed"))
                        elif wt.branch and _ahead(wt.path, base) and pr_lookup(wt.path, wt.branch) is None:
                            found.append(Item("no_pr", main.name, str(wt.path), wt.branch,
                                              f"pushed, but no PR into {base}"))
                    except (subprocess.SubprocessError, OSError):
                        pass
                continue
            if not mine:  # a linked worktree no tool call named: nothing of this session's in it
                continue
            found += check_worktree(main.name, wt, base=base, pr_lookup=pr_lookup)
        except (subprocess.SubprocessError, OSError):
            continue
    heads = {str(w.path): w.head for w in trees if w.path.resolve() != main.resolve()}
    if not found or not _may_hold(payload, found, heads):
        return None
    lines = [f"- {i.path} ({i.branch or 'detached'}): {i.kind}: {i.detail}" for i in found]
    reason = ("Work is stranded outside a PR (house rules, GET /audit/house-rules):\n" + "\n".join(lines) +
              f"\nFor each line, do the one that fits:\n- Work {base} does not have: commit it, push, and open a PR "
              f"into {base}; for a stop before it's done, open a draft PR that says where you stopped.\n"
              "- A scratch file you made (a saved diff, a log): delete it.\n"
              "- Anything else, or you are waiting on the user: leave it, say so in one line and stop. "
              "That is a complete answer.\n"
              "A stale or obsolete edit is not this work: an older copy of a file already replaced on "
              f"{base}, on a branch {base} already contains. Leave it, and do not commit it or open a PR for it.")
    return {"decision": "block", "reason": reason}


def _open_prs(path: Path) -> list[dict[str, Any]] | str:
    try:
        r = subprocess.run(["gh", "pr", "list", "--state", "open", "--limit", "100", "--json",
                            "number,title,url,headRefName,isDraft,mergeable,labels,statusCheckRollup"],
                           cwd=path, capture_output=True, text=True, timeout=_GH_TIMEOUT_S * 2, check=True)
        return json.loads(r.stdout or "[]")
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return f"gh pr list failed: {exc}"


def pr_items(repo: str, path: Path, prs: list[dict[str, Any]]) -> list[Item]:
    out = []
    for pr in prs:
        head, url, num = pr.get("headRefName", ""), pr.get("url", ""), pr.get("number")
        labels = {(lb or {}).get("name") for lb in pr.get("labels") or []}
        if NEEDS_HUMAN in labels:
            out.append(Item("needs_human", repo, str(path), head, f"#{num} {pr.get('title', '')}", url))
        if pr.get("mergeable") == "CONFLICTING":
            out.append(Item("conflicting", repo, str(path), head, f"#{num} conflicts with its base", url))
        red = sorted({check_runs.label(c) or "?" for c in check_runs.current(pr.get("statusCheckRollup"))
                      if check_runs.is_red(c)})
        if red:
            out.append(Item("red_ci", repo, str(path), head, f"#{num} failing: {', '.join(red)}", url))
    return out


def _merged(wt: Worktree, base: str, pr_lookup: PrLookup) -> bool:
    """Its PR merged, and nothing in it moved for ``QUIET_S``: a fresh branch with no commits yet looks merged
    by ancestry, and a session may still be inside a worktree whose PR just merged."""
    if not wt.branch or wt.branch in (base, "main", "master"):
        return False
    pr = pr_lookup(wt.path, wt.branch)
    if not (isinstance(pr, dict) and pr.get("state") == "MERGED"):
        return False
    return not _touched_since(wt, time.time() - QUIET_S)


def sweep(repos: list[tuple[str, Path]], *, prune: bool = False, pr_lookup: PrLookup = gh_pr,
          open_prs: Callable[[Path], list[dict[str, Any]] | str] = _open_prs) -> Report:
    rep = Report(generated_at=datetime.now(UTC).isoformat(timespec="seconds"))
    for name, path in repos:
        if not (path / ".git").exists():
            continue
        try:
            trees, base = worktrees(path), default_branch(path)
        except (subprocess.SubprocessError, OSError) as exc:
            rep.errors.append(f"{name}: {exc}")
            continue
        for wt in trees:
            try:
                items = check_worktree(name, wt, base=base, pr_lookup=pr_lookup)
                main = wt.path.resolve() == path.resolve()
                if not items and not main and _merged(wt, base, pr_lookup):
                    if prune:
                        _git(path, "worktree", "remove", str(wt.path))
                        rep.pruned.append(str(wt.path))
                    else:
                        items.append(Item("merged_worktree", name, str(wt.path), wt.branch,
                                          "merged and clean: --prune removes it"))
                rep.items += items
            except (subprocess.SubprocessError, OSError) as exc:
                rep.errors.append(f"{name} {wt.path}: {exc}")
        prs = open_prs(path)
        if isinstance(prs, str):
            rep.errors.append(f"{name}: {prs}")
        else:
            rep.items += pr_items(name, path, prs)
    return rep


def suite_checkouts(home: Path | None = None) -> list[tuple[str, Path]]:
    """This repo plus the working checkout ``~/<name>`` of each enabled suite repo (never a mirror)."""
    from auditor.config import load_ecosystem_config

    root = home or Path.home()
    here = Path(__file__).resolve().parents[1]
    seen, out = set(), []
    for name, path in [(r.name, root / r.name) for r in load_ecosystem_config().repos] + [("", here)]:
        if not (path / ".git").exists():  # not a checkout: git would answer for an enclosing repo (a dotfiles ~)
            continue
        try:
            common = Path(_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()
        except (subprocess.SubprocessError, OSError):
            continue
        # one entry per repository, however many worktrees it has; named after its main checkout
        if common not in seen and "mirrors" not in common.parts:
            seen.add(common)
            out.append((name or common.parent.name, common.parent))
    return out


def write_report(rep: Report, output_dir: str | Path) -> Path:
    from auditor.fsutil import atomic_write_text

    out = Path(output_dir) / REPORT_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, json.dumps(asdict(rep), indent=1))
    return out


def render(rep: Report) -> str:
    if not rep.items and not rep.pruned and not rep.errors:
        return "Nothing stranded."
    lines = []
    for i in rep.items:
        lines.append(f"{i.kind:16} {i.repo:20} {i.branch or '(detached)':32} {i.detail}  {i.url or i.path}")
    lines += [f"pruned           {p}" for p in rep.pruned]
    lines += [f"error            {e}" for e in rep.errors]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m auditor.stranded")
    ap.add_argument("--hook", action="store_true", help="Run as a Claude Code Stop hook (JSON on stdin)")
    args = ap.parse_args(argv)
    if not args.hook:
        print(render(sweep(suite_checkouts())))
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        answer = hook(payload if isinstance(payload, dict) else {})
    except Exception:  # a broken hook must never trap a session
        logger.debug("stranded hook failed", exc_info=True)
        return 0
    if answer:
        print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
