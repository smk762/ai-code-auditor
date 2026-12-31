"""A lease file written without an offset must not crash the liveness check (auditor/pr_lease.py)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import pr_lease

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
URL = "https://github.com/acme/demo/pull/1"
HELD_BY = "claude-code:claude-haiku-5.5"
OTHER = "cursor:grok-4.7"


def _write(tmp_path: Path, until: str, url: str = URL) -> None:
    """A lease record as a legacy writer, a hand edit, or another process might leave it."""
    file = tmp_path / pr_lease.REPORT_DIR / pr_lease.LEASE_NAME
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({
        url: {"agent": HELD_BY, "at": "2026-12-17T10:00:00", "until": until, "token": "legacy-token"},
    }), encoding="utf-8")


def test_a_naive_until_is_held_as_utc_and_does_not_crash(tmp_path: Path) -> None:
    """``pack_loop/pr_leases.json`` read by leases() and claim(): an unoffset ``until`` used to raise TypeError."""
    future = (NOW + timedelta(hours=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    assert "+" not in future and not future.endswith("Z")
    _write(tmp_path, future)
    assert pr_lease.leases(tmp_path, now=NOW)[URL]["agent"] == HELD_BY
    with pytest.raises(pr_lease.Held):  # still held: a second session must not take it, or crash taking it
        pr_lease.claim(tmp_path, URL, OTHER, now=NOW)

    # the other direction: an aware until against a naive now
    aware = (NOW + timedelta(hours=1)).isoformat(timespec="seconds")
    _write(tmp_path, aware)
    assert URL in pr_lease.leases(tmp_path, now=NOW.replace(tzinfo=None))

    # a trailing Z is UTC, so a still-valid lease is not treated as expired
    _write(tmp_path, (NOW + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert URL in pr_lease.leases(tmp_path, now=NOW)
    with pytest.raises(pr_lease.Held):
        pr_lease.claim(tmp_path, URL, OTHER, now=NOW)

    # past, once both sides are UTC, is not live: the next claim may take it
    _write(tmp_path, (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat(timespec="seconds"))
    assert pr_lease.leases(tmp_path, now=NOW) == {}
    taken = pr_lease.claim(tmp_path, URL, OTHER, now=NOW)
    assert taken["agent"] == OTHER

    # a malformed until is not live (fail-open, not fail-closed): it does not raise, leases()
    # drops the entry, and claim() may take a PR whose expiry cannot be read
    _write(tmp_path, "not-a-timestamp")
    assert pr_lease.leases(tmp_path, now=NOW) == {}
    assert pr_lease.claim(tmp_path, URL, OTHER, now=NOW)["agent"] == OTHER


def test_release_with_a_non_ascii_token_answers_false_and_keeps_the_lease(tmp_path: Path) -> None:
    """A release can't match a token that isn't ASCII (tokens are ASCII), so it answers False, not a TypeError."""
    _write(tmp_path, "2026-12-17T13:00:00+00:00")
    assert pr_lease.release(tmp_path, URL, HELD_BY, "tökén-ü") is False
    assert URL in pr_lease.leases(tmp_path, now=NOW)
