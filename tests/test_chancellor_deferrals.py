"""Unit tests for auditor.chancellor_deferrals ("Decide later" & smart auto-wake)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import chancellor_deferrals
from auditor.chancellor_deferrals import (
    STORE_NAME,
    DeferralError,
    DeferralRecord,
    clear_deferral,
    defer_item,
    evaluate_deferral,
    fingerprint_digest,
    list_deferrals,
    validate_item_id,
)


def test_validate_item_id_accepts_canonical_prefixes_and_rejects_bad() -> None:
    assert validate_item_id("pr:ai-code-auditor#42") == "pr:ai-code-auditor#42"
    assert validate_item_id("adr:ai-code-auditor:0012-chancellor") == "adr:ai-code-auditor:0012-chancellor"
    assert validate_item_id("harness:ai-code-auditor#99") == "harness:ai-code-auditor#99"
    assert validate_item_id("approval:module_cycle:cyc-1234") == "approval:module_cycle:cyc-1234"
    assert validate_item_id("eval:prop-7") == "eval:prop-7"

    for bad in ("", "   ", "unknown:123", "pr:", "adr:"):
        with pytest.raises(DeferralError):
            validate_item_id(bad)


@pytest.mark.parametrize(("preset", "days"), [("3d", 3), ("7d", 7), ("14d", 14), ("until-change", None)])
def test_defer_item_presets_and_persistence(tmp_path: Path, preset: str, days: int | None) -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    fp = {"blocks_count": 1, "head_sha": "abc123", "labels": ["needs-human"]}
    rec = defer_item(
        tmp_path,
        item_id="pr:ai-code-auditor#101",
        duration=preset,
        note="Waiting for weekly sync",
        fingerprint=fp,
        now=now,
    )

    assert rec.duration == preset
    assert rec.deferred_at == now.isoformat()
    if days is None:
        assert rec.until is None
    else:
        assert rec.until == (now + timedelta(days=days)).isoformat()
    assert rec.fingerprint_hash == fingerprint_digest(fp)

    store_file = tmp_path / STORE_NAME
    assert store_file.is_file()
    raw = json.loads(store_file.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert "pr:ai-code-auditor#101" in raw["deferrals"]

    loaded = list_deferrals(tmp_path)
    assert loaded["pr:ai-code-auditor#101"] == rec
    assert DeferralRecord.from_dict(rec.to_dict()) == rec


def test_defer_item_rejects_unknown_duration(tmp_path: Path) -> None:
    with pytest.raises(DeferralError, match="duration"):
        defer_item(tmp_path, item_id="pr:repo#1", duration="99d")


def test_clear_deferral_removes_record_and_handles_missing(tmp_path: Path) -> None:
    assert clear_deferral(tmp_path, item_id="pr:repo#1") is False
    assert clear_deferral(tmp_path, item_id="") is False

    defer_item(tmp_path, item_id="pr:repo#1", duration="7d")
    assert "pr:repo#1" in list_deferrals(tmp_path)
    assert clear_deferral(tmp_path, item_id="pr:repo#1") is True
    assert "pr:repo#1" not in list_deferrals(tmp_path)
    assert clear_deferral(tmp_path, item_id="pr:repo#1") is False


def test_corrupt_store_is_handled_without_crashing(tmp_path: Path) -> None:
    (tmp_path / STORE_NAME).write_text("{not valid json", encoding="utf-8")
    assert list_deferrals(tmp_path) == {}


def test_evaluate_deferral_timed_stays_deferred_then_expires(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    fp = {"blocks_count": 0, "head_sha": "sha1", "labels": ["needs-human", "touches-auth"]}
    rec = defer_item(tmp_path, item_id="pr:repo#5", duration="3d", fingerprint=fp, now=now)

    still, reason = evaluate_deferral(rec, current_fingerprint=fp, now=now + timedelta(days=2, hours=23))
    assert (still, reason) == (True, "")

    still, reason = evaluate_deferral(rec, current_fingerprint=fp, now=now + timedelta(days=3))
    assert (still, reason) == (False, "expired")


def test_evaluate_deferral_until_change_never_expires_by_time(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    fp = {"status": "pending", "count": 1}
    rec = defer_item(tmp_path, item_id="eval:prop-1", duration="until-change", fingerprint=fp, now=now)

    still, reason = evaluate_deferral(rec, current_fingerprint=fp, now=now + timedelta(days=365))
    assert (still, reason) == (True, "")

    still, reason = evaluate_deferral(
        rec,
        current_fingerprint={"status": "pending", "count": 2},
        now=now + timedelta(hours=1),
    )
    assert (still, reason) == (False, "material_change")


@pytest.mark.parametrize(
    ("prev_fp", "curr_fp", "expected_reason"),
    [
        (
            {"blocks_count": 0, "head_sha": "aaa", "labels": ["needs-human"]},
            {"blocks_count": 2, "head_sha": "aaa", "labels": ["needs-human"]},
            "unblock_leverage_increased",
        ),
        (
            {"drift_commits": 0, "reverts": 0},
            {"drift_commits": 0, "reverts": 1},
            "new_revert",
        ),
        (
            {"drift_commits": 1, "reverts": 0},
            {"drift_commits": 2, "reverts": 0},
            "new_post_merge_drift",
        ),
        (
            {"open_packs": 0, "rethink_suggested": False},
            {"open_packs": 1, "rethink_suggested": True},
            "new_post_merge_drift",
        ),
        (
            {"blocks_count": 0, "head_sha": "aaa", "labels": ["needs-human"]},
            {"blocks_count": 0, "head_sha": "bbb", "labels": ["needs-human"]},
            "new_commit",
        ),
        (
            {"blocks_count": 0, "head_sha": "aaa", "labels": ["needs-human", "touches-auth"]},
            {"blocks_count": 0, "head_sha": "aaa", "labels": ["needs-human", "touches-auth", "fix-attempts-exhausted"]},
            "labels_changed",
        ),
    ],
)
def test_evaluate_deferral_smart_auto_wake_before_expiry(
    tmp_path: Path,
    prev_fp: dict,
    curr_fp: dict,
    expected_reason: str,
) -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    rec = defer_item(tmp_path, item_id="pr:repo#77", duration="14d", fingerprint=prev_fp, now=now)

    still, reason = evaluate_deferral(rec, current_fingerprint=curr_fp, now=now + timedelta(hours=2))
    assert still is False
    assert reason == expected_reason


def test_evaluate_deferral_without_baseline_fingerprint_waits_for_timer(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    rec = defer_item(tmp_path, item_id="pr:repo#88", duration="7d", fingerprint=None, now=now)
    live_fp = {"blocks_count": 2, "head_sha": "abc123", "labels": ["needs-human", "touches-auth"]}

    # Must not immediately wake at t=0s or t+2d just because no baseline fingerprint was stored
    assert evaluate_deferral(rec, current_fingerprint=live_fp, now=now) == (True, "")
    assert evaluate_deferral(rec, current_fingerprint=live_fp, now=now + timedelta(days=2)) == (True, "")
    # Still expires cleanly on schedule
    assert evaluate_deferral(rec, current_fingerprint=live_fp, now=now + timedelta(days=7)) == (False, "expired")


def _store_error() -> type[Exception]:
    # Looked up at runtime so tests collect and fail cleanly on trees without DeferralStoreError.
    return chancellor_deferrals.DeferralStoreError


@pytest.mark.parametrize(
    "payload",
    [
        b"{not valid json",
        b'{"deferrals": {"pr:repo#1": ',
        b"\xff\xfe\x00invalid-utf8",
        b"[]",
        b"{}",
        b'{"deferrals": []}',
        b'{"deferrals": {"pr:repo#1": "not-an-object"}}',
    ],
    ids=[
        "invalid_json",
        "truncated_json",
        "invalid_utf8",
        "non_object_root",
        "missing_deferrals_key",
        "deferrals_not_object",
        "entry_not_object",
    ],
)
def test_corrupt_store_refuses_writes_and_preserves_file(tmp_path: Path, payload: bytes) -> None:
    store = tmp_path / STORE_NAME
    store.write_bytes(payload)

    with pytest.raises(_store_error()):
        defer_item(tmp_path, item_id="pr:repo#2", duration="7d")
    assert store.read_bytes() == payload

    with pytest.raises(_store_error()):
        clear_deferral(tmp_path, item_id="pr:repo#1")
    assert store.read_bytes() == payload

    with pytest.raises(_store_error()):
        list_deferrals(tmp_path, strict=True)
    assert list_deferrals(tmp_path) == {}


def test_transient_read_error_refuses_writes_and_preserves_existing_deferrals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    defer_item(tmp_path, item_id="pr:repo#1", duration="7d", note="keep me")
    store = tmp_path / STORE_NAME
    original = store.read_bytes()
    real_read_text = Path.read_text

    def deny_store(self: Path, *args, **kwargs):
        if self == store:
            raise PermissionError("transient EACCES")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_store)
    with pytest.raises(_store_error()):
        defer_item(tmp_path, item_id="pr:repo#2", duration="7d")
    with pytest.raises(_store_error()):
        clear_deferral(tmp_path, item_id="pr:repo#1")
    monkeypatch.undo()

    assert store.read_bytes() == original
    loaded = list_deferrals(tmp_path)
    assert set(loaded) == {"pr:repo#1"}
    assert loaded["pr:repo#1"].note == "keep me"


def test_http_chancellor_defer_refuses_to_overwrite_corrupt_or_unreadable_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "1")
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)

    store = tmp_path / STORE_NAME
    with TestClient(audit_api.app, raise_server_exceptions=False) as client:
        seed = client.post(
            "/audit/chancellor/defer",
            json={"item_id": "pr:repo#1", "duration": "7d", "note": "existing", "fingerprint": {}},
        )
        assert seed.status_code == 200, seed.text
        original = store.read_bytes()

        # Simulate a transient permission error on the deferrals file during a write request.
        real_read_text = Path.read_text

        def deny_store(self: Path, *args, **kwargs):
            if self == store:
                raise PermissionError("transient EACCES")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", deny_store)
        r_perm = client.post(
            "/audit/chancellor/defer",
            json={"item_id": "pr:repo#2", "duration": "7d", "fingerprint": {}},
        )
        monkeypatch.setattr(Path, "read_text", real_read_text)
        assert r_perm.status_code == 500
        assert store.read_bytes() == original

        # Simulate a truncated/corrupt deferrals file on disk before defer and clear requests.
        corrupt = b'{"schema_version": 1, "deferrals": {"pr:repo#1": '
        store.write_bytes(corrupt)
        r_corrupt_defer = client.post(
            "/audit/chancellor/defer",
            json={"item_id": "pr:repo#2", "duration": "7d", "fingerprint": {}},
        )
        assert r_corrupt_defer.status_code == 500
        assert store.read_bytes() == corrupt

        r_corrupt_clear = client.post(
            "/audit/chancellor/defer",
            json={"item_id": "pr:repo#1", "clear": True},
        )
        assert r_corrupt_clear.status_code == 500
        assert store.read_bytes() == corrupt


def test_until_change_without_a_fingerprint_is_refused_and_a_stored_one_wakes(tmp_path: Path) -> None:
    with pytest.raises(DeferralError, match="no change could ever wake it"):
        defer_item(tmp_path, item_id="pr:repo#9", duration="until-change")
    old = DeferralRecord(item_id="pr:repo#9", duration="until-change", deferred_at="2026-12-01T00:00:00+00:00")
    assert evaluate_deferral(old, current_fingerprint={"head_sha": "a"}) == (False, "no_fingerprint")


def test_int_val_handles_infinite_float_without_overflow() -> None:
    rec = DeferralRecord(
        item_id="pr:repo#9",
        duration="until-change",
        deferred_at="2026-12-01T00:00:00+00:00",
        fingerprint={"blocks_count": 1},
    )
    assert evaluate_deferral(rec, current_fingerprint={"blocks_count": float("inf")})[0] is False
    assert evaluate_deferral(rec, current_fingerprint={"blocks_count": float("-inf")})[0] is False
