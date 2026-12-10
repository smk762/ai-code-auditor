#!/usr/bin/env python3
"""Regenerate the "Tools" and "Prompts" sections of docs/mcp.md from the MCP server's registered tools (#239).

    python scripts/gen_mcp_docs.py           # rewrite the section
    python scripts/gen_mcp_docs.py --check   # exit 1 when it differs (tests/test_mcp_server.py)

The section is the doc's last: everything from its first ``###`` to the end of the file is generated.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DOC = ROOT / "docs" / "mcp.md"


def render(doc: str) -> str:
    from auditor.mcp_server import tool_reference

    m = re.search(r"^## Tools\n\n(?:(?!### ).+\n)+\n", doc, re.MULTILINE)
    if not m:
        raise SystemExit("docs/mcp.md needs a '## Tools' heading, an intro paragraph, then the generated tools")
    return doc[:m.end()] + tool_reference()


def main() -> int:
    doc = DOC.read_text(encoding="utf-8")
    new = render(doc)
    if "--check" in sys.argv[1:]:
        if new != doc:
            print("docs/mcp.md is out of date: run python scripts/gen_mcp_docs.py", file=sys.stderr)
            return 1
        return 0
    DOC.write_text(new, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
