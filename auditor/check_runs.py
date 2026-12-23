"""What a commit's CI checks say, read the same way everywhere (the pack loop, unblock, the merge and tag routes, repo
readiness, PR intel, the stranded-work sweep).

GitHub keeps every run of a check on the commit. A workflow with ``cancel-in-progress`` that starts again on the same
commit (a label or the body changed) leaves a ``CANCELLED`` run beside the one that replaced it, and GitHub's own
rollup then reads ``FAILURE`` for good. :func:`current` leaves those out.

Only a cancelled run is ever left out, and only when a later run of the same workflow's same check really ran. A
failure stays, whatever ran after it; a cancelled run nothing replaced stays red; and a later run that was skipped
replaces nothing, because it tested nothing.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

RED = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"})
_OK = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_REPLACES_NOTHING = frozenset({"SKIPPED", "NEUTRAL", "STALE"})
_RUN_URL = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/actions/runs/(\d+)(?:/|$)")

# The fields of a GraphQL ``CheckRun`` that say which workflow run it belongs to. In a private repo they need a token
# with Actions: read, which the merge App's lacks: see :func:`run_refused`.
RUN_FIELDS = "checkSuite { workflowRun { databaseId workflow { name } } }"


def run_refused(error: Any) -> bool:
    """Whether a GraphQL error only says the token may not read a check's workflow run. The rest of the answer stands,
    and such a check has no known run, so it is never left out: CI reads as GitHub reports it."""
    return (isinstance(error, dict) and error.get("type") == "FORBIDDEN"
            and "workflowRun" in (error.get("path") or []))


def outcome(check: dict[str, Any]) -> str:
    """A check run's conclusion or a commit status's state, upper case; "" while it hasn't one."""
    return str(check.get("conclusion") or check.get("state") or "").upper()


def pending(check: dict[str, Any]) -> bool:
    """Whether a check is still running, or expected and not yet started."""
    return (str(check.get("status") or "COMPLETED").upper() != "COMPLETED"
            or outcome(check) in ("", "PENDING", "EXPECTED"))


def is_red(check: dict[str, Any]) -> bool:
    return outcome(check) in RED


def label(check: dict[str, Any]) -> str:
    return str(check.get("name") or check.get("context") or "")


def _run(check: dict[str, Any]) -> tuple[tuple[str, str], int] | None:
    """``((workflow, check name), workflow run id)``, from ``gh --json`` or GraphQL (:data:`RUN_FIELDS`). Run ids only
    go up. None when either isn't known: such a check replaces nothing and is never left out."""
    suite = check.get("checkSuite")
    run = suite.get("workflowRun") if isinstance(suite, dict) else None
    run = run if isinstance(run, dict) else {}
    flow = run.get("workflow")
    workflow = str((flow.get("name") if isinstance(flow, dict) else "") or check.get("workflowName") or "")
    number = run.get("databaseId")
    if not isinstance(number, int):
        m = _RUN_URL.match(str(check.get("detailsUrl") or ""))
        number = int(m.group(1)) if m else None
    name = str(check.get("name") or "")
    return ((workflow, name), number) if workflow and name and number is not None else None


def current(checks: Iterable[Any] | None) -> list[dict[str, Any]]:
    """*checks* without the cancelled runs a later run of the same check replaced."""
    rows = [c for c in checks or [] if isinstance(c, dict)]
    latest: dict[tuple[str, str], int] = {}
    for c in rows:
        if outcome(c) not in _REPLACES_NOTHING and (r := _run(c)):
            latest[r[0]] = max(r[1], latest.get(r[0], r[1]))

    def replaced(c: dict[str, Any]) -> bool:
        return outcome(c) == "CANCELLED" and (r := _run(c)) is not None and r[1] < latest.get(r[0], r[1])

    return [c for c in rows if not replaced(c)]


def rollup_state(rollup: dict[str, Any]) -> str:
    """GitHub's ``statusCheckRollup.state``, read again without the replaced runs when they may be all that is red.

    Stays what GitHub says unless every check was read (``pageInfo.hasNextPage`` is false), something was left out
    and nothing left is red or has an outcome not known here: then PENDING while one runs, SUCCESS if one passed."""
    state = str(rollup.get("state") or "").upper()
    contexts = rollup.get("contexts")
    if state not in ("FAILURE", "ERROR") or not isinstance(contexts, dict):
        return state
    page, nodes = contexts.get("pageInfo"), contexts.get("nodes") or []
    if not isinstance(page, dict) or page.get("hasNextPage") is not False or not all(isinstance(n, dict) for n in nodes):
        return state
    left = current(nodes)
    if len(left) == len(nodes) or not all(pending(c) or outcome(c) in _OK for c in left):
        return state
    if any(pending(c) for c in left):
        return "PENDING"
    return "SUCCESS" if any(outcome(c) == "SUCCESS" for c in left) else state
