"""The MCP page fixture's loop must call only tools and arguments it declares."""
from __future__ import annotations

import json
import re
from pathlib import Path

# Body of GET /audit/mcp.json (web/fixtures/review/index.json). web/e2e/mock.ts serves it unchanged.
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "review" / "mcp.json"
_CALL = re.compile(r"(\w+)\(([^)]*)\)")


def test_mcp_fixture_loop_matches_declared_tool_schemas() -> None:
    """pack-ai-code-auditor-3d4ca10133: the loop named pack_set_status(id, "claimed") and
    validate_patch(...), but pack_set_status declared only pack_id and validate_patch was absent."""
    page = json.loads(FIXTURE.read_text(encoding="utf-8"))
    tools = {t["name"]: t for t in page["tools"]}
    for name, raw_args in _CALL.findall(page["loop"]):
        assert name in tools, f"loop calls {name}, which tools does not declare"
        declared = [a["name"] for a in tools[name]["arguments"]]
        positional = [part.strip() for part in raw_args.split(",") if part.strip()]
        assert len(positional) <= len(declared), (
            f"{name} is called with {positional} but declares {declared}"
        )
        for index, raw in enumerate(positional):
            if raw[:1] in {'"', "'"}:
                continue  # a value for the argument in this slot, not a name
            assert raw == declared[index], (
                f"{name} call uses {raw!r} where the schema's argument is {declared[index]!r}"
            )
    status = next(a for a in tools["pack_set_status"]["arguments"] if a["name"] == "status")
    assert status["default"] == "required"
    assert "claimed" in status["type"]
    validate = {a["name"] for a in tools["validate_patch"]["arguments"]}
    assert {"repo", "patch", "pack_id"} <= validate
