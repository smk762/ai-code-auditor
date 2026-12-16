"""The append-only logs that grant or withhold authority: suspensions, merge grants, tag grants.

Their state is a fold over every line, so a line that can't be read may be the one that takes authority away: a
suspension, a revocation. Two rules hold for all three, and live here once:

* **Writing never joins a line to a damaged one.** :func:`append` ends a line an earlier crash cut short before it
  adds its own, and returns only once the row is on disk.
* **Reading reports damage, never skips it.** :func:`read` returns the readable rows and the numbers of the lines that
  aren't a row of that log: a JSON object with an action the log knows and the id that action is about. Each log's
  module decides what damage means, always towards less authority: the suspension log suspends everything, a grant log
  grants nothing.

A damaged log stays damaged until a person repairs it: look at the named lines in the file, work out what each was
meant to record, and delete or complete it. Nothing here rewrites a line. An editor saves the file as it was opened, so
check afterwards that no row added meanwhile was lost.

This file is merge policy (``autonomy.POLICY_PATHS``).
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from auditor.fsutil import append_line


@dataclass(frozen=True)
class Log:
    rows: list[dict[str, Any]] = field(default_factory=list)
    damage: str = ""  # what couldn't be read, or "" for a log that reads whole


def _row(raw: bytes, about: Mapping[str, str]) -> dict[str, Any] | None:
    try:
        row = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # UnicodeDecodeError and JSONDecodeError are both ValueErrors
        return None
    if not isinstance(row, dict):
        return None
    action = row.get("action")
    target = row.get(about[action]) if isinstance(action, str) and action in about else None
    return row if isinstance(target, str) and target.strip() else None


def read(path: Path, about: Mapping[str, str]) -> Log:
    """Every row of the log at *path*. *about* maps each action the log knows to the field holding the id it is about:
    a row with another action, or without that id, would be ignored by the fold, so it is damage too. No
    file is an empty log; one that can't be opened is damaged."""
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
        row = _row(raw, about)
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
