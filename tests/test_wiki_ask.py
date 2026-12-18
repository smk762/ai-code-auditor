"""Wiki ask context stays inside the repo's wiki directory."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from wiki import ask


def test_a_wiki_slug_cannot_read_a_page_outside_the_repo_dir(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-0237fa9d2c: a slug joined under the wiki dir stays there."""
    leaked = tmp_path / "outside.md"
    leaked.write_text("LEAKED", encoding="utf-8")
    monkeypatch.setattr(ask.notes_mod, "load_notes", lambda *_a, **_k: {})
    monkeypatch.setattr(ask.pages_mod, "repo_context", lambda *_a, **_k: "ctx")
    monkeypatch.setattr(ask.pages_mod, "PAGES", {"../outside": ("T", "b"), "overview": ("O", "b")})
    monkeypatch.setattr(ask, "structure_block", lambda _repo: "")
    wiki = tmp_path / "out" / "wiki" / "r"
    wiki.mkdir(parents=True)
    (wiki / "overview.md").write_text("the overview", encoding="utf-8")

    text = ask._context(SimpleNamespace(name="r"), tmp_path / "out")

    assert "LEAKED" not in text
    assert "the overview" in text
