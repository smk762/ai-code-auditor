"""Which validation starts now: the API's running validations, counted per repo.

A validation starts while fewer than ``validate.max_concurrent`` run. Past that, only one for a repo that has none
running starts, up to ``validate.repo_floor_slots`` more, so one repo's burst can't keep every other repo waiting.
``max_concurrent + repo_floor_slots`` is therefore the most that ever run. Nothing queues: the route answers 429
(``api_evidence._validation_slot``), since a queued request still holds a thread.

Two validations of one repo may run together: each has its own copy of the tree and its own scratch HOME and TMPDIR,
and they lock what they share (the base fetch, an env's build, a lockfile's install).
"""
from __future__ import annotations

import threading
from collections import Counter

from auditor import limits


class Slots:
    """The validations running in this process. The limits are read at each start, so a new value needs no restart."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: Counter[str] = Counter()

    def running(self) -> int:
        with self._lock:
            return self._running.total()

    def take(self, repo: str) -> bool:
        """Count a validation of *repo* as running, or False when it has to wait. No repo name: no floor."""
        most = limits.count("validate.max_concurrent")
        floor = limits.count("validate.repo_floor_slots")
        with self._lock:
            if repo and not self._running[repo]:
                most += floor
            if self._running.total() >= most:
                return False
            self._running[repo] += 1
            return True

    def give(self, repo: str) -> None:
        with self._lock:
            self._running[repo] -= 1
            self._running += Counter()  # drop the repos with none running


SLOTS = Slots()  # this process's: the API runs as one
