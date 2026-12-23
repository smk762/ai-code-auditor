"""PRs that wait for another PR to merge (``waiting-for-pr``): park them, and bring them back once it has.

On 2026-12-22 the ``web`` check failed on ai-code-auditor #1592, a Python change, because of a slow test. Its author
found the fix open as #1590 and said so, but the only label the rules offered was ``needs-human`` with
``fix-attempts-exhausted``. #1590 merged eight minutes later, and #1592 stayed with a person for ten hours.

An agent names the other PR in its own PR's description ("Waiting for #1590", read by
:func:`auditor.pr_model.parse_dependencies`, so PR intel shows the same link) and adds the label (house rules §3).
``blocked-by-dev`` (:mod:`auditor.dev_blocked`) is for a cause with no PR to name: it watches the checks on ``dev``.
Both are parked and let go by the same code, :func:`auditor.dev_blocked.release`; only the question differs:

* ``merge``: every PR it names has merged and, in the same repo, reached ``dev``, and this one is red on a branch that
  lacks some of ``dev``. The conflict bot merges dev in.
* ``clear``: they have all merged and there is nothing to merge in for, or the description names no PR. The label comes
  off and the PR is worked like any other.
* ``person``: one was closed without merging, the label has been on for :data:`WAIT`, or they have all merged and this
  PR is a draft (``Draft: blocked``, house rules §2): no bot works a draft or marks one ready, so it would stay there.
* ``wait``: anything else, an unreadable forge included.

An issue it names is not waited for: only a PR says when it is done. The label never makes a red check pass, and the
merge route still refuses red CI.
"""
from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import dev_blocked, pr_labels
from auditor.pr_model import parse_dependencies

logger = logging.getLogger(__name__)

STATE = "waiting_pr"  # what unblock.state_of calls a PR that carries the label
WAIT = timedelta(days=7)  # longer than dev_blocked.WAIT: the other PR may itself wait for a person


def _on_since(slug: str, number: int, api: dev_blocked.Api) -> datetime | None:
    """When the label last went on."""
    rows = api(f"repos/{slug}/issues/{number}/events?per_page=100",
               '.[] | select(.event == "labeled") | {name: .label.name, at: .created_at}')
    on = [dev_blocked.when(r.get("at")) for r in rows if str(r.get("name") or "").lower() == pr_labels.WAITING_FOR_PR]
    return max((t for t in on if t), default=None)


def _other(slug: str, other: str, number: int, api: dev_blocked.Api) -> str:
    """``merged``, ``closed``, ``open`` or ``issue``: how far PR *number* of *other* is, for a PR of *slug*. One merged
    into some other branch of the same repo is still ``open``: ``dev`` doesn't have it yet."""
    row = api(f"repos/{other}/issues/{number}",
              "{state, pr: (.pull_request != null), merged_at: .pull_request.merged_at}")[0]
    if not row.get("pr"):
        return "issue"
    if not row.get("merged_at"):
        return "closed" if row.get("state") == "closed" else "open"
    if other.lower() != slug.lower():
        return "merged"
    sha = api(f"repos/{slug}/pulls/{number}", "{sha: .merge_commit_sha}")[0].get("sha")
    ahead = api(f"repos/{slug}/compare/dev...{sha}", "{ahead_by}")[0].get("ahead_by")
    return "merged" if ahead == 0 else "open"


def verdict(slug: str, number: int, head: str, api: dev_blocked.Api, now: datetime) -> tuple[str, str]:
    """``(merge | clear | person | wait, why)`` for PR *number* of *slug* at commit *head*."""
    owner, repo = slug.split("/", 1)
    pr = api(f"repos/{slug}/pulls/{number}", "{body, draft}")[0]
    body = str(pr.get("body") or "")
    waits: list[str] = []
    merged: list[str] = []
    for dep in parse_dependencies(body, owner=owner, repo=repo):
        other, n = dep["slug"], dep["number"]
        if (other.lower(), n) == (slug.lower(), number):
            continue
        ref = f"#{n}" if other.lower() == slug.lower() else f"{other}#{n}"
        try:
            state = _other(slug, other, n, api)
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
            # a mistyped number is never readable: it counts as open, so that the wait still ends
            logger.warning("waiting-for-pr: couldn't read %s for %s#%s: %s", ref, slug, number, exc)
            state = "open"
        if state == "closed":
            return "person", f"{ref}, which it waits for, was closed without merging"
        if state == "open":
            waits.append(ref)
        elif state == "merged":
            merged.append(ref)
    if waits:
        why = f"{', '.join(waits)} hasn't merged into dev yet"
        since = _on_since(slug, number, api)
        if since is not None and now - since >= WAIT:
            return "person", f"{why}, {WAIT.days} days on"
        return "wait", why
    if not merged:
        return "clear", "its description names no PR it waits for"
    why = f"{', '.join(merged)} merged"
    if pr.get("draft"):
        return "person", f"{why}, but this PR is still a draft: merge dev in if it needs it, then mark it ready"
    if dev_blocked.red_checks(slug, head, api) and \
            api(f"repos/{slug}/compare/dev...{head}", "{behind_by}")[0].get("behind_by") != 0:
        return "merge", why
    return "clear", why


def release(output_dir: Path, items: Iterable[Mapping[str, Any]], **kw: Any) -> dict[str, str]:
    """:func:`auditor.dev_blocked.release` for PRs in :data:`STATE`: this module's :func:`verdict`, this label."""
    return dev_blocked.release(output_dir, items, ask=verdict, label=pr_labels.WAITING_FOR_PR, **kw)
