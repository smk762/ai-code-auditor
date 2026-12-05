"""The agent house rules (auditor/house_rules.md) and the autonomy answer an agent asks before merging its own PR."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from auditor import autonomy


def test_the_house_rules_route_serves_every_rule(client) -> None:
    r = client.get("/audit/house-rules")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    text = r.text
    for rule in ("git worktree add", "origin/dev", "without asking", "gh pr checks", "/audit/autonomy/decide",
                 "auto_merge", "needs-human", "the way past it", "git merge origin/dev", "alembic merge heads",
                 "/code-review high", "issue for each finding left unfixed", "never merge `main` back"):
        assert rule in text, f"house rules lost: {rule}"


def test_the_pr_step_points_every_surface_at_the_house_rules() -> None:
    """test_pack_flow_ends_in_a_pr pins PR_STEP on every surface; this pins the link inside it."""
    from auditor import trailers

    assert "/audit/house-rules" in trailers.PR_STEP and "/audit/autonomy/decide" in trailers.PR_STEP


def _state(tmp_path: Path, scope: str, level: str) -> None:
    (tmp_path / autonomy.STATE_NAME).write_text(json.dumps({"scopes": {scope: {"level": level, "reason": "test"}}}))


@pytest.fixture
def merge_ceiling(monkeypatch: pytest.MonkeyPatch) -> autonomy.Config:
    real = autonomy.load_config()
    cfg = autonomy.Config(**{**real.__dict__, "ceiling": "auto_merge"})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: cfg)
    return cfg


def test_an_agent_may_merge_only_at_auto_merge(client, tmp_path: Path, merge_ceiling) -> None:
    agent = "claude-code:claude-opus-5.5"
    scope = autonomy.scope_key("demo", "", agent)
    q = {"repo": "demo", "agent": agent, "paths": "app/x.py"}

    _state(tmp_path, scope, "ready_pr")
    body = client.get("/audit/autonomy/decide", params=q).json()
    assert body["level"] == "ready_pr" and body["may_merge"] is False

    _state(tmp_path, scope, "auto_merge")
    assert client.get("/audit/autonomy/decide", params=q).json()["may_merge"] is True
    # another agent's level is its own: it starts at the default and may not merge
    assert client.get("/audit/autonomy/decide", params={**q, "agent": "cursor"}).json()["may_merge"] is False


def test_an_irreversible_change_is_never_mergeable_by_an_agent(client, tmp_path: Path, merge_ceiling) -> None:
    agent = "claude-code:claude-opus-5.5"
    _state(tmp_path, autonomy.scope_key("demo", "", agent), "auto_merge")
    for extra in ({"paths": "alembic/versions/0042_x.py"}, {"paths": "app/auth.py"}, {"title": "Drop old rows"}):
        body = client.get("/audit/autonomy/decide", params={"repo": "demo", "agent": agent, **extra}).json()
        assert body["level"] == "draft_pr" and body["may_merge"] is False and body["irreversible"], extra

