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



def test_the_brief_links_the_pack_at_the_apis_current_base(client, tmp_path: Path, monkeypatch) -> None:
    """#346: a pack written when the API was plain http on the LAN kept linking there after it moved to https."""
    from auditor.agent_pack import AgentCodingPack, rebuild_index, write_pack

    pack = AgentCodingPack.from_dict({"work_item_id": "pack-old", "kind": "nightly", "repo": {"name": "demo"},
                                      "narrative": {"title": "t"},
                                      "repair": {"pack_url": "http://192.0.2.7:8765/audit/packs/pack-old"}})
    write_pack(pack, tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "https://audit.example")
    brief = client.get("/audit/packs/pack-old/brief").text
    assert "Full pack: https://audit.example/audit/packs/pack-old" in brief and "192.0.2.7" not in brief
    # without a configured base, the stored link is all there is
    assert "192.0.2.7" in pack.to_brief_md()


@pytest.mark.parametrize("path", ["config/autonomy.yaml", "profiles/acme/autonomy.yaml", "config/guard_seeds.yaml",
                                  "auditor/evidence.py", "auditor/reland.py", "auditor/autonomy.py",
                                  "auditor/house_rules.md", "./auditor/suspension.py"])
def test_a_change_to_the_merge_policy_is_never_mergeable_by_an_agent(client, tmp_path: Path, merge_ceiling,
                                                                     path: str) -> None:
    # A conflict an agent resolves in autonomy.yaml must not loosen the rules that then let it merge (house rules §4).
    agent = "claude-code:claude-opus-5.5"
    _state(tmp_path, autonomy.scope_key("demo", "", agent), "auto_merge")
    body = client.get("/audit/autonomy/decide",
                      params={"repo": "demo", "agent": agent, "paths": f"app/x.py,{path}"}).json()
    assert body["level"] == "ready_pr" and body["may_merge"] is False and "merge policy" in body["reason"], body


def test_the_house_rules_keep_agents_out_of_merge_policy_conflicts() -> None:
    text = (Path(__file__).resolve().parents[1] / "auditor" / "house_rules.md").read_text(encoding="utf-8")
    section4 = text.split("## 4.", 1)[1].split("## 5.", 1)[0]
    assert "Don't resolve a conflict in" in section4 and "`autonomy.yaml`" in section4 and "needs-human" in section4


@pytest.mark.parametrize("doc", ["auditor/house_rules.md", "AGENTS.md"])
def test_the_decide_command_lets_curl_encode_its_query(doc: str) -> None:
    # pack-ai-code-auditor-29591d0eb7: a hand-built ?title=<pr title> cut a title at its first "&", so the words
    # the irreversible check reads never arrived, and an "=" in it could add parameters.
    text = (Path(__file__).resolve().parent.parent / doc).read_text(encoding="utf-8")
    assert "/audit/autonomy/decide?" not in text, f"{doc}: build the decide query with curl -G --data-urlencode"
    assert '--data-urlencode "paths=$(git diff --name-only' in text, f"{doc}: take the paths from the diff"
