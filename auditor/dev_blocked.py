"""PRs whose CI is red for a reason outside them (``blocked-by-dev``): park them, and bring them back once ``dev`` is
fixed.

On 2026-12-22 a release of one package turned the same check red on five open PRs of argus-lightbox, a one-line docs
change among them. Each was labelled ``fix-attempts-exhausted``, which hands a PR to a person and which no code takes
off. ``dev`` was fixed 70 minutes later and the five stayed where they were.

``blocked-by-dev`` says "not this PR's fault, and nothing to fix here". The CI pass puts it on before it pays for a
session, when every red check of the PR fails on ``dev``'s head too (:func:`red_on_dev`; 2026-12-24: one check broken
on ``dev``, 28 sessions on 28 PRs, none green). The loop's fix session answers it
(``RESULT: blocked_by_dev``), or an agent puts it on by the house rules (§3). A session that answers ``cant_fix`` over
checks that are by then all red on ``dev`` too is taken to have said the same. While it is on, no session is paid for
(:func:`auditor.unblock.state_of` shows the PR as :data:`STATE`). Each pass of the conflict bot, and each whole CI pass
of the pack loop (it parks PRs too, and goes on when the bot is off or its term has ended), asks :func:`verdict`:

* ``merge``: every check that is red on the PR has since passed on ``dev``'s head, in a run that started after the
  check first failed on the PR (a rerun that fails again doesn't move that). A run from before it proves nothing:
  ``dev`` was green on 2026-12-22 too, on a run from before the release. Nor does a skipped one. The PR is marked for
  the conflict bot to merge dev in (:mod:`auditor.dev_moved`) and the label comes off.
* ``clear``: nothing is red any more, or dev has passed the red checks since and the branch already holds all of
  ``dev``, so what is red is its own. The label comes off and the PR is worked like any other.
* ``person``: still blocked :data:`WAIT` after its failure and after the label went on. Somebody has to fix ``dev``,
  so a person is told. Once :data:`NOTICE_AT` PRs of a repo wait for one check, the watchdog says so without that wait
  (:func:`waiting`).
* ``wait``: anything else, an unreadable forge included.

A PR that waits for one other PR, by number, is :mod:`auditor.waiting_pr`: another label and question, let go by the
same :func:`release`.

The PR that fixes ``dev`` isn't parked for the check it fixes: that check passes on it, so it isn't red there. If it is
red there too, it can't be told from the others and is parked like them. A push that turns it green lets it go, and so
does taking the label off: the CI pass parks one commit once. Else the two notices above reach a person.

The label is an agent's word, or a comparison by check name. All a wrong one buys is a wait of at most :data:`WAIT`: it never makes a red check pass,
and the merge route still refuses red CI.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor import check_runs, dev_moved, pr_labels

logger = logging.getLogger(__name__)

STATE = "dev_blocked"  # what unblock.state_of calls a PR that carries the label
WAIT = timedelta(hours=48)
NOTICE_AT = 3  # PRs of one repo parked for the same check before the watchdog says that dev is broken
_TESTED_NOTHING = frozenset({"CANCELLED", "ACTION_REQUIRED"})  # red on a PR, but no proof that dev is broken
_EVENT_PAGES = 100  # of 100 events; past this the latest label was not read, so the wait is not decided from a stale one
Api = Callable[[str, str], list[dict[str, Any]]]  # (path, jq filter) -> the objects it printed, every page
Ask = Callable[[str, int, str, Api, datetime], tuple[str, str]]  # (slug, number, head, api, now) -> what to do, why

_PR = re.compile(r"^https://github\.com/([^/]+/[^/]+)/pull/(\d+)$")
_RUNS = ".check_runs[] | {name, status, conclusion, started_at, completed_at}"
# A commit status in a check run's shape: CI reads as red on one too (pack_loop.ci_state)
_STATUSES = ('.[] | {name: .context, status: (if .state == "pending" then "in_progress" else "completed" end), '
             'conclusion: .state, started_at: .created_at, completed_at: .updated_at}')


def gh_api(path: str, jq: str) -> list[dict[str, Any]]:
    """``gh api`` with every page read. The loop's services have a gh login and no token in their env."""
    text = subprocess.run(["gh", "api", "--paginate", path, "--jq", jq], capture_output=True, encoding="utf-8",
                          errors="replace", timeout=60, check=True).stdout
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def when(value: Any) -> datetime | None:
    """A GitHub timestamp as an aware time, None when it isn't one."""
    try:
        got = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return got if got.tzinfo else got.replace(tzinfo=UTC)


_NO_TIME = datetime.min.replace(tzinfo=UTC)  # a run with no readable start sorts first


def _started(r: dict[str, Any]) -> datetime:
    """When a run started, as an instant: text order misreads mixed fractions and offsets (".5Z" < "Z")."""
    return when(r.get("started_at")) or _NO_TIME


