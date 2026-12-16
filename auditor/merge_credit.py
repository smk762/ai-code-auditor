"""Which PR brought each introduced finding into ``dev`` (#675): the merge hook's per-PR split of ``introduced``.

A merge refresh audits a range that can hold several merges (the debounce coalesces them), so its
``introduced`` count says nothing about any one PR. This reads the range from git, no model:

- :func:`prs_in_range`: the PRs the range merged, in first-parent order. A first-parent merge commit titled
  ``Merge pull request #N`` brings PR N: the commits it merged (``M^1..M^2``) and the merge itself. A
  first-parent commit whose subject ends ``(#N)`` is PR N squashed. Any other first-parent commit was pushed
  straight to the branch and is no PR's.
- :func:`blame`: the commit that last wrote a line as of ``after`` (``git blame --porcelain -L n,n``).
- :func:`credit`: each introduced finding's PR by blaming its line. A line no PR in the range wrote (a direct
  push, a blame that failed, a commit outside the range) is ``unattributed``, never guessed.

The merge hook records ``prs`` (every PR in the range, so a PR that introduced nothing still counts in the
denominator), ``introduced_by_pr`` (PR number -> severity -> count) and ``introduced_unattributed``.
Trust metrics join PR numbers to the server's attribution (``trust_metrics.introduced_by_agent``).
"""
from __future__ import annotations

import logging
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

logger = logging.getLogger(__name__)

ZERO_SHA = "0" * 40
_MERGE_PR = re.compile(r"^Merge pull request #(\d+)\b")
_SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
TIMEOUT_S = 60


def _git(git_dir: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(git_dir), *args], capture_output=True, timeout=TIMEOUT_S, check=True,
                          encoding="utf-8", errors="replace").stdout


def _range(before: str, after: str) -> list[str]:
    return [after] if not before or before == ZERO_SHA else [f"{before}..{after}"]


def prs_in_range(git_dir: Path, before: str, after: str) -> tuple[list[int], dict[str, int]]:
    """(the PR numbers the range merged, oldest first; commit sha -> its PR number). Raises on a git error."""
    prs: list[int] = []
    owner: dict[str, int] = {}
    log = _git(git_dir, "log", "--first-parent", "--reverse", "--format=%H%x00%P%x00%s", *_range(before, after), "--")
    for line in log.split("\n"):  # not splitlines(): a subject can hold U+2028 or a form feed
        sha, parents, subject = (line.split("\0") + ["", ""])[:3]
        parents_l = parents.split()
        if len(parents_l) > 1 and (m := _MERGE_PR.match(subject)):
            n = int(m.group(1))
            for c in _git(git_dir, "rev-list", f"{parents_l[0]}..{parents_l[1]}", "--").split():
                owner.setdefault(c, n)
        elif m := _SQUASH_PR.search(subject):
            n = int(m.group(1))
        else:
            continue
        owner[sha] = n
        if n not in prs:
            prs.append(n)
    return prs, owner


def blame(git_dir: Path, after: str, path: str, line: int) -> str:
    """The commit that last wrote *line* (1-based) of *path* as of *after*, or ``""`` when git can't say."""
    try:
        out = _git(git_dir, "blame", "--porcelain", "-L", f"{line},{line}", after, "--", path)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        logger.info("blame failed for %s:%s at %s: %s", path, line, after[:12], exc)
        return ""
    head = out.split(" ", 1)[0] if out else ""
    return head if _SHA.match(head) else ""


def credit(git_dir: Path, before: str, after: str, introduced: list[tuple[str, int, str]], *,
           prefix: str = "") -> dict[str, object]:
    """Split *introduced* findings ((path relative to *prefix*, line, severity)) by the PR that wrote the line.

    Returns ``prs``, ``introduced_by_pr`` ({"<n>": {severity: count}}) and ``introduced_unattributed``; or, when
    the range can't be read, ``prs`` None and every finding unattributed (unknown, never "no PR")."""
    try:
        prs, owner = prs_in_range(git_dir, before, after)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("could not list the PRs in %s..%s: %s", before[:12], after[:12], exc)
        return {"prs": None, "introduced_by_pr": {}, "introduced_unattributed": len(introduced)}
    by_pr: dict[str, Counter[str]] = defaultdict(Counter)
    lost = 0
    base = prefix.strip("/")
    for path, line, severity in introduced:
        full = f"{base}/{path}" if base else path
        n = owner.get(blame(git_dir, after, full, max(line, 1))) if owner else None
        if n is None:
            lost += 1
        else:
            by_pr[str(n)][str(severity).upper()] += 1
    return {"prs": prs, "introduced_by_pr": {k: dict(v) for k, v in sorted(by_pr.items(), key=lambda kv: int(kv[0]))},
            "introduced_unattributed": lost}
