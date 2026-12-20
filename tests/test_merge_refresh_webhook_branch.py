"""Push webhook: only the watched branch is enqueued, and the setup doc states that contract."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import audit_api


def _signed(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _webhook_section() -> str:
    doc = (Path(__file__).resolve().parents[1] / "contrib/github/merge-refresh-webhook.md").read_text(
        encoding="utf-8")
    start = doc.index("## Optional webhook")
    rest = doc[start:]
    nxt = rest.find("\n## ", 1)
    return rest if nxt == -1 else rest[:nxt]


def test_webhook_filters_ref_against_merge_branch_before_enqueue(monkeypatch: pytest.MonkeyPatch) -> None:
    """A push whose ref is not refs/heads/<AI_AUDIT_MERGE_BRANCH> must not be enqueued, and the setup
    doc must say that filter is the contract (the subscription itself is repo-wide)."""
    from auditor import merge_hook

    queued: list = []

    class _Sched:
        def enqueue(self, event):
            queued.append(event)
            return {"accepted": True}

    monkeypatch.setattr(merge_hook, "get_scheduler", lambda: _Sched())
    monkeypatch.setenv("AI_AUDIT_MERGE_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("AI_AUDIT_MERGE_HOOK_ENABLED", "1")
    monkeypatch.setenv("AI_AUDIT_MERGE_BRANCH", "release")

    def post(ref: str):
        body = json.dumps({
            "ref": ref,
            "before": "a" * 40,
            "after": "b" * 40,
            "repository": {"name": "argus-cortex"},
        }).encode()
        return TestClient(audit_api.app).post(
            "/audit/hooks/github",
            content=body,
            headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": _signed(body, "s3cret")},
        )

    for ref in ("refs/heads/dev", "refs/heads/release-notes", "refs/tags/release"):
        ignored = post(ref)
        assert ignored.status_code == 200
        body = ignored.json()
        assert body["accepted"] is False
        assert "configured merge branch" in body["reason"]
        assert queued == []

    accepted = post("refs/heads/release")
    assert accepted.status_code == 202
    assert accepted.json()["accepted"] is True
    assert len(queued) == 1
    assert queued[0].ref == "refs/heads/release"
    assert queued[0].repo == "argus-cortex"

    section = _webhook_section()
    assert "Before enqueueing" in section
    assert "payload `ref`" in section
    assert "refs/heads/<AI_AUDIT_MERGE_BRANCH>" in section
    assert "Only that ref is enqueued" in section
    assert "does not consume" in section
    assert "AI_AUDIT_MERGE_DEBOUNCE_S" in section
    assert "AI_AUDIT_MERGE_GLOBAL_GAP_S" in section
