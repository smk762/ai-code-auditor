"""Whether a pre-merge review of an earlier commit still covers a PR's head, when only ``dev`` was merged in since.

A merge of ``dev`` moves a PR's head, and a review marker names a commit, so each such merge used to ask for a review of
a change that had just been reviewed. :func:`carried` says a review of commit R still counts for head H when git itself
shows that nothing of the PR's own changed. All of it is read from git objects (:func:`fetched`), never from a commit
message, a comment or a diff that a merge could hide an edit from:

- **Only merges of dev came after R.** From H back along first parents to R, every commit is a merge of two parents
  whose second is a state ``dev`` really had: a commit on ``dev``'s own first-parent line. Any other commit ends it,
  a one-line one and one later reverted included, and so does a merge of another branch. R is then an ancestor of H.
- **Each merge is the one git makes by itself.** It is made again (``git merge-tree``) and the two trees must be the
  same object. A conflict somebody resolved, or an edit put in the merge commit, gives another tree.
- **The PR's own change is the same**: its diff against its merge base with ``dev``, at R and at H (:func:`change`).
  Paths, modes, added and removed lines, and the three unchanged lines git shows around each change must be equal,
  byte for byte. The lines around a change count, because the reviewer judged it beside them: where ``dev`` changed the
  next line, somebody should look again. Line numbers don't, nor the function git names after them: ``dev`` adding
  lines higher up in the file is the ordinary case, and git's own clean merge is what placed the change. A rename is read
  as a removal and an addition, so a file ``dev`` moved is another path, and a binary file is compared by its bytes.
- **The reviewer saw that diff.** The merge base must be one commit, and on ``dev``'s own first-parent line. A branch cut
  from another PR's has a merge base that moves when that PR lands: its change would then be measured from a commit the
  reviewer didn't measure from. A stacked PR's review ends there.

Whoever calls this also leaves out a marker older than a change of the PR's base (:func:`auditor.pre_merge_review.carry`).

**What stays open.** ``dev`` may have changed something the PR relies on without touching its lines: a function it calls,
a default it reads. No comparison of the PR's own lines sees that. CI on H does, as it runs the whole suite on the
merged tree, and the merge route still needs it green on H, so this never stands in for a check. It is also the risk every
reviewed PR already has when ``dev`` moves and nobody merges it in: the review there counts, and CI never ran the two
together.

Anything that can't be read, takes too long or is too big raises :class:`Unreadable`: the review is then needed, as it was
before this rule. This file is merge policy (``protected_paths.MERGE_POLICY``).
"""
from __future__ import annotations

import contextlib
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path

DEV_REF = "refs/carry/dev"
MAX_MERGES = 50  # merges of dev between the reviewed commit and the head
MAX_DIFF_BYTES = 20_000_000
BUDGET_S = 120.0  # for the fetch and every git call of one PR
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_HUNK_RE = re.compile(rb"@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@")
# Plumbing, which no diff setting changes, with what attributes or a default could change pinned.
_DIFF = ("diff-tree", "-r", "-p", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text",
         "--full-index", "-U3", "--inter-hunk-context=0", "--diff-algorithm=myers", "--src-prefix=a/",
         "--dst-prefix=b/")


class Unreadable(RuntimeError):
    """Git or GitHub didn't give what the rule needs: no review carries over."""


@dataclass(frozen=True)
class Carry:
    """``commit`` is the reviewed commit that still counts, or "" with ``why`` none does."""
    commit: str = ""
    why: str = ""


@dataclass
class Repo:
    """A bare repository with the objects to read. It has no config, attributes or hooks but its own."""
    git_dir: Path
    deadline: float = field(default_factory=lambda: time.monotonic() + BUDGET_S)

    def run(self, *args: str, ok: Collection[int] = (0,)) -> subprocess.CompletedProcess[bytes]:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Unreadable("out of time")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
                   GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        try:
            got = subprocess.run(["git", "--git-dir", str(self.git_dir), "-c", f"core.attributesFile={os.devnull}",
                                  # asked only where GitHub wants a login (a private repo); reads GH_TOKEN itself
                                  "-c", "credential.helper=!gh auth git-credential", *args],
                                 capture_output=True, timeout=left, env=env)
        except (subprocess.SubprocessError, OSError) as exc:
            raise Unreadable(f"git {args[0]}: {type(exc).__name__}") from exc
        if got.returncode not in ok:
            raise Unreadable(f"git {args[0]} exited {got.returncode}")
        return got

    def lines(self, *args: str, ok: Collection[int] = (0,)) -> list[str]:
        return self.run(*args, ok=ok).stdout.decode("ascii", "replace").split("\n")[:-1]


