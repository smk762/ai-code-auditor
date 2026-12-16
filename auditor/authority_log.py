"""The append-only logs that grant or withhold authority: suspensions, merge grants, tag grants.

Their state is a fold over every line, so a line that can't be read may be the one that takes authority away: a
suspension, a revocation. Two rules hold for all three, and live here once:

* **Writing never joins a line to a damaged one.** :func:`append` ends a line an earlier crash cut short before it
  adds its own, and returns only once the row is on disk.
* **Reading reports damage, never skips it.** :func:`read` returns the readable rows and the numbers of the lines that
  aren't a JSON object. Each log's module decides what damage means, always towards less authority: the suspension
  log suspends everything, a grant log grants nothing.

A damaged log stays damaged until a person repairs it: look at the named lines in the file, work out what each was
meant to record, and delete or complete it. Nothing here rewrites a line.

This file is merge policy (``autonomy.POLICY_PATHS``).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from auditor.fsutil import append_line


@dataclass(frozen=True)
class Log:
    rows: list[dict[str, Any]] = field(default_factory=list)
    damage: str = ""  # what couldn't be read, or "" for a log that reads whole


def _row(raw: bytes) -> dict[str, Any] | None:
    try:
        row = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # UnicodeDecodeError and JSONDecodeError are both ValueErrors
        return None
    return row if isinstance(row, dict) else None


def read(path: Path) -> Log:
    """Every row of the log at *path*. No file is an empty log; one that can't be opened is damaged."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Log()
    except OSError as exc:
        return Log(damage=f"{path.name} can't be read ({type(exc).__name__}): a person must repair it")
    rows: list[dict[str, Any]] = []
    bad: list[int] = []
    for n, raw in enumerate(data.split(b"\n"), 1):
        if not raw.strip():
            continue
        row = _row(raw)
        if row is None:
            bad.append(n)
        else:
            rows.append(row)
    if not bad:
        return Log(rows)
    where = ", ".join(map(str, bad[:5])) + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")
    return Log(rows, f"{path.name} has {'lines' if len(bad) > 1 else 'a line'} that can't be read ({where}): "
                     "a person must repair it")


def append(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    append_line(path, json.dumps(row, sort_keys=True))
