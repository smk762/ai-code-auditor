"""Wiki ask stays inside the repo's wiki directory."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from wiki import ask


def test_a_wiki_slug_cannot_read_a_page_outside_the_repo_dir(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-0237fa9d2c: a slug joined under the wiki dir stays there."""
    leaked = tmp_path / "out" / "wiki" / "outside.md"  # what `<wiki dir>/../outside.md` names
    leaked.parent.mkdir(parents=True)
    leaked.write_text("LEAKED", encoding="utf-8")
    monkeypatch.setattr(ask.notes_mod, "load_notes", lambda *_a, **_k: {})
    monkeypatch.setattr(ask.pages_mod, "repo_context", lambda *_a, **_k: "ctx")
    monkeypatch.setattr(ask.pages_mod, "PAGES", {"../outside": ("T", "b"), "overview": ("O", "b")})
    monkeypatch.setattr(ask, "structure_block", lambda _repo: "")
    monkeypatch.setattr("auditor.config.load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="r", enabled=True)]))
    monkeypatch.setattr("auditor.config.load_model_provider_config",
                        lambda: SimpleNamespace(provider="other", model="m"))
    monkeypatch.setattr("auditor.repo_resolver.resolve_scan_root", lambda _repo: tmp_path)
    seen: list[str] = []

    class _Client:
        def __init__(self, lane: str) -> None:
            self.lane = lane

        def generate(self, prompt: str) -> str:
            seen.append(prompt)
            return "answered from the wiki"

    monkeypatch.setattr("auditor.llm_client.LLMClient", _Client)
    wiki = tmp_path / "out" / "wiki" / "r"
    wiki.mkdir()
    (wiki / "overview.md").write_text("the overview", encoding="utf-8")

    ask.ask(tmp_path / "out", "r", "what is the overview")

    assert seen and "LEAKED" not in seen[0]
    assert "the overview" in seen[0]
