"""The timeout circuit: stop validating a repo on a base commit whose test suite keeps timing out.

A validate_patch run whose tests time out proves nothing about the patch, and the next run on the same base commit
under the same limit (``validate.test_timeout_s``) mostly times out the same way: every retry holds a validation slot
for the whole limit and spins. So each timed-out run is counted per (repo, base commit). After
``validate.timeout_breaker_runs`` of them in a row the circuit for that repo opens, and validate_patch refuses the
repo on that commit at once (HTTP 503, with the reason and the way past) instead of running the suite again.

It closes by itself when the base commit changes (a fix to the slow test lands on dev, so the next request resolves a
new base), or when a person clears it (``POST /audit/validate/circuits/clear`` or ``ai-audit validate-circuit
--clear``) after raising the limit or fixing the host. A run on that commit that finishes, failing or passing, resets
the count: a single slow night is not a slow suite. The watchdog's ``circuits`` check reports every open circuit.

State is one small file in the output dir (``validate_circuit.json``), shared by the API's worker threads under a
file lock. Nothing here judges a patch: an open circuit refuses before any test runs, so it can never turn a failure
into a pass.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_join
from argus_cortex.timestamps import utc_now_iso

from auditor import limits
from auditor.fsutil import atomic_write_text

STATE_NAME = "validate_circuit.json"
STALE_DAYS = 14  # a pinned commit's count with no run since is dropped
TIMEOUT_MARK = "timed out after"  # validator.py's error for a test run (or a whole validation) that ran out of time
CLEAR_HINT = ("fix what makes the suite slow on dev (the next base commit closes this), or raise "
              "validate.test_timeout_s in config/limits.yaml, then clear it: POST /audit/validate/circuits/clear "
              "{\"repo\": ...} or ai-audit validate-circuit --clear <repo> (a person: no agent token)")


def timed_out(errors: Iterable[str]) -> bool:
    """Whether a validation result's errors say its test run ran out of time."""
    return any(TIMEOUT_MARK in str(e) for e in errors or ())


def threshold() -> int:
    return limits.count("validate.timeout_breaker_runs")


def _path(output_dir: str | Path) -> Path:
    return Path(output_dir) / STATE_NAME


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = safe_join(path.parent, path.name + ".lock", label="circuit lock")
    with open(lock, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def unreadable(output_dir: str | Path) -> str:
    """Why the circuits' file can't be read, or "". No file is no circuit; one that can't be read says nothing."""
    try:
        data = json.loads(_path(output_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as exc:
        return type(exc).__name__
    return "" if isinstance(data, dict) else f"top level is {type(data).__name__}, not an object"


def _save(path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(state, indent=1, sort_keys=True))


def _repo(state: dict[str, Any], repo: str) -> dict[str, dict[str, Any]]:
    shas = state.get(repo)
    return {k: v for k, v in shas.items() if isinstance(v, dict)} if isinstance(shas, dict) else {}


def _age_days(stamp: str, now: datetime) -> float:
    try:
        return (now - datetime.fromisoformat(stamp)).total_seconds() / 86400
    except (TypeError, ValueError):
        return float("inf")


def refusal(output_dir: str | Path, repo: str, sha: str) -> str:
    """The reason to refuse *repo* on base commit *sha* at once, or "" when its circuit is closed."""
    entry = _repo(_load(_path(output_dir)), repo).get(sha) if sha else None
    if not entry or not entry.get("opened_at"):
        return ""
    return (f"validate_patch refuses {repo} on base commit {sha[:12]}: its tests timed out "
            f"{entry.get('timeouts')} run(s) in a row on this commit (limit validate.test_timeout_s = "
            f"{entry.get('timeout_s')} s), so another run would time out too. The circuit opened at "
            f"{entry.get('opened_at')}. Way past: {CLEAR_HINT}. Don't retry by hand: a PR waiting on this stays "
            f"labelled needs-evidence (house rules §2).")


def record(output_dir: str | Path, repo: str, sha: str, *, timed_out_run: bool, timeout_s: int,
           pinned: bool = False, patch_sha: str = "") -> bool:
    """Count one finished validation of *repo* on base commit *sha* (*pinned*: a request's ``base_ref``, not the
    dev tip). Returns True when this run opened the circuit.

    A dev-tip run on a new commit drops what was counted on earlier dev tips (the base commit changed); counts on
    pinned commits (awaiting-evidence pins each PR's merge base) stay until a run there finishes or
    ``STALE_DAYS`` pass without one."""
    if not sha:
        return False
    path = _path(output_dir)
    now = datetime.now(UTC)
    with _locked(path):
        state = _load(path)
        shas = {k: v for k, v in _repo(state, repo).items()
                if k == sha or (v.get("pinned") and _age_days(str(v.get("last_at")), now) < STALE_DAYS)
                or (pinned and not v.get("pinned"))}
        entry = shas.pop(sha, None) or {"timeouts": 0}
        opened = False
        if timed_out_run:
            entry["timeouts"] = int(entry.get("timeouts") or 0) + 1
            entry["timeout_s"] = timeout_s
            # sticky: the same SHA is often a pinned base_ref and the dev tip; a tip run must not demote it
            entry["pinned"] = bool(entry.get("pinned")) or pinned
            entry["last_at"] = now.isoformat(timespec="seconds")
            if patch_sha:
                entry["patches"] = [*(entry.get("patches") or []), patch_sha][-10:]
            opened = not entry.get("opened_at") and entry["timeouts"] >= threshold()
            if opened:
                entry["opened_at"] = entry["last_at"]
            shas[sha] = entry
        # a run that finished resets its commit's count: one slow night is not a slow suite
        if shas:
            state[repo] = shas
        else:
            state.pop(repo, None)
        _save(path, state)
        return opened


def clear(output_dir: str | Path, repo: str, *, by: str) -> list[dict[str, Any]]:
    """A person closes *repo*'s circuits (every commit). Returns the entries removed, each with its commit."""
    path = _path(output_dir)
    with _locked(path):
        state = _load(path)
        removed = _repo(state, repo)
        if repo in state:
            state.pop(repo)
            _save(path, state)
    at = utc_now_iso()
    return [{**e, "sha": sha, "cleared_by": by, "cleared_at": at} for sha, e in removed.items()]


def entries(output_dir: str | Path) -> list[dict[str, Any]]:
    """Every (repo, commit) with a timed-out run counted, open circuits and not-yet-open counts alike."""
    state = _load(_path(output_dir))
    return [{"repo": repo, "sha": sha, **e} for repo in sorted(state) for sha, e in _repo(state, repo).items()]


def open_circuits(output_dir: str | Path) -> list[dict[str, Any]]:
    return [e for e in entries(output_dir) if e.get("opened_at")]
