"""Text an agent runs names the configured API base, never the request's Host."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from tests.test_agent_pack import _client

ROOT = Path(__file__).resolve().parents[1]
# Where the request's own base is read on purpose, and why.
ALLOWED = {
    "auditor/routes/review.py": "the MCP page shows a person the address their own browser reached (INVARIANTS.md)",
    "auditor/routes/ops.py": "the standing-agent handoff: PR #1105 takes it out; drop this line once that is on dev",
}
HANDOFFS = ["/audit/work/clear-packs", "/audit/work/unblock", "/audit/prs/opened/handoff?repo=demo&pr=3"]


@pytest.mark.parametrize("path", HANDOFFS)
def test_a_handoff_never_names_the_request_host(tmp_path: Path, monkeypatch, path: str) -> None:
    monkeypatch.delenv("AI_AUDIT_PUBLIC_BASE_URL", raising=False)
    r = _client(tmp_path, monkeypatch).get(path, headers={"Host": "attacker.example"})
    assert r.status_code == 200, r.text
    assert "attacker.example" not in r.text
    line = r.json()["instruction"]
    assert 'curl -s "$AI_AUDIT_PUBLIC_BASE_URL/audit/' in line

    # the reader's shell fills in the address: the copied line reaches a real URL as it stands
    echoed = subprocess.run(["sh", "-c", line[line.index("curl -s "):].replace("curl -s", "echo", 1)], text=True,
                            capture_output=True, check=True, env={"AI_AUDIT_PUBLIC_BASE_URL": "https://audit.example"})
    assert echoed.stdout.startswith("https://audit.example/audit/") and "format=text" in echoed.stdout


def test_search_links_never_name_the_request_host(tmp_path: Path, monkeypatch) -> None:
    from auditor import rag_client

    monkeypatch.delenv("AI_AUDIT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setattr(rag_client, "search", lambda *_a, **_k: {
        "hits": [{"url": "http://old.example/audit/packs/p", "title": "t", "text": "x"}]})
    r = _client(tmp_path, monkeypatch).get("/audit/search?q=x", headers={"Host": "attacker.example"})
    assert r.status_code == 200 and r.json()["hits"][0]["url"] == "/audit/packs/p"


def test_no_other_code_reads_the_requests_own_base() -> None:
    """The base of an agent's instructions is ``publish.agent_api_base``; a new exception needs a reason in ALLOWED."""
    found = set()
    for top in ("auditor", "conductor", "wiki"):
        for p in (ROOT / top).rglob("*.py"):
            for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Attribute) and node.attr == "base_url" and isinstance(node.value, ast.Name)
                        and node.value.id in ("request", "req")):
                    found.add(p.relative_to(ROOT).as_posix())
    assert found <= set(ALLOWED), sorted(found - set(ALLOWED))
