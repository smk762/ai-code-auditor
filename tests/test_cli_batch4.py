"""``ai-audit eval trust`` output and the CLI role gate (``cli._enforce_cli_role``)."""
from __future__ import annotations

import os
import json
import sys
from types import SimpleNamespace

import pytest

import cli


def _gate(**kw):
    g = {"id": "g", "value": 0.5, "threshold": 0.9, "op": ">=", "n": 10, "min_n": 5,
         "status": "fail", "issue": 1, "note": ""}
    return {**g, **kw}


def _report(gates):
    return {"gates": gates,
            "summary": {"pass": 0, "fail": len(gates), "insufficient": 0, "pending": 0},
            "exit": {"gates_two_weeks": {"met": False},
                     "metrics_four_weeks": {"met": False, "note": "n/a"}, "met": False}}


def _eval_args(**kw):
    return SimpleNamespace(**{"seeded": False, "repos": "", "json": False, "no_record": True, **kw})


def _patch_eval(monkeypatch, tmp_path, rep):
    from auditor import eval_seeded, trust_eval

    monkeypatch.setattr(cli, "_output_dir_default", lambda: str(tmp_path))
    monkeypatch.setattr(trust_eval, "evaluate", lambda out, record=True: rep)
    monkeypatch.setattr(eval_seeded, "run", lambda out, repos=None: {
        "fix": {"detected": 3, "n": 4}, "control": {"wrongly_accepted": 0, "n": 4},
        "repos_with_scenarios": ["r1"], "seconds": 1})


def test_seeded_json_output_stays_one_json_document(monkeypatch, tmp_path, capsys) -> None:
    _patch_eval(monkeypatch, tmp_path, _report([_gate()]))
    cli._run_eval_trust(_eval_args(seeded=True, json=True))
    out = capsys.readouterr()
    payload = json.loads(out.out)  # raised before: the summary line came first
    assert payload["seeded"]["fix"]["detected"] == 3
    assert "seeded eval: 3/4" in out.err


def test_seeded_summary_is_on_stdout_without_json(monkeypatch, tmp_path, capsys) -> None:
    _patch_eval(monkeypatch, tmp_path, _report([_gate()]))
    cli._run_eval_trust(_eval_args(seeded=True))
    assert "seeded eval: 3/4" in capsys.readouterr().out


def test_count_threshold_is_not_shown_as_a_percentage(monkeypatch, tmp_path, capsys) -> None:
    _patch_eval(monkeypatch, tmp_path, _report([_gate(id="count", value=3, threshold=5),
                                                _gate(id="ratio", value=0.5, threshold=0.9)]))
    cli._run_eval_trust(_eval_args())
    lines = {ln.split()[1]: ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("FAIL")}
    assert ">= 5 " in lines["count"] and "500%" not in lines["count"]
    assert ">= 90%" in lines["ratio"]


# --- role gate --------------------------------------------------------------------------------

def _main(monkeypatch, argv, *, auth_mode):
    ran = []
    monkeypatch.setattr(sys, "argv", ["ai-audit", *argv])
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=auth_mode, auth_code_env="X", repos=[]))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(cli, "run_repo_audit", lambda: ran.append("repo-run"))
    monkeypatch.setattr(cli, "run_benchmark", lambda *a, **k: ran.append("qa"))
    return ran


def test_repo_run_without_jwt_is_refused_when_auth_is_on(monkeypatch) -> None:
    ran = _main(monkeypatch, ["repo-run"], auth_mode=True)
    with pytest.raises(PermissionError, match="admin JWT"):
        cli.main()
    assert ran == []


def test_repo_run_without_jwt_still_runs_with_auth_off(monkeypatch) -> None:
    # The host default: nightly timers run `ai-audit repo-run` with no JWT.
    ran = _main(monkeypatch, ["repo-run"], auth_mode=False)
    cli.main()
    assert ran == ["repo-run"]


def test_repo_run_hands_the_flag_jwt_to_the_pipeline(monkeypatch) -> None:
    # The pipeline re-checks the admin JWT from AI_AUDIT_AUTH_TOKEN; a token given only as --auth-token must reach it.
    seen = []
    monkeypatch.setattr(cli, "enforce_role", lambda tok, role, action: None)
    ran = _main(monkeypatch, ["repo-run", "--auth-token", "flag-jwt"], auth_mode=True)
    monkeypatch.setattr(cli, "run_repo_audit", lambda: seen.append(os.environ.get("AI_AUDIT_AUTH_TOKEN")))
    cli.main()
    assert ran == [] and seen == ["flag-jwt"]


def test_qa_benchmark_without_jwt_is_refused_when_auth_is_on(monkeypatch) -> None:
    ran = _main(monkeypatch, ["qa-benchmark"], auth_mode=True)
    with pytest.raises(PermissionError, match="analyst JWT"):
        cli.main()
    assert ran == []


def test_a_given_jwt_is_always_role_checked(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(cli, "enforce_role", lambda tok, role, action: seen.append((tok, role, action)))
    cli._enforce_cli_role(SimpleNamespace(auth_mode=False), "tok", "admin", "cli:x")
    assert seen == [("tok", "admin", "cli:x")]


def test_read_only_repair_without_jwt_is_refused_when_auth_is_on(monkeypatch) -> None:
    import requests

    sent = []
    monkeypatch.setattr(requests, "post", lambda *a, **k: sent.append(k))
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=True, auth_code_env="X"))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    with pytest.raises(PermissionError, match="analyst JWT"):
        cli._run_repair(repo_name="r", repair_api_url="http://rag.test", pack_id="ext-1")
    assert sent == []


