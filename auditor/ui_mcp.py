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


def tools() -> list[dict[str, Any]]:
    """Each registered tool, read-only ones first: what it does and its arguments (``default`` is ``required``,
    ``optional``, or the value as JSON)."""
    out = []
    for tool in sorted(mcp_server.mcp._tool_manager.list_tools(),
                       key=lambda t: (mcp_server.TOOLS[t.name] != "read", t.name)):
        required = set(tool.parameters.get("required", []))
        args = []
        for name, schema in tool.parameters.get("properties", {}).items():
            if name == "ctx":
                continue
            value = schema.get("default")
            args.append({"name": name, "type": _type(schema),
                         "default": "required" if name in required else "optional" if value in ("", None) else json.dumps(value)})
        out.append({"name": tool.name, "read_only": mcp_server.TOOLS[tool.name] == "read",
                    "description": " ".join(inspect.cleandoc(tool.description or "").split()), "arguments": args})
    return out


def tools_markdown() -> str:
    """Each registered tool: what it does and a table of its arguments (type; required, optional, or its default)."""
    lines: list[str] = []
    for tool in tools():
        lines += [f"### `{tool['name']}`", "",
                  f"**{'Read-only' if tool['read_only'] else 'Changes state (needs the token)'}.** {tool['description']}", ""]
        if tool["arguments"]:
            lines += ["| Argument | Type | Default |", "| --- | --- | --- |"]
            for a in tool["arguments"]:
                default = a["default"] if a["default"] in ("required", "optional") else f"`{a['default']}`"
                lines.append(f"| `{a['name']}` | {_cell(a['type'])} | {default} |")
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


def page_data(base_url: str) -> dict[str, Any]:
    """The page for the web app: where to connect, the loop, and each tool with its arguments."""
    from auditor.ui import render_markdown

    return {"endpoint": base_url + mcp_server.PATH, "connect_html": render_markdown(_doc_prose(base_url)),
            "loop": mcp_server.INSTRUCTIONS.strip(),
            "tools": [{"name": t["name"], "read_only": t["read_only"], "html": render_markdown(t["description"]),
                       "arguments": t["arguments"]} for t in tools()]}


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
