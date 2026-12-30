from __future__ import annotations

from auditor.chancellor import build_digest
from tests.test_chancellor import FakeSources


def test_pending_approval_counts_preserve_zero_and_skip_malformed_rows(caplog) -> None:
    sources = FakeSources(
        pending_approvals=[
            {"id": "zero", "kind": "module_cycle", "count": 0},
            {"id": "bad", "kind": "module_cycle", "count": "2.5"},
            {"id": "missing", "kind": "module_cycle"},
        ]
    )

    digest = build_digest(".", sources=sources, feed="pending_approvals")

    counts = {card.item_id.rsplit(":", 1)[-1]: card.fingerprint["count"] for card in digest.cards}
    assert counts == {"zero": 0, "bad": 1, "missing": 1}
    assert "invalid pending approval count" in caplog.text
