"""Agent feedback on packs (#242): why an agent couldn't fix one, in a category it picks.

An agent that finds a pack wrong, can't reproduce it, or is blocked says so here instead of giving up
silently or burying it in a status note. Feedback is evidence for a person to read: it never changes a
pack's status, the trust headline or a gate, so nothing that resolves, closes or measures packs reads
this module (``tests/test_pack_feedback.py`` holds that line).

Each pack's feedback is one append-only JSONL file under ``<output>/pack_feedback/``, named like the
pack's own file, so reading one pack's feedback costs the same however many packs there are.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, get_args

from auditor import untrusted
from auditor.agent_pack import pack_file_path

Category = Literal["false_positive", "cant_reproduce", "blocked_by_env", "blocked_on_repo", "too_big", "unclear",
                   "other"]
CATEGORIES: tuple[str, ...] = get_args(Category)
CATEGORY_HINTS = {
    "false_positive": "the finding is wrong: the code is fine as it is",
    "cant_reproduce": "no test could make the described failure happen on dev",
    "blocked_by_env": "validate_patch or the repo's tests can't run (missing deps, services, credentials)",
    "blocked_on_repo": "the fix lives in another repo (name it): later hand-offs leave the pack out",
    "too_big": "the fix needs more than one PR or a design decision",
    "unclear": "the brief doesn't say enough to act on",
    "other": "anything else",
}
DIR_NAME = "pack_feedback"
MIN_MESSAGE = 10
MAX_MESSAGE = 2000
MAX_AGENT = 100
BRIEF_LIMIT = 5

_LOCK = threading.Lock()
# What an agent id may show outside a block: `<tool>:<model>` characters, never a sentence to read as advice.
_AGENT_UNSAFE = re.compile(r"[^\w.:@/+-]")


def _path(output_dir: str | Path, pack_id: str) -> Path:
    return Path(output_dir) / DIR_NAME / f"{pack_file_path(output_dir, pack_id).stem}.jsonl"


def record(output_dir: str | Path, pack_id: str, *, category: str, message: str, agent: str = "") -> dict[str, Any]:
    """Append one entry for *pack_id* and return it. Raises ``ValueError`` on a bad category or message.

    The caller checks the pack exists; this never reads or writes the pack itself."""
    if category not in CATEGORIES:
        raise ValueError(f"category must be one of {', '.join(CATEGORIES)}")
    message = message.strip()
    if not MIN_MESSAGE <= len(message) <= MAX_MESSAGE:
        raise ValueError(f"message must be {MIN_MESSAGE}-{MAX_MESSAGE} characters: say what you saw and tried")
    entry = {
        "pack_id": pack_id,
        "category": category,
        "message": message,
        "agent": agent.strip()[:MAX_AGENT],
        "at": datetime.now(timezone.utc).isoformat(),
    }
    path = _path(output_dir, pack_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK, path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def _read(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn last line from a crash mid-append: the earlier entries still stand
        if isinstance(row, dict):
            rows.append(row)
    return rows


def for_pack(output_dir: str | Path, pack_id: str) -> list[dict[str, Any]]:
    """Every entry on *pack_id*, oldest first ([] when it has none)."""
    path = _path(output_dir, pack_id)
    return _read(path) if path.exists() else []


def brief_section(entries: list[dict[str, Any]], limit: int = BRIEF_LIMIT) -> str:
    """Markdown appended to a pack's brief: the latest *limit* entries, newest first.

    A message is free text an agent wrote, often quoting the scanned repo, so each goes in an untrusted-data block
    like the brief's other quoted fields (#272). Only the category, a sanitised agent id and the date sit outside.
    """
    if not entries:
        return ""
    lines = ["", "## Agent feedback", "",
             f"{len(entries)} report(s) from agents that worked on this pack (newest first). "
             "Feedback doesn't change the pack's status; read it before you start.", ""]
    for e in reversed(entries[-limit:]):
        agent = _AGENT_UNSAFE.sub("", str(e.get("agent") or ""))[:MAX_AGENT]
        who = f" ({agent})" if agent else ""
        category = e.get("category") if e.get("category") in CATEGORIES else "other"
        at = re.sub(r"[^0-9-]", "", str(e.get("at", ""))[:10])
        text = " ".join(str(e.get("message", "")).split())
        lines += [f"- **{category}**{who}, {at}:", "", untrusted.block(text), ""]
    return "\n".join(lines) + "\n"


def summary(output_dir: str | Path, *, limit: int = 100) -> dict[str, Any]:
    """Counts by category and pack, plus the latest *limit* entries across every pack."""
    root = Path(output_dir) / DIR_NAME
    rows: list[dict[str, Any]] = []
    if root.is_dir():
        for path in sorted(root.glob("*.jsonl")):
            rows.extend(_read(path))
    by_category = {c: 0 for c in CATEGORIES}
    by_pack: dict[str, int] = {}
    for r in rows:
        by_category[r.get("category", "other")] = by_category.get(r.get("category", "other"), 0) + 1
        by_pack[r.get("pack_id", "")] = by_pack.get(r.get("pack_id", ""), 0) + 1
    rows.sort(key=lambda r: str(r.get("at", "")), reverse=True)
    return {"count": len(rows), "by_category": by_category, "by_pack": by_pack,
            "categories": CATEGORY_HINTS, "latest": rows[:limit]}


def blocked_on_repo(output_dir: str | Path, pack_id: str) -> dict[str, Any] | None:
    """The pack's latest feedback when it says the fix lives in another repo, else None. The hand-off reads it
    to stop handing the pack out again (#346); it is still never evidence, and never changes the pack."""
    entries = for_pack(output_dir, pack_id)
    last = entries[-1] if entries else None
    return last if last and last.get("category") == "blocked_on_repo" else None
