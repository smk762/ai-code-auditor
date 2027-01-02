"""Which triage packs may be solved already: the free first pass of the weekly ``triage-prescan`` job.

Pack GC closes a pack once its cited lines are gone from dev. One whose lines are still there, though the code around
them was fixed, waits in the triage list (:mod:`auditor.triage`) for a person. This lists the packs whose code changed
on dev since the finding was last reported, for an agent to read and judge. It calls no model and closes nothing: a
changed function is a reason to look, not a fix (on 2027-01-02 most of them were still open).

*Changed* means, in a Python file, the innermost function the pack cites, or, outside one and in any other file, the
:data:`WINDOW` lines on either side of the cited line. Spacing doesn't count, except a function's indentation, which can
be the fix. A fix made in another function or file isn't seen.

What was read and is still open is kept (:func:`still_open`, ``triage_prescan.json``) with the commit it was read at, so
the next run lists a pack again only when its code changed after that.
"""
from __future__ import annotations

import ast
import json
import logging
import textwrap
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import pack_gc, triage, untrusted
from auditor.decisions import locked
from auditor.finding_match import squeeze
from auditor.fsutil import atomic_write_text
from auditor.repo_paths import mirror_paths
from auditor.trust_metrics import PackView, load_packs

logger = logging.getLogger(__name__)

STATE = "triage_prescan.json"
WINDOW = 10
SAME = "unchanged"
UNKNOWN = "can't tell"  # no mirror, or the file as it was then can't be read


@dataclass(frozen=True)
class Look:
    """One triage pack and what became of the code it cites."""
    pack_id: str
    repo: str
    kind: str  # of its triage task
    path: str
    line: int
    title: str
    since: str  # what the code is compared with: a date, or the commit it was last read at
    change: str  # SAME, UNKNOWN, or what changed


def _squeezed(lines: list[str]) -> list[str]:
    return [t for t in (squeeze(x) for x in lines) if t]


def _body(lines: list[str]) -> list[str]:
    """A function's lines as compared: how deep each is indented counts, how deep the whole function is doesn't."""
    return [f"{x[:len(x) - len(x.lstrip())]}{squeeze(x)}" for x in textwrap.dedent("\n".join(lines)).split("\n") if x.strip()]


def _functions(lines: list[str]) -> dict[str, tuple[int, int]] | None:
    """Each function's dotted name and its lines; None when the file doesn't parse."""
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, RecursionError):
        return None
    found: dict[str, tuple[int, int]] = {}

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = prefix
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}."
                if not isinstance(child, ast.ClassDef):
                    first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                    found[name[:-1]] = (first, child.end_lineno or child.lineno)
            walk(child, name)

    walk(tree, "")
    return found


def compare(path: str, line: int, old: list[str] | None, new: list[str] | None) -> str:
    """What became of the code at *line* of *old* in *new*."""
    if old is None:
        return UNKNOWN
    if new is None:
        return "the file is gone"
    before = _functions(old) if path.endswith(".py") else None
    around = {n: span for n, span in (before or {}).items() if span[0] <= line <= span[1]}
    after = _functions(new) if around else None
    if around and after is not None:
        name, (lo, hi) = max(around.items(), key=lambda kv: kv[1][0])  # the innermost
        if name not in after:
            return f"{name} is gone"
        now_lo, now_hi = after[name]
        return SAME if _body(old[lo - 1:hi]) == _body(new[now_lo - 1:now_hi]) else f"{name} changed"
    window = _squeezed(old[max(0, line - 1 - WINDOW):line + WINDOW])
    return SAME if pack_gc.code_still_there(window, new) else f"the lines around L{line} changed"


def _state(out: Path) -> dict[str, str]:
    """Pack id → the commit it was last read at and found open."""
    try:
        read = json.loads((out / STATE).read_text(encoding="utf-8"))["open_at"]
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("triage prescan: %s can't be read (%s), so every pack counts as never read", STATE, exc)
        return {}
    return {str(k): str(v) for k, v in read.items()} if isinstance(read, dict) else {}


def _look(p: PackView, kind: str, m: pack_gc.Mirror | None, read_at: str) -> Look:
    def said(since: str, change: str) -> Look:
        return Look(p.id, p.repo, kind, p.path, p.line, p.title, since, change)

    seen = p.detected_at
    if m is None or not m.ok or not p.path or seen is None:
        return said("", UNKNOWN)
    new, files = m.lines(p.path), m.files()
    if new is None and (files is None or p.path in files):
        return said("", UNKNOWN)  # there, or not known to be gone, and not readable
    if read_at:
        r = m._git("show", f"{read_at}:{p.path}")
        # the pack's line is from the report; the code it cites is found again in what was read later
        if r.returncode == 0:
            old = r.stdout.splitlines()
            return said(read_at[:10], _since_read(p, m.lines_at(p.path, seen), old, new))
    return said(f"{seen:%Y-%m-%d}", compare(p.path, p.line, m.lines_at(p.path, seen), new))


