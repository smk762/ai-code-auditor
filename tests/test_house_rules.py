"""The agent house rules (auditor/house_rules.md) and the autonomy answer an agent asks before merging its own PR."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from auditor import autonomy


def test_the_house_rules_route_serves_every_rule(client) -> None:
    r = client.get("/audit/house-rules")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    text = r.text
    for rule in ("git worktree add", "origin/dev", "without asking", "gh pr checks", "/audit/autonomy/decide",
                 '"would_merge": true', "merge_pr", "/audit/autonomy/merge", "route.reasons", ".github/workflows/",
                 "needs-human", "the way past it", "git merge origin/dev", "alembic merge heads",
                 "/code-review high", "issue for each finding left unfixed", "never merge `main` back"):
        assert rule in text, f"house rules lost: {rule}"


def test_the_pr_step_points_every_surface_at_the_house_rules() -> None:
    """test_pack_flow_ends_in_a_pr pins PR_STEP on every surface; this pins the link inside it."""
    from auditor import trailers

    assert "/audit/house-rules" in trailers.PR_STEP and "/audit/autonomy/decide" in trailers.PR_STEP
    assert "route.would_merge" in trailers.PR_STEP and "never any other way" in trailers.PR_STEP


def _flat(text: str) -> str:
    return " ".join(str(text).split())


def _clear_packs_text() -> str:
    """The clear-packs loop (auditor/clear_packs.py) in every variant: the MCP prompt, its route and the work page's
    form serve this one text (test_clear_packs::test_the_route_the_prompt_and_the_page_serve_one_text)."""
    from auditor import clear_packs

    return "\n".join(clear_packs.instructions("http://api", repo=r, severity=s, count=c)["prompt"]
                     for r in ("", "demo") for s in clear_packs.SEVERITY_CHOICES for c in ("", "3"))


def test_no_agent_text_tells_an_agent_to_run_gh_pr_merge(client, tmp_path: Path) -> None:
    """#546: the merge route is the only way an agent merges, and `dev` refuses everything else but an admin bypass.
    `gh pr merge` is named once, in the prohibition the house rules state (trailers.NO_OTHER_MERGE); any other
    mention in a text an agent reads is an instruction to merge around the route, or a hint that it may."""
    from auditor import agent_pack, audit_api, fix_loop, mcp_server, pack_awareness, pack_loop, server_merge, trailers
    from auditor import work

    root = Path(__file__).resolve().parents[1]
    rule = _flat(trailers.NO_OTHER_MERGE)
    assert rule in _flat((root / "auditor" / "house_rules.md").read_text(encoding="utf-8")), \
        "the house rules must state the one prohibition"
    entry = [{"id": "p1", "repo": "demo", "kind": "nightly", "status": "open"}]
    brief = agent_pack.AgentCodingPack.from_dict({"work_item_id": "pack-x", "kind": "nightly", "repo": {"name": "demo"},
                                                  "narrative": {"title": "t"}})
    cycle = agent_pack.AgentCodingPack.from_dict({"work_item_id": "pack-y", "kind": "module_cycle",
                                                  "repo": {"name": "demo"}, "narrative": {"title": "t"}})
    surfaces = {
        **{f: (root / f).read_text(encoding="utf-8")
           for f in ("auditor/house_rules.md", "AGENTS.md", "CLAUDE.md", "docs/mcp.md", "docs/deployment.md")},
        "PR_STEP": trailers.PR_STEP, "LOOP_PR_STEP": trailers.LOOP_PR_STEP,
        "awareness block": pack_awareness.render_agents_section("demo"),
        "cursor rule": pack_awareness.render_rule("demo"), "PR template": pack_awareness.render_pr_section(),
        "served flow": pack_awareness.render_flow("demo"),
        "MCP instructions": mcp_server.INSTRUCTIONS,
        "work hand-off": work._handoff(entry, "demo", ["p1"], base_url="http://api")["prompt"],
        "loop hand-off": work._handoff(entry, "demo", ["p1"], base_url="http://api", loop=True)["prompt"],
        "clear-packs loop": _clear_packs_text(),
        "pack-loop prompts": pack_loop.PREAMBLE + pack_loop.CI_FIX,
        "fix-loop prompts": fix_loop.SYSTEM + fix_loop.CI_SYSTEM,
        "pack briefs": brief.to_brief_md() + cycle.to_brief_md(),
        "decide's route block": json.dumps(server_merge.preview("demo", 7, output_dir=tmp_path)),
        "decide and merge routes": f"{audit_api.get_autonomy_decide.__doc__} {audit_api.post_autonomy_merge.__doc__}",
        "trust policy": client.get("/audit/trust/policy.json").text,
    }
    told = [name for name, text in surfaces.items() if "gh pr merge" in _flat(text).replace(rule, "").lower()]
    assert not told, f"these name `gh pr merge` outside the house rules' one prohibition: {told}"


TAG_MAKING = ("git tag", "push --tags", "--follow-tags", "gh release")


def test_no_agent_text_tells_an_agent_to_make_a_tag(client, tmp_path: Path) -> None:
    """#608: nightly-* and v* tags come only from the tag route under a person's grant. A way to make a tag by hand is
    named once, in the house rules' prohibition (trailers.NO_OTHER_TAG); every text an agent reads that tells it how
    to merge says when it may ask the tag route (trailers.TAG_RULE)."""
    from auditor import agent_pack, audit_api, fix_loop, mcp_server, pack_awareness, pack_loop, server_tag, trailers
    from auditor import work

    root = Path(__file__).resolve().parents[1]
    rule = _flat(trailers.NO_OTHER_TAG)
    rules_md = _flat((root / "auditor" / "house_rules.md").read_text(encoding="utf-8"))
    assert rule in rules_md, "the house rules must state the one prohibition"
    entry = [{"id": "p1", "repo": "demo", "kind": "nightly", "status": "open"}]
    brief = agent_pack.AgentCodingPack.from_dict({"work_item_id": "pack-x", "kind": "nightly", "repo": {"name": "demo"},
                                                  "narrative": {"title": "t"}})
    tools = {name: (fn.__doc__ or "") for name, fn in vars(mcp_server).items()
             if name in ("tag_repo", "tag_decide", "merge_pr", "merge_decide")}
    surfaces = {
        **{f: (root / f).read_text(encoding="utf-8")
           for f in ("auditor/house_rules.md", "AGENTS.md", "CLAUDE.md", "docs/mcp.md", "docs/deployment.md")},
        "PR_STEP": trailers.PR_STEP, "LOOP_PR_STEP": trailers.LOOP_PR_STEP, "TAG_RULE": trailers.TAG_RULE,
        "awareness block": pack_awareness.render_agents_section("demo"),
        "cursor rule": pack_awareness.render_rule("demo"), "PR template": pack_awareness.render_pr_section(),
        "served flow": pack_awareness.render_flow("demo"),
        "MCP instructions": mcp_server.INSTRUCTIONS, **{f"MCP {k}": v for k, v in tools.items()},
        "work hand-off": work._handoff(entry, "demo", ["p1"], base_url="http://api")["prompt"],
        "loop hand-off": work._handoff(entry, "demo", ["p1"], base_url="http://api", loop=True)["prompt"],
        "clear-packs loop": _clear_packs_text(),
        "pack-loop prompts": pack_loop.PREAMBLE + pack_loop.CI_FIX,
        "fix-loop prompts": fix_loop.SYSTEM + fix_loop.CI_SYSTEM,
        "pack brief": brief.to_brief_md(),
        "tag decide": json.dumps(server_tag.decide("demo", "nightly", output_dir=tmp_path)),
        "tag routes": f"{audit_api.get_tag_decide.__doc__} {audit_api.post_autonomy_tag.__doc__}",
        "trust policy": client.get("/audit/trust/policy.json").text,
    }
    told = {name: [w for w in TAG_MAKING if w in _flat(text).replace(rule, "").lower()]
            for name, text in surfaces.items()}
    assert not {k: v for k, v in told.items() if v}, f"these name a way to make a tag outside the prohibition: {told}"
    # when an agent may ask: the route takes a work token (it is a work route) and the grant, not the caller, scopes it
    from auditor import agent_tokens

    assert ("POST", "/audit/autonomy/tag") in agent_tokens.WORK_ROUTES
    tag_rule = _flat(trailers.TAG_RULE)
    for name in ("AGENTS.md", "MCP instructions"):
        assert tag_rule in _flat(surfaces[name]), f"{name} must say when an agent may ask for a tag"
    assert "work token" in rules_md and "tag_decide" in rules_md and "would_tag" in rules_md
    assert "would_tag" in tools["tag_repo"] and "Never make a nightly-* or v* tag any other way" in _flat(tools["tag_repo"])


def _state(tmp_path: Path, agent: str, rank: str) -> None:
    """*agent* at *rank* in every tier."""
    units = {autonomy.unit_key(agent, t): {"rank": rank, "reason": "test"} for t in ("LOW", "MEDIUM", "HIGH")}
    (tmp_path / autonomy.STATE_NAME).write_text(json.dumps({"units": units}))


@pytest.fixture
def merge_ceiling(monkeypatch: pytest.MonkeyPatch) -> autonomy.Config:
    real = autonomy.load_config()
    cfg = autonomy.Config(**{**real.__dict__, "ceiling": "merge"})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: cfg)
    return cfg


def _ask(client, tmp_path: Path, monkeypatch, files: tuple[str, ...], *, title: str = "Fix x",
         agent: str = "claude-code:claude-opus-5.5") -> dict:
    """decide for PR 7 of demo, whose diff on GitHub changes *files* and was validated by *agent*'s token."""
    from tests.test_merge_trust import _diff, _pr, _validated

    diff = _diff(*files)
    _pr(monkeypatch, diff, title=title)
    _validated(tmp_path, diff, agent=agent)
    return client.get("/audit/autonomy/decide", params={"repo": "demo", "pr": 7}).json()