@pytest.mark.parametrize("argv", [
    ["packs", "--set-status", "resolved", "--id", "p1"],
    ["packs", "--gc"],
    ["packs", "--dedupe"],
    ["packs", "--reindex"],
])
def test_mutating_packs_ops_without_jwt_are_refused_when_auth_is_on(monkeypatch, tmp_path, argv) -> None:
    from auditor import agent_pack, pack_gc

    wrote = []
    _main(monkeypatch, argv, auth_mode=True)
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=True, auth_code_env="X", repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr(agent_pack, "update_pack_status", lambda *a, **k: wrote.append(a))
    monkeypatch.setattr(agent_pack, "dedupe_packs", lambda *a, **k: wrote.append(a))
    monkeypatch.setattr(agent_pack, "rebuild_index", lambda *a, **k: wrote.append(a))
    monkeypatch.setattr(pack_gc, "run", lambda *a, **k: wrote.append(a))
    with pytest.raises(PermissionError, match="admin JWT"):
        cli.main()
    assert wrote == []


def test_mutating_packs_ops_are_role_checked_when_a_jwt_is_given(monkeypatch, tmp_path) -> None:
    from auditor import agent_pack

    seen = []
    _main(monkeypatch, ["packs", "--set-status", "resolved", "--id", "p1"], auth_mode=False)
    monkeypatch.setenv("AI_AUDIT_AUTH_TOKEN", "tok")
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=False, auth_code_env="X", repos=[], output_dir=str(tmp_path)))

    def refuse(tok, role, action):
        seen.append((role, action))
        raise PermissionError("low role")

    monkeypatch.setattr(cli, "enforce_role", refuse)
    monkeypatch.setattr(agent_pack, "update_pack_status", lambda *a, **k: pytest.fail("pack written"))
    with pytest.raises(PermissionError):
        cli.main()
    assert seen == [("admin", "cli:packs")]


def test_dry_run_and_reads_of_packs_need_no_jwt(monkeypatch, tmp_path) -> None:
    from auditor import pack_gc

    ran = []
    _main(monkeypatch, ["packs", "--gc", "--dry-run", "--json"], auth_mode=True)
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=True, auth_code_env="X", repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr(pack_gc, "run", lambda *a, **k: ran.append(k["dry_run"]) or {})
    cli.main()
    assert ran == [True]


def test_approve_extraction_of_an_unknown_candidate_exits_cleanly(monkeypatch, tmp_path) -> None:
    """pack-ai-code-auditor-90f60e2b65: an unknown id raised ValueError (a traceback) where every other
    not-found path in main() exits with a message."""
    _main(monkeypatch, ["approve-extraction", "--candidate-id", "no-such-id"], auth_mode=False)
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=False, auth_code_env="X", repos=[], output_dir=str(tmp_path)))
    with pytest.raises(SystemExit, match="Candidate id not found: no-such-id"):
        cli.main()


@pytest.mark.parametrize("run", ["diff_audit", "ask"])
def test_analyst_reads_without_jwt_are_refused_when_auth_is_on(monkeypatch, run) -> None:
    # pack-ai-code-auditor-ad98604bcf: an unset AI_AUDIT_AUTH_TOKEN skipped the role check.
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=True, auth_code_env="X", repos=[]))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(cli, "EmbeddingIndex", lambda *a, **k: pytest.fail("ran past the gate"))
    with pytest.raises(PermissionError, match="analyst JWT"):
        if run == "diff_audit":
            cli._run_diff_audit(repo_name="r")
        else:
            cli._run_ask("q")


def test_post_merge_refresh_caps_oversized_response(monkeypatch) -> None:
    """pack-ai-code-auditor-1746b7f689: _post_merge_refresh must bound bytes read from /audit/merge."""
    from auditor import http_open

    huge = b'{"ok": true, "pad": "' + b"a" * (10 * 1024 * 1024 + 64) + b'"}'
    seen_args: list[int | None] = []

    class _HugeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n: int | None = None) -> bytes:
            seen_args.append(n)
            return huge if n is None or n < 0 else huge[:n]

    monkeypatch.setattr(http_open, "urlopen", lambda req, timeout=30: _HugeResp())
    with pytest.raises(ValueError, match="exceeded"):
        cli._post_merge_refresh("http://127.0.0.1:8765", {"repo": "r"})
    assert seen_args and seen_args[0] is not None and seen_args[0] > 0


def test_merge_refresh_schedule_caps_the_api_response(monkeypatch) -> None:
    # pack-ai-code-auditor-1746b7f689: merge-refresh --schedule must bound bytes read from /audit/merge.
    from auditor import http_open

    huge = b'{"ok": true, "pad": "' + b"a" * (10 * 1024 * 1024 + 64) + b'"}'
    seen: list[int | None] = []

    class _Huge:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n: int | None = None) -> bytes:
            seen.append(n)
            return huge if n is None or n < 0 else huge[:n]

    monkeypatch.setattr(sys, "argv",
                        ["ai-audit", "merge-refresh", "--repo", "r", "--schedule",
                         "--api-base", "http://127.0.0.1:8765"])
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", repos=[]))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(http_open, "urlopen", lambda req, timeout=30: _Huge())
    with pytest.raises(ValueError, match="exceeded"):
        cli.main()
    assert seen and seen[0] is not None and seen[0] > 0
