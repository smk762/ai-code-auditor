"""docs/repair-quickstart.md: a request copied from it carries the credential its route asks for."""
from __future__ import annotations

import re
from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "docs" / "repair-quickstart.md"


def test_every_post_in_the_quickstart_sends_its_token() -> None:
    # pack-ai-code-auditor-8538aa08eb, -50731eba3e: every POST here is a write route, refused without one
    # A command runs to the next blank line, fence or curl, so its last line and a one-line POST are checked too.
    commands = re.findall(r"^curl .*?(?=^curl |^```|^[ \t]*$|\Z)", DOC.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    posts = [(*re.search(r"http://127\.0\.0\.1:(\d+)(\S+)", cmd).groups(), cmd) for cmd in commands if "-X POST" in cmd]
    assert len(posts) == 6, [path for _port, path, _cmd in posts]
    want = {"8765": '-H "X-API-Token: $AI_AUDIT_API_TOKEN"', "9150": '-H "Authorization: Bearer $RAG_CHAT_API_KEY"'}
    assert [path for port, path, cmd in posts if want[port] not in cmd] == []
