"""The free first pass over the triage list (auditor/triage_prescan.py): which packs' code changed since they were reported."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from auditor import comparisons, pack_gc, triage_prescan
from tests.test_triage import at_path
from tests.test_work import write_index

OLD = "def one(x):\n    return x[0]\n\n\ndef two(x):\n    return x[1]\n"
SEEN = "2026-12-10T00:00:00+00:00"


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        self.git("init", "-q")

    def git(self, *args: str, at: str = "") -> None:
        env = {**os.environ, "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at} if at else None
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.root, env=env, check=True)

    def commit(self, text: str, day: int, name: str = "a.py") -> dict[str, pack_gc.Mirror]:
        (self.root / name).write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", f"day {day}", at=f"2026-12-{day:02}T00:00:00+00:00")
        return self.mirrors()

    def mirrors(self) -> dict[str, pack_gc.Mirror]:
        return {"r": pack_gc.Mirror(self.root)}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Repo:
    """Repo r with two packs in a.py, in function one (line 2) and function two (line 6)."""
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    out = tmp_path / "out"
    write_index(out, [at_path(pid, "a.py", severity="HIGH", seen=SEEN) for pid in ("p1", "p2")])
    for pid, line in (("p1", 2), ("p2", 6)):
        (out / "agent_packs" / f"{pid}.yaml").write_text(yaml.safe_dump({
            "work_item_id": pid, "kind": "nightly", "status": "open", "repo": {"name": "r"},
            "location": {"file_path": "a.py", "line": line}, "provenance": {"detected_at": SEEN}}))
    made = Repo(tmp_path / "r")
    made.commit(OLD, 1)
    return made


def changed(repo: Repo) -> dict[str, str]:
    looks = triage_prescan.scan(repo.root.parent / "out", mirrors=repo.mirrors())
    assert {x.pack_id for x in looks} == {"p1", "p2"}
    return {x.pack_id: x.change for x in looks if x.change != triage_prescan.SAME}


def test_only_a_pack_whose_own_function_changed_is_listed(repo: Repo) -> None:
    assert changed(repo) == {}
    repo.commit("import os\n\n\n" + OLD.replace("x[1]", "x[1] if x else None"), 20)  # two changed; one only moved
    assert changed(repo) == {"p2": "two changed"}


def test_a_pack_read_and_still_open_is_listed_again_only_when_its_code_changes(repo: Repo) -> None:
    out = repo.root.parent / "out"
    moved = "import os\n\n\n" + OLD.replace("x[1]", "x[1] if x else None")
    mirrors = repo.commit(moved, 20)
    assert triage_prescan.still_open(out, ["p2", "nope"], mirrors=mirrors) == ["p2"]
    assert changed(repo) == {}
    repo.commit(moved.replace("x[0]", "x[:1]"), 21)
    assert changed(repo) == {"p1": "one changed"}
    repo.commit(moved.replace("if x else None", "if len(x) > 1 else None"), 22)
    assert changed(repo) == {"p2": "two changed"}


def test_a_pack_that_cannot_be_compared_is_said_never_taken_for_unchanged(repo: Repo) -> None:
    looks = triage_prescan.scan(repo.root.parent / "out", mirrors={})
    assert {x.change for x in looks} == {triage_prescan.UNKNOWN}
    assert "2 couldn't be compared" in triage_prescan.render(looks)


def test_the_list_keeps_the_repos_words_in_one_untrusted_block(repo: Repo) -> None:
    repo.git("rm", "-q", "a.py")
    repo.git("commit", "-qm", "gone", at="2026-12-20T00:00:00+00:00")
    text = triage_prescan.render(triage_prescan.scan(repo.root.parent / "out", mirrors=repo.mirrors()))
    head, _, block = text.partition("```untrusted-repo-data")
    assert "the file is gone" in block and "a.py" in block and "a.py" not in head and "p1" in head


@pytest.mark.parametrize("old, new, said", [
    ("a\nb\nc\n", "x\na\n  b\nc\n", triage_prescan.SAME), ("a\nb\nc\n", "a\nB\nc\n", "the lines around L2 changed")])
def test_other_files_are_compared_by_the_lines_around_the_pack(old: str, new: str, said: str) -> None:
    assert triage_prescan.compare("a.md", 2, old.splitlines(), new.splitlines()) == said


def test_a_statement_moved_out_of_a_loop_is_a_change_and_a_function_moved_whole_is_not() -> None:
    old = ["def f(x):", "    for i in x:", "        pass", "        return i"]
    assert triage_prescan.compare("a.py", 4, old, [*old[:3], "    return i"]) == "f changed"
    assert triage_prescan.compare("a.py", 4, ["if 1:", *(f"    {x}" for x in old)], old) == triage_prescan.SAME


def test_the_json_keeps_the_repos_words_in_untrusted_blocks(repo: Repo) -> None:
    repo.commit(OLD.replace("x[1]", "x[1] if x else None"), 20)
    (row,) = triage_prescan.as_json(triage_prescan.scan(repo.root.parent / "out", mirrors=repo.mirrors()))["changed"]
    assert all(row[k].startswith("```untrusted-repo-data") for k in ("path", "change"))