@contextlib.contextmanager
def fetched(url: str, branch: str, head: str) -> Iterator[Repo]:
    """A temporary repository holding *url*'s *branch* (:data:`DEV_REF`) and *head* with their whole history. File
    contents come only as a merge or a diff asks for them: the commits and trees of this repo are a few MB."""
    if not _SHA_RE.fullmatch(head):
        raise Unreadable("the head is not a full commit sha")
    try:
        tmp = tempfile.TemporaryDirectory(prefix="review-carry-", ignore_cleanup_errors=True)
    except OSError as exc:
        raise Unreadable(f"no temporary directory: {type(exc).__name__}") from exc
    with tmp as name:
        repo = Repo(Path(name) / "repo.git")
        # HEAD names a branch that doesn't exist: a bare repository takes its attributes from HEAD's tree
        repo.run("init", "-q", "--bare", "--template=", "--initial-branch=none")
        for key, value in (("remote.origin.url", url), ("remote.origin.promisor", "true"),
                           ("remote.origin.partialclonefilter", "blob:none")):
            repo.run("config", key, value)
        repo.run("fetch", "-q", "--no-tags", "--filter=blob:none", "origin", f"+refs/heads/{branch}:{DEV_REF}", head)
        yield repo


def carried(repo: Repo, head: str, reviewed: Collection[str], *, dev: str = DEV_REF) -> Carry:
    """The commit of *reviewed* whose review still covers *head* (see the module docstring), the nearest one to it."""
    mainline = frozenset(repo.lines("rev-list", "--first-parent", dev))
    merges: list[tuple[str, str, str]] = []
    at = head
    while at not in reviewed:
        if len(merges) >= MAX_MERGES:
            return Carry(why=f"more than {MAX_MERGES} merges came after it")
        parents = repo.lines("rev-list", "--parents", "-n", "1", at)[0].split(" ")[1:]
        if len(parents) != 2:
            return Carry(why=f"{at[:12]} is a commit of the branch's own, and no commit from there on is reviewed")
        own, came = parents
        if came not in mainline:
            return Carry(why=f"the merge {at[:12]} brought in {came[:12]}, which {dev.rsplit('/', 1)[-1]} never was at")
        merges.append((at, own, came))
        at = own
    for merge, own, came in merges:
        redone = repo.run("merge-tree", "--write-tree", "--no-messages", own, came, ok=(0, 1))
        if redone.returncode:
            return Carry(why=f"the merge {merge[:12]} had a conflict that was resolved by hand")
        if redone.stdout.decode("ascii", "replace").strip() != repo.lines("rev-parse", f"{merge}^{{tree}}")[0]:
            return Carry(why=f"the merge {merge[:12]} holds something git's own merge doesn't")
    changes = []
    for commit in (at, head):
        bases = repo.lines("merge-base", "--all", dev, commit, ok=(0, 1))
        if len(bases) != 1 or bases[0] not in mainline:
            return Carry(why=f"{commit[:12]} doesn't start from one state of {dev.rsplit('/', 1)[-1]} (a stacked branch?)")
        changes.append(change(repo, bases[0], commit))
    if not changes[0]:
        return Carry(why=f"{at[:12]} changes nothing")
    if changes[0] != changes[1]:
        return Carry(why=f"the PR's own change, or the lines right around it, is not what it was at {at[:12]}")
    return Carry(commit=at)


def change(repo: Repo, base: str, commit: str) -> list[bytes]:
    """What *commit* changes from *base*, as git's diff lines without what moves when other lines do: a hunk's numbers
    and the function named after them, and the blob names.

    Not :func:`auditor.merge_trust.context_fingerprint`, which has to match a patch someone sent with GitHub's diff: it
    drops carriage returns and reads a binary file as a marker. Both diffs here are git's own, so they compare exactly."""
    out = repo.run(*_DIFF, base, commit).stdout
    if len(out) > MAX_DIFF_BYTES:
        raise Unreadable("the diff is too big to compare")
    keep: list[bytes] = []
    old = new = 0  # hunk lines still to come on each side: those are content, whatever they look like
    for line in out.split(b"\n"):
        if old > 0 or new > 0:
            tag = line[:1]
            old -= tag in (b" ", b"-")
            new -= tag in (b" ", b"+")
        elif m := _HUNK_RE.match(line):
            old, new = (int(n) if n is not None else 1 for n in m.groups())
            line = b"@@"
        elif line.startswith(b"index "):
            continue
        keep.append(line)
    if old > 0 or new > 0:
        raise Unreadable("the diff is cut short")
    return keep if out else []
