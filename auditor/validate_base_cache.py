"""What a project's tests did on a ``dev`` commit, kept so the next patch on that commit needn't rerun them all.

When a patch's tests fail, ``validator._against_base`` runs the same suite on the tree without the patch, and
only failures the patch introduced count. For a repo whose ``dev`` fails a few tests in the validation env
(ai-code-auditor fails two there), every run pays that second full suite: in December 2026 it was about half of
each 15-minute ai-code-auditor run, and those runs were the validator's p95 (epic #545, task 3).

A base commit's tests give the same answer to every patch on it, so a complete base run is kept here, keyed on
everything that can change its outcome:

- the repo and the full base commit sha (a tree copied from a path that isn't git has no sha: nothing is kept);
- the project's path in the tree and the test ids the run was limited to (a markerless root's loose tests);
- the test env: the venv's ``pyvenv.cfg`` and every installed distribution with its version, so a rebuilt env
  that resolved a newer dependency is a different env (an interpreter outside a venv has no such identity, and
  nothing is kept for it);
- how the tests were isolated (``netns.Plan``: network, filesystem, any allowance);
- for a repo whose suite is split (``validator.parallel_args``), the options that split this run across workers or keep
  it in one process: a test that leans on another can fail in one and pass in the other;
- the validator's own code (this module, ``validator.py``, ``netns.py``), so a change to how a run is judged
  starts afresh.

A kept run never stands in for a test result on its own. It only says which of the patch's failures need
checking on the base tree: those are run again there, alone, and only the ones that fail there again are set
aside (:func:`validator._against_base`). A flake that failed once on the base is never kept as an excuse, and
anything that can't be confirmed counts against the patch, exactly as a missing base run does. Only a complete
run is kept: one that finished, printed pytest's summary and listed every failure it counted.

A whole run in one process that ran out of time is noted beside them (:meth:`BaseRuns.timed_out`), with the limit it
had. It says nothing about any test, only that the run isn't worth starting: after :data:`TIMEOUTS_TO_SKIP` of them the
validator goes straight to what it does when that run doesn't finish (#2553). A busy host can time out a run that would
finish, so runs that overlapped count as one, each counts for a day, and a longer limit tries it again.

Nothing here touches the patch's own run, the evidence bar or merge trust: each request still runs its patched
suite and its repro, and is recorded for its own caller.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_join

from auditor import validate_cache
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

DIR_NAME = "_validate_base_runs"
MAX_AGE_S = 14 * 86400  # a dev commit older than this has rarely a patch left to validate on it
TIMEOUTS_TO_SKIP = 2  # one may be the host's load
TIMEOUT_AGE_S = 86400
_TIMEOUTS_KEPT = 20
_SHA_LENGTHS = (40, 64)  # a full SHA-1 or SHA-256 commit id: never a ref or an abbreviation


def hash_validator_sources() -> str:
    here = Path(__file__).parent  # read, not imported: validator imports this module
    h = hashlib.sha256()
    for name in ("validator.py", "netns.py", Path(__file__).name):
        h.update(safe_join(here, name, label="validator source").read_bytes())
    return h.hexdigest()[:16]


# Hashed once, at import, so it describes the code this process loaded. Read on the first call instead, an edit or
# pull after start would label this process's runs with code that never ran them, and the label would stick.
_VALIDATOR_VERSION = hash_validator_sources()


def validator_version() -> str:
    """A hash of the code that runs and judges a base run: any change to it is a fresh start."""
    return _VALIDATOR_VERSION


def env_identity(python: Path) -> str:
    """The test env *python* belongs to: its ``pyvenv.cfg`` and installed distributions, or "" when it isn't a
    venv (nothing then says what is installed, so nothing is kept)."""
    venv = Path(python).parent.parent  # not resolved: bin/python is a symlink to the base interpreter
    try:
        cfg = validate_cache.read_venv_config(venv)
        dists = sorted(p.name for p in venv.glob("lib/*/site-packages/*.dist-info"))
    except (OSError, UnicodeDecodeError):
        return ""
    if not dists:
        return ""
    return hashlib.sha256("\n".join([cfg, *dists]).encode("utf-8", "surrogateescape")).hexdigest()[:24]


@dataclass
class BaseRuns:
    """Kept base runs for one validate_patch request: the repo and the commit its trees were exported at.
    ``hits``, ``misses``, ``stored`` and ``skipped`` (runs not started, as they time out) count what this request did,
    for its action-log line."""
    directory: Path
    repo: str
    sha: str
    prefix: str = ""  # the repo's directory inside its git checkout, when it isn't the root
    hits: int = 0
    misses: int = 0
    stored: int = 0
    skipped: int = 0
    _keys: dict[str, str] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return bool(self.repo) and len(self.sha) in _SHA_LENGTHS and all(c in "0123456789abcdef" for c in self.sha)

    def key(self, *, project: str, only: list[str] | None, python: Path, plan: Any,
            split: list[str] | None = None) -> str:
        """The key for one project's base run, or "" when the run can't be identified well enough to keep."""
        if not self.usable:
            return ""
        env = env_identity(python)
        if not env:
            return ""
        parts = {
            "repo": self.repo, "sha": self.sha, "prefix": self.prefix, "project": project, "only": sorted(only) if only else None,
            "env": env, "validator": validator_version(),
            "isolation": [bool(getattr(plan, "isolate", True)), bool(getattr(plan, "fs", False)),
                          str(getattr(plan, "note", "") or "")],
        }
        if split:
            parts["split"] = split
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, key: str) -> dict[str, list[str]] | None:
        """The kept run for *key* (``{failed, errored}``), or None. An unreadable entry is a miss."""
        if not key:
            return None
        try:
            data = json.loads(self._path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.misses += 1
            return None
        if not (isinstance(data, dict) and data.get("key") == key and isinstance(data.get("failed"), list)
                and isinstance(data.get("errored"), list)):
            self.misses += 1
            return None
        self.hits += 1
        return {"failed": [str(t) for t in data["failed"]], "errored": [str(t) for t in data["errored"]]}

    def put(self, key: str, *, failed: set[str], errored: set[str], duration_ms: int) -> None:
        """Keep a complete base run. Never raises: a run that can't be kept is only run again next time."""
        if not key:
            return
        line = {"key": key, "repo": self.repo, "sha": self.sha, "failed": sorted(failed), "errored": sorted(errored),
                "duration_ms": int(duration_ms), "at": int(time.time())}
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._path(key), json.dumps(line, sort_keys=True))
            self.stored += 1
        except OSError as exc:
            logger.warning("could not keep the base run of %s at %s: %s", self.repo, self.sha[:12], exc)
            return
        prune(self.directory)

    def _timeouts(self, key: str) -> list[dict[str, int]]:
        """The runs of *key* that ran out of time in the last day, ``{limit_s, started, at}``. An unreadable note is none."""
        try:
            data = json.loads(self._path(f"{key}.timeouts").read_text(encoding="utf-8"))
            runs = [{k: int(r[k]) for k in ("limit_s", "started", "at")} for r in data["runs"]] if data["key"] == key else []
        except (OSError, ValueError, KeyError, TypeError):
            return []
        now = time.time()
        return [r for r in runs if now - TIMEOUT_AGE_S < r["at"] <= now + 60]

    def timed_out(self, key: str, limit_s: int, *, took_s: float) -> None:
        """Note that the run of *key* that just ended didn't finish in *limit_s*; it took *took_s*. Never
        raises. Of two noted at the same moment one may be lost, and the run is then only started once more."""
        if not key:
            return
        now = time.time()
        runs = [*self._timeouts(key), {"limit_s": int(limit_s), "started": int(now - took_s), "at": int(now)}]
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._path(f"{key}.timeouts"),
                              json.dumps({"key": key, "repo": self.repo, "sha": self.sha,
                                          "runs": runs[-_TIMEOUTS_KEPT:]}, sort_keys=True))
        except OSError as exc:
            logger.warning("could not note the timed-out base run of %s at %s: %s", self.repo, self.sha[:12], exc)

    def will_time_out(self, key: str, limit_s: int) -> bool:
        """Whether the run of *key* ran out of time often enough lately, with at least *limit_s* each time. One that
        began before the last counted one ended shared its load, so it isn't counted."""
        count, ended = 0, 0
        for r in sorted(self._timeouts(key) if key else [], key=lambda r: r["at"]):
            if r["limit_s"] >= limit_s and r["started"] >= ended:
                count, ended = count + 1, r["at"]
        if count < TIMEOUTS_TO_SKIP:
            return False
        self.skipped += 1
        return True


def prune(directory: Path, *, max_age_s: float = MAX_AGE_S, now: float | None = None) -> int:
    """Remove kept runs older than *max_age_s*. Returns how many went. Never raises."""
    cutoff = (now if now is not None else time.time()) - max_age_s
    gone = 0
    try:
        entries = list(directory.glob("*.json"))
    except OSError:
        return 0
    for p in entries:
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                gone += 1
        except OSError:
            continue
    return gone


def for_request(output_dir: str | Path, repo: str, base: Any) -> BaseRuns:
    """The kept runs for a request validating on *base* (a ``validate_base.BaseRef``)."""
    return BaseRuns(Path(output_dir) / DIR_NAME, repo, str(getattr(base, "sha", "") or "").lower(),
                    str(getattr(base, "prefix", "") or ""))
