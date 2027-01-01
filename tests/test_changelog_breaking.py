"""A breaking rename is filed as breaking, with the old name and the migration path (#1456).

`awaiting-evidence` became `needs-evidence`: dashboards, MCP clients, the merge bot's checks and external automation
filter on the label, so the rename is a contract change and one reading CHANGELOG.md to plan an upgrade must not have
to find it under Added.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests import test_secret_exposure_guard as secret_exposure

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
OLD, NEW = "awaiting-evidence", "needs-evidence"


def _unreleased() -> dict[str, str]:
    """The [Unreleased] section's subsections by name ("Added", "Changed", ...), a repeated name's joined."""
    body = CHANGELOG.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    parts = re.split(r"^### (\w+)\s*$", body, flags=re.MULTILINE)
    sections: dict[str, str] = {}
    for name, text in zip(parts[1::2], parts[2::2], strict=True):
        sections[name] = sections.get(name, "") + text
    return sections


def test_the_rename_is_not_filed_under_added() -> None:
    added = _unreleased()["Added"]
    assert not re.search(rf"`?{OLD}`?\s+is now\s+`?{NEW}`?", added), (
        "the label rename reads as a feature addition: file it as breaking (Removed/Changed)")


def test_the_rename_is_a_breaking_entry_with_the_old_name_and_the_migration_path() -> None:
    sections = _unreleased()
    entries = [e for name in ("Removed", "Changed") for e in sections.get(name, "").split("\n- ")[1:]]
    renaming = [e for e in entries if OLD in e and NEW in e]
    assert renaming, f"no Removed/Changed entry names both `{OLD}` and `{NEW}`"
    assert any("BREAKING" in e for e in renaming), f"the `{OLD}` rename is not marked as breaking"
    assert any("migrat" in e.lower() or "swap" in e.lower() for e in renaming), (
        "the breaking entry says neither what migrates the old label nor how")


def test_the_plain_http_rule_is_a_breaking_entry_with_what_it_stops_and_both_ways_out() -> None:
    """v0.3.0's `.env.example` set the API's address to plain http, so an upgraded install stops sending to it."""
    sections = _unreleased()
    entries = [e for name in ("Removed", "Changed") for e in sections.get(name, "").split("\n- ")[1:]]
    entry = next((e for e in entries if "BREAKING" in e and "ARGUS_PLAIN_HTTP_KEY_HOSTS" in e), "")
    assert entry, "no breaking Removed/Changed entry names ARGUS_PLAIN_HTTP_KEY_HOSTS"
    for named in ("https", "AI_AUDIT_PUBLIC_BASE_URL", "merge-poll", "webhook", "RAG_CHAT_API_KEY", "LLM",
                  "revalidate"):
        assert named in entry, f"the plain-http entry doesn't name {named}"


def test_the_plain_http_rule_is_not_promised_for_the_senders_that_lack_it() -> None:
    """While call sites wait for the shared check (#1148), every text that states the rule says it doesn't cover all."""
    if not any(why == secret_exposure._NOT_MOVED for _hits, why in secret_exposure.ALLOWED.values()):
        return
    entry = next(e for e in _unreleased()["Changed"].split("\n- ") if "BREAKING" in e and "PLAIN_HTTP_KEY_HOSTS" in e)
    assert "no credential is sent" not in entry
    env = (ROOT / ".env.example").read_text(encoding="utf-8").split("AI_AUDIT_PUBLIC_BASE_URL=https", 1)[1]
    deployment = (ROOT / "docs/deployment.md").read_text(encoding="utf-8").split("holds for `AI_AUDIT_PUBLIC_BASE_URL`", 1)[1]
    for name, text in (("CHANGELOG.md", entry), (".env.example", env[:900]), ("deployment.md", deployment[:900])):
        assert "#1148" in text, f"{name} doesn't say that some commands don't check the address yet"


def test_an_added_entry_names_no_config_file_the_same_release_removes() -> None:
    # pack-ai-code-auditor-46e4ad25ea: the cleanup crew's entry still sent operators to config/cleanup_crew.yaml
    named = {kind: set(re.findall(r"`(config/[\w.-]+)`", text)) for kind, text in _unreleased().items()}
    assert not {f for f in named.get("Added", set()) & named.get("Removed", set()) if not (ROOT / f).exists()}
