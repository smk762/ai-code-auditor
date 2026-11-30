"""Blind-except guard fixture: code the rule must accept (tests/test_blind_except_guard.py). Never imported.

Ruff ``--select BLE001`` reports nothing here either.
"""

import logging

logger = logging.getLogger(__name__)
log = logger


def f():
    return 1


class Worker:
    def __init__(self):
        self._logger = logger

    def run(self):
        try:
            f()
        except Exception:
            self._logger.exception("worker failed")


def cases(paths, repos):
    try:
        f()
    except ValueError as exc:  # narrow: not blind
        logger.warning("bad value: %s", exc)
    try:
        f()
    except Exception:
        raise
    try:
        f()
    except Exception as exc:
        raise exc
    try:
        f()
    except Exception as exc:
        raise RuntimeError("wrapped") from exc
    try:
        f()
    except Exception:
        if paths:
            raise
        logger.warning("ignored")
    try:
        f()
    except Exception:
        logger.exception("failed")
    try:
        f()
    except Exception:
        logging.exception("failed")
    try:
        f()
    except Exception:
        logging.getLogger("x").error("failed", exc_info=True)
    try:
        f()
    except Exception:
        log.warning("failed", exc_info=True)
    try:
        f()
    except Exception:
        for p in paths:
            logger.exception("failed on %s", p)
    for repo in repos:
        try:
            f()
        except Exception as exc:  # noqa: BLE001 — one bad repo must not stop the nightly pass
            logger.warning("skip %s: %s", repo, exc)
    try:
        f()
    except Exception as exc:  # noqa: BLE001, S110 - the metric is best effort and logged
        logger.warning("metric failed: %s", exc)
    try:
        f()
    except Exception as exc:  # noqa: BLE001
        # a pipeline tail never fails its caller: the run stands without it
        logger.warning("tail failed: %s", exc)
    try:
        f()
    except:  # noqa: E722 — a bare except is E722's to report, not BLE001's
        logger.warning("bare")
    return paths
