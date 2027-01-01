"""``.env.example``: every key is set once, and the audit API is published on loopback by default.

dotenv and docker compose's ``env_file`` keep the last of two assignments, so a second line silently wins over the
documented one: a copied file must not publish audit-api on every interface.
"""
from __future__ import annotations

import re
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


def test_the_suite_files_shared_keys_are_not_assigned() -> None:
    # pack-ai-code-auditor-208c2d1345: these live in the Argus suite file. A blank `NAME=` copied into .env wins
    # over the suite file in docker compose (its later env_file wins), so the example must leave them commented.
    shared = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY", "GEMINI_API_KEY", "AI_AUDIT_API_TOKEN",
              "AI_AUDIT_PUBLIC_BASE_URL"}
    assert sorted(k for k, _ in _assignments() if k in shared or k.startswith("AUDIT_WORK_")) == []


def test_a_copied_file_sets_no_placeholder_over_the_suite_files_value(tmp_path: Path, monkeypatch) -> None:
    """The host's load order: ``.env`` beats the suite file, so a ``<PLACEHOLDER>`` copied as it is would clobber it."""
    import os

    from auditor.env_loader import load_env_file

    assert [k for k, v in _assignments() if re.search(r"<[^<>]+>", v)] == []
    names = ("DATABASE_URL", "S3_SECRET_ACCESS_KEY", "S3_BUCKET", "S3_REGION", "LORA_API_BASE_URL")
    (tmp_path / ".env").write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    suite = tmp_path / "suite.env"
    suite.write_text("".join(f"{n}=from-suite\n" for n in names), encoding="utf-8")
    monkeypatch.setattr(os, "environ", {"ARGUS_ENV_FILE": str(suite), "HOME": str(tmp_path)})
    monkeypatch.chdir(tmp_path)
    load_env_file()
    assert {n: os.environ[n] for n in names} == dict.fromkeys(names, "from-suite")


def test_a_commented_placeholder_line_works_once_uncommented_and_filled_in() -> None:
    """A note after the value would become part of it: the loader keeps the rest of the line."""
    lines = re.findall(r"^# ?([A-Z][A-Z0-9_]*)=(.*<[^<>]+>.*)$", EXAMPLE.read_text(encoding="utf-8"), re.MULTILINE)
    assert "DATABASE_URL" in dict(lines)
    filled = {k: re.sub(r"<[^<>]+>", "x", v).strip() for k, v in lines}
    assert [k for k, v in filled.items() if re.search(r"\s", v) and not re.fullmatch(r"'[^']*'|\"[^\"]*\"", v)] == []
