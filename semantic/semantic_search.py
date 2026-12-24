from __future__ import annotations

from semantic.embedding_index import EmbeddingIndex


class SemanticSearch:
    """Code-unit search for the copilot.

    Off (no hits) while the index's embedder is ``local-hash``, the configured default: its vectors are hash
    bytes, so it returned arbitrary units, which the copilot cited and answered from at the confidence of real
    matches (#333). Configure a real embedder (``config/embedder.yaml``) and rebuild the index to turn it on."""

    def __init__(self, index: EmbeddingIndex):
        self.index = index

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.index, "meaningful", False))

    def query(self, text: str, top_k: int = 5) -> list[dict]:
        if not self.enabled:
            return []
        return self.index.search(query=text, top_k=top_k)
