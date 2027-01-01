"""Agent memory notes that events have overtaken (auditor/memory_audit.py): each kind of hit has a note that is one
and a twin that isn't."""
from __future__ import annotations

import os
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from auditor import memory_audit as ma

WROTE = datetime(2026, 12, 8, 3, tzinfo=UTC)
TODAY = date(2026, 12, 26)


def _folder(tmp_path: Path, notes: dict[str, tuple[str, str]], index: str | None = None) -> Path:
    """``notes``: name → (description, body)."""
    for name, (desc, body) in notes.items():
        p = tmp_path / f"{name}.md"
        p.write_text(f'---\nname: {name}\ndescription: "{desc}"\nmetadata:\n  modified: {WROTE.isoformat()}\n---\n{body}\n')
        os.utime(p, (WROTE.timestamp(),) * 2)
    (tmp_path / ma.INDEX).write_text(index if index is not None else "".join(f"- [{n}]({n}.md) — x\n" for n in notes))
    return tmp_path


def _hits(folder: Path, closed=lambda n: None, root: Path | None = None) -> list[tuple[str, str]]:
    return [(h.kind, h.note) for h in ma.audit(folder, root or folder, today=TODAY, closed=closed)]


def test_only_what_closed_after_the_note_was_written_is_reported(tmp_path: Path) -> None:
    when = {1: datetime(2026, 12, 9, tzinfo=UTC), 2: datetime(2026, 12, 7, tzinfo=UTC), 3: None}
    folder = _folder(tmp_path, {"after": ("epic #1 is the priority", ""), "before": ("#2 is done", ""),
                                "open": ("#3 is next", ""), "other-repo": ("mithrandir#1 and x/y#1", "")})
    assert _hits(folder, when.__getitem__) == [("closed", "after.md")]


def test_a_stamp_far_ahead_of_now_does_not_move_the_note_forward(tmp_path: Path) -> None:
    """A mistyped stamp in 2099 used to make the note look written after any close, so the hit was lost."""
    p = tmp_path / "a.md"
    p.write_text('---\nname: a\ndescription: "epic #1 is the priority"\nmetadata:\n  modified: 2099-01-01T00:00:00+00:00\n---\n')
    os.utime(p, (WROTE.timestamp(),) * 2)
    (tmp_path / ma.INDEX).write_text("- [a](a.md) — x\n")
    closed_later = {1: datetime(2026, 12, 20, tzinfo=UTC)}
    assert _hits(tmp_path, closed_later.get) == [("closed", "a.md")]


def test_an_issue_named_only_in_the_index_line_counts(tmp_path: Path) -> None:
    folder = _folder(tmp_path, {"a": ("no ref", "")}, "- [a](a.md) — #1 is the priority\n")
    assert _hits(folder, lambda n: datetime(2026, 12, 9, tzinfo=UTC)) == [("closed", "a.md")]


def test_an_issue_that_cannot_be_read_is_said_never_taken_for_open(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a, **kw):
        raise subprocess.CalledProcessError(1, "gh")
    monkeypatch.setattr(ma.proc, "run", refuse)
    assert _hits(_folder(tmp_path, {"a": ("#1 is next", "")}), ma.closed_at) == [("unknown", "a.md")]


def test_only_a_date_that_was_ahead_and_has_passed_is_reported(tmp_path: Path) -> None:
    folder = _folder(tmp_path, {"passed": ("x", "judge after 2026-12-20"), "ahead": ("x", "judge after 2027-01-03"),
                                "history": ("x", "decided 2026-12-01"), "perth-morning": ("x", "set 2026-12-09"),
                                "no-date": ("x", "2026-19-45")})
    assert _hits(folder) == [("date", "passed.md")]


def test_missing_files_and_broken_links_are_reported(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "auditor").mkdir(parents=True)
    (root / "auditor/here.py").touch()
    notes = tmp_path / "notes"
    notes.mkdir()
    folder = _folder(notes, {"a": ("x", "`auditor/here.py` [[b]]"), "b": ("x", "`auditor/gone.py` [[nowhere]]"),
                             "unlisted": ("x", "")}, "- [a](a.md) — x\n- [b](b.md) — x\n- [c](c.md) — x\n")
    assert _hits(folder, root=root) == [("link", ma.INDEX), ("path", "b.md"), ("link", "b.md"), ("link", "unlisted.md")]


def test_a_path_that_leads_out_of_the_checkout_is_never_looked_up(tmp_path: Path) -> None:
    root, notes = tmp_path / "repo", tmp_path / "notes"
    (root / "auditor").mkdir(parents=True)
    notes.mkdir()
    (tmp_path / "outside.txt").touch()
    folder = _folder(notes, {"a": ("x", "`auditor/../../outside.txt`")})
    assert _hits(folder, root=root) == [("path", "a.md")]


def test_a_folder_with_no_index_is_refused_not_clean(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no MEMORY.md"):
        ma.audit(tmp_path, tmp_path)
