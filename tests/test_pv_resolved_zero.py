from tests.test_recurrence_labels import _pv

def test_pv_resolved_zero() -> None:
    p = _pv("zero1", title="Same day", resolved=0)
    assert p.status == "resolved"
    assert p.history == [{"status": "resolved", "at": "2026-12-01T00:00:00+00:00"}]
