"""Code search is off while the embedder is local-hash: hash bytes ranked as meaning were noise (#333)."""
from __future__ import annotations

from pathlib import Path

from auditor.config import EmbedderProviderConfig
from auditor.contracts import CodeUnit
from semantic.embedding_index import EmbeddingIndex
from semantic.semantic_search import SemanticSearch


def _unit(i: int) -> CodeUnit:
    return CodeUnit(id=f"u{i}", repo="r", file_path=f"f{i}.py", symbol=f"s{i}", kind="function", language="python",
                    start_line=1, end_line=2, raw_text=f"def s{i}(): pass", raw_text_hash=f"h{i}")


def test_a_local_hash_index_answers_nothing_and_says_so(tmp_path: Path) -> None:
    local = EmbedderProviderConfig(provider="local-hash", model="local-hash", dim=64)
    index = EmbeddingIndex(path=str(tmp_path / "idx.faiss"), provider_config=local)
    index.rebuild([_unit(1), _unit(2)])
    assert index.search("q")  # the index itself still works: its mechanics stay testable
    search = SemanticSearch(index)
    assert search.enabled is False and search.query("anything") == []


def test_an_openai_compatible_provider_without_an_endpoint_is_local_hash_too(tmp_path: Path) -> None:
    cfg = EmbedderProviderConfig(provider="openai-compatible", model="m", dim=64, endpoint="")
    assert SemanticSearch(EmbeddingIndex(path=str(tmp_path / "i.faiss"), provider_config=cfg)).enabled is False


def test_a_real_embedder_searches(tmp_path: Path) -> None:
    cfg = EmbedderProviderConfig(provider="openai-compatible", model="m", dim=64, endpoint="http://embed.invalid")
    index = EmbeddingIndex(path=str(tmp_path / "i.faiss"), provider_config=cfg)
    calls = []
    index.search = lambda query, top_k=5: calls.append(query) or [{"repo": "r"}]
    assert SemanticSearch(index).enabled and SemanticSearch(index).query("q") == [{"repo": "r"}] and calls == ["q"]


def test_an_index_without_meaningful_fails_closed() -> None:
    from typing import Any

    class _BareIndex:
        def search(self, query: str, top_k: int = 5) -> list[dict]:
            raise AssertionError("searched an index without meaningful")

    bare: Any = _BareIndex()
    search = SemanticSearch(bare)
    assert search.enabled is False and search.query("anything") == []

