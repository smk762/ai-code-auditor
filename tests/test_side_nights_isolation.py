from datetime import date
from collections import Counter
from auditor.finder_report import Side


def test_side_only_does_not_share_nights_counter() -> None:
    c = Counter({date(2027, 1, 1): 5})
    side = Side(row={}, units=[], packs=[], nights=c)
    child = side.only(lambda u: True, 0.0)
    child.nights[date(2027, 1, 1)] += 1
    assert side.nights[date(2027, 1, 1)] == 5
    assert child.nights[date(2027, 1, 1)] == 6
