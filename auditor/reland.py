"""A pack patch that re-lands what a recent revert removed doesn't resolve on its own.

A person's revert has a reason the loop can't see. In argus-ci, #73 reverted a semgrep generator
rework after a review found a regression; the pack loop then re-landed the same rework (#76), each
commit passing ``validate_patch`` with fresh fixtures, and it shipped with the regression. So a
passing patch that puts back enough of what a recent revert took out ends ``unverified``
(``evidence.decide``) until a person reviews it against the revert's reason (``reland_reviewed``).

The check is line matching, nothing cleverer:

* **Reverts**: non-merge commits on the validated base (the repo's ``dev``) from the last
  :data:`WINDOW_DAYS` whose message says ``revert``/``reverts``/``reverted`` anywhere (argus-ci's
  revert said "Reverts 725f432 ..." in its body, not ``Revert "..."`` in its subject). A revert that a
  later revert names by its short sha has itself been undone and is dropped.
* **Lines**: a revert's deleted lines and the patch's added lines, whitespace-normalised, keeping only
  lines of at least :data:`MIN_LINE_CHARS` non-space characters, from files that aren't generated
  (lock files, minified JS, or a file whose first lines say "generated" / "do not edit").
* **Re-landed**: the patch adds at least :data:`MIN_MATCHED_LINES` distinct lines the revert deleted,
  and they are at least :data:`MIN_MATCHED_SHARE` of the patch's distinct added lines.

Read-only: ``git log`` / ``git show`` against the base's git dir, never a fetch or a checkout. Any git
failure skips the check (``check`` returns why), so the rule can never fail a validation by itself.
"""
from __future__ import annotations

import logging
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

WINDOW_DAYS = 60  # a revert older than this has had its review; re-landing it is ordinary work again
# Short lines (``}``, ``return x``, ``import os``) recur in any code and would match by chance.
MIN_LINE_CHARS = 12
# Both thresholds must hold. The count keeps a patch that shares a handful of ordinary lines with a big
# revert from tripping; the share keeps a large patch that happens to repeat 20 lines from counting, so
# what trips is a patch that is mostly the reverted work. argus-ci #76 re-added hundreds of #73's lines.
MIN_MATCHED_LINES = 20
MIN_MATCHED_SHARE = 0.25
MIN_REVIEW_CHARS = 40  # a person's reland_reviewed note: long enough to say what was checked

_REVERT_RE = re.compile(r"\brevert(s|ed)?\b", re.IGNORECASE)
_GENERATED_SUFFIXES = (".lock", ".min.js", "package-lock.json")
_GENERATED_HEAD_RE = re.compile(r"generated|do not edit", re.IGNORECASE)
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


@dataclass
class Revert:
    sha: str
    subject: str
    message: str
    removed: set[str] = field(default_factory=set)


def normalise(line: str) -> str:
    return " ".join(line.split())


def _keep(line: str) -> bool:
    return len(line.replace(" ", "")) >= MIN_LINE_CHARS


def generated_path(path: str) -> bool:
    return path.endswith(_GENERATED_SUFFIXES)


def generated_head(text: str | None) -> bool:
    """The file's first three lines say it is generated."""
    return bool(text) and bool(_GENERATED_HEAD_RE.search("\n".join(text.splitlines()[:3])))


def diff_lines(diff: str, sign: str) -> dict[str, list[str]]:
    """``{path: [lines]}`` a unified diff adds (*sign* ``+``) or deletes (``-``), unnormalised.
    The path is the new side's for ``+`` and the old side's for ``-`` (``/dev/null`` sides are dropped).

    Inside a hunk, its ``@@`` line counts say how many lines are content: a deleted ``-- comment`` reads
    ``--- comment`` and is a deleted line, not a file header."""
    out: dict[str, list[str]] = {}
    path = ""
    hunked = False  # the current file has had a hunk: its content is inside hunks only
    header = "+++ " if sign == "+" else "--- "
    old_left = new_left = 0  # content lines left in the current hunk, per side
    for line in diff.split("\n"):  # not splitlines(): a form feed or \x1c inside a line isn't a line break
        mark = line[:1]
        if (old_left > 0 or new_left > 0) and mark in (" ", "", "-", "+", "\\"):
            if mark in (" ", ""):  # context (an empty line is context whose space was stripped)
                old_left, new_left = old_left - 1, new_left - 1
            elif mark == "-":
                old_left -= 1
            elif mark == "+":
                new_left -= 1
            # "\ No newline at end of file" counts on neither side
            if path and mark == sign:
                out.setdefault(path, []).append(line[1:])
            continue
        old_left = new_left = 0  # any other line ends a hunk its counts overstated
        if m := _HUNK_RE.match(line):
            old_left = 1 if m.group(1) is None else int(m.group(1))
            new_left = 1 if m.group(2) is None else int(m.group(2))
            hunked = True
            continue
        if line.startswith(("+++ ", "--- ")):
            hunked = False
            if line.startswith(header):
                name = line[4:].split("\t", 1)[0].strip()
                path = "" if name == "/dev/null" else re.sub(r"^[ab]/", "", name)
            continue
        if line.startswith("diff --git "):
            path, hunked = "", False
            continue
        # Outside a hunk, a +/- line is content only in a diff with no hunk headers at all. After a file's
        # hunks it is something else: a format-patch "-- " signature, a bullet in the next commit's message.
        if path and not hunked and line.startswith(sign):
            out.setdefault(path, []).append(line[1:])
    return out


