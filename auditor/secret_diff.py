"""A git diff with its credentials replaced as they are in the files it was made from.

A hunk may hold part of a credential whose start is outside it, which a screen of the diff alone can't tell. So
each file a diff names is read whole, on both sides, and screened (:mod:`auditor.secret_screen`); every line of the
diff is then taken from the screened file on its own side. Placeholders keep the line count, so the hunk headers stay
true, and a line the screen emptied is marked. Callers: the review session's ``read_diff`` (:mod:`auditor.fix_loop`) and :mod:`auditor.harm_context`.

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


class _Side:
    """One side of a changed file: its screened lines, and the text of those the screen changed."""

    def __init__(self, blob: str, read: Callable[[str], str | None]):
        text = read(blob) if blob.strip("0") else ""  # all zeros: the file isn't on this side
        self.known = text is not None
        self.lines = secret_screen.screen_text(text, cache=False).text.split("\n") if text else []
        self.hidden = "\n".join(raw for raw, line in zip((text or "").split("\n"), self.lines, strict=False) if raw != line)

    def take(self, number: int, raw: str) -> str:
        """Line *number*; *raw* is the diff's own line. One the screen emptied (a credential's second line on) is
        marked: a blank would hide from a reviewer that something is there. A submodule has only a commit id."""
        if 0 < number <= len(self.lines):
            return self.lines[number - 1] or (_HIDDEN if raw else "")
        return raw if not self.lines and _SUBMODULE.fullmatch(raw) else _HIDDEN


def screen_diff(diff: str, read: Callable[[str], str | None]) -> str:
    """*diff* (``git diff`` or ``git show``, uncoloured, not a merge's combined one) with each line as its screened
    file has it. *read* gives a blob's text by its id, or None when it can't be read; it is called only for a file
    that has a hunk."""
    out: list[str] = []
    ids = ("0", "0")
    sides = (_Side("0", read), _Side("0", read))
    fresh = True  # sides are already those of ids
    headings: dict[str, bool] = {}  # of this file: whether each may be shown
    o = n = o_left = n_left = 0  # the next line of each side, and how many the hunk still holds
    for line in diff.split("\n"):
        mark, raw = line[:1], line[1:]
        if o_left <= 0 and n_left <= 0:
            if m := _INDEX.fullmatch(line):
                ids, fresh, headings = (m[1], m[2]), False, {}
            elif m := _HUNK.fullmatch(line):
                if not fresh:
                    sides, fresh = (_Side(ids[0], read), _Side(ids[1], read)), True
                o, n = int(m[2]), int(m[4])
                o_left, n_left = (int(c) if c is not None else 1 for c in (m[3], m[5]))
                if (said := m[6]) and said not in headings:
                    # git repeats a line from above the hunk here, cut to a length (maybe inside a character)
                    headings[said] = all(s.known and said.rstrip("\ufffd") not in s.hidden for s in sides)
                line = f"{m[1]} {said}" if said and headings[said] else m[1]
        elif mark == "-":
            line = mark + sides[0].take(o, raw)
            o, o_left = o + 1, o_left - 1
        elif mark == "+":
            line = mark + sides[1].take(n, raw)
            n, n_left = n + 1, n_left - 1
        elif mark != "\\":  # context (not "\ No newline…"): replaced when either side's screen did
            was, now = sides[0].take(o, raw), sides[1].take(n, raw)
            text = was if now == raw else now if was in (raw, now) else _HIDDEN  # each side hid another part
            line = f" {text}" if text else mark  # mark: "" for a blank line under diff.suppressBlankEmpty
            o, n, o_left, n_left = o + 1, n + 1, o_left - 1, n_left - 1
        out.append(line)
    return "\n".join(out)
