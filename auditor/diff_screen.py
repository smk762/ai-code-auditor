"""A git diff with its credentials replaced as they are in the files it was made from.

A hunk may hold part of a credential whose start is outside it, which a screen of the diff alone can't tell. So
each file a diff names is read whole, on both sides, and screened (:mod:`auditor.secret_screen`); every line of the
diff is then taken from the screened file on its own side. Placeholders keep the line count, so the hunk headers stay
true. Callers: the review session's ``read_diff`` (:mod:`auditor.fix_loop`) and :mod:`auditor.harm_context`.

The files are found by the blob ids git writes on each file's ``index`` line, so a rename, a file that became a
symlink and a swap with a directory need nothing special. A line whose file can't be read is replaced, never passed on.
"""
from __future__ import annotations

import re
from collections.abc import Callable

from auditor import secret_screen

_INDEX = re.compile(r"index ([0-9a-f]{4,64})\.\.([0-9a-f]{4,64})(?: \d+)?")
_HUNK = re.compile(r"(@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@)(?: (.*))?")
_SUBMODULE = re.compile(r"Subproject commit [0-9a-f]{40,64}(?:-dirty)?")
_HIDDEN = secret_screen.PLACEHOLDER.format(kind="line")


def _lines(blob: str, read: Callable[[str], str | None]) -> list[str]:
    text = read(blob) if blob.strip("0") else None  # all zeros: the file isn't on this side
    return secret_screen.screen_text(text, cache=False).text.split("\n") if text else []


def _take(side: list[str], number: int, raw: str) -> str:
    """Line *number* of a screened file; *raw* is the diff's own line. A submodule has no file, only a commit id."""
    if 0 < number <= len(side):
        return side[number - 1]
    return raw if not side and _SUBMODULE.fullmatch(raw) else _HIDDEN


def screen_diff(diff: str, read: Callable[[str], str | None]) -> str:
    """*diff* (``git diff`` or ``git show``, uncoloured, not a merge's combined one) with each line as its screened
    file has it. *read* gives a blob's text by its id, or None when it can't be read."""
    out: list[str] = []
    old: list[str] = []
    new: list[str] = []
    o = n = o_left = n_left = 0  # the next line of each side, and how many the hunk still holds
    for line in diff.split("\n"):
        mark, raw = line[:1], line[1:]
        if o_left <= 0 and n_left <= 0:
            if m := _INDEX.fullmatch(line):
                old, new = _lines(m[1], read), _lines(m[2], read)
            elif m := _HUNK.fullmatch(line):
                o, n = int(m[2]), int(m[4])
                o_left, n_left = (int(c) if c is not None else 1 for c in (m[3], m[5]))
                # git repeats a line from above the hunk here: kept only as both screened files have it
                shown = m[6] and all(any(ln.startswith(m[6]) for ln in side) for side in (old, new))
                line = f"{m[1]} {m[6]}" if shown else m[1]
        elif mark == "-":
            line = mark + _take(old, o, raw)
            o, o_left = o + 1, o_left - 1
        elif mark == "+":
            line = mark + _take(new, n, raw)
            n, n_left = n + 1, n_left - 1
        elif mark != "\\":  # context (not "\ No newline…"): replaced when either side's screen did
            was, now = _take(old, o, raw), _take(new, n, raw)
            line = " " + (was if now == raw else now if was in (raw, now) else _HIDDEN)  # each side hid another part
            o, n, o_left, n_left = o + 1, n + 1, o_left - 1, n_left - 1
        out.append(line)
    return "\n".join(out)
