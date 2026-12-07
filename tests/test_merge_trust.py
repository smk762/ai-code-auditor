"""Merge trust is derived on the server (auditor/merge_trust.py): /audit/autonomy/decide reads the PR from GitHub and
validate_patch's record, never the caller's class, paths or agent, nor the commit trailers."""
from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from auditor import action_log, audit_api, autonomy
from auditor.agent_pack import AgentCodingPack, write_pack

CC = "claude-code:claude-opus-5.5"


class _MergeTrust:
    """``auditor.merge_trust``, imported on first use, so this file still collects on a tree without it and
    validate_patch's run on dev (all the patch's tests together) isn't stopped by a collection error. Patch it by
    its dotted path (``monkeypatch.setattr("auditor.merge_trust.x", ...)``), never through this object."""

    def __getattr__(self, name: str):
        return getattr(importlib.import_module("auditor.merge_trust"), name)


merge_trust = _MergeTrust()


def _diff(*files: str, line: str = "b") -> str:
    return "".join(f"diff --git a/{f} b/{f}\nindex 1111111..2222222 100644\n--- a/{f}\n+++ b/{f}\n"
                   f"@@ -1,2 +1,2 @@\n ctx\n-a\n+{line}\n" for f in files)


FIX = _diff("app/x.py")
TRAILERS = f"Fix x\n\nPack: pack-demo-1\nClass: style\nAgent: {CC}\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"


@pytest.fixture
def merge_ceiling(monkeypatch: pytest.MonkeyPatch) -> autonomy.Config:
    cfg = autonomy.Config(**{**autonomy.load_config().__dict__, "ceiling": "auto_merge"})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: cfg)
    return cfg


def _state(tmp_path: Path, agent: str, level: str = "auto_merge", cls: str = "") -> None:
    scope = autonomy.scope_key("demo", cls, agent)
    (tmp_path / autonomy.STATE_NAME).write_text(json.dumps({"scopes": {scope: {"level": level, "reason": "test"}}}))


def _pr(monkeypatch: pytest.MonkeyPatch, diff: str = FIX, *, title: str = "Fix x", draft: bool = False,
        messages: tuple[str, ...] = (TRAILERS,)) -> None:
    monkeypatch.setattr("auditor.merge_trust.fetch_pr", lambda repo, n: {
        "title": title, "draft": draft, "head": "abc123", "messages": list(messages), "diff": diff})


def _validated(tmp_path: Path, diff: str = FIX, agent: str = CC, cls: str = "") -> None:
    assert merge_trust.record(tmp_path, repo="demo", patch=diff, agent=agent, base_sha="0123456789abcdef",
                              packs=[{"id": "pack-demo-1", "class": cls}])


def _ask(client, **params) -> dict:
    return client.get("/audit/autonomy/decide", params={"repo": "demo", "pr": 7, **params}).json()


# ── the fingerprint ──────────────────────────────────────────────────────────

def test_the_fingerprint_matches_a_moved_change_and_nothing_else() -> None:
    moved = FIX.replace("@@ -1,2 +1,2 @@\n ctx\n", "@@ -40,3 +40,3 @@\n other\n context\n").replace(
        "index 1111111..2222222", "index 3333333..4444444")
    assert merge_trust.fingerprint(moved) == merge_trust.fingerprint(FIX)
    assert merge_trust.fingerprint(_diff("app/x.py", line="c")) != merge_trust.fingerprint(FIX)
    assert merge_trust.fingerprint(_diff("app/x.py", "app/y.py")) != merge_trust.fingerprint(FIX)
    assert merge_trust.fingerprint(_diff("app/y.py")) != merge_trust.fingerprint(FIX)


def test_diff_paths_name_every_file_and_a_nameless_one_is_refused() -> None:
    rename = "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n"
    binary = "diff --git a/img.png b/img.png\nindex 1..2 100644\nBinary files a/img.png and b/img.png differ\n"
    assert merge_trust.diff_paths(_diff("app/x.py") + rename + binary) == ["app/x.py", "old.py", "new.py", "img.png"]
    with pytest.raises(merge_trust.DiffError):
        merge_trust.diff_paths("diff --git garbled\n+x\n")