def filtered(lines: list[str]) -> set[str]:
    return {n for n in map(normalise, lines) if _keep(n)}


class _Git:
    def __init__(self, git_dir: Path):
        self.git_dir = Path(git_dir).absolute()

    def run(self, *args: str) -> str:
        """stdout of a read-only git command; raises RuntimeError on any failure."""
        try:
            r = subprocess.run(["git", "--no-optional-locks", "--git-dir", str(self.git_dir), *args],
                               capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"git {args[0]}: {exc}") from exc
        if r.returncode != 0:
            raise RuntimeError(f"git {args[0]}: {r.stderr.strip()[:200] or r.returncode}")
        return r.stdout

    def show_file(self, rev: str, path: str) -> str | None:
        try:
            return self.run("show", f"{rev}:{path}")
        except RuntimeError:
            return None


def recent_reverts(git_dir: Path, ref: str = "origin/dev", *, prefix: str = "",
                   now: float | None = None) -> list[Revert]:
    """The reverts in *ref*'s last :data:`WINDOW_DAYS`, each with the lines it deleted (filtered).
    *prefix* is the repo's path inside its checkout, so the paths match the patch's. Raises RuntimeError."""
    git = _Git(git_dir)
    since = int((time.time() if now is None else now) - WINDOW_DAYS * 86400)
    log = git.run("log", "--no-merges", f"--since={since}", "--format=%H%x00%s%x00%B%x1e", ref, "--")
    found: list[Revert] = []
    for rec in log.split("\x1e"):
        parts = rec.strip("\n").split("\x00")
        if len(parts) < 3 or not _REVERT_RE.search(parts[2]):
            continue
        found.append(Revert(sha=parts[0], subject=parts[1].strip(), message=parts[2]))
    # A revert named by a later revert (git log lists newest first) has itself been reverted.
    undone = {r.sha for i, r in enumerate(found)
              for later in found[:i] if any(r.sha.startswith(s) for s in _SHA_RE.findall(later.message))}
    reverts = [r for r in found if r.sha not in undone]
    rel = [f"--relative={prefix.strip('/')}"] if prefix.strip("/") else []
    for r in reverts:
        diff = git.run("show", "--format=", "--unified=0", "--no-color", "--no-renames", "--no-ext-diff", *rel, r.sha)
        for path, lines in diff_lines(diff, "-").items():
            full = f"{prefix.strip('/')}/{path}" if rel else path
            if generated_path(path) or generated_head(git.show_file(f"{r.sha}^", full)):
                continue
            r.removed |= filtered(lines)
    return reverts


def patch_added(patch: str, git: _Git | None = None, ref: str = "", prefix: str = "", *,
                binary: bool = False) -> set[str]:
    """The patch's added lines, filtered, from files that aren't generated. A file's head is read from
    *ref* when it exists there, else from the patch's own added lines (a new file). *binary*: only those of files with
    a NUL byte in what they add (how git tells a binary file), else only those of the others."""
    added: set[str] = set()
    for path, lines in diff_lines(patch, "+").items():
        if any("\0" in ln for ln in lines) != binary:
            continue
        if generated_path(path):
            continue
        head = None
        if git is not None and ref:
            head = git.show_file(ref, f"{prefix.strip('/')}/{path}" if prefix.strip("/") else path)
        if generated_head(head if head is not None else "\n".join(lines[:3])):
            continue
        added |= filtered(lines)
    return added


def relands(patch: str, reverts: list[Revert], added: set[str] | None = None,
            binary: set[str] | None = None) -> list[dict[str, object]]:
    """``[{sha, subject, lines}]`` for each revert the patch re-lands. A *binary* file's lines (:func:`patch_added`)
    count where they match a revert, but not towards the size of the patch: an image's bytes aren't code."""
    if added is None:
        added, binary = patch_added(patch), patch_added(patch, binary=True)
    out: list[dict[str, object]] = []
    for r in reverts:
        matched = (added | (binary or set())) & r.removed
        n = len(matched)
        if n >= MIN_MATCHED_LINES and n / len(added | matched) >= MIN_MATCHED_SHARE:
            out.append({"sha": r.sha, "subject": r.subject[:200], "lines": n})
    return out


def check(patch: str, git_dir: Path | None, ref: str = "origin/dev", *, prefix: str = "",
          now: float | None = None) -> tuple[list[dict[str, object]], str]:
    """``(relands, "")``, or ``([], "skipped: <why>")`` when the check couldn't run. Never raises."""
    if git_dir is None or not Path(git_dir).exists():
        return [], "skipped: no git mirror for the base"
    try:
        reverts = recent_reverts(git_dir, ref or "origin/dev", prefix=prefix, now=now)
        if not reverts:
            return [], ""
        git, at = _Git(git_dir), ref or "origin/dev"
        return relands(patch, reverts, patch_added(patch, git, at, prefix),
                       patch_added(patch, git, at, prefix, binary=True)), ""
    except Exception as exc:  # fail open: the check never fails a validation by itself
        logger.warning("reland check skipped: %s", exc, exc_info=True)
        return [], f"skipped: {str(exc)[:200]}"
