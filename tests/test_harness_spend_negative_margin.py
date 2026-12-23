from auditor import harness_changes as hc

def test_negative_margin_and_zero_or_negative_gain_does_not_divide_by_zero() -> None:
    change = {"better": "up", "before": {"value": 0.50}}
    last = {"verdict": "as_expected", "after": {"value": 0.50}, "margin": -0.1}
    assert hc.gain_of(change, last, {"usd": 5.0})["usd_per_unit"] is None
    last_neg = {"verdict": "as_expected", "after": {"value": 0.40}, "margin": -0.1}
    assert hc.gain_of(change, last_neg, {"usd": 5.0})["usd_per_unit"] is None
