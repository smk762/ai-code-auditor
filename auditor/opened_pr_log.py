"""The file behind :mod:`auditor.opened_prs`, for reading only: which agent registered which PR.

It imports nothing that reads the forge or judges a PR, so any module can ask who opened a PR without importing what
registers one. Decide, the merge route, grants and the trust metrics must not read it (see ``opened_prs``).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from auditor.textio import read_text_lenient

LOG_NAME = "prs_opened.jsonl"
SHA = re.compile(r"^[0-9a-f]{40}\Z")


def path(output_dir: str | Path) -> Path:
    return Path(output_dir) / LOG_NAME


def rows(file: Path) -> list[dict[str, Any]]:
    """Every line of *file* that is a JSON object; a torn or broken line is passed over."""
    lines = read_text_lenient(file, default="").splitlines()
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def kept(row: dict[str, Any]) -> dict[str, Any] | None:
    """A record line as the page and the usage count show it, or None when it is not one."""
    if row.get("kind") != "record" or not isinstance(row.get("pr"), int):
        return None
    head = str(row.get("head") or "")
    agent, repo, at = (str(row.get(k) or "") for k in ("agent", "repo", "at"))
    if not (agent and repo and at and SHA.match(head)):
        return None
    return {"at": at, "agent": agent, "repo": repo, "pr": row["pr"], "head": head,
            "pack_backed": row.get("pack_backed") is True}


def records(output_dir: str | Path) -> list[dict[str, Any]]:
    """The kept records, oldest first. Attempt lines are not records."""
    return [r for row in rows(path(output_dir)) if (r := kept(row))]
