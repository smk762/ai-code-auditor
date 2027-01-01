"""When the nightly pack loop starts: once the night's packs exist, not after the batch review's slow tail.

``ai-audit-batch-review.service`` runs the nightly pipeline (``pipelines/nightly_repo_audit.py``). The pack loop
needs what its pack stages write (emit, GC, classes, class, readiness and cycle packs): nothing in its tail
(revalidate, awaiting evidence, merge reconciliation, the metrics, autonomy, the gates) feeds the loop's choice of
packs or models. So once the pack stages are done the pipeline calls :func:`packs_ready`: revalidate reserves
tonight's batch (``revalidate.reserve``: the loop leaves those packs to it, so the two never run validate_patch on
one pack), then the loop's unit is started (``systemctl --user start --no-block``, the unit named by
:data:`UNIT_VAR`, which only the installed batch-review unit sets) and the pipeline goes on with its tail beside the
loop. The loop's merges are decided by the server on the ranks and suspensions in force when it asks, as any agent's
by day are: tonight's refresh lands while the loop runs.

The batch-review unit also starts the loop when it ends (``OnSuccess=`` and ``OnFailure=``): a backstop if the early
start failed, and the fallback when the batch review fails before its packs are ready (a provider out of credit,
say). The loop then works the packs it has, on every provider whose night budget allows.

Whichever start comes first has the night: the loop unit's ``ExecCondition`` (``ai-audit pack-loop
--claim-night``, :func:`claim`) records the night's start, and once that run gets past its checks to its work
(:func:`mark_worked`, from ``pack-loop --nightly``) every later start is skipped until the next night begins
(``pack_loop.night_start_hour``, local time). That keeps one nightly run a night: a second run would get a fresh
night budget. A start that failed before its work (claude missing, a broken env) doesn't hold the night, so the
batch review's end starts the loop again. ``pack_loop.run_lock`` still keeps two runs from overlapping.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

UNIT_VAR = "AI_AUDIT_PACKS_READY_UNIT"  # the unit packs_ready() starts; unset: it starts nothing
_UNIT = re.compile(r"^ai-audit-[a-z0-9-]+\.service$")
STARTS_NAME = "night_starts.jsonl"  # under reports/pack_loop/: one line per night the nightly loop started
KEEP = 60  # lines kept


def night_began(now: datetime, hour: int) -> datetime:
    """The start of the night *now* is in: the last *hour*:00 at or before *now*, in *now*'s own time zone (the
    host's local time when it has none)."""
    if now.tzinfo is not None:
        local = now
        began = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        return began if began <= local else began - timedelta(days=1)

    # Resolve the wall-clock start separately: astimezone() on `now` snapshots
    # today's offset, while this date may fall on the other side of a DST change.
    began = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if began > now:
        began -= timedelta(days=1)
    return began.astimezone()


def next_clock(hhmm: str, now: datetime | None = None) -> datetime:
    """The next time after *now* that the host's clock reads *hhmm* (``HH:MM``): today's, or tomorrow's once that has
    passed. The offset is that date's own, so a clock change in between doesn't move it."""
    hh, mm = (int(x) for x in hhmm.split(":"))
    now = (now or datetime.now()).astimezone()
    at = now.replace(hour=hh, minute=mm, second=0, microsecond=0, tzinfo=None)
    return (at if at.astimezone() > now else at + timedelta(days=1)).astimezone()


def _path(output_dir: str | Path) -> Path:
    from auditor.pack_loop import REPORT_DIR

    return Path(output_dir) / REPORT_DIR / STARTS_NAME


def _rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("at"):
            rows.append(row)
    return rows


def starts(output_dir: str | Path) -> list[dict[str, Any]]:
    """Every recorded night start, oldest first (the last :data:`KEEP`)."""
    return _rows(_path(output_dir))


def started_tonight(output_dir: str | Path, *, now: datetime | None = None,
                    hour: int | None = None) -> dict[str, Any] | None:
    """This night's recorded start of the nightly loop that reached its work (:func:`mark_worked`), else its last
    recorded start, or None."""
    from auditor import limits

    now = now or datetime.now().astimezone()
    began = night_began(now, limits.count("pack_loop.night_start_hour") if hour is None else hour)
    tonight = []
    for row in _rows(_path(output_dir)):
        try:
            at = datetime.fromisoformat(str(row["at"]))
        except ValueError:
            continue
        if at.tzinfo is not None and at >= began:
            tonight.append(row)
    return next((r for r in tonight if r.get("worked")), tonight[-1] if tonight else None)


