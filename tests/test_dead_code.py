"""No dead code in the shipped tree: a function, class, method or import nothing calls is a pattern an agent can
copy, and a config knob nothing reads is a setting that silently does nothing.

vulture scans the code and the tests together (a helper only tests use still counts as used) and reports only
shipped paths. Class-level fields are left out: dataclass and ORM fields are written out (``asdict``, JSON,
the DB) rather than read by name. Unused locals and arguments are checked (vulture's 100% confidence)."""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

vulture = pytest.importorskip("vulture", reason="vulture is in .[dev]")

SCANNED = ["auditor", "conductor", "pipelines", "patterns", "semantic", "wiki", "ecosystem", "copilot",
           "security", "qa", "memory", "scripts", "demo/build.py", "cli.py", "tests"]
EXCLUDE = ["tests/fixtures/*", "*/demo/vendor/*"]
# Entry points vulture can't see: FastAPI routes, MCP tools, middleware, pydantic validators, pytest fixtures.
DECORATORS = ["@app.*", "@router.*", "@_tool", "@*.middleware", "@field_validator", "@model_validator", "@pytest.fixture*"]

# Used by something vulture can't follow. Each entry says what.
KNOWN = {
    "demo/build.py:handle_starttag": "HTMLParser override: feed() calls it by name",
    "auditor/fixer_proxy.py:log_message": "BaseHTTPRequestHandler override",
    "auditor/fixer_proxy.py:do_POST": "BaseHTTPRequestHandler dispatches by method name",
    "auditor/harness_metrics.py:transcripts": "Logs is read by a Metric's kind (getattr in read, covers and _days)",
    "auditor/mcp_server.py:clear_packs_prompt": "MCPServer serves it as the clear_packs prompt (@mcp.prompt)",
}


def _dead() -> list[str]:
    v = vulture.Vulture(ignore_decorators=DECORATORS)
    v.scavenge([str(ROOT / p) for p in SCANNED], exclude=[str(ROOT / e) for e in EXCLUDE])
    out = []
    for item in v.get_unused_code(min_confidence=60):
        rel = Path(item.filename).resolve().relative_to(ROOT).as_posix()
        if rel.startswith("tests/") or f"{rel}:{item.name}" in KNOWN:
            continue
        if item.typ in {"variable", "attribute"} and item.confidence < 100:
            continue  # a class-level field (see the module docstring)
        out.append(f"{rel}:{item.first_lineno}: unused {item.typ} {item.name!r}")
    return out


def test_no_dead_code_in_the_shipped_tree() -> None:
    dead = _dead()
    assert not dead, ("delete these, or add the entry point vulture can't see to KNOWN with what uses it:\n"
                      + "\n".join(dead))


def test_every_known_entry_is_still_there() -> None:
    """An allowance for code that's since gone would quietly cover the next thing with that name."""
    gone = [k for k in KNOWN if f"def {k.split(':')[1]}(" not in (ROOT / k.split(":")[0]).read_text(encoding="utf-8")]
    assert not gone, f"remove from KNOWN: {gone}"
