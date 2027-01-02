"""Chancellor "Decide later" deferral store and smart auto-wake engine (#2267).

When a person chooses "Decide later" on a Chancellor decision card, the item is snoozed in
``<output_dir>/chancellor_deferrals.json`` (written atomically via :func:`auditor.fsutil.atomic_write_text`).
Timed presets (``3d``, ``7d``, ``14d``) hide the item until expiry; ``until-change`` hides it indefinitely
until its material state changes.

Smart auto-wake surfaces a snoozed item before its timer expires whenever its current fingerprint shows
material escalation: unblock leverage increased (``blocks_count`` grew), a new revert appeared, new
post-merge ADR drift landed, a PR gained a new commit (``head_sha`` changed), or new labels appeared.
``until-change`` needs a fingerprint to compare with: one without is refused, and a stored one wakes.
"""
from __future__ import annotations

import fcntl
import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from argus_cortex.hashing import sha256_hex
from argus_cortex.timestamps import utc_now_iso

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

STORE_NAME = "chancellor_deferrals.json"
DEFAULT_DURATION = "7d"
PRESET_DAYS: dict[str, int | None] = {
    "3d": 3,
    "7d": 7,
    "14d": 14,
    "until-change": None,
}
CANONICAL_PREFIXES = ("pr:", "adr:", "harness:", "approval:", "eval:", "pack:")


class DeferralError(ValueError):
    """Raised when a deferral request carries an invalid item ID or preset duration."""


class DeferralStoreError(RuntimeError):
    """Raised when an existing deferrals store cannot be read or parsed and must not be overwritten."""


@dataclass(frozen=True)
class DeferralRecord:
    """One persisted "Decide later" deferral record with its material state snapshot."""

    item_id: str
    duration: str
    deferred_at: str
    until: str | None = None
    note: str = ""
    fingerprint: dict[str, Any] = field(default_factory=dict)
    fingerprint_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "duration": self.duration,
            "deferred_at": self.deferred_at,
            "until": self.until,
            "note": self.note,
            "fingerprint": dict(self.fingerprint),
            "fingerprint_hash": self.fingerprint_hash or fingerprint_digest(self.fingerprint),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeferralRecord:
        fp = dict(data.get("fingerprint") or {}) if isinstance(data.get("fingerprint"), Mapping) else {}
        fp_hash = str(data.get("fingerprint_hash") or "") or fingerprint_digest(fp)
        until_raw = data.get("until")
        return cls(
            item_id=str(data.get("item_id") or ""),
            duration=str(data.get("duration") or DEFAULT_DURATION),
            deferred_at=str(data.get("deferred_at") or ""),
            until=str(until_raw) if until_raw else None,
            note=str(data.get("note") or ""),
            fingerprint=fp,
            fingerprint_hash=fp_hash,
        )


def validate_item_id(item_id: str) -> str:
    """Validate and normalize a canonical Chancellor item ID."""
    cleaned = str(item_id or "").strip()
    if not cleaned:
        raise DeferralError("item_id must not be empty")
    for prefix in CANONICAL_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            return cleaned
    raise DeferralError(
        f"item_id {cleaned!r} must start with one of {', '.join(CANONICAL_PREFIXES)}"
    )


