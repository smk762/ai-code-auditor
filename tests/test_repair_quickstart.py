"""docs/repair-quickstart.md: a request copied from it carries the credential its route asks for."""
from __future__ import annotations

import re
from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "docs" / "repair-quickstart.md"


def test_every_post_in_the_quickstart_sends_its_token() -> None:
    # pack-ai-code-auditor-8538aa08eb, -50731eba3e: every POST here is a write route, refused without one
    posts = re.findall(r"^curl [^\n]*-X POST http://127\.0\.0\.1:(\d+)(\S+)((?:[^\n]*\\\n)+)", DOC.read_text(encoding="utf-8"),
                       re.MULTILINE)
    assert len(posts) == 6, [path for _port, path, _rest in posts]
    want = {"8765": '-H "X-API-Token: $AI_AUDIT_API_TOKEN"', "9150": '-H "Authorization: Bearer $RAG_CHAT_API_KEY"'}
    assert [path for port, path, rest in posts if want[port] not in rest] == []
