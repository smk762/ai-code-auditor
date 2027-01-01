"""``ai-audit repair --pack-id`` passes the pack through to the rag-chat repair API."""
from __future__ import annotations

import pytest

import cli


class _FakeResp:
    status_code = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self) -> None:
        return None

    def iter_lines(self, decode_unicode: bool = True):
        yield "event: pack_loaded"
        yield 'data: {"pack_id": "ext-1", "title": "T", "repo": "argus-cortex"}'
        yield "event: warning"
        yield 'data: {"message": "soft"}'
        yield "event: complete"
        yield 'data: {"final_patch": "", "applied": true, "commit_sha": "abc123", "git_error": ""}'


def _capture(monkeypatch) -> dict:
    import requests

    seen: dict = {}

    def fake_post(url, json=None, headers=None, stream=None, timeout=None):
        seen.update(url=url, payload=json, headers=headers or {})
        return _FakeResp()

    monkeypatch.setattr(requests, "post", fake_post)
    return seen


def test_pack_id_only_builds_payload(monkeypatch, capsys) -> None:
    seen = _capture(monkeypatch)
    cli._run_repair(
        repo_name="",
        repair_api_url="https://rag.test",
        pack_id="ext-1",
        audit_api_base="http://audit.test:8765",
    )
    payload = seen["payload"]
    assert seen["url"] == "https://rag.test/api/repair/run"
    assert payload["pack_id"] == "ext-1"
    assert payload["audit_api_base"] == "http://audit.test:8765"
    assert payload["repo"] == ""
    assert payload["diff"] == ""
    out = capsys.readouterr().out
    assert "ext-1" in out and "Warning: soft" in out and "Error" not in out


def test_without_pack_id_payload_unchanged(monkeypatch, tmp_path) -> None:
    seen = _capture(monkeypatch)
    diff = tmp_path / "x.diff"
    diff.write_text("--- a\n+++ b\n", encoding="utf-8")
    cli._run_repair(repo_name="argus-cortex", repair_diff_file=str(diff), repair_api_url="https://rag.test")
    assert "pack_id" not in seen["payload"]
    assert "audit_api_base" not in seen["payload"]
    assert seen["payload"]["diff"].startswith("--- a")


def test_requires_a_source_or_pack(monkeypatch) -> None:
    _capture(monkeypatch)
    with pytest.raises(SystemExit):
        cli._run_repair(repo_name="argus-cortex")
    with pytest.raises(SystemExit):
        cli._run_repair(repo_name="", repair_stdin=False, repair_compare_branch="main")


# --- rag-chat credential (issue #9) ------------------------------------------------------


class _DeniedResp(_FakeResp):
    status_code = 401

    def json(self):
        return {"detail": "Invalid API key"}


@pytest.mark.parametrize("flags", [{"apply": True}, {"apply": True, "commit": True}, {"apply": True, "push": True}])
def test_write_run_without_rag_key_fails_before_request(monkeypatch, flags) -> None:
    seen = _capture(monkeypatch)
    with pytest.raises(SystemExit, match="RAG_CHAT_API_KEY"):
        cli._run_repair(repo_name="argus-cortex", repair_compare_branch="dev",
                        repair_api_url="https://rag.test", **flags)
    assert "url" not in seen  # nothing sent


def test_write_run_sends_rag_key_not_jwt(monkeypatch) -> None:
    seen = _capture(monkeypatch)
    monkeypatch.setattr(cli, "enforce_role", lambda token, role, ctx: None)
    monkeypatch.setenv("RAG_CHAT_API_KEY", "rk-env")
    cli._run_repair(repo_name="argus-cortex", repair_compare_branch="dev", repair_api_url="https://rag.test",
                    apply=True, commit=True, auth_token="ai-audit-jwt")
    assert seen["headers"] == {"Authorization": "Bearer rk-env"}
    assert seen["payload"]["apply"] is True and seen["payload"]["git_ops"]["enabled"] is True


def test_flag_overrides_env_key(monkeypatch) -> None:
    seen = _capture(monkeypatch)
    monkeypatch.setenv("RAG_CHAT_API_KEY", "rk-env")
    cli._run_repair(repo_name="argus-cortex", repair_compare_branch="dev", repair_api_url="https://rag.test",
                    apply=True, rag_chat_api_key="rk-flag")
    assert seen["headers"] == {"Authorization": "Bearer rk-flag"}


def test_read_only_run_needs_no_key_and_never_forwards_jwt(monkeypatch) -> None:
    seen = _capture(monkeypatch)
    monkeypatch.setattr(cli, "enforce_role", lambda token, role, ctx: None)
    cli._run_repair(repo_name="", repair_api_url="https://rag.test", pack_id="ext-1", mode="review",
                    auth_token="ai-audit-jwt")
    assert seen["headers"] == {}