def _invocation() -> dict[str, str]:
    """systemd's id of this unit start (``INVOCATION_ID``, shared by its ExecCondition and ExecStart); {} outside
    a unit."""
    inv = os.getenv("INVOCATION_ID", "").strip()
    return {"invocation": inv} if inv else {}


def _same_start(row: dict[str, Any]) -> bool:
    """Whether *row* was written by this unit start (its invocation id) or, outside a unit, by this process."""
    inv = _invocation().get("invocation")
    if inv:
        return row.get("invocation") == inv
    return not row.get("invocation") and row.get("pid") == os.getpid()


def claim(output_dir: str | Path, *, now: datetime | None = None,
          hour: int | None = None) -> tuple[bool, dict[str, Any]]:
    """``(True, row)`` when this is the night's first start of the nightly loop (recorded), else ``(False, the
    night's recorded start)``. Atomic under a file lock: of two starts at once, one gets the night."""
    now = now if now is not None and now.tzinfo is not None else (now or datetime.now()).astimezone()
    path = _path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            if (had := started_tonight(output_dir, now=now, hour=hour)) is not None and had.get("worked"):
                return False, had
            # a start tonight that never reached its work (claude missing, the env broken) doesn't hold the night:
            # the batch review's end starts the loop again
            row = {"at": now.isoformat(timespec="seconds"), "pid": os.getpid(), **_invocation()}
            keep = [json.dumps(r) for r in _rows(path)][-(KEEP - 1):] + [json.dumps(row)]
            from auditor.fsutil import atomic_write_text

            atomic_write_text(path, "\n".join(keep) + "\n")
            return True, row
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def mark_worked(output_dir: str | Path, *, now: datetime | None = None) -> None:
    """The nightly loop got past its checks and is about to work (and may spend): tonight's start now holds the
    night. Before this, a start that fails (its ExecStart can't run) leaves the night to the next start."""
    now = now if now is not None and now.tzinfo is not None else (now or datetime.now()).astimezone()
    path = _path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            rows = _rows(path)
            # only this unit start's own unworked row: stamping the last row would mark a failed earlier start,
            # or a unit start this hand-run overlapped, as the one that reached its work. The ExecCondition that
            # wrote that row is another process than this ExecStart, so a unit start is matched by systemd's
            # invocation id (the same for both), not the pid
            if rows and not rows[-1].get("worked") and _same_start(rows[-1]):
                rows[-1]["worked"] = now.isoformat(timespec="seconds")
            else:  # another start's row, or a run by hand outside the unit: a start of its own
                rows.append({"at": now.isoformat(timespec="seconds"), "pid": os.getpid(), **_invocation(),
                             "worked": now.isoformat(timespec="seconds")})
            from auditor.fsutil import atomic_write_text

            atomic_write_text(path, "\n".join(json.dumps(r) for r in rows[-KEEP:]) + "\n")
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


Runner = Callable[..., subprocess.CompletedProcess]


def start_loop(*, runner: Runner = subprocess.run) -> str:
    """Start the unit :data:`UNIT_VAR` names without waiting for it; what happened, in words. Never raises."""
    unit = os.getenv(UNIT_VAR, "").strip()
    if not unit:
        return f"not started: {UNIT_VAR} is unset (the installed batch-review unit sets it)"
    if not _UNIT.match(unit):
        return f"not started: {UNIT_VAR}={unit!r} isn't an ai-audit-*.service unit"
    try:
        r = runner(["systemctl", "--user", "start", "--no-block", unit], capture_output=True, text=True,
                   timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"not started: {type(exc).__name__}: {exc}"[:300]
    if r.returncode != 0:
        return f"not started: systemctl exited {r.returncode}: {(r.stderr or '').strip()[:200]}"
    return f"started {unit}"


def packs_ready(output_dir: str | Path, *, runner: Runner = subprocess.run) -> dict[str, Any]:
    """The pipeline's signal that tonight's packs exist: reserve revalidate's batch, then start the loop. Never
    raises: a loop that didn't start here is started when the batch review ends."""
    from auditor import revalidate

    got: dict[str, Any] = {"revalidate_reserved": revalidate.reserve_quietly(output_dir)}
    if "error" in got["revalidate_reserved"]:
        # without the reservation the loop and revalidate could validate one pack: the loop waits for the
        # batch review to end (OnSuccess=), as before
        got["loop"] = "not started early: revalidate's batch couldn't be reserved"
        logger.warning("packs ready, but the pack loop %s", got["loop"])
        return got
    got["loop"] = start_loop(runner=runner)
    if not got["loop"].startswith("started"):
        logger.warning("packs ready, but the pack loop %s", got["loop"])
    return got
