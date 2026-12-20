"""Which repos the night conductor works on, and in what order.

A session plans tasks repo by repo until ``max_tasks_per_session``. Taken in config order, the same first
repos were hunted every night and the rest never were (6 of 33). Now each session takes them in this order:

1. repos whose ``origin/dev`` moved since their last hunt, or that were never hunted;
2. then the repo hunted longest ago;
3. config order breaks ties.

A repo is recorded as hunted (time and the ``origin/dev`` SHA it was hunted at) only once its tasks have run, so
a repo cut by the cap, a dry run or a crash keeps its place. The record is ``<output_dir>/conductor/rotation.json``.
Mirrors are only read (``git rev-parse``).
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, TypeVar

from argus_cortex.fs import safe_join

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

T = TypeVar("T")


def state_path(output_dir: str | Path, name: str = "rotation.json") -> Path:
    """The nightly record by default; the weekly Opus pass keeps its own (``weekly_rotation.json``)."""
    return safe_join(Path(output_dir) / "conductor", name, label="rotation record")


def load(output_dir: str | Path, name: str = "rotation.json") -> dict[str, dict[str, str]]:
    try:
        p = state_path(output_dir, name)
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # ValueError: bad JSON, a non-UTF-8 byte, or a refused name
        # An unreadable record only costs ordering: every repo reads as never hunted.
        logger.warning("rotation record unreadable (%s): %s", name, exc)
        return {}
    return data if isinstance(data, dict) else {}


def head_sha(repo_path: str | Path) -> str:
    """``origin/dev`` of a mirror, or "" when git can't say (then only the age orders the repo)."""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", "-q", "origin/dev^{commit}"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def order(repos: Iterable[T], state: dict[str, dict[str, str]], heads: dict[str, str],
          name: Any = lambda r: r.name) -> list[T]:
    """*repos* ordered as the module docstring says. *heads* maps repo name to its ``origin/dev`` now."""
    items = list(repos)

    def key(pair: tuple[int, T]) -> tuple[int, str, int]:
        i, repo = pair
        n = name(repo)
        last = state.get(n) or {}
        moved = not last or bool(heads.get(n) and heads.get(n) != last.get("sha"))
        return (0 if moved else 1, str(last.get("hunted_at") or ""), i)

    return [r for _, r in sorted(enumerate(items), key=key)]


def record(output_dir: str | Path, hunted: dict[str, str], *, now: datetime | None = None,
           name: str = "rotation.json") -> None:
    """Mark *hunted* (repo name -> ``origin/dev`` SHA it was hunted at) as hunted now."""
    if not hunted:
        return
    state = load(output_dir, name)
    at = (now or datetime.now(timezone.utc)).isoformat()
    for repo, sha in hunted.items():
        state[repo] = {"hunted_at": at, "sha": sha}
    p = state_path(output_dir, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(state, indent=1, sort_keys=True) + "\n")