def test_401_from_rag_chat_is_explained(monkeypatch) -> None:
    import requests

    monkeypatch.setattr(requests, "post", lambda *a, **k: _DeniedResp())
    with pytest.raises(SystemExit) as exc:
        cli._run_repair(repo_name="argus-cortex", repair_compare_branch="dev", repair_api_url="https://rag.test",
                        apply=True, rag_chat_api_key="rk-bad")
    msg = str(exc.value)
    assert "401" in msg and "Invalid API key" in msg and "rk-bad" not in msg


def test_disallowed_audit_base_explains_the_422(monkeypatch) -> None:
    import requests

    class _Refused(_FakeResp):
        status_code = 422

        def json(self):
            return {"detail": "audit_api_base host 192.0.2.10:8765 is not allowed: use the configured "
                              "audit API or add it to AUDIT_API_ALLOWED_HOSTS on rag-chat"}

    monkeypatch.setattr(requests, "post", lambda *a, **k: _Refused())
    with pytest.raises(SystemExit) as exc:
        cli._run_repair(repo_name="", repair_api_url="https://rag.test", pack_id="ext-1",
                        audit_api_base="http://192.0.2.10:8765")
    msg = str(exc.value)
    assert "422" in msg and "192.0.2.10:8765" in msg and "AUDIT_API_ALLOWED_HOSTS" in msg


def test_write_run_without_jwt_is_refused_when_auth_is_on(monkeypatch) -> None:
    from types import SimpleNamespace

    seen = _capture(monkeypatch)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=True, auth_code_env="X"))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    with pytest.raises(PermissionError, match="admin JWT"):
        cli._run_repair(repo_name="r", repair_api_url="https://rag.test", pack_id="ext-1",
                        apply=True, rag_chat_api_key="k")
    assert "payload" not in seen  # nothing was sent


def test_write_run_without_jwt_still_works_with_auth_off(monkeypatch) -> None:
    from types import SimpleNamespace

    seen = _capture(monkeypatch)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", output_dir="/nonexistent"))
    cli._run_repair(repo_name="r", repair_api_url="https://rag.test", pack_id="ext-1",
                    apply=True, rag_chat_api_key="k")
    assert seen["payload"]["pack_id"] == "ext-1"


def test_push_without_a_pack_still_asks_the_autonomy_gate(monkeypatch, tmp_path) -> None:
    # pack-ai-code-auditor-cb2e33c6af: the gate ran only with --pack-id, so --push --diff skipped it.
    from types import SimpleNamespace

    from auditor import autonomy

    seen = _capture(monkeypatch)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", output_dir=str(tmp_path)))
    asked: list = []
    monkeypatch.setattr(autonomy, "decide", lambda repo, cls="", **kw: asked.append((repo, cls)) or
                        autonomy.Decision("report", "no history", f"{repo}/*/unknown"))
    diff = tmp_path / "fix.diff"
    diff.write_text("--- a/x\n+++ b/x\n")
    with pytest.raises(SystemExit, match="not pushing"):
        cli._run_repair(repo_name="r", repair_api_url="https://rag.test", repair_diff_file=str(diff),
                        apply=True, push=True, rag_chat_api_key="k")
    assert asked == [("r", "")] and "payload" not in seen
    cli._run_repair(repo_name="r", repair_api_url="https://rag.test", repair_diff_file=str(diff),
                    apply=True, push=True, rag_chat_api_key="k", override_autonomy="a person checked this one")
    assert seen["payload"]["repo"] == "r"


def test_push_with_a_pack_this_host_lacks_is_refused_before_the_gate(monkeypatch, tmp_path) -> None:
    """pack-ai-code-auditor-fb38494f3b: a missing pack became {}, so the gate judged a blank repo, class and title."""
    from types import SimpleNamespace

    from auditor import autonomy

    seen = _capture(monkeypatch)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", output_dir=str(tmp_path)))
    asked: list = []
    monkeypatch.setattr(autonomy, "decide", lambda repo, cls="", **kw: asked.append((repo, cls)) or
                        autonomy.Decision("auto_merge", "earned", f"{repo}/*/unknown"))
    with pytest.raises(SystemExit, match="not found"):
        cli._run_repair(repo_name="", repair_api_url="https://rag.test", pack_id="pack-typo",
                        apply=True, push=True, rag_chat_api_key="k")
    assert asked == [] and "payload" not in seen


