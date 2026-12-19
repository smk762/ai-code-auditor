"""Standing-agent handoff route (auditor/routes/ops.py)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from auditor import audit_api, standing_agents
from tests.test_standing_agents import JOB, _cfg


def test_the_handoff_url_ignores_the_request_host(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-02b094c51c: an unauthenticated caller cannot plant the fetch host."""
    monkeypatch.delenv("AI_AUDIT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(standing_agents, "CONFIG_PATH", _cfg(tmp_path, JOB))

    client = TestClient(audit_api.app)
    body = client.get("/audit/standing-agents/job/handoff", headers={"Host": "attacker.example"}).json()
    assert "attacker.example" not in body["instruction"]
    assert "testserver" not in body["instruction"]
    assert body["url"].startswith("/audit/standing-agents/job/handoff")
    # a bare path is nothing curl can fetch: the line takes the API's address from the reader's environment
    assert f'curl -fsS "$AI_AUDIT_PUBLIC_BASE_URL{body["url"]}"' in body["instruction"]

    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "https://audit.example")
    body = client.get("/audit/standing-agents/job/handoff", headers={"Host": "attacker.example"}).json()
    assert body["url"].startswith("https://audit.example/audit/standing-agents/job/handoff")
    assert f"curl -fsS '{body['url']}'" in body["instruction"]
    assert "attacker.example" not in body["instruction"]
