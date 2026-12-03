"""ui_wiki: a repo name from the URL never leads out of the wiki dir, and one bad index entry is skipped."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from auditor import ui_wiki


@pytest.fixture()
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(ui_wiki, "_repo_configs", lambda: {})
    monkeypatch.setattr(ui_wiki, "_poll", lambda _o: {})
    (tmp_path / "wiki").mkdir()
    return tmp_path


def _index(d: Path, pages: list[dict]) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / "INDEX.json").write_text(json.dumps({"pages": pages}), encoding="utf-8")


@pytest.mark.parametrize("repo", ["..", ".", "../wiki", "a/b", "/etc", ""])
def test_a_repo_that_is_not_one_plain_segment_reads_nothing(out: Path, repo: str) -> None:
    # an INDEX.json and a page one level above the wiki root: "..", taken as a repo, would reach them
    _index(out, [{"slug": "s", "title": "Secret", "file": "secret.md"}])
    (out / "secret.md").write_text("not a wiki page", encoding="utf-8")
    assert ui_wiki.repo_index(out, repo) is None
    assert ui_wiki.page_data(out, repo, "s") is None


def test_a_page_file_linked_out_of_the_repo_dir_is_not_read(out: Path) -> None:
    (out / "secret.md").write_text("host file", encoding="utf-8")
    d = out / "wiki" / "r"
    _index(d, [{"slug": "s", "title": "S", "file": "s.md"}, {"slug": "up", "title": "U", "file": "../x.md"}])
    (d / "s.md").symlink_to(out / "secret.md")
    (out / "wiki" / "x.md").write_text("sibling", encoding="utf-8")
    assert ui_wiki.page_data(out, "r", "s") is None
    assert ui_wiki.page_data(out, "r", "up") is None


def test_a_plain_page_still_reads(out: Path) -> None:
    d = out / "wiki" / "argus-x.y_z"
    _index(d, [{"slug": "s", "title": "S", "file": "s.md"}])
    (d / "s.md").write_text("# hi", encoding="utf-8")
    assert ui_wiki.page_data(out, "argus-x.y_z", "s")["markdown"] == "# hi"


def test_one_malformed_page_entry_does_not_sink_the_listing(out: Path) -> None:
    (out / "wiki" / "INDEX.json").write_text(json.dumps({"repos": {"a": {}, "b": {}}}), encoding="utf-8")
    _index(out / "wiki" / "a", [{"slug": "ok", "title": "OK", "file": "ok.md"}, {"slug": "no-title"}, "junk"])
    _index(out / "wiki" / "b", [{"slug": "fine", "title": "Fine", "file": "f.md"}])
    repos = {r["repo"]: r for r in ui_wiki.wiki_repos(out)["repos"]}
    assert [p["slug"] for p in repos["a"]["pages"]] == ["ok"]
    assert [p["slug"] for p in repos["b"]["pages"]] == ["fine"]
    assert ui_wiki.page_data(out, "a", "no-title") is None
