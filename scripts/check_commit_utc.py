#!/usr/bin/env python3
"""Commits are dated in UTC (CLAUDE.md "Branches"), reported on every PR into dev
(.github/workflows/commit-utc.yml) and by tests/test_commit_utc.py.

    check_commit_utc.py --base <ref> --head <ref> [--repo DIR]

Every commit in ``base..head`` must carry a UTC offset on both its author date and its committer date
(``TZ=UTC git commit``, and the same for ``git merge``, which makes a commit too). Two kinds are left alone:

- a commit the forge made (committer ``noreply@github.com``: a merge or "Update branch" on GitHub, an edit in
  its web editor). GitHub dates those in the account's own zone, and nobody chose it.
- a commit made before ``ENFORCED_FROM``: old history stays as it is, and a branch pushed before the check
  existed isn't asked to rewrite itself.

A pushed commit can't be redated without rewriting the branch, which the house rules forbid, so the workflow is
advisory: it reports exit 1 as warnings and still passes. The message says how to fix a commit before the push.

Exit 0 when every commit is in UTC, 1 when one isn't, 2 on a usage or git error.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import UTC, datetime
from typing import NamedTuple

FORGE_COMMITTER = "noreply@github.com"
ENFORCED_FROM = int(datetime(2026, 12, 23, tzinfo=UTC).timestamp())
_UTC_OFFSETS = frozenset({"+0000", "-0000"})
_SEP = "\x1f"
_SUBJECT_MAX = 120
# Never --reset-author: a branch can hold other people's commits, and only the zone is wrong.
_REDATE = 'TZ=UTC git commit --amend --no-edit --date="$(git show -s --format=@%at HEAD) +0000"'


class Commit(NamedTuple):
    sha: str
    author_offset: str
    committer_offset: str
    committed_at: int
    committer_email: str
    subject: str


def problem(c: Commit) -> str | None:
    """What is wrong with *c*'s dates, or None when it is in UTC or left alone."""
    if c.committer_email == FORGE_COMMITTER or c.committed_at < ENFORCED_FROM:
        return None
    off = [f"{which} date {offset}" for which, offset in (("author", c.author_offset), ("committer", c.committer_offset))
           if offset not in _UTC_OFFSETS]
    return ", ".join(off) or None


def _git(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, encoding="utf-8", errors="replace",
                          check=False, timeout=120)


def commits(repo: str, base: str, head: str) -> list[Commit]:
    """The commits in ``base..head``, newest first."""
    for ref in (base, head):
        if ref.startswith("-") or _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode != 0:
            raise ValueError(f"cannot resolve {ref!r} in {repo}")
    fmt = _SEP.join(("%H", "%ad", "%cd", "%ce", "%s"))
    # -z: one NUL-ended record per commit. A subject may hold any other character, a line break of some kind included.
    log = _git(repo, "log", "-z", "--date=raw", f"--format={fmt}", f"{base}..{head}")
    if log.returncode != 0:
        raise ValueError(log.stderr.strip())
    out = []
    for record in filter(None, log.stdout.split("\0")):
        sha, authored, committed, email, subject = record.strip("\n").split(_SEP, 4)
        at, committer_offset = committed.split()
        out.append(Commit(sha, authored.split()[1], committer_offset, int(at), email, subject))
    return out


def shown(subject: str) -> str:
    """*subject* as one line of plain text for a CI log: it is the PR author's text, so nothing in it may start a
    line of its own or read as a command to the runner."""
    plain = "".join(ch if ch.isprintable() else "?" for ch in subject)
    return plain.replace("##[", "## [")[:_SUBJECT_MAX]


def check(repo: str, base: str, head: str) -> str | None:
    """The problem with the commits in ``base..head``, or None when all are dated in UTC."""
    bad = [(c, why) for c in commits(repo, base, head) if (why := problem(c))]
    if not bad:
        return None
    lines = "\n".join(f"  {c.sha[:12]} {why}: {shown(c.subject)}" for c, why in bad)
    return (f"{len(bad)} commit(s) not dated in UTC:\n{lines}\n"
            f"Commit and merge with TZ=UTC. Not pushed yet: rebase the branch onto `{base}`, which rewrites the commits "
            f"in {base}..{head} with their dates in UTC and keeps each one's author and the moment it was written: "
            f"`git rebase --exec '{_REDATE}' {base}`. "
            "Already pushed: leave it, never force the branch (house rules).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repo", default=".")
    args = parser.parse_args(argv)
    try:
        found = check(args.repo, args.base, args.head)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"check_commit_utc: {exc}", file=sys.stderr)
        return 2
    if found:
        print(found, file=sys.stderr)
        return 1
    print("commits in UTC: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
