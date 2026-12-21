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
    assert body["url"].startswith("$AI_AUDIT_PUBLIC_BASE_URL/audit/standing-agents/job/handoff")
    # a bare path is nothing curl can fetch: the line takes the API's address from the reader's environment
    assert f'curl -fsS "{body["url"]}"' in body["instruction"]

    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "https://audit.example")
    body = client.get("/audit/standing-agents/job/handoff", headers={"Host": "attacker.example"}).json()
    assert body["url"].startswith("https://audit.example/audit/standing-agents/job/handoff")
    assert f'curl -fsS "{body["url"]}"' in body["instruction"]
    assert "attacker.example" not in body["instruction"]


def test_an_unreadable_alerts_report_does_not_leak_its_error(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-691e7667cd: the no-auth alerts route answers a fixed 500, not the exception's text."""
    from auditor.watchdog import REPORT_NAME

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    (tmp_path / REPORT_NAME).write_text('{"checks": [{"name": "services:api"}]}', encoding="utf-8")

    res = TestClient(audit_api.app).get("/audit/alerts.json")
    assert res.status_code == 500
    assert res.json()["detail"] == "the watchdog's report can't be read"
    assert "status" not in res.text
