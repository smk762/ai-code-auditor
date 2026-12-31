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
    # Missing counts intentionally use the documented default; fractional strings are malformed and skipped.
    assert counts == {"zero": 0, "missing": 1}
    assert "bad" not in counts
    assert "invalid pending approval count" in caplog.text


def test_an_infinite_pending_approval_count_falls_back_to_one_and_keeps_the_feed(caplog) -> None:
    sources = FakeSources(
        pending_approvals=[
            {"id": "inf", "kind": "module_cycle", "count": float("inf")},
            {"id": "ok", "kind": "module_cycle", "count": 3},
        ]
    )

    digest = build_digest(".", sources=sources, feed="pending_approvals")

    counts = {card.item_id.rsplit(":", 1)[-1]: card.fingerprint["count"] for card in digest.cards}
    assert counts == {"inf": 1, "ok": 3}
    assert "invalid pending approval count" in caplog.text