def test_an_agent_may_merge_only_at_auto_merge(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    agent = "claude-code:claude-opus-5.5"

    _state(tmp_path, agent, "pr")
    body = _ask(client, tmp_path, monkeypatch, ("app/x.py",))
    assert body["level"] == "ready_pr" and body["may_merge"] is False

    _state(tmp_path, agent, "merge")
    assert _ask(client, tmp_path, monkeypatch, ("app/x.py",))["may_merge"] is True
    # another agent's level is its own: it starts at the default and may not merge
    assert _ask(client, tmp_path, monkeypatch, ("app/y.py",), agent="cursor")["may_merge"] is False


def test_an_irreversible_change_is_never_mergeable_by_an_agent(client, tmp_path: Path, merge_ceiling,
                                                                monkeypatch) -> None:
    agent = "claude-code:claude-opus-5.5"
    _state(tmp_path, agent, "merge")
    for files, title in ((("alembic/versions/0042_x.py",), "Fix x"), (("app/auth.py",), "Fix x"),
                         (("app/x.py",), "Drop old rows")):
        body = _ask(client, tmp_path, monkeypatch, files, title=title)
        assert body["rank"] == "pr" and body["may_merge"] is False and body["sensitive"], files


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
                                  "auditor/house_rules.md", "./auditor/suspension.py",
                                  "auditor/merge_trust.py", "auditor//reland.py", "app/../auditor/autonomy.py"])