def _since_read(p: PackView, first: list[str] | None, read: list[str], new: list[str] | None) -> str:
    """:func:`compare` from the version last *read*, whose line numbers the report's may not fit: the same function, or
    for a pack outside one, any change to the file."""
    if new is None:
        return "the file is gone"
    if first is not None and p.path.endswith(".py"):
        names = [n for n, (lo, hi) in (_functions(first) or {}).items() if lo <= p.line <= hi]
        spans = _functions(read) or {}
        if names and (name := max(names, key=len)) in spans:
            return compare(p.path, spans[name][0], read, new)
    return SAME if _squeezed(read) == _squeezed(new) else "the file changed"


def scan(output_dir: str | Path, *, repo: str = "", mirrors: dict[str, pack_gc.Mirror] | None = None) -> list[Look]:
    """Every pack in *repo*'s triage tasks (every repo's when empty), in the list's order."""
    out = Path(output_dir)
    kinds = {pid: kind for kind, r, _, entries in triage.groups(out) if not repo or r == repo
             for pid in (str(e["id"]) for e in entries)}
    from auditor.agent_pack import pack_file_path

    packs = {p.id: p for p in load_packs(out, [pack_file_path(out, pid) for pid in kinds])}
    if mirrors is None:
        mirrors = {name: pack_gc.Mirror(path) for name, path in mirror_paths().items()}
    read = _state(out)
    with ThreadPoolExecutor(max_workers=8) as pool:  # git reads, which release the GIL
        return list(pool.map(lambda p: _look(p, kinds[p.id], mirrors.get(p.repo), read.get(p.id, "")), packs.values()))


def still_open(output_dir: str | Path, pack_ids: list[str], *, mirrors: dict[str, pack_gc.Mirror] | None = None) -> list[str]:
    """Keep that *pack_ids* were read on dev as the mirrors have it now and are still open. Answers the ids kept; one
    with no pack or no readable mirror isn't. Packs no longer in the triage list leave the file."""
    from auditor.agent_pack import pack_file_path

    out = Path(output_dir)
    if mirrors is None:
        mirrors = {name: pack_gc.Mirror(path) for name, path in mirror_paths().items()}
    tips: dict[str, str] = {}
    for p in load_packs(out, [f for pid in pack_ids if (f := pack_file_path(out, pid)).exists()]):
        m = mirrors.get(p.repo)
        if m is not None and m.ok and (r := m._git("rev-parse", m.ref)).returncode == 0:
            tips[p.id] = r.stdout.strip()
    listed = {str(e["id"]) for *_, entries in triage.groups(out) for e in entries}
    with locked(out / STATE):
        kept = {pid: sha for pid, sha in {**_state(out), **tips}.items() if pid in listed}
        atomic_write_text(out / STATE, json.dumps({"at": datetime.now(UTC).isoformat(), "open_at": kept}, indent=1))
    return sorted(tips)


def render(looks: list[Look]) -> str:
    """The packs to read, for an agent: the scanned repos' words only in one untrusted block, numbered like the list."""
    todo = [x for x in looks if x.change not in (SAME, UNKNOWN)]
    unknown = sum(x.change == UNKNOWN for x in looks)
    lines = [f"{len(looks)} packs in the triage list; the code of {len(todo)} changed since the finding was last reported or read."
             + (f" {unknown} couldn't be compared." if unknown else ""), ""]
    lines += [f"{n}. {x.pack_id} | {x.kind} | {x.repo} | since {x.since}" for n, x in enumerate(todo, start=1)]
    if todo:
        per = Counter(x.kind for x in todo)
        said = "\n".join(f"{n}. {x.path}:{x.line} | {x.change} | {' '.join(x.title.split())}" for n, x in enumerate(todo, start=1))
        lines += ["", "By kind: " + ", ".join(f"{k} {per[k]}" for k in triage.KINDS if per[k]), "",
                  "Where each is, what changed and its title, by number.", untrusted.NOTE, "", untrusted.block(said)]
    return "\n".join(lines)


def as_json(looks: list[Look]) -> dict[str, Any]:
    """The same for a program. An agent may read it too, so the scanned repos' words are in untrusted blocks here as well."""
    return {"packs": len(looks), "changed": [untrusted.fields(vars(x), "path", "title", "change") for x in looks
                                             if x.change not in (SAME, UNKNOWN)],
            "unknown": [x.pack_id for x in looks if x.change == UNKNOWN]}
