"""The watchdog's report as read back: in full for a person, reduced for anyone else.

``auditor/watchdog.py`` writes two files. ``watchdog.json`` is what the routes without login serve, so it holds only
what anyone may know (:func:`public_rows`); ``watchdog_detail.json`` holds every row in full. Everything that reads
the report does it through :func:`read_report`, whose default is the public form.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REPORT_NAME = "watchdog.json"  # what anyone may read: the open routes serve it (public_rows)
DETAIL_NAME = "watchdog_detail.json"  # every row in full: for a person (read_report(detail=True)) and the next run
PUBLIC_KEYS = ("ran_at",)
# which protection is failing is not for a reader without login; the words it gets instead
PRIVATE_FAMILIES = {"box": "the agent box check"}

_PUBLIC_SAYS = {"ok": "found nothing failing", "warn": "has a warning", "fail": "is failing"}


def public_rows(rows: list[dict[str, Any]], *, since: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """*rows* as a reader without login may see them: each :data:`PRIVATE_FAMILIES` family's rows as one row that says
    only whether it is failing and since when (*since* by family, or the oldest of its rows): not what, how many or
    why."""
    out: list[dict[str, Any]] = []
    private: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        family = str(row["name"]).split(": ", 1)[-1].split(":", 1)[0]
        if family not in PRIVATE_FAMILIES:
            out.append(row)
            continue
        if family not in private:
            out.append({"name": family})  # its place in the list; filled in below
        private.setdefault(family, []).append(row)
    for i, row in enumerate(out):
        if (got := private.get(row["name"])) is None:
            continue
        status = next((s for s in ("fail", "warn") if any(r["status"] == s for r in got)), "ok")
        step = "" if status == "ok" else (f"Run ai-audit watchdog --only {row['name']} on the host to see why, or read "
                                          "/audit/watchdog.json with the API token")
        began = "" if status == "ok" else (since or {}).get(row["name"]) or min(
            (str(r["since"]) for r in got if r["status"] == status and r.get("since")), default="")
        says = f"{PRIVATE_FAMILIES[row['name']]} {_PUBLIC_SAYS[status]}"
        out[i] = {"name": row["name"], "status": status, "detail": says, "next_step": step, "alert_key": "",
                  "affects": [], "commands": [], "since": began}
    return out


def read_report(output_dir: str | Path, *, detail: bool = False) -> dict[str, Any]:
    """The last run's report: :func:`public_rows` unless the caller asks for *detail*, which only a person's
    credential may be answered with. The file is public already; it is reduced again here because a host checkout
    older than this one writes it in full. Raises when there is no report or it isn't one."""
    out = Path(output_dir)
    rep = json.loads((out / REPORT_NAME).read_text(encoding="utf-8"))
    if not isinstance(rep, dict) or not isinstance(rep.get("checks"), list):
        raise ValueError(f"{REPORT_NAME} is not a watchdog report")
    if not detail:
        return {**{k: rep[k] for k in PUBLIC_KEYS if k in rep}, "checks": public_rows(rep["checks"])}
    try:
        full = json.loads((out / DETAIL_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return rep
    same = (isinstance(full, dict) and isinstance(full.get("checks"), list) and rep.get("ran_at") is not None
            and full.get("ran_at") == rep.get("ran_at"))
    return full if same else rep  # another run's detail is not this report's
