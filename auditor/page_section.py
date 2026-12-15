"""One section of a page or report that must not blank the rest of it (#922).

A page built from several sources (the summary, the repos page, the wiki's findings page) loads each one on its own:
when a source raises, that section shows its default and the page says it is missing, rather than the whole page
failing. ``section`` is the one implementation; ``tests/test_page_section_guard.py`` refuses a local copy of it.

The catch-all is the point (any source's failure, a DB driver's or a bad file's alike), so the warning carries the
traceback; that is the form the blind-except rule accepts without a waiver.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


def section(name: str, fn: Callable[[], T], default: T, errors: list[str] | None = None, *, page: str = "page",
            on_error: Callable[[Exception], object] | None = None) -> T:
    """``fn()``, or *default* when it raises. A failure is logged as ``<page>: <name> unavailable`` with its
    traceback, appended to *errors* as ``<name>: <type>: <message>`` (300 characters at most), and handed to
    *on_error* for a page that words it its own way."""
    try:
        return fn()
    except Exception as exc:
        logger.warning("%s: %s unavailable: %s", page, name, exc, exc_info=True)
        if errors is not None:
            errors.append(f"{name}: {type(exc).__name__}: {exc}"[:300])
        if on_error is not None:
            on_error(exc)
        return default
