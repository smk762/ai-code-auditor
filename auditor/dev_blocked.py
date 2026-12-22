"""PRs whose CI is red for a reason outside them (``blocked-by-dev``): park them, and bring them back once ``dev`` is
fixed.

On 2026-12-22 a release of one package turned the same check red on five open PRs of argus-lightbox, a one-line docs
change among them. Each was labelled ``fix-attempts-exhausted``, which hands a PR to a person and which no code takes
off. ``dev`` was fixed 70 minutes later and the five stayed where they were.

``blocked-by-dev`` says "not this PR's fault, and nothing to fix here". The loop's fix session answers it
(``RESULT: blocked_by_dev``), or an agent puts it on by the house rules (§3). While it is on, no session is paid for
(:func:`auditor.unblock.state_of` shows the PR as :data:`STATE`). Each pass of the conflict bot asks :func:`verdict`:

* ``merge``: every check that is red on the PR has since passed on ``dev``'s head, in a run that ended after the PR's
  failure. A pass from before it proves nothing: ``dev`` was green on 2026-12-22 too, on a run from before the
  release. The PR is marked for the conflict bot to merge dev in (:mod:`auditor.dev_moved`) and the label comes off.
* ``clear``: nothing is red any more, or the branch already holds all of ``dev``, so what is red is its own. The label
  comes off and the PR is worked like any other.
* ``person``: still blocked :data:`WAIT` after its failure. Somebody has to fix ``dev``, so a person is told.
* ``wait``: anything else, an unreadable forge included.

The label is an agent's word. All a wrong one buys is a wait of at most :data:`WAIT`: it never makes a red check pass,
and the merge route still refuses red CI.
"""
from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor import dev_moved, pr_labels

logger = logging.getLogger(__name__)

STATE = "dev_blocked"  # what unblock.state_of calls a PR that carries the label
WAIT = timedelta(hours=48)
Api = Callable[[str, str], list[dict[str, Any]]]  # (path, jq filter) -> the objects it printed, every page

_RUNS = ".check_runs[] | {name, status, conclusion, started_at, completed_at}"
_FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required", "cancelled"})
_PASSED = frozenset({"success", "neutral", "skipped"})


def gh_api(path: str, jq: str) -> list[dict[str, Any]]:
    """``gh api`` with every page read. The loop's services have a gh login and no token in their env."""
    text = subprocess.run(["gh", "api", "--paginate", path, "--jq", jq], capture_output=True, encoding="utf-8",
                          errors="replace", timeout=60, check=True).stdout
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _at(value: Any) -> datetime | None:
    try:
        got = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return got if got.tzinfo else got.replace(tzinfo=UTC)


