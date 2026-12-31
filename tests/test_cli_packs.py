"""SSE parsing in ``ai-audit repair`` (``cli._run_repair``)."""
from __future__ import annotations

import pytest

import cli
from auditor import autonomy


def _stream(monkeypatch, lines: list[str]) -> None:
    import requests

    class _Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self) -> None:
            return None

        def iter_lines(self, decode_unicode: bool = True):
            yield from lines

    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp())


def test_event_name_does_not_leak_into_the_next_event(monkeypatch, capsys) -> None:
    _stream(monkeypatch, [
        "event: warning",
        'data: {"message": "soft"}',
        "",
        'data: {"final_patch": "patch-body", "applied": true, "branch": "fix/x"}',
        "",
    ])
    cli._run_repair(repo_name="argus-cortex", repair_compare_branch="dev", repair_api_url="http://rag.test")
    out = capsys.readouterr().out
    assert "Warning: soft" in out
    assert "Warning: None" not in out
    assert "Branch:        fix/x" in out and "--- Final patch ---" in out


def test_non_object_json_data_is_printed_not_fatal(monkeypatch, capsys) -> None:
    _stream(monkeypatch, [
        "data: [1, 2]",
        "",
        "data: 42",
        "",
        'data: {"message": "after"}',
        "",
    ])
    with pytest.raises(SystemExit, match="after"):
        cli._run_repair(repo_name="argus-cortex", repair_compare_branch="dev", repair_api_url="http://rag.test")
    out = capsys.readouterr().out
    assert "data: [1, 2]" in out and "data: 42" in out
    assert "Error: after" in out


def _complete(extra: str) -> list[str]:
    return ["event: complete", 'data: {"final_patch": "p", ' + extra + "}", ""]


@pytest.mark.parametrize("flags,lines,said", [
    ([], ["event: error", 'data: {"message": "model unreachable"}', ""], "model unreachable"),
    ([], ["event: started", 'data: {"job_id": "repair-1"}', ""], "without a final result"),
    (["--apply"], _complete('"applied": false, "error": "No patch passed validation"'), "No patch passed"),
    (["--apply", "--commit"], _complete('"applied": true, "commit_sha": ""'), "nothing was committed"),
    (["--apply", "--push"], _complete('"applied": true, "commit_sha": "abc", "git_error": "push failed"'),
     "push failed"),
])
def test_a_failed_repair_run_exits_non_zero(monkeypatch, flags, lines, said) -> None:
    _stream(monkeypatch, lines)
    monkeypatch.setenv("RAG_CHAT_API_KEY", "rk")
    monkeypatch.setattr(cli, "enforce_role", lambda token, role, ctx: None)
    monkeypatch.setattr(autonomy, "decide", lambda *a, **k: autonomy.Decision("merge", "test", "unit", True))
    monkeypatch.setattr("sys.argv", ["ai-audit", "repair", "--repo", "argus-cortex", "--compare-branch", "dev",
                                     "--repair-api-url", "https://rag.test", "--mode", "auto_fix", *flags])
    with pytest.raises(SystemExit, match=said):
        cli.main()


@pytest.mark.parametrize("flags", [[], ["--apply", "--push"]])
def test_a_repair_run_that_did_what_was_asked_returns(monkeypatch, flags) -> None:
    _stream(monkeypatch, _complete('"applied": true, "commit_sha": "abc", "git_error": "", "error": ""'))
    monkeypatch.setenv("RAG_CHAT_API_KEY", "rk")
    monkeypatch.setattr(cli, "enforce_role", lambda token, role, ctx: None)
    monkeypatch.setattr(autonomy, "decide", lambda *a, **k: autonomy.Decision("merge", "test", "unit", True))
    monkeypatch.setattr("sys.argv", ["ai-audit", "repair", "--repo", "argus-cortex", "--compare-branch", "dev",
                                     "--repair-api-url", "https://rag.test", "--mode", "auto_fix", *flags])
    cli.main()