def test_a_change_to_the_merge_policy_is_never_mergeable_by_an_agent(client, tmp_path: Path, merge_ceiling,
                                                                     monkeypatch, path: str) -> None:
    # A conflict an agent resolves in autonomy.yaml must not loosen the rules that then let it merge (house rules §4).
    agent = "claude-code:claude-opus-5.5"
    _state(tmp_path, agent, "merge")
    body = _ask(client, tmp_path, monkeypatch, ("app/x.py", path))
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
    assert '--data-urlencode "pr=<pr>"' in text, f"{doc}: decide is asked about the PR, by number"
    # the server derives class, paths and agent from the PR and validate_patch's record (auditor/merge_trust.py)
    for sent in ("paths=", "class=", "agent=<"):
        assert f'--data-urlencode "{sent}' not in text, f"{doc}: decide ignores {sent}; don't tell agents to send it"


# These two run on dev too (no new module imported): there, the caller's agent, class and paths alone earned auto_merge.
def test_a_self_declared_agent_never_earns_auto_merge(client, tmp_path: Path, merge_ceiling) -> None:
    # pack-ai-code-auditor-c37fa2ac16: the agent comes from the token that ran validate_patch, never from the caller
    agent = "claude-code:claude-opus-5.5"
    _state(tmp_path, agent, "merge")
    body = client.get("/audit/autonomy/decide", params={"repo": "demo", "agent": agent}).json()
    assert body["may_merge"] is False and body["level"] != "auto_merge", body