def _newest(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each check's last-started run: a re-run stands for the one it replaced."""
    got: dict[str, dict[str, Any]] = {}
    for r in sorted(runs, key=lambda r: str(r.get("started_at") or "")):
        got[str(r.get("name") or "")] = r
    return got


def verdict(slug: str, head: str, api: Api, now: datetime) -> tuple[str, str]:
    """``(merge | clear | person | wait, why)`` for the PR of *slug* at commit *head*."""
    mine = _newest(api(f"repos/{slug}/commits/{head}/check-runs?per_page=100", _RUNS))
    if any(r.get("status") != "completed" for r in mine.values()):
        return "wait", "its checks are still running"
    red = {n: r for n, r in mine.items() if r.get("conclusion") in _FAILED}
    if not red:
        return "clear", "none of its checks is red any more"
    ended = {n: _at(r.get("completed_at")) for n, r in red.items()}
    behind = api(f"repos/{slug}/compare/dev...{head}", "{behind_by}")
    if behind and behind[0].get("behind_by") == 0:
        return "clear", f"the branch already holds all of dev, so what is red is its own: {', '.join(sorted(red))}"
    devs = _newest(api(f"repos/{slug}/commits/dev/check-runs?per_page=100", _RUNS))
    unmet = []
    for name in sorted(red):
        run, failed_at = devs.get(name) or {}, ended[name]
        passed_at = _at(run.get("completed_at"))
        if not (run.get("status") == "completed" and run.get("conclusion") in _PASSED and passed_at and failed_at
                and passed_at > failed_at):
            unmet.append(name)
    if not unmet:
        return "merge", f"dev has passed {', '.join(sorted(red))} since"
    why = f"{', '.join(unmet)} hasn't passed on dev since it failed here"
    since = min((t for t in ended.values() if t), default=None)
    if since is not None and now - since >= WAIT:
        return "person", f"{why}, {int(WAIT.total_seconds() // 3600)} hours on: dev has to be fixed"
    return "wait", why


def park(url: str, cwd: Path, why: str) -> bool:
    """Put ``blocked-by-dev`` on *url* and say why in a comment. Whether the label went on: without it the PR stays red
    and gets another session, so the caller must let this one count as an attempt."""
    from auditor import pack_loop, secret_screen

    m = pack_loop._PR_SLUG.match(url)
    if not m:
        logger.warning("dev-blocked: %s is not a GitHub PR URL; not labelled", url)
        return False
    try:
        pack_loop._gh_labels(cwd, m.group(1), int(m.group(2)), [pr_labels.BLOCKED_BY_DEV])
    except (subprocess.SubprocessError, OSError):
        logger.warning("dev-blocked: couldn't label %s", url, exc_info=True)
        return False
    body = (f"**{pr_labels.BLOCKED_BY_DEV}**: {why}\n\nNo fix session runs here while the label is on. Once the same "
            "checks pass on `dev`, the conflict bot takes it off and merges `dev` in. After "
            f"{int(WAIT.total_seconds() // 3600)} hours a person is asked instead.")
    subprocess.run(["gh", "pr", "comment", url, "--body", secret_screen.redact(body, where=f"dev-blocked {url}")],
                   cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False)
    return True


def _unlabel(url: str) -> None:
    from auditor import pack_loop

    m = pack_loop._PR_SLUG.match(url)
    if m:
        subprocess.run(["gh", "api", "--method", "DELETE",
                        f"repos/{m.group(1)}/issues/{int(m.group(2))}/labels/{quote(pr_labels.BLOCKED_BY_DEV, safe='')}"],
                       capture_output=True, timeout=60, check=True)


def _hand_over(url: str, why: str) -> None:
    from auditor import pack_loop

    pack_loop.needs_human(url, Path.home(), why)


def release(output_dir: Path, *, view: Callable[[str], Mapping[str, Any]] | None, now: datetime, api: Api = gh_api,
            unlabel: Callable[[str], None] = _unlabel, hand_over: Callable[[str, str], None] = _hand_over,
            ) -> dict[str, str]:
    """Ask :func:`verdict` about every parked agent PR and act on it: ``{url: what came of it}``. One PR's failure
    leaves it parked and the rest go on. The caller's next read of the forge sees the PR without its label."""
    from auditor import pack_loop, unblock

    done: dict[str, str] = {}
    for item in unblock.selection(output_dir, view=view, now=now, states=(STATE,), with_head=True):
        url, head = item["url"], item["head"]
        m = pack_loop._PR_SLUG.match(url)
        if item.get("lease") or not (m and head):
            continue
        try:
            what, why = verdict(m.group(1), head, api, now)
            if what == "merge":  # the mark first: were the label off without it, a red_ci_bot session would be paid for
                dev_moved.mark(output_dir, url, head, dev_moved.DEV_FIXED, now=now)
            elif what == "person":  # and here: were the label off alone, the PR would be nobody's
                hand_over(url, why)
            if what != "wait":
                unlabel(url)
            done[url] = f"{what}: {why}"
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            logger.warning("dev-blocked: %s stays parked: %s", url, exc, exc_info=True)
            done[url] = f"wait: {type(exc).__name__}"
    return done