def fingerprint_digest(fingerprint: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 hex digest of a material state fingerprint."""
    payload = json.dumps(dict(fingerprint), sort_keys=True, separators=(",", ":"), default=str)
    return sha256_hex(payload.encode("utf-8"))


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _now_utc(now: datetime | None) -> datetime:
    if now is None:
        parsed = _parse_iso(utc_now_iso())
        return parsed if parsed is not None else datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)


def _store_path(output_dir: str | Path) -> Path:
    return Path(output_dir) / STORE_NAME


@contextmanager
def _locked(output_dir: str | Path) -> Iterator[None]:
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    with open(root / f".{STORE_NAME}.lock", "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read_raw(path: Path, *, strict: bool = True) -> dict[str, DeferralRecord]:
    """Load deferral records from *path*.

    A missing file returns ``{}``. When *strict* is ``True`` (the default, used by write paths),
    an unreadable, corrupt, or malformed existing store raises :class:`DeferralStoreError` so a
    subsequent save can never overwrite existing deferrals with an empty mapping. Read-only
    callers pass ``strict=False`` to log a warning and fall back to ``{}``.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    # ValueError covers JSONDecodeError and UnicodeDecodeError; deep nesting raises RecursionError.
    except (OSError, ValueError, RecursionError) as exc:
        if strict:
            raise DeferralStoreError(f"chancellor deferrals unreadable at {path}: {exc}") from exc
        logger.warning("chancellor deferrals unreadable at %s: %s", path, exc)
        return {}

    if not isinstance(raw, dict):
        msg = f"chancellor deferrals malformed at {path}: expected JSON object, got {type(raw).__name__}"
        if strict:
            raise DeferralStoreError(msg)
        logger.warning("%s", msg)
        return {}

    items = raw.get("deferrals")
    if not isinstance(items, Mapping):
        msg = f"chancellor deferrals malformed at {path}: 'deferrals' is {type(items).__name__}, expected JSON object"
        if strict:
            raise DeferralStoreError(msg)
        logger.warning("%s", msg)
        return {}

    out: dict[str, DeferralRecord] = {}
    for key, val in items.items():
        if not isinstance(val, Mapping):
            msg = (
                f"chancellor deferrals malformed at {path}: "
                f"entry {key!r} is {type(val).__name__}, expected JSON object"
            )
            if strict:
                raise DeferralStoreError(msg)
            logger.warning("%s", msg)
            continue
        rec = DeferralRecord.from_dict({"item_id": key, **val})
        if rec.item_id:
            out[rec.item_id] = rec
    return out


def _write_raw(path: Path, records: Mapping[str, DeferralRecord], *, updated_at: str) -> None:
    payload = {
        "schema_version": 1,
        "updated_at": updated_at,
        "deferrals": {k: records[k].to_dict() for k in sorted(records)},
    }
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def list_deferrals(output_dir: str | Path, *, strict: bool = False) -> dict[str, DeferralRecord]:
    """Return all stored deferrals keyed by canonical ``item_id``.

    By default (``strict=False``), read-only callers log a warning and return ``{}`` when the
    store cannot be read; pass ``strict=True`` to raise :class:`DeferralStoreError` instead.
    """
    return _read_raw(_store_path(output_dir), strict=strict)


def defer_item(
    output_dir: str | Path,
    *,
    item_id: str,
    duration: str = DEFAULT_DURATION,
    note: str = "",
    fingerprint: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> DeferralRecord:
    """Persist a "Decide later" deferral for *item_id* and return the stored record."""
    cid = validate_item_id(item_id)
    dur = str(duration or DEFAULT_DURATION).strip().lower()
    if dur not in PRESET_DAYS:
        raise DeferralError(f"duration must be one of {', '.join(PRESET_DAYS)}, got {duration!r}")
    at = _now_utc(now)
    days = PRESET_DAYS[dur]
    until = (at + timedelta(days=days)).isoformat() if days is not None else None
    fp = dict(fingerprint or {})
    if days is None and not fp:
        raise DeferralError(f"{cid} can't be deferred until-change: its current state wasn't read, so no change "
                            "could ever wake it. Try again, or defer it for 3d, 7d or 14d")
    record = DeferralRecord(
        item_id=cid,
        duration=dur,
        deferred_at=at.isoformat(),
        until=until,
        note=str(note or "").strip()[:1000],
        fingerprint=fp,
        fingerprint_hash=fingerprint_digest(fp),
    )
    path = _store_path(output_dir)
    with _locked(output_dir):
        records = _read_raw(path)
        records[cid] = record
        _write_raw(path, records, updated_at=at.isoformat())
    return record


def clear_deferral(output_dir: str | Path, *, item_id: str) -> bool:
    """Remove an existing deferral for *item_id*. Returns ``True`` if one was removed."""
    cid = str(item_id or "").strip()
    if not cid:
        return False
    path = _store_path(output_dir)
    with _locked(output_dir):
        records = _read_raw(path)
        if cid not in records:
            return False
        del records[cid]
        _write_raw(path, records, updated_at=utc_now_iso())
    return True


def _int_val(mapping: Mapping[str, Any], key: str) -> int:
    raw = mapping.get(key)
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0


def _label_set(mapping: Mapping[str, Any]) -> set[str]:
    raw = mapping.get("labels")
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return set()
    return {str(lb).strip().lower() for lb in raw if str(lb).strip()}


def evaluate_deferral(
    record: DeferralRecord,
    *,
    current_fingerprint: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Evaluate whether *record* remains deferred or should wake up.

    Returns ``(is_still_deferred, wake_reason)``:
    - ``(False, "expired")`` when a timed preset's ``until`` timestamp has passed.
    - ``(False, <escalation_reason>)`` on smart auto-wake before expiry when *current_fingerprint*
      shows material escalation (``unblock_leverage_increased``, ``new_revert``,
      ``new_post_merge_drift``, ``new_commit``, ``labels_changed``, or ``material_change`` for
      ``until-change``).
    - ``(False, "no_fingerprint")`` for an ``until-change`` record stored without one: nothing could ever wake it.
    - ``(True, "")`` when the item should remain deferred.
    """
    at = _now_utc(now)
    until_dt = _parse_iso(record.until)
    if until_dt is not None and at >= until_dt:
        return False, "expired"
    if record.duration == "until-change" and not record.fingerprint:
        return False, "no_fingerprint"

    if current_fingerprint is not None and record.fingerprint:
        prev = record.fingerprint
        curr = dict(current_fingerprint)

        if "blocks_count" in prev and _int_val(curr, "blocks_count") > _int_val(prev, "blocks_count"):
            return False, "unblock_leverage_increased"

        if "reverts" in prev and _int_val(curr, "reverts") > _int_val(prev, "reverts"):
            return False, "new_revert"

        if (
            ("drift_commits" in prev and _int_val(curr, "drift_commits") > _int_val(prev, "drift_commits"))
            or ("open_packs" in prev and _int_val(curr, "open_packs") > _int_val(prev, "open_packs"))
            or (
                "rethink_suggested" in prev
                and bool(curr.get("rethink_suggested"))
                and not bool(prev.get("rethink_suggested"))
            )
        ):
            return False, "new_post_merge_drift"

        if "head_sha" in prev:
            prev_sha = str(prev.get("head_sha") or "").strip()
            curr_sha = str(curr.get("head_sha") or "").strip()
            if curr_sha and curr_sha != prev_sha:
                return False, "new_commit"

        if "labels" in prev and (_label_set(curr) - _label_set(prev)):
            return False, "labels_changed"

        if record.duration == "until-change":
            prev_hash = record.fingerprint_hash or fingerprint_digest(prev)
            if fingerprint_digest(curr) != prev_hash:
                return False, "material_change"

    return True, ""