def test_caller_supplied_class_and_paths_never_earn_auto_merge(client, tmp_path: Path, merge_ceiling) -> None:
    # pack-ai-code-auditor-29591d0eb7: class and paths come from the PR's diff and validate_patch's record
    agent = "claude-code:claude-opus-5.5"
    _state(tmp_path, agent, "merge")
    body = client.get("/audit/autonomy/decide", params={"repo": "demo", "agent": agent, "class": "style",
                                                         "paths": "app/x.py", "title": "Tidy"}).json()
    assert body["may_merge"] is False and body["level"] != "auto_merge", body


_API_BASE_RE = re.compile(r"(?:audit API base \(`|AI_AUDIT_PUBLIC_BASE_URL=)(\S+?)[`\s]")


def _api_base_is_https(base: str) -> bool:
    """True only for an https base. Quotes are part of the capture (dotenv writes
    ``AI_AUDIT_PUBLIC_BASE_URL="http://..."``); ``HTTP://`` and a bare ``host:port`` are cleartext too."""
    return base.strip('"\'').lower().startswith("https://")


@pytest.mark.parametrize("doc", ["AGENTS.md", ".env.example"])
def test_the_documented_api_base_is_https(doc: str) -> None:
    # pack-ai-code-auditor-5f8efcdecf: agents send their token on every write; an http:// base sends it in cleartext
    # pack-ai-code-auditor-d0ca9f6222: a literal unquoted http:// prefix misses quoted, uppercase and scheme-less bases
    text = (Path(__file__).resolve().parent.parent / doc).read_text(encoding="utf-8")
    bases = _API_BASE_RE.findall(text)
    assert bases, f"{doc}: documents no API base"
    assert all(_api_base_is_https(b) for b in bases), f"{doc}: the API base must be https://, not {bases}"


@pytest.mark.parametrize("snippet", [
    'AI_AUDIT_PUBLIC_BASE_URL="http://dragon:8080"\n',
    "AI_AUDIT_PUBLIC_BASE_URL='http://dragon:8080'\n",
    "AI_AUDIT_PUBLIC_BASE_URL=HTTP://dragon:8080\n",
    "AI_AUDIT_PUBLIC_BASE_URL=http://dragon:8080\n",
    "AI_AUDIT_PUBLIC_BASE_URL=dragon:8080\n",
    "the audit API base (`http://dragon:8080`) leaks the token\n",
    "the audit API base (`HTTP://dragon:8080`) leaks the token\n",
    "the audit API base (`dragon:8080`) leaks the token\n",
], ids=["quoted-http", "single-quoted-http", "uppercase-scheme", "bare-http", "scheme-less",
        "markdown-http", "markdown-uppercase", "markdown-scheme-less"])
def test_a_cleartext_documented_api_base_is_rejected(snippet: str) -> None:
    """pack-ai-code-auditor-d0ca9f6222: quoted, uppercase and scheme-less bases must not pass the https guard."""
    bases = _API_BASE_RE.findall(snippet)
    assert bases, snippet
    assert not all(_api_base_is_https(b) for b in bases), bases


@pytest.mark.parametrize("snippet", [
    "AI_AUDIT_PUBLIC_BASE_URL=https://<AGENT_HOST> \n",
    'AI_AUDIT_PUBLIC_BASE_URL="https://dragon"\n',
    "AI_AUDIT_PUBLIC_BASE_URL='HTTPS://dragon'\n",
    "the audit API base (`https://<AUDIT_HOST>`) stays\n",
])
def test_an_https_documented_api_base_is_accepted(snippet: str) -> None:
    bases = _API_BASE_RE.findall(snippet)
    assert bases and all(_api_base_is_https(b) for b in bases), bases


def test_the_pre_merge_marker_does_not_cover_commits_the_reviewer_just_wrote() -> None:
    """pack-ai-code-auditor-08ea59d315: a reviewer's own fix commits are not the reviewed head."""
    text = (Path(__file__).resolve().parents[1] / "auditor/house_rules.md").read_text(encoding="utf-8")
    assert "do not record the marker" in text
    assert "on that new head" in text
    assert "second reviewer" in text
    assert "session that wrote the fixes" in text
