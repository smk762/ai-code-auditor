"""Blind-except guard fixture: each line marked ``expect`` must be reported (tests/test_blind_except_guard.py).

Never imported. Ruff ``--select BLE001`` reports exactly the lines marked ``expect``. The last three
handlers carry a ``noqa`` that gives no reason (none, only codes, a comment under it too short): ruff
accepts those, this test reports them, so it also expects each line ending in a bare marker.
"""

import logging

from somewhere import logger as imported_logger

logger = logging.getLogger(__name__)
_log = logger
catalog = logger


def f():
    return 1


def cases(items):
    try:
        f()
    except Exception as exc:  # expect: BLE001 swallowed into a return value
        return str(exc)
    try:
        f()
    except BaseException:  # expect: BLE001
        logger.warning("failed")
    try:
        f()
    except (ValueError, Exception) as exc:  # expect: BLE001 a broad name in a tuple
        logger.warning("failed: %s", exc)
    try:
        f()
    except Exception as exc:  # expect: BLE001 a new error that drops the cause
        raise ValueError(str(exc))
    try:
        f()
    except Exception:  # expect: BLE001 raise ... from None
        raise ValueError("x") from None
    try:
        f()
    except Exception:  # expect: BLE001 the raise is inside a nested try
        try:
            f()
        except ValueError:
            raise
    try:
        f()
    except Exception:  # expect: BLE001 the raise is inside a nested function
        def again():
            raise
        return again
    try:
        f()
    except Exception:  # expect: BLE001 exc_info=False logs no traceback
        logger.error("failed", exc_info=False)
    try:
        f()
    except Exception:  # expect: BLE001 not a level that takes exc_info
        logger.fatal("failed", exc_info=True)
    try:
        f()
    except Exception:  # expect: BLE001 _log is not a logger name to ruff
        _log.exception("failed")
    try:
        f()
    except Exception:  # expect: BLE001 nor is catalog
        catalog.exception("failed")
    try:
        f()
    except Exception:  # expect: BLE001 an imported logger isn't guessed at
        imported_logger.exception("failed")
    try:
        f()
    except Exception:  # expect: BLE001 the log call's value is used, not a statement
        return logger.exception("failed")
    try:
        f()
    except Exception:  # noqa: BLE001
        logger.warning("failed")
    try:
        f()
    except Exception:  # noqa: S110, BLE001
        pass
    try:
        f()
    except Exception:  # noqa: BLE001
        # too short
        logger.warning("failed")
    return items
