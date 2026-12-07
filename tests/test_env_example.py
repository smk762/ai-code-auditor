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


def test_no_well_known_default_credential_is_shipped_as_a_value() -> None:
    # pack-ai-code-auditor-c532072143, pack-ai-code-auditor-e5fa86761b: testpass, minioadmin and change-me
    # worked as copied, so an unedited .env pointed every service at a guessable password.
    known = ("testpass", "testuser", "minioadmin", "change-me", "changeme")
    hits = [(k, v) for k, v in _assignments() if any(s in v.lower() for s in known)]
    assert hits == []
