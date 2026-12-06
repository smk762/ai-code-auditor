"""``.env.example``: every key is set once, and the audit API is published on loopback by default.

dotenv and docker compose's ``env_file`` keep the last of two assignments, so a second line silently wins over the
documented one: a copied file must not publish audit-api on every interface.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def _assignments() -> list[tuple[str, str]]:
    out = []
    for line in EXAMPLE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out.append((key.removeprefix("export ").strip(), value.strip()))
    return out


def test_every_key_is_set_once() -> None:
    dupes = sorted(k for k, n in Counter(k for k, _ in _assignments()).items() if n > 1)
    assert dupes == []


def test_the_audit_api_binds_loopback_by_default() -> None:
    values = [v for k, v in _assignments() if k == "AUDIT_API_BIND_IP"]
    assert values and values[-1] == "127.0.0.1"