def _newest(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each check's last-started run: a re-run stands for the one it replaced. Runs with no name share the "" key;
    GitHub always names a check run or status, so that only ever holds a malformed record."""
    got: dict[str, dict[str, Any]] = {}
    for r in sorted(runs, key=_started):
        got[str(r.get("name") or "")] = r
    return got


def _checks(slug: str, ref: str, api: Api) -> list[dict[str, Any]]:
    """Every check run and commit status of *ref*, reruns and what they replaced included. Not the pre-merge review:
    it waits on a review of this PR, never on dev."""
    from auditor.pre_merge_review import STATUS_CONTEXT

    rows = [*api(f"repos/{slug}/commits/{ref}/check-runs?per_page=100&filter=all", _RUNS),
            *api(f"repos/{slug}/commits/{ref}/statuses?per_page=100", _STATUSES)]
    # GitHub lists the newest first; oldest first here, so that of two started in one second the later one stands
    return [r for r in reversed(rows) if r.get("name") != STATUS_CONTEXT]


def _failing_since(runs: list[dict[str, Any]], name: str) -> datetime | None:
    """When check *name* first failed with no pass since: a rerun that fails again is the same failure.

    The first red run of the streak owns that time. A missing or unreadable ``completed_at`` falls back to
    ``started_at``; it must not leave the streak undated for a later red run to claim.
    """
    since: datetime | None = None
    seen = False
    for r in sorted((r for r in runs if r.get("name") == name), key=_started):
        if r.get("conclusion") == "success":
            since, seen = None, False
        elif check_runs.is_red(r) and not seen:
            since = when(r.get("completed_at")) or when(r.get("started_at"))
            seen = True
    return since


def red_checks(slug: str, head: str, api: Api) -> list[str]:
    """The names of the checks that are red at *head* now."""
    return sorted(n for n, r in _newest(_checks(slug, head, api)).items() if check_runs.is_red(r))


def _broken_on_dev(slug: str, api: Api) -> frozenset[str]:
    """The checks whose newest completed run on ``dev``'s current head failed. One with no completed run there, or
    whose last was cancelled or skipped, says nothing: it isn't among them."""
    done = [r for r in _checks(slug, "dev", api) if r.get("status") == "completed"]
    return frozenset(n for n, r in _newest(done).items()
                     if check_runs.is_red(r) and check_runs.outcome(r) not in _TESTED_NOTHING)


def red_on_dev(url: str, head: str, *, api: Api | None = None,
               known: dict[str, frozenset[str]] | None = None) -> list[str]:
    """The PR's red checks at *head*, when every one of them fails on ``dev``'s head too (:func:`_broken_on_dev`); else
    []. The cause is then outside the PR, whatever a session made of it. [] too when the forge can't be read: nothing is
    known. *known* keeps what ``dev`` answered per repo, "couldn't be read" included, so a pass asks once."""
    m = _PR.match(url)
    if not (m and head):
        return []
    slug, known = m.group(1), {} if known is None else known
    try:
        if slug not in known:
            known[slug] = frozenset()  # what stands when the next line raises
            known[slug] = _broken_on_dev(slug, api or gh_api)
        if not known[slug]:
            return []
        red = red_checks(slug, head, api or gh_api)
        return red if red and set(red) <= known[slug] else []
    except (subprocess.SubprocessError, OSError, ValueError):
        logger.warning("dev-blocked: couldn't compare %s with dev", url, exc_info=True)
        return []


def waiting(prs: Mapping[str, Mapping[str, Any]]) -> dict[tuple[str, str], list[str]]:
    """``{(repo, check): the open PRs parked for it}`` from the entries of ``prs.json``: those the CI pass parked
    itself, whose checks it compared (``dev_red``). One parked on an agent's word names no check."""
    got: dict[tuple[str, str], list[str]] = {}
    for url, p in prs.items():
        if p.get("state") in ("merged", "closed") or p.get("needs_human"):
            continue
        for name in p.get("dev_red") or []:
            got.setdefault((str(p.get("repo")), str(name)), []).append(url)
    return got


def labelled_at(slug: str, number: int, label: str, api: Api) -> datetime | None:
    """When *label* last went on. Events are oldest-first, a hundred a page, so every page is read."""
    on: list[datetime | None] = []
    # Labeled rows, then the raw page length. The filter drops the rest, so the reply's own length is not
    # the page's; an api that already paginates returns every page's length in one reply, short last page included.
    jq = ('(.[] | select(.event == "labeled") | {name: .label.name, at: .created_at}), {n: length}')
    for page in range(1, _EVENT_PAGES + 1):
        rows = api(f"repos/{slug}/issues/{number}/events?per_page=100&page={page}", jq)
        on += [when(r.get("at")) for r in rows if str(r.get("name") or "").lower() == label]
        counts = [n for r in rows if isinstance(n := r.get("n"), int) and "at" not in r]
        if not counts or any(n < 100 for n in counts):
            break
    else:
        raise ValueError(f"{slug}#{number}: more than {_EVENT_PAGES} pages of issue events")
    return max((t for t in on if t), default=None)


def _ask(slug: str, number: int, head: str, api: Api, now: datetime) -> tuple[str, str]:
    """:func:`verdict`, but no person before the PR has been parked for :data:`WAIT`: one parked days after its check
    failed would otherwise be handed over at the next pass, however soon dev is fixed."""
    what, why = verdict(slug, head, api, now)
    if what == "person":
        since = labelled_at(slug, number, pr_labels.BLOCKED_BY_DEV, api)
        if since and now - since < WAIT:
            return "wait", f"{why}, but parked only since {since.isoformat(timespec='minutes')}"
    return what, why


def verdict(slug: str, head: str, api: Api, now: datetime) -> tuple[str, str]:
    """``(merge | clear | person | wait, why)`` for the PR of *slug* at commit *head*."""
    runs = _checks(slug, head, api)
    mine = _newest(runs)
    running = sorted(n for n, r in mine.items() if r.get("status") != "completed")
    red = sorted(n for n, r in mine.items() if check_runs.is_red(r) and n not in running)
    if not red and not running:
        return "clear", "none of its checks is red any more"
    failed = {n: _failing_since(runs, n) for n in red or running}
    since = min((t for t in failed.values() if t), default=None)
    overdue = since is not None and now - since >= WAIT
    hours = int(WAIT.total_seconds() // 3600)
    if not red:  # a rerun that never ends (no runner, an approval nobody gives) must not hold the PR for good
        why = f"{', '.join(running)} still running"
        return ("person", f"{why} {hours} hours after its checks failed") if overdue else ("wait", why)
    devs = _newest(_checks(slug, "dev", api))
    unmet = []
    for name in red:
        run, failed_at = devs.get(name) or {}, failed[name]
        began = when(run.get("started_at"))  # not when it ended: a run under way at the failure tested the old world
        if not (run.get("status") == "completed" and run.get("conclusion") == "success" and began and failed_at
                and began > failed_at):
            unmet.append(name)
    if not unmet:
        # only now: while dev itself is still broken, a branch that holds all of it is red for dev's reason
        behind = api(f"repos/{slug}/compare/dev...{head}", "{behind_by}")
        if behind and behind[0].get("behind_by") == 0:
            return "clear", f"the branch already holds all of dev, so what is red is its own: {', '.join(red)}"
        return "merge", f"dev has passed {', '.join(red)} since"
    why = f"{', '.join(unmet)} hasn't passed on dev since it failed here"
    return ("person", f"{why}, {hours} hours on: dev has to be fixed") if overdue else ("wait", why)


def park(url: str, cwd: Path, why: str, *, label: Callable[[Path, str, int, list[str]], None]) -> bool:
    """Put ``blocked-by-dev`` on *url* and say why in a comment. Whether the label went on: without it the PR stays red
    and gets another session, so the caller must let this one count as an attempt. *label* is the loop's REST add."""
    from auditor import secret_screen

    m = _PR.match(url)
    if not m:
        logger.warning("dev-blocked: %s is not a GitHub PR URL; not labelled", url)
        return False
    try:
        label(cwd, m.group(1), int(m.group(2)), [pr_labels.BLOCKED_BY_DEV])
    except (subprocess.SubprocessError, OSError):
        logger.warning("dev-blocked: couldn't label %s", url, exc_info=True)
        return False
    body = (f"**{pr_labels.BLOCKED_BY_DEV}**: {why}\n\nNo fix session runs here while the label is on. Once the same "
            "checks pass on `dev`, the conflict bot takes it off and merges `dev` in. After "
            f"{int(WAIT.total_seconds() // 3600)} hours a person is asked instead. If this PR is the fix for `dev`, or its "
            "own cause is a different one, take the label off and the loop works on it.")
    try:
        subprocess.run(["gh", "pr", "comment", url, "--body", secret_screen.redact(body, where=f"dev-blocked {url}")],
                       cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False)
    except (subprocess.SubprocessError, OSError):  # the label is on, which is what parks it
        logger.warning("dev-blocked: couldn't comment on %s", url, exc_info=True)
    return True


def _unlabel(url: str, label: str) -> None:
    m = _PR.match(url)
    if m:
        subprocess.run(["gh", "api", "--method", "DELETE",
                        f"repos/{m.group(1)}/issues/{int(m.group(2))}/labels/{quote(label, safe='')}"],
                       capture_output=True, timeout=60, check=True)


def release(output_dir: Path, items: Iterable[Mapping[str, Any]], *, now: datetime,
            hand_over: Callable[[str, str], None], api: Api | None = None,
            unlabel: Callable[[str], None] | None = None, ask: Ask = _ask,
            label: str = pr_labels.BLOCKED_BY_DEV) -> dict[str, str]:
    """Ask *ask* (:func:`verdict`) about each agent PR in *items* parked with *label* (``unblock.selection`` in
    :data:`STATE`, with heads) and act on it: ``{url: what came of it}``. One PR's failure leaves it parked and the rest go on. The caller's next
    read of the forge sees the PR without its label. *hand_over* gives one to a person, with the reason, and
    raises when it couldn't: that PR stays parked and is asked about again."""
    done: dict[str, str] = {}
    for item in items:
        url, head = item["url"], item["head"]
        m = _PR.match(url)
        if item.get("lease") or not (m and head):
            continue
        try:
            forge_api = api or gh_api
            what, why = ask(m.group(1), int(m.group(2)), head, forge_api, now)
            # A caller may supply an ask function that has a less specific verdict than the
            # parking rule.  Never release a still-blocked branch merely because that verdict
            # said it was clear (or mergeable): an outstanding red check on dev remains an
            # external cause until dev has passed it (or the branch has caught up with dev).
            # Check both answers here, rather than relying only on the normal ``verdict``
            # implementation; callers are allowed to provide ``ask`` functions of their own.
            if what in ("clear", "merge") and label == pr_labels.BLOCKED_BY_DEV:
                blocked = red_on_dev(url, head, api=forge_api)
                if blocked:
                    comparison = forge_api(
                        f"repos/{m.group(1)}/compare/dev...{head}", "{behind_by}"
                    )
                    if not comparison or comparison[0].get("behind_by") != 0:
                        what, why = "wait", f"{', '.join(blocked)} still fails on dev"
            # The event API is occasionally unavailable (and callers such as the pack loop already have a
            # trustworthy local timestamp for when they first observed the parking label).  Do not hand a PR to a
            # person before that local parking interval has elapsed merely because the forge could not report the
            # label event.
            parked_at = when(item.get("parked_at"))
            if what == "person" and parked_at and now - parked_at < WAIT:
                what, why = "wait", f"{why}, but parked only since {parked_at.isoformat(timespec='minutes')}"
            if what == "merge":  # the mark first: were the label off without it, a red_ci_bot session would be paid for
                dev_moved.mark(output_dir, url, head, dev_moved.DEV_FIXED, now=now)
            elif what == "person":  # and here: were the label off alone, the PR would be nobody's
                hand_over(url, why)
            # Recheck the cause before releasing a merge verdict.  The PR may have been read while dev was changing;
            # releasing on that stale answer would immediately make the pack loop pay for a session on a still-broken
            # check.  ``clear`` is deliberately not rechecked: it means the branch already contains dev and its red
            # check is the PR's own problem.
            # A waiting-for-pr merge is a different, already-established route: its blocker has
            # merged into dev, and the conflict bot must be allowed to merge dev into the PR.
            # Rechecking red_on_dev here would mistake the PR's (expected) red check for a
            # still-broken dev check and strand waiting PRs.  For blocked-by-dev, however, keep
            # the label if dev is still broken.  The branch may already contain dev, in which
            # case the red check is its own and ``clear`` remains valid.
            if (label == pr_labels.BLOCKED_BY_DEV and what in {"merge", "clear"}
                    and red_on_dev(url, head, api=api or gh_api)):
                m = _PR.match(url)
                slug = m.group(1) if m else ""
                behind = ((api or gh_api)(f"repos/{slug}/compare/dev...{head}", "{behind_by}")
                          if slug else [])
                if not behind or behind[0].get("behind_by") != 0:
                    what, why = "wait", "dev is still broken while releasing the parked PR"
            # Only a terminal verdict releases the parking label.  In particular, keep it for ``wait`` even if a
            # custom ask implementation returns an unfamiliar status: a parked PR must never become eligible for a
            # paid session while dev is still unresolved.
            if what in {"merge", "clear", "person"}:
                # Do not release a dev parking label based on a verdict that became stale
                # while the forge was being read.  In particular, a red dev check must keep
                # the PR parked even when the ordinary verdict classified it as clear.
                if label == pr_labels.BLOCKED_BY_DEV and red_on_dev(url, head, api=api or gh_api):
                    what, why = "wait", "dev is still broken while releasing the parked PR"
                else:
                    (unlabel or partial(_unlabel, label=label))(url)
            done[url] = f"{what}: {why}"
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
            logger.warning("%s: %s stays parked: %s", label, url, exc, exc_info=True)
            done[url] = f"wait: {type(exc).__name__}"
    return done
