"""The merge poll's state file: dev tips the poll last saw, merges a refresh couldn't audit, and the last
merge each repo's refresh did audit (#288).

The file (``reports/merge_poll_state.json``) is shared by the host's hourly poll and the API container's
merge worker through the ``reports/`` mount, so every write is a read-modify-write under an exclusive
``flock`` on a sibling ``.lock`` file, ending in an atomic replace. Each writer changes only its own keys:
the poll ``repos`` and ``branch``, the merge worker ``pending`` and ``audited``.

``pending[repo]`` is a merge the refresh couldn't audit: ``before`` (the start the refresh computed, never
an empty request), ``after`` (the merge commit; a failure that never learned it records nothing, since the
poll could never retry it), ``attempts`` and the last ``error``. The poll retries it while
``attempts < merge_retry_max()``: the first run plus ``merge_retry_max() - 1`` retries. Any later refresh of
the repo starts at the pending ``before`` when that range leads to its merge, and clears the entry only once
it has audited that range.

``audited[repo]`` is the last merge a refresh audited, where a refresh with no ``before`` starts when it is
later than the mirror's tip (the nightly sync).

Leaf module: it imports neither ``merge_hook`` nor ``merge_poll``, which both use it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import limits
from auditor.fsutil import fsync_dir_after_write

logger = logging.getLogger(__name__)

def merge_retry_max() -> int:
    """Refresh attempts per unaudited merge, the first included (``nightly.merge_retry_max`` in
    config/limits.yaml): the poll retries a pending merge while its ``attempts`` is below this, so it gets this
    many minus one retries."""
    return limits.count("nightly.merge_retry_max")


def merge_poll_state_path(output_dir: str | Path | None = None) -> Path:
    explicit = (os.getenv("AI_AUDIT_MERGE_POLL_STATE") or "").strip()
    if explicit:
        return Path(explicit)
    root = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    return root / "merge_poll_state.json"


class StateUnreadable(ValueError):
    """The state file exists but can't be read or isn't a state: not the same as no state yet."""


def _empty_state() -> dict[str, Any]:
    """A fresh empty state: every path of :func:`load_state` returns this same shape."""
    return {"repos": {}, "pending": {}, "audited": {}, "updated_at": ""}


def load_state(path: Path, *, strict: bool = False) -> dict[str, Any]:
    """The poll state. A missing file is an empty state. An unreadable or malformed one is read as
    empty too, with a warning, for the pages that only show it; writers pass *strict* and get
    :class:`StateUnreadable`, so they never save an empty state over the one they couldn't read."""
    if not path.exists():
        return _empty_state()
    problem = ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    # ValueError covers JSONDecodeError and UnicodeDecodeError; a deeply nested document raises RecursionError
    except (OSError, ValueError, RecursionError) as exc:
        problem = f"{exc.__class__.__name__}: {exc}"[:300]
    else:
        if not isinstance(data, dict):
            problem = f"top level is {type(data).__name__}, not an object"
        else:
            for key in ("repos", "pending", "audited"):
                if data.get(key) is not None and not isinstance(data[key], dict):
                    problem = f"{key!r} is {type(data[key]).__name__}, not an object"
                    break
    if problem:
        if strict:
            raise StateUnreadable(f"{path}: {problem}")
        logger.warning("merge poll state %s unreadable, shown as empty: %s", path, problem)
        return _empty_state()
    for key in ("repos", "pending", "audited"):
        if data.get(key) is None:
            data[key] = {}
    data.setdefault("updated_at", "")
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Write *state* whole by an atomic replace (a temp file of its own, so two writers never share one).
    Callers that read the file first hold :func:`state_lock`; :func:`update_state` does both."""
    path.parent.mkdir(parents=True, exist_ok=True)
    state = dict(state)
    state["updated_at"] = datetime.now(UTC).isoformat()
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
            # Durable before the rename: after a power loss the name must hold the old state or the new,
            # never an empty file that drops every pending merge.
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    fsync_dir_after_write(path)  # the state is saved: a failure here is logged, never raised as "not saved"


@contextlib.contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Exclusive lock for a read-modify-write of the state at *path*, across processes (the host poll and
    the API container share the file) and threads (each holder opens the lock file itself)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def update_state(path: Path, change: Callable[[dict[str, Any]], Any]) -> Any:
    """Re-read the state under the lock, apply *change* to it in place, and save it. Raises
    :class:`StateUnreadable` (writing nothing) when the file can't be read."""
    with state_lock(path):
        state = load_state(path, strict=True)
        out = change(state)
        save_state(path, state)
        return out


def _find(section: dict[str, Any], repo: str) -> str | None:
    """The key in *section* naming *repo*: a webhook names the GitHub repo, the config may differ in case."""
    if repo in section:
        return repo
    low = repo.lower()
    return next((k for k in section if k.lower() == low), None)