# ── decide ───────────────────────────────────────────────────────────────────

def test_a_validated_pr_by_a_token_agent_at_auto_merge_may_merge(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _validated(tmp_path)
    _state(tmp_path, CC)
    body = _ask(client)
    assert body["may_merge"] is True, body
    assert body["derived"]["agent"] == CC and body["derived"]["packs"] == ["pack-demo-1"]
    assert body["derived"]["paths"] == ["app/x.py"]


def test_a_trailer_claiming_a_pack_or_agent_validate_never_recorded_cant_reach_auto_merge(
        client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _state(tmp_path, CC)
    _pr(monkeypatch)  # the PR's commit says Pack: pack-demo-1, Agent: claude-code:claude-opus-5.5
    # no validate_patch run at all
    body = _ask(client, agent=CC)
    assert body["may_merge"] is False and body["level"] != "auto_merge", body
    assert body["derived"]["unverified_claims"] == {"packs": ["pack-demo-1"], "agents": [CC]}
    assert "agent" in body["ignored"]["params"]
    # validated, but with the shared token: the run names no agent, so the trailer's agent counts for nothing
    _validated(tmp_path, agent="")
    body = _ask(client, agent=CC)
    assert body["may_merge"] is False and body["scope"] == "demo/unclassified/unknown", body
    # validated by the agent, but a different change from the one the PR carries
    (tmp_path / merge_trust.RECORD_NAME).unlink()
    _validated(tmp_path, diff=_diff("app/x.py", line="harmless"))
    body = _ask(client, agent=CC)
    assert body["may_merge"] is False and "no validate_patch run" in body["reason"], body


def test_caller_supplied_paths_and_class_cant_hide_an_irreversible_path(client, tmp_path: Path, merge_ceiling,
                                                                          monkeypatch) -> None:
    real = _diff("app/x.py", "alembic/versions/0042_drop.py")
    _pr(monkeypatch, real)
    _validated(tmp_path, real)
    _state(tmp_path, CC)
    body = _ask(client, paths="app/x.py", **{"class": "style"}, title="Tidy")
    assert body["level"] == "draft_pr" and body["irreversible"] and body["may_merge"] is False, body
    assert set(body["ignored"]["params"]) == {"paths", "class", "title"}
    assert "alembic/versions/0042_drop.py" in body["derived"]["paths"]


def test_the_class_is_the_validated_packs_not_the_callers(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _validated(tmp_path, cls="sql_injection")
    _state(tmp_path, CC, cls="style")  # the class the caller would like to be judged in
    body = _ask(client, **{"class": "style"})
    assert body["scope"] == "demo/sql_injection/" + CC and body["may_merge"] is False, body


def test_a_github_failure_fails_closed(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _validated(tmp_path)
    _state(tmp_path, CC)
    _state(tmp_path, "unknown")  # even a scope at auto_merge

    def down(repo: str, n: int) -> dict:
        raise merge_trust.PrUnavailable("GitHub: URLError: timed out")

    monkeypatch.setattr("auditor.merge_trust.fetch_pr", down)
    body = _ask(client)
    assert body["level"] == "draft_pr" and body["may_merge"] is False and "fail closed" in body["reason"], body
    assert body["derived"]["paths"] is None
    # an old-style call with no PR number can't be derived either
    old = client.get("/audit/autonomy/decide", params={"repo": "demo", "agent": CC, "paths": "app/x.py"}).json()
    assert old["level"] == "draft_pr" and old["may_merge"] is False and "no pr=" in old["reason"], old
    assert set(old["ignored"]["params"]) == {"agent", "paths"}


def test_a_github_error_inside_the_client_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "o/demo")
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def boom(self, slug, number):
        raise OSError("connection refused")

    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub.pull", boom)
    with pytest.raises(merge_trust.PrUnavailable):
        merge_trust.fetch_pr("demo", 7)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "")
    with pytest.raises(merge_trust.PrUnavailable):
        merge_trust.fetch_pr("demo", 7)


def test_a_draft_pr_never_gets_auto_merge(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch, draft=True)
    _validated(tmp_path)
    _state(tmp_path, CC)
    body = _ask(client)
    assert body["level"] == "ready_pr" and body["may_merge"] is False and "draft" in body["reason"], body


# ── what validate_patch records ──────────────────────────────────────────────

def _resolved_pack(tmp_path: Path) -> None:
    write_pack(AgentCodingPack.from_dict({"work_item_id": "pack-demo-1", "kind": "nightly", "repo": {"name": "demo"},
                                          "narrative": {"title": "t"},
                                          "governance": {"finding_class": {"id": "ssrf"}}}), tmp_path)


@pytest.mark.parametrize("token_agent", [CC, ""])
def test_validate_patch_records_the_tokens_agent_never_the_requests(tmp_path: Path, monkeypatch,
                                                                    token_agent: str) -> None:
    monkeypatch.setattr(audit_api, "_output_dir", lambda: str(tmp_path))
    _resolved_pack(tmp_path)
    req = audit_api._ValidatePatchRequest(repo="demo", patch=FIX, pack_id="pack-demo-1", agent="spoofed:x")
    _, tok = action_log.new_request()
    try:
        action_log.set_caller("agent" if token_agent else "token", agent=token_agent, scope="work")
        audit_api._record_validated_change(req, {"passed": True, "base_sha": "abc"},
                                           [{"pack": {"id": "pack-demo-1", "updated": True, "status": "resolved"}}])
    finally:
        action_log.end_request(tok)
    [run] = merge_trust.matching(tmp_path, "demo", merge_trust.fingerprint(FIX))
    assert run["agent"] == token_agent and "spoofed" not in json.dumps(run)
    assert run["packs"] == [{"id": "pack-demo-1", "class": "ssrf"}]


def test_a_run_that_resolved_nothing_is_not_recorded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audit_api, "_output_dir", lambda: str(tmp_path))
    _resolved_pack(tmp_path)
    req = audit_api._ValidatePatchRequest(repo="demo", patch=FIX, pack_id="pack-demo-1")
    for response, status in (({"passed": True}, "unverified"), ({"passed": False}, "resolved")):
        audit_api._record_validated_change(req, response,
                                           [{"pack": {"id": "pack-demo-1", "updated": True, "status": status}}])
    assert not (tmp_path / merge_trust.RECORD_NAME).exists()


# ── shared-token runs (#503) ─────────────────────────────────────────────────

def test_an_agents_run_isnt_cancelled_by_a_shared_token_run_on_the_same_diff(
        client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    # #503: pack-loop PRs validated through an MCP connection that carried the shared token were "unknown", and
    # re-validating the same diff with the agent's token still was: the empty-agent run counted as a second agent.
    _pr(monkeypatch)
    _state(tmp_path, CC)
    _validated(tmp_path, agent="")
    _validated(tmp_path, agent=CC)
    body = _ask(client)
    assert body["derived"]["agent"] == CC and body["derived"]["problem"] == "", body
    assert body["may_merge"] is True, body


def test_a_pr_validated_only_with_the_shared_token_says_so(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _state(tmp_path, CC)
    _validated(tmp_path, agent="")
    body = _ask(client)
    assert body["derived"]["agent"] == "unknown" and body["may_merge"] is False, body
    assert body["derived"]["problem"] == merge_trust.SHARED_TOKEN_ONLY
    assert "AI_AUDIT_AGENT_TOKEN" in body["reason"]


def test_two_agents_on_one_diff_still_credit_neither(client, tmp_path: Path, merge_ceiling, monkeypatch) -> None:
    _pr(monkeypatch)
    _state(tmp_path, CC)
    _validated(tmp_path, agent=CC)
    _validated(tmp_path, agent="cursor")
    body = _ask(client)
    assert body["derived"]["agent"] == "unknown" and body["may_merge"] is False, body
    assert "2 different agents" in body["derived"]["problem"]
