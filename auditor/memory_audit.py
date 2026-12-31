"""Agent memory notes that events have overtaken: the facts a script can check, before any model is asked.

Claude Code keeps notes between sessions in ``~/.claude/projects/<project>/memory``: one markdown file a note, and
``MEMORY.md``, the index every session loads. No PR reviews them, so a note goes on saying "the current priority"
after the epic closed. This reads the folder and reports (:func:`audit`):

- ``closed``: an issue or PR of this repo that the note's description or index line names, closed since the note was
  written. One already closed by then is history the note knew about;
- ``date``: a date that was ahead when the note was written and has passed ("judge after 2027-01-03"). The next day
  doesn't count: a note written in Perth in the morning names a day that is still ahead in UTC;
- ``path``: a file of this repo the note names that is gone;
- ``link``: an index line with no note, a note with no index line, or a ``[[link]]`` to no note;
- ``unknown``: an issue that couldn't be read. It is never taken for open.

A hit is a note to read again, not one that is wrong: a merged PR may be all the note says. It changes nothing. What
to do with each is the ``memory-audit`` standing agent's to propose and the user's to pick. The notes are private
and this repo is public, so what this prints stays out of PRs and issues.
"""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import yaml
from argus_cortex.fs import safe_join

from auditor import proc
from auditor.textio import read_text_lenient

REPO = "smk762/ai-code-auditor"
INDEX = "MEMORY.md"
LOOKUPS = 8  # issues read at once
_REF = re.compile(r"(?<![\w/#])#(\d+)\b")  # not another repo's (``mithrandir#32``)
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_PATH = re.compile(r"`((?:auditor|config|docs|scripts|tests|web)/[\w./-]+\.\w+)")
_WIKILINK = re.compile(r"\[\[([^\]\n]+)\]\]")
_INDEX_LINK = re.compile(r"\]\(([^)\s]+\.md)\)")
_STAMP_AHEAD = timedelta(days=1)  # a naive stamp is read as UTC: a local clock can be a day ahead of it


@dataclass(frozen=True, slots=True)
class Hit:
    kind: str  # closed | date | path | link | unknown
    note: str
    says: str


@dataclass(frozen=True, slots=True)
class Note:
    file: str
    name: str
    description: str
    body: str
    written: datetime


def default_dir() -> Path:
    """The notes of sessions started in the audit host's checkout (Claude Code names the folder after its path)."""
    return Path.home() / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(Path.home() / "ai-code-auditor")) / "memory"


def _note(path: Path) -> Note:
    text = read_text_lenient(path)
    front, body = {}, text
    if text.startswith("---\n") and (end := text.find("\n---", 4)) > 0:
        body = text[end + 4:]
        try:
            front = yaml.safe_load(text[4:end])
        except yaml.YAMLError:
            front = {}
    front = front if isinstance(front, dict) else {}
    written = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    meta = front.get("metadata")
    try:
        stamp = datetime.fromisoformat(str(meta.get("modified") if isinstance(meta, dict) else ""))
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
        if stamp <= datetime.now(UTC) + _STAMP_AHEAD:  # a far-future or mistyped stamp can't move the note forward
            written = max(written, stamp)
    except ValueError:  # no stamp, or a damaged one: the file's own time stands
        pass
    return Note(path.name, str(front.get("name") or path.stem), str(front.get("description") or ""), body, written)


def closed_at(number: int) -> datetime | None:
    """When this repo's issue or PR closed (a merge closes a PR); None while it is open. ``ValueError``: can't tell."""
    try:
        got = proc.run(["gh", "api", f"repos/{REPO}/issues/{number}"], capture_output=True, text=True, timeout=30,
                       check=True)
        row = json.loads(got.stdout)
        if row["state"] == "open":
            return None
        return datetime.fromisoformat(row["closed_at"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"#{number} couldn't be read") from exc


def audit(folder: Path, root: Path, *, today: date | None = None,
          closed: Callable[[int], datetime | None] = closed_at) -> list[Hit]:
    """Every hit, by note. ``root`` is the checkout the notes' paths are looked up in."""
    if not (folder / INDEX).is_file():
        raise ValueError(f"no {INDEX} in {folder}")
    today = today or datetime.now(UTC).date()
    notes = [_note(p) for p in sorted(folder.glob("*.md")) if p.name != INDEX]
    lines: dict[str, str] = {}
    for line in read_text_lenient(folder / INDEX).splitlines():
        for name in _INDEX_LINK.findall(line):
            lines[name] = line
    files, names = {n.file for n in notes}, {n.name for n in notes} | {Path(n.file).stem for n in notes}
    hits = [Hit("link", INDEX, f"names {f}, which doesn't exist") for f in sorted(set(lines) - files)]
    heads = {n.file: f"{n.description}\n{lines.get(n.file, '')}" for n in notes}
    refs = {f: sorted({int(x) for x in _REF.findall(head)}) for f, head in heads.items()}

    def look(num: int) -> datetime | None | ValueError:
        try:
            return closed(num)
        except ValueError as exc:
            return exc

    nums = sorted({num for of_note in refs.values() for num in of_note})
    with ThreadPoolExecutor(LOOKUPS) as pool:
        seen = dict(zip(nums, pool.map(look, nums), strict=True))
    for n in notes:
        if n.file not in lines:
            hits.append(Hit("link", n.file, f"has no line in {INDEX}"))
        for num in refs[n.file]:
            when = seen[num]
            if isinstance(when, ValueError):
                hits.append(Hit("unknown", n.file, str(when)))
            elif when and when > n.written:
                hits.append(Hit("closed", n.file, f"#{num} closed {when.date()}, after the note was written"))
        for day in sorted(set(_DATE.findall(f"{heads[n.file]}\n{n.body}"))):
            try:
                ahead = n.written.date() + timedelta(days=1) < date.fromisoformat(day) < today
            except ValueError:
                continue
            if ahead:
                hits.append(Hit("date", n.file, f"{day} was ahead when the note was written and has passed"))
        for path in sorted(set(_PATH.findall(n.body))):
            try:
                there = safe_join(root, path).exists()
            except ValueError:  # it leads out of the checkout: no file of this repo
                there = False
            if not there:
                hits.append(Hit("path", n.file, f"{path} is gone"))
        for link in sorted(set(_WIKILINK.findall(n.body)) - names):
            hits.append(Hit("link", n.file, f"[[{link}]] is no note"))
    return hits


def render(hits: list[Hit]) -> str:
    if not hits:
        return "nothing overtaken"
    return "\n".join(f"{h.kind:8} {h.note}: {h.says}" for h in hits)
