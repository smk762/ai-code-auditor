"""The /ui/mcp page: how to connect to the MCP server and what each tool takes.

One source each, so the page can't drift: the prose is ``docs/mcp.md`` above its generated "Tools" section
(copied into the image for this), the loop is the ``INSTRUCTIONS`` the server sends every client, and the
tools with their arguments come from the registered tools' own schemas. The page names this server's real
``/mcp`` URL where the doc names ``$AI_AUDIT_PUBLIC_BASE_URL``.
"""
from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import Any

from auditor import mcp_server
from auditor.textio import read_text_lenient

DOC = Path(__file__).resolve().parents[1] / "docs" / "mcp.md"
BASE_VAR = "$AI_AUDIT_PUBLIC_BASE_URL"
_REPO_LINK = re.compile(r"\[([^\]]+)\]\((?!https?://|/|#)[^)]+\)")  # a link to a repo file: no page serves it


def _type(schema: dict[str, Any]) -> str:
    """A JSON-schema type as a person reads it: ``string``, ``list of string``, ``"a" | "b"``."""
    if "enum" in schema:
        return " | ".join(f'"{v}"' for v in schema["enum"])
    if "anyOf" in schema:
        return " | ".join(dict.fromkeys(_type(s) for s in schema["anyOf"] if s.get("type") != "null"))
    kind = str(schema.get("type") or "any")
    if kind == "array":
        return f"list of {_type(schema.get('items') or {})}"
    if kind == "object" and isinstance(schema.get("additionalProperties"), dict):
        return f"map of string to {_type(schema['additionalProperties'])}"
    return kind


def _cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").splitlines())  # a line break would end the table row


def tools_markdown() -> str:
    """Each registered tool: what it does and a table of its arguments (type; required, optional, or its default)."""
    lines: list[str] = []
    tools = sorted(mcp_server.mcp._tool_manager.list_tools(),
                   key=lambda t: (mcp_server.TOOLS[t.name] != "read", t.name))
    for tool in tools:
        read = mcp_server.TOOLS[tool.name] == "read"
        props = {k: v for k, v in tool.parameters.get("properties", {}).items() if k != "ctx"}
        required = set(tool.parameters.get("required", []))
        lines += [f"### `{tool.name}`", "",
                  f"**{'Read-only' if read else 'Changes state (needs the token)'}.** "
                  + " ".join(inspect.cleandoc(tool.description or "").split()), ""]
        if props:
            lines += ["| Argument | Type | Default |", "| --- | --- | --- |"]
            for name, schema in props.items():
                value = schema.get("default")
                default = ("required" if name in required else "optional" if value in ("", None)
                           else f"`{json.dumps(value)}`")
                lines.append(f"| `{name}` | {_cell(_type(schema))} | {default} |")
            lines.append("")
    return "\n".join(lines)


def _doc_prose(base_url: str) -> str:
    """``docs/mcp.md`` between its title and its generated tool list, naming this server's URL."""
    try:
        doc = read_text_lenient(DOC)
    except OSError:
        return (f"The MCP server is at `{base_url}{mcp_server.PATH}` (streamable HTTP). `docs/mcp.md` in the "
                "repo says how to connect a client; this install doesn't carry it.\n")
    doc = doc.split("\n## Tools\n", 1)[0]
    doc = re.sub(r"\A# .*\n", "", doc)
    doc = _REPO_LINK.sub(r"\1", doc)
    return doc.replace(f"{BASE_VAR}{mcp_server.PATH}", f"{base_url}{mcp_server.PATH}").strip() + "\n"


def page_markdown(base_url: str) -> str:
    return "\n".join([
        _doc_prose(base_url),
        "## The loop", "",
        "What the server tells every client that connects:", "",
        "```text", mcp_server.INSTRUCTIONS.strip(), "```", "",
        "## Tools", "",
        "Read from the running server, so this is what a client's `tools/list` returns.", "",
        tools_markdown(),
    ])
