"""Regression: a naive ``now`` must not raise out of the revalidate reservation check."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from auditor import revalidate


def test_naive_now_is_utc_and_does_not_raise(tmp_path: Path) -> None:
    at = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
    (tmp_path / revalidate.PENDING_NAME).write_text(
        json.dumps({"at": at.isoformat(), "ids": ["pack-a"]}), encoding="utf-8")
    # same clock, no tzinfo: aware-minus-naive used to raise TypeError outside the parse try
    naive = datetime(2026, 12, 5, 4, 0)
    assert revalidate.reserved(tmp_path, now=naive) == {"pack-a"}
    stale = naive + timedelta(hours=revalidate.PENDING_HOURS, seconds=1)
    assert revalidate.reserved(tmp_path, now=stale) == set()
