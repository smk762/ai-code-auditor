"""The argus-lightbox Cursor pack rule names one source for the base URL and one for the token.

The rule is alwaysApply, so an agent follows it as written. Reading the host from `.env` and also
being told not to search env files cannot both be followed: the agent may skip `.env` and guess the
host, or open env files for the token. Each value has one source and a failure path when it is missing.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULE = (
    ROOT / "tests" / "fixtures" / "pack_awareness_drift" / "argus-lightbox"
    / ".cursor" / "rules" / "agent-coding-packs.mdc"
)


def _sections(text: str) -> tuple[str, str]:
    intro, rest = text.split("1. **Bundle", 1)
    claim = rest.split("2. **Claim**", 1)[1].split("3. **Fix:**", 1)[0]
    return intro, claim


def test_lightbox_rule_names_one_source_for_base_url_and_token() -> None:
    intro, claim = _sections(RULE.read_text(encoding="utf-8"))

    assert "AI_AUDIT_PUBLIC_BASE_URL" in intro
    assert "only source is the local `.env`" in intro
    assert "missing or empty" in intro
    assert "ask the user" in intro
    assert "don't guess" in intro
    assert "don't search env files" not in intro
    assert "Do not read the token from `.env`" in intro

    assert "$AI_AUDIT_API_TOKEN" in claim
    assert "only sources are your environment" in claim
    assert "~/.claude/settings.json" in claim
    assert "not `.env` or any other env file" in claim
    assert "missing, empty, or you get a 401" in claim
    assert "ask the user" in claim
    assert "don't search env files for the token" in claim
