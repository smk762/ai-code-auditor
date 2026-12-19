"""A session's conversation is kept for replay (auditor/session_archive.py): screened, private, and never in the way."""
from __future__ import annotations

import gzip
import json
import stat
from pathlib import Path

import pytest

from auditor import agent_box, fix_loop, pack_loop, secret_screen, session_archive
from tests.test_agent_box import _boxed_pick

SID = "abcdef12-3456"
GITHUB = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dF3hJ5"


def _read(path: Path) -> list:
    return [json.loads(ln) for ln in gzip.decompress(path.read_bytes()).decode().splitlines()]


def _box_transcript(box, rows) -> None:
    d = box.state / "projects" / "-work"
    d.mkdir(parents=True)
    (d / f"{SID}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.mark.parametrize("sid", [SID, ""])  # "": a timeout gives no session id
def test_a_boxed_sessions_transcript_outlives_its_box(tmp_path, monkeypatch, sid) -> None:
    box_dir = tmp_path / "box"
    real = agent_box.discard

    def session(_bin, _prompt, _cwd, *, box=None, **_k):
        _box_transcript(box, [{"type": "user", "message": {"content": "fix it"}}])
        return {"num_turns": 2, "result": "RESULT: resolved", "session_id": sid,
                "modelUsage": {"claude-opus-5-5": {"inputTokens": 1}}}

    o, box, calls = _boxed_pick(tmp_path, monkeypatch, pr_url="https://github.com/o/r/pull/1", session=session)
    assert calls["discard"] == [box]
    real(box, run=lambda *_a, **_k: None)
    assert not box_dir.exists()
    assert o.transcript == f"{SID}.jsonl.gz" and o.served_models == ["claude-opus-5-5"]
    assert o.prompt_sha == session_archive.prompt_sha(pack_loop.BOX_NOTE, pack_loop.PREAMBLE)
    assert o.harness_commit == session_archive.harness_commit()
    assert _read(tmp_path / "pack_loop" / "transcripts" / o.transcript)[0]["message"]["content"] == "fix it"


def test_a_kept_transcript_holds_no_credential_and_is_private(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "own-provider-key-value")
    store = tmp_path / "sessions.yaml"
    store.write_text("sessions: {'a:b': session-token-value}\n")
    monkeypatch.setenv("AI_AUDIT_AGENT_SESSION_TOKENS", str(store))
    src = tmp_path / f"{SID}.jsonl"
    src.write_text(json.dumps({"message": {"content": [
        {"type": "thinking", "thinking": f"the key is {GITHUB}"},
        {"type": "tool_result", "content": "env: own-provider-key-value session-token-value"}]}})
        + f'\n{{"cut mid-write {GITHUB}')
    name = session_archive.save_transcript(tmp_path / "out", src)
    path = tmp_path / "out" / "pack_loop" / "transcripts" / name
    text = gzip.decompress(path.read_bytes()).decode()
    for secret in (GITHUB, "own-provider-key-value", "session-token-value"):
        assert secret not in text
    assert "the key is <secret:" in text and "cut mid-write" in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_what_cant_be_screened_or_is_too_big_is_not_kept_and_never_raises(tmp_path, monkeypatch) -> None:
    src = tmp_path / f"{SID}.jsonl"
    src.write_text('{"a": "b"}\n')
    monkeypatch.setattr(session_archive, "MAX_BYTES", 5)
    assert session_archive.save_transcript(tmp_path / "out", src) == ""
    monkeypatch.undo()

    def down(*_a, **_k):
        raise secret_screen.ScreenUnavailable("no detector")

    monkeypatch.setattr(secret_screen, "screen_text", down)
    assert session_archive.save_transcript(tmp_path / "out", src) == ""
    assert session_archive.save_chat(tmp_path / "out", "fl-1", {"messages": ["x"]}) == ""
    assert session_archive.save_transcript(tmp_path / "out", tmp_path / "gone.jsonl") == ""
    assert not list((tmp_path / "out").rglob("*.gz"))


def test_the_prompt_version_changes_with_the_template_and_not_with_the_pack() -> None:
    sha = session_archive.prompt_sha
    assert sha(fix_loop.SYSTEM, "[]") == sha(fix_loop.SYSTEM, "[]") != sha(fix_loop.SYSTEM + " ", "[]")
    assert sha("ab", "c") != sha("a", "bc")
