"""A session's conversation is kept for replay (auditor/session_archive.py): screened, private, and never in the way."""
from __future__ import annotations

import dataclasses
import gzip
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import (
    agent_box,
    agent_tokens,
    fix_loop,
    pack_loop,
    secret_screen,
    session_archive,
)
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


def test_every_credential_a_session_inherits_is_removed(tmp_path, monkeypatch) -> None:
    other = agent_tokens.TOKEN_PREFIX + "Zz9-" * 10 + "abc"  # another agent's, from the suite file: in no variable here
    monkeypatch.setenv("AI_AUDIT_MERGE_WEBHOOK_SECRET", "webhook-secret-value")
    assert "AI_AUDIT_MERGE_WEBHOOK_SECRET" in pack_loop.session_env()
    src = tmp_path / f"{SID}.jsonl"
    src.write_text(json.dumps({"content": f"webhook-secret-value {other}"}) + "\n")
    name = session_archive.save_transcript(tmp_path / "out", src)
    own = session_archive.OWN_SECRET
    assert _read(tmp_path / "out" / "pack_loop" / "transcripts" / name) == [{"content": f"{own} {own}"}]


@pytest.mark.parametrize("password", ["db%40pass-value", 'db"pass\\value'])
def test_a_credential_printed_outside_its_own_form_is_removed(tmp_path, monkeypatch, password) -> None:
    monkeypatch.setenv("DATABASE_URL", f"postgresql://auditor:{password}@db.example:5433/audit")
    monkeypatch.setenv("REDIS_URL", "redis://postgres:postgres@cache.example:6379/0")  # a stand-in, not a value
    plain = password.replace("%40", "@")
    src = tmp_path / f"{SID}.jsonl"
    src.write_text(json.dumps({"a": f"password={plain}", "b": json.dumps({"pw": plain}), "c": "postgres"}) + "\n")
    name = session_archive.save_transcript(tmp_path / "out", src)
    own = session_archive.OWN_SECRET
    assert _read(tmp_path / "out" / "pack_loop" / "transcripts" / name) == [
        {"a": f"password={own}", "b": json.dumps({"pw": own}), "c": "postgres"}]


def test_a_private_key_in_an_edits_diff_lines_is_removed(tmp_path) -> None:
    body = [f"MIIEvQIBADANBgkqhkiG9w0BAQEFAASC{i:02d}" + "Ab3/" * 7 for i in range(6)]
    pem = ["-----BEGIN PRIVATE KEY-----", *body, "-----END PRIVATE KEY-----"]
    src = tmp_path / f"{SID}.jsonl"
    src.write_text(json.dumps({"lines": [" a = 1", *(f"-{ln}" for ln in pem), "+b = 2"], "two": ["x\ny", "z"]}) + "\n")
    name = session_archive.save_transcript(tmp_path / "out", src)
    row = _read(tmp_path / "out" / "pack_loop" / "transcripts" / name)[0]
    assert not any(ln in json.dumps(row) for ln in body)
    assert row["lines"][0] == " a = 1" and row["lines"][-1] == "+b = 2" and len(row["lines"]) == len(pem) + 2
    assert row["two"] == ["x\ny", "z"]


def test_half_a_surrogate_pair_doesnt_lose_the_conversation(tmp_path) -> None:
    src = tmp_path / f"{SID}.jsonl"
    src.write_text('{"a": "cut \\ud83d", "b": "\\\\ é"}\n')
    out = tmp_path / "out" / "pack_loop" / "transcripts"
    row = {"a": "cut \ud83d", "b": "\\ é"}
    assert _read(out / session_archive.save_transcript(tmp_path / "out", src)) == [row]
    assert _read(out / session_archive.save_chat(tmp_path / "out", "fl-1", row)) == [row]


def test_a_sessions_subagents_are_kept_with_it_and_a_symlink_is_not_read(tmp_path) -> None:
    src = tmp_path / f"{SID}.jsonl"
    src.write_text('{"n": 1}')
    subs = tmp_path / SID / "subagents"
    subs.mkdir(parents=True)
    (subs / "agent-a.jsonl").write_text('{"n": 2, "agentId": "a"}\n')
    (tmp_path / "other.jsonl").write_text('{"n": 3}\n')
    (subs / "agent-b.jsonl").symlink_to(tmp_path / "other.jsonl")
    name = session_archive.save_transcript(tmp_path / "out", src)
    assert [r["n"] for r in _read(tmp_path / "out" / "pack_loop" / "transcripts" / name)] == [1, 2]


def test_a_killed_runs_box_is_swept_only_after_its_conversation_is_kept(tmp_path, monkeypatch) -> None:
    box = agent_box.Box(name="old", dir=tmp_path / "boxes" / "old", branch="", slug="")
    _box_transcript(box, [{"n": 1}])
    (box.state / "projects" / "-work" / "fedcba98-7654.jsonl").write_text('{"n": 2}\n')  # it started claude itself
    os.utime(box.dir, (1, 1))
    cfg = dataclasses.replace(agent_box.load_config(), root=str(tmp_path / "boxes"))
    out = tmp_path / "out"
    monkeypatch.setattr(pack_loop.work, "_index_entries", lambda _o: [{"id": "pack-x"}])
    monkeypatch.setattr(pack_loop, "select", lambda *_a, **_k: ([], {}))
    monkeypatch.setattr(agent_box, "load_config", lambda *_a: cfg)
    monkeypatch.setattr(agent_box, "wanted", lambda *_a: True)
    monkeypatch.setattr(agent_box, "_docker", lambda *_a, **_k: SimpleNamespace(stdout=""))
    pack_loop.run(out, api=None, binary="claude", limit=0, budget_usd=0, per_pack_usd=0, recover_map={},
                  ci=lambda *_a, **_k: [], month_left=lambda: 0.0)
    assert not box.dir.exists()
    assert _read(out / "pack_loop" / "transcripts" / f"{SID}.jsonl.gz") == [{"n": 1}]
    assert _read(out / "pack_loop" / "transcripts" / "fedcba98-7654.jsonl.gz") == [{"n": 2}]


def test_the_screen_never_holds_the_loop(tmp_path, monkeypatch) -> None:
    src = tmp_path / f"{SID}.jsonl"
    src.write_text(json.dumps({"a": "eyJ" * 70_000, "b": "kept"}) + "\n")  # 30 s in the JWT pattern
    name = session_archive.save_transcript(tmp_path / "out", src)
    row = _read(tmp_path / "out" / "pack_loop" / "transcripts" / name)[0]
    assert row == {"a": "<not kept: a string of 210000 characters>", "b": "kept"}
    monkeypatch.setattr(session_archive, "SCREEN_S", -1.0)
    assert session_archive.save_transcript(tmp_path / "late", src) == ""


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
