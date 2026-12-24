"""PRs that wait for another PR to merge (``waiting-for-pr``): park them, and bring them back once it has.

On 2026-12-22 the ``web`` check failed on ai-code-auditor #1592, a Python change, because of a slow test. Its author
found the fix open as #1590 and said so, but the only label the rules offered was ``needs-human`` with
``fix-attempts-exhausted``. #1590 merged eight minutes later, and #1592 stayed with a person for ten hours.

An agent names the other PR in its own PR's description ("Waiting for #1590", or several: "Waiting for #12 and #13",
:func:`waits_for`) and adds the label (house rules §3).
``blocked-by-dev`` (:mod:`auditor.dev_blocked`) is for a cause with no PR to name: it watches the checks on ``dev``.
Both are parked and let go by the same code, :func:`auditor.dev_blocked.release`; only the question differs:

* ``merge``: every PR it names has merged and, in the same repo, reached ``dev``, and this one is red on a branch that
  lacks some of ``dev``. The conflict bot merges dev in.
* ``clear``: they have all merged and there is nothing to merge in for, or the description names no PR. The label comes
  off and the PR is worked like any other.
* ``person``: one was closed without merging, the label has been on for :data:`WAIT` (or, with no label timestamp, the
  PR is that old or its start time can't be read), or they have all merged and this
  PR is a draft (``Draft: blocked``, house rules §2): no bot works a draft or marks one ready, so it would stay there.
* ``wait``: anything else, an unreadable forge included.

An issue it names is not waited for: only a PR says when it is done. The label never makes a red check pass, and the
merge route still refuses red CI.
"""
from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import dev_blocked, pr_labels
from auditor.pr_model import parse_dependencies, refs_in

logger = logging.getLogger(__name__)

STATE = "waiting_pr"  # what unblock.state_of calls a PR that carries the label
WAIT = timedelta(days=7)  # longer than dev_blocked.WAIT: the other PR may itself wait for a person


_WAITING_RE = re.compile(r"\bwaiting (?:for|on)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?](?:\s|$)")
_LINE_CAP = 500  # characters read after "waiting for": a list of PRs fits, and the time stays linear
_EVENT_PAGES = 100  # of 100 events; past this the latest label was not read, so the wait is not decided from a stale one


def waits_for(body: str, *, owner: str, repo: str) -> list[tuple[str, int]]:
    """The PRs *body* says this one waits for: every one named after "waiting for" up to the end of that sentence or
    line, and the prerequisites PR intel reads ("Depends on #7"), which takes only the first of a list."""
    found = [(d["slug"], int(d["number"])) for d in parse_dependencies(body, owner=owner, repo=repo)]
    read_to = 0
    for m in _WAITING_RE.finditer(body):
        if m.start() < read_to:  # inside what the last one read
            continue
        line = body[m.end():m.end() + _LINE_CAP].split("\n", 1)[0]
        sentence = _SENTENCE_END.split(line, maxsplit=1)[0]
        found += refs_in(sentence, owner=owner, repo=repo)
        read_to = m.end() + len(sentence)
    return list(dict.fromkeys(found))


def _on_since(slug: str, number: int, api: dev_blocked.Api) -> datetime | None:
    """When the label last went on. Events are oldest-first, a hundred a page, so every page is read."""
    on: list[datetime | None] = []
    # Labeled rows, then the raw page length. The filter drops the rest, so the reply's own length is not
    # the page's; an api that already paginates returns every page's length in one reply, short last page included.
    jq = ('(.[] | select(.event == "labeled") | {name: .label.name, at: .created_at}), {n: length}')
    for page in range(1, _EVENT_PAGES + 1):
        rows = api(f"repos/{slug}/issues/{number}/events?per_page=100&page={page}", jq)
        on += [dev_blocked.when(r.get("at")) for r in rows
               if str(r.get("name") or "").lower() == pr_labels.WAITING_FOR_PR]
        counts = [n for r in rows if isinstance(n := r.get("n"), int) and "at" not in r]
        if not counts or any(n < 100 for n in counts):
            break
    else:
        raise ValueError(f"{slug}#{number}: more than {_EVENT_PAGES} pages of issue events")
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
    pr = api(f"repos/{slug}/pulls/{number}", "{body, draft, created_at}")[0]
    body = str(pr.get("body") or "")
    waits: list[str] = []
    merged: list[str] = []
    for other, n in waits_for(body, owner=owner, repo=repo):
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
        if since is None:
            since = dev_blocked.when(pr.get("created_at"))
            if since is None:
                return "person", f"{why}, and when {pr_labels.WAITING_FOR_PR} went on couldn't be read"
            if now - since >= WAIT:
                return "person", f"{why}, {WAIT.days} days since PR opened ({pr_labels.WAITING_FOR_PR} label time missing)"
        elif now - since >= WAIT:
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
