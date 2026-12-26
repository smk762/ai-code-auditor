"""Where a static scanner's failed run is recorded (:mod:`auditor.static_tools` says why). A module of its own, so that a
scanner ``static_tools`` runs, such as the suite rules, can record one without importing it back."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_FAILURES: ContextVar[list[str] | None] = ContextVar("static_tool_failures", default=None)


@contextmanager
def recording_failures() -> Iterator[list[str]]:
    """Collect ``"<tool>: <why>"`` for every scanner that fails inside the block."""
    sink: list[str] = []
    token = _FAILURES.set(sink)
    try:
        yield sink
    finally:
        _FAILURES.reset(token)


def record_failure(tool: str, why: str, detail: str = "") -> None:
    """Add a failed scanner run to :func:`recording_failures`' list; nothing when no caller is recording."""
    sink = _FAILURES.get()
    if sink is not None:
        sink.append(f"{tool}: {why}{': ' + detail if detail else ''}"[:500])