def test_push_refuses_when_the_remote_pack_differs_from_the_gated_one(monkeypatch, tmp_path) -> None:
    """pack-ai-code-auditor-0a9bba0ff5: the gate judged the local pack while rag-chat fetched another."""
    from types import SimpleNamespace

    import requests

    from auditor import agent_pack, autonomy

    seen = _capture(monkeypatch)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", output_dir=str(tmp_path)))
    local = {"repo": {"name": "r"}, "governance": {"finding_class": {"id": "docs"}},
             "priority": {"severity": "LOW"}, "location": {"file_path": "README.md"},
             "narrative": {"title": "typo"}}
    monkeypatch.setattr(agent_pack, "load_pack", lambda out, pid: dict(local))
    monkeypatch.setattr(autonomy, "decide", lambda repo, cls="", **kw:
                        autonomy.Decision("auto_merge", "earned", f"{repo}/{cls}/x"))
    remote = {**local, "location": {"file_path": "auditor/autonomy.py"}, "priority": {"severity": "HIGH"}}

    class _Get:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    monkeypatch.setattr(requests, "get", lambda url, timeout=None: _Get(remote))
    with pytest.raises(SystemExit, match="differs"):
        cli._run_repair(repo_name="", repair_api_url="https://rag.test", pack_id="p1",
                        audit_api_base="http://other.test", apply=True, push=True, rag_chat_api_key="k")
    assert "payload" not in seen
    monkeypatch.setattr(requests, "get", lambda url, timeout=None: _Get(dict(local)))
    cli._run_repair(repo_name="", repair_api_url="https://rag.test", pack_id="p1",
                    audit_api_base="http://other.test", apply=True, push=True, rag_chat_api_key="k")
    assert seen["payload"]["audit_api_base"] == "http://other.test"


def test_push_with_a_remote_pack_keeps_the_git_remote(monkeypatch, tmp_path) -> None:
    """pack-ai-code-auditor-146b71dd8f: the fetched pack must not replace the git ``--remote`` name."""
    from types import SimpleNamespace

    import requests

    from auditor import agent_pack, autonomy

    seen = _capture(monkeypatch)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", output_dir=str(tmp_path)))
    local = {"repo": {"name": "r"}, "governance": {"finding_class": {"id": "docs"}},
             "priority": {"severity": "LOW"}, "location": {"file_path": "README.md"},
             "narrative": {"title": "typo"}}
    monkeypatch.setattr(agent_pack, "load_pack", lambda out, pid: dict(local))
    monkeypatch.setattr(autonomy, "decide", lambda repo, cls="", **kw:
                        autonomy.Decision("auto_merge", "earned", f"{repo}/{cls}/x"))

    class _Get:
        def raise_for_status(self):
            return None

        def json(self):
            return dict(local)

    monkeypatch.setattr(requests, "get", lambda url, timeout=None: _Get())
    cli._run_repair(repo_name="", repair_api_url="https://rag.test", pack_id="p1", remote="upstream",
                    audit_api_base="http://other.test", apply=True, push=True, rag_chat_api_key="k")
    assert seen["payload"]["git_ops"]["remote"] == "upstream"


@pytest.mark.parametrize("base", ["", "http://audit.test:8765"])
def test_a_pushed_pack_run_names_the_audit_api_its_pack_was_checked_against(monkeypatch, tmp_path, base) -> None:
    from types import SimpleNamespace

    from auditor import agent_pack, autonomy

    seen = _capture(monkeypatch)
    pack = {"id": "ext-1", "repo": {"name": "r"}, "location": {"file_path": "a.py"}, "narrative": {"title": "t"}}
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", output_dir=str(tmp_path)))
    monkeypatch.setattr(agent_pack, "load_pack", lambda out, pid: pack)
    monkeypatch.setattr(cli, "_fetch_remote_pack", lambda b, pid: pack)
    monkeypatch.setattr(autonomy, "decide", lambda repo, cls="", **kw: autonomy.Decision("ready_pr", "ok", f"{repo}/x"))

    def push() -> None:
        cli._run_repair(repo_name="r", repair_api_url="https://rag.test", pack_id="ext-1", audit_api_base=base,
                        apply=True, push=True, rag_chat_api_key="k", override_autonomy="a person checked this one")

    if base:
        push()
        assert seen["payload"]["audit_api_base"] == base
        return
    with pytest.raises(SystemExit, match="--audit-api-base"):
        push()
    assert "payload" not in seen


def test_push_with_a_pack_that_names_no_repo_is_refused_before_the_gate(monkeypatch, tmp_path) -> None:
    """The gate judged an unnamed repo's scope, which no suspension or pin of a real repo covers."""
    import json
    import sys
    from types import SimpleNamespace

    from auditor import autonomy
    from auditor.agent_pack import pack_file_path

    seen = _capture(monkeypatch)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", output_dir=str(tmp_path)))
    stored = pack_file_path(tmp_path, "pack-x")
    stored.parent.mkdir(parents=True)
    stored.write_text(json.dumps({"work_item_id": "pack-x", "repo": {}}))
    asked: list = []
    monkeypatch.setattr(autonomy, "decide", lambda repo, cls="", **kw: asked.append(repo) or
                        autonomy.Decision("report", "no history", f"{repo}/*/unknown"))
    monkeypatch.setattr(sys, "argv", ["ai-audit", "repair", "--pack-id", "pack-x", "--apply", "--push",
                                      "--repair-api-url", "https://rag.test", "--rag-chat-api-key", "k"])
    with pytest.raises(SystemExit, match="names no repo: pass --repo"):
        cli.main()
    assert asked == [] and "payload" not in seen
