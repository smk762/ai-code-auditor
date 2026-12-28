"""An agent PR a session is working on shows it: a draft, labelled ``<task>-in-progress`` (owner, 2026-12-24).

:func:`working` wraps one fix or review session of the CI pass (:func:`auditor.pack_loop.ci_pass`). The label goes on
before the PR is made a draft, and comes off after it is ready again, so a session that dies part-way leaves the label:
:mod:`auditor.unblock` reads a labelled draft as the PR it was, and the PR scanner takes the mark off one no lease
holds (:func:`finish`). Only a ready PR is marked, so a marked draft is always one this module drafted. A PR with a
``touches-*`` label, or ``human-only``, is left a draft when the session ends, for a person to mark ready.

Marking never stops a session, which the lease already guards: a failure is logged.
"""
from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from auditor import pr_labels

logger = logging.getLogger(__name__)

_PR = re.compile(r"\Ahttps://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/(\d{1,9})\Z")


def names(view: Mapping[str, Any]) -> set[str]:
    return {str((lb or {}).get("name") or "").lower() for lb in view.get("labels") or []}


def marked(view: Mapping[str, Any]) -> bool:
    return bool(names(view) & pr_labels.IN_PROGRESS)


def _drafted(view: Mapping[str, Any]) -> bool:
    """Whether the PR is a draft for a reason of its own, not one a session made."""
    return bool(view.get("isDraft")) and not marked(view)


# what a view that couldn't be read raises
_UNREADABLE = (subprocess.SubprocessError, OSError, ValueError, RuntimeError, LookupError)


def _gh(cwd: Path, *args: str) -> None:
    subprocess.run(["gh", *args], cwd=cwd, capture_output=True, timeout=60, check=True)


def progress_label_for(state: str) -> str | None:
    """The in-progress label for *state*: ``test_missing`` reuses ``red``'s ``ci-fix-in-progress`` label."""
    return pr_labels.PROGRESS_FOR.get(state) or (
        pr_labels.PROGRESS_FOR["red"] if state == "test_missing" else None
    )


def start(url: str, cwd: Path, state: str) -> None:
    """Label PR *url* for the session about to work its *state*, then make it a draft."""
    m = _PR.match(url)
    label = progress_label_for(state)
    if not (m and label):
        return
    lb = pr_labels.LABELS[label]
    try:
        _gh(cwd, "label", "create", lb.name, "--color", lb.color, "--description", lb.description, "--force",
            "-R", m.group(1))
        _gh(cwd, "api", "--method", "POST", f"repos/{m.group(1)}/issues/{m.group(2)}/labels", "-f", f"labels[]={label}")
        _gh(cwd, "pr", "ready", "--undo", url)
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("couldn't mark %s %s: %s", url, label, type(exc).__name__)


def finish(url: str, cwd: Path, view: Callable[[str], dict[str, Any]]) -> None:
    """Mark PR *url* ready, unless it touches something sensitive or a person has taken it, then take its in-progress label off. The labels are
    read now: the session, or a person, may have added one. A step that fails keeps the label, so a later pass tries
    again."""
    m = _PR.match(url)
    if not m:
        return
    try:
        now = view(url)
        have = names(now)
        if not have & pr_labels.IN_PROGRESS:  # never marked, or unmarked since: a draft now isn't ours to undo
            return
        if str(now.get("state") or "OPEN").upper() == "OPEN" and not have & (pr_labels.TOUCHES | {pr_labels.HUMAN_ONLY}):
            _gh(cwd, "pr", "ready", url)
        for label in sorted(have & pr_labels.IN_PROGRESS):
            _gh(cwd, "api", "--method", "DELETE", f"repos/{m.group(1)}/issues/{m.group(2)}/labels/{label}")
    except _UNREADABLE as exc:
        logger.warning("couldn't unmark %s: %s", url, type(exc).__name__)


@contextmanager
def working(url: str, cwd: Path, state: str, before: Mapping[str, Any],
            view: Callable[[str], dict[str, Any]]) -> Iterator[None]:
    """Mark PR *url* while the block runs. One already a draft and not marked waits on something of its own, so it
    is neither marked nor made ready. *before* is the pass's view of it, which may be hours old by this session, so it
    is read again; one that can't be read isn't marked."""
    now: Mapping[str, Any] | None = None
    if not _drafted(before):
        try:
            now = view(url)
        except _UNREADABLE as exc:
            logger.warning("couldn't read %s, so it isn't marked: %s", url, type(exc).__name__)
    if now is None or _drafted(now):
        yield
        return
    start(url, cwd, state)
    try:
        yield
    finally:
        finish(url, cwd, view)