def get_entry(state: dict[str, Any], key: str, repo: str) -> dict[str, Any] | None:
    section = state.get(key)
    if not isinstance(section, dict):
        return None
    found = _find(section, repo)
    entry = section.get(found) if found is not None else None
    return dict(entry) if isinstance(entry, dict) else None


def pending_for(path: Path, repo: str) -> dict[str, Any] | None:
    """*repo*'s unaudited merge, or None. An unreadable state reads as none (and is logged)."""
    return get_entry(load_state(path), "pending", repo)


def last_audited(path: Path, repo: str) -> str:
    """The last merge commit a refresh audited for *repo*, or ""."""
    entry = get_entry(load_state(path), "audited", repo) or {}
    return str(entry.get("sha") or "").strip()


def record_outcome(
    path: Path,
    repo: str,
    *,
    audited: bool,
    before: str,
    after: str,
    covered: dict[str, Any] | None,
    error: str = "",
    batch: list[str] | None = None,
) -> str:
    """Record one refresh of *repo* and return what was done (for the log and tests).

    *covered* is the pending entry the refresh started from and audited through, or None. *before* is the
    start the refresh computed and *after* the merge commit it learned ("" when it never did).

    Audited: *after* becomes the repo's last audited merge, and the pending entry is cleared only if it is
    still the one *covered* (another process may have recorded a newer one meanwhile).
    Not audited: the pending entry keeps the earliest start (an existing entry's ``before``, never the later
    merge's), takes *after*, and counts the attempt; a new merge commit restarts the count. With no *after*
    nothing is recorded: the poll could never match it to a merge.

    *batch*: not audited only because its reviews are in these Message Batches (the merge refresh's background
    audit). The merge waits: the entry keeps its attempts (0 for a new one), so the wait never uses up
    ``merge_retry_max``, and ``batch`` records the ids and since when it has waited (kept while the same merge
    keeps waiting). The watchdog reads an entry waiting less than :data:`BATCH_WAIT_S` as waiting, not failing."""

    def change(state: dict[str, Any]) -> str:
        pending = state.setdefault("pending", {})
        key = _find(pending, repo)
        current = pending.get(key) if key is not None else None
        now = datetime.now(UTC).isoformat()
        if audited:
            if after:
                done = state.setdefault("audited", {})
                done[_find(done, repo) or repo] = {"sha": after, "at": now}
            if current is not None and covered is not None and _same_range(current, covered):
                del pending[key]
                return "audited; pending cleared"
            return "audited" + ("; pending kept (not covered)" if current is not None else "")
        if not after:
            return "not audited; merge commit unknown, nothing recorded"
        same = isinstance(current, dict) and str(current.get("after") or "") == after
        if isinstance(current, dict):
            start = str(current.get("before") or "")
            first = str(current.get("first_failed_at") or now)
            attempts = attempts_of(current) if same else 0
        else:
            start, attempts, first = before, 0, now
        entry: dict[str, Any] = {
            "before": start,
            "after": after,
            "attempts": attempts if batch else attempts + 1,
            "error": (error or "not audited")[:400],
            "first_failed_at": first,
            "last_attempt_at": now,
        }
        if batch:
            earlier = current.get("batch") if same and isinstance(current, dict) else None
            since = str(earlier.get("since") or "") if isinstance(earlier, dict) else ""
            entry["batch"] = {"ids": list(batch), "since": since or now}
            pending[key or repo] = entry
            return f"waiting on batch {', '.join(batch)}; pending, attempts {attempts} (not counted)"
        pending[key or repo] = entry
        return f"not audited; pending attempt {entry['attempts']}"

    return update_state(path, change)


BATCH_WAIT_S = 24 * 3600  # Message Batches expire at 24 h: a merge waiting longer is late, not waiting


def batch_waiting(entry: dict[str, Any], now: float | None = None) -> bool:
    """Whether a pending *entry* is waiting on a batch younger than :data:`BATCH_WAIT_S` (not a failure)."""
    batch = entry.get("batch") if isinstance(entry, dict) else None
    if not isinstance(batch, dict) or not batch.get("ids"):
        return False
    try:
        since = datetime.fromisoformat(str(batch.get("since") or "")).timestamp()
    except ValueError:
        return False
    now = time.time() if now is None else now
    return now - since < BATCH_WAIT_S


def attempts_of(entry: dict[str, Any]) -> int:
    try:
        return max(0, int(entry.get("attempts") or 0))
    except (TypeError, ValueError):
        return 0


def _same_range(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (str(a.get("before") or ""), str(a.get("after") or "")) == (
        str(b.get("before") or ""), str(b.get("after") or ""))
