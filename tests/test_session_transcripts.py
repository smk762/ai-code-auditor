"""Pack-loop transcripts are kept, screened, and never read through a box's links (auditor/session_transcripts.py)."""
from __future__ import annotations

import gzip
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from auditor import agent_box, pack_loop, secret_screen
from auditor import session_transcripts as st

catch_up = st.catch_up  # the real one: conftest stubs it for every test
SID = "abcdef12-0000-4000-8000-000000000001"


def _text(out: Path, name: str = SID) -> str:
    return gzip.decompress((out / st.TRANSCRIPTS_DIR / f"{name}.jsonl.gz").read_bytes()).decode()


def _box(tmp_path: Path, sid: str = SID, text: str = '{"n": 1}\n') -> agent_box.Box:
    box = agent_box.Box(name="n", dir=tmp_path / "boxes" / "n", branch="fix/pack-loop-r-x", slug="o/r")
    proj = box.state / "projects" / "-work"
    proj.mkdir(parents=True)
    (proj / f"{sid}.jsonl").write_text(text)
    return box


def _session(*_a, **_k):
    return {"total_cost_usd": 0.1, "num_turns": 1, "result": "RESULT: resolved", "session_id": SID}


def test_a_boxed_session_is_kept_before_its_box_goes(tmp_path, monkeypatch):
    import auditor.agent_pack as ap

    box = _box(tmp_path)
    out = tmp_path / "out"

    class FakeApi:
        base = "http://x"

        def handoff(self, _repo, pid):
            return {"ids": [pid], "prompt": "do it"}

    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setattr(pack_loop, "billing_for", lambda _p: "api")
    monkeypatch.setattr(pack_loop, "make_box", lambda _p: box)
    monkeypatch.setattr(pack_loop, "run_session", _session)
    monkeypatch.setattr(agent_box, "pr_for", lambda *_a, **_k: "https://github.com/o/r/pull/1")
    monkeypatch.setattr(agent_box, "stop", lambda *_a, **_k: None)
    monkeypatch.setattr(ap, "load_pack", lambda *_a: {"status": "resolved"})
    pick = pack_loop.Pick(id="pack-r-x", repo="r", severity="MEDIUM", score=1, status="open", checkout="/x/r",
                          title="Off-by-one in the page count")
    pack_loop.work_one(pick, api=FakeApi(), output_dir=out, binary="claude", budget_usd=1, stale_days=7)
    assert not box.dir.exists()  # really discarded
    assert _text(out) == '{"n": 1}\n'


def test_a_ci_fix_is_kept(tmp_path, monkeypatch):
    box, out = _box(tmp_path), tmp_path / "out"
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    monkeypatch.setattr(pack_loop, "make_pr_box", lambda *_a: box)
    monkeypatch.setattr(pack_loop, "failure_detail", lambda *_a: "")
    monkeypatch.setattr(pack_loop, "run_session", _session)
    monkeypatch.setattr(agent_box, "stop", lambda *_a, **_k: None)
    r = pack_loop.CiResult(url="https://github.com/o/r/pull/1", pack_id="pack-r-x", repo="r", state="red")
    pack_loop.fix_pr(r, {"branch": "fix/pack-loop-r-x", "checkout": str(tmp_path / "co"), "box": "b"}, {},
                     binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3, output_dir=out)
    assert not box.dir.exists() and _text(out) == '{"n": 1}\n'


def test_a_timed_out_session_still_names_its_transcript(tmp_path, monkeypatch):
    seen: list[str] = []

    def slow(cmd, **_k):
        seen.extend(cmd)
        raise subprocess.TimeoutExpired(cmd="claude", timeout=1)

    monkeypatch.setattr(pack_loop, "session_settings", lambda _a: ("aat_x", tmp_path / "s.json"))
    monkeypatch.setattr(pack_loop, "_run_group", slow)
    res = pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, billing="plan")
    assert res["is_error"] and res["session_id"] == seen[seen.index("--session-id") + 1]


def test_credentials_are_screened_and_the_copy_is_private(tmp_path):
    secrets = ["aat_" + "Ab3" * 14, "ghs_" + "Zz9" * 30, "sk-ant-" + "q1W" * 20]
    src = tmp_path / f"{SID}.jsonl"
    src.write_text("\n".join(json.dumps({"env": f"TOKEN={s}\n"}) for s in secrets) + "\n")
    assert st.keep(src, tmp_path, SID)
    text = _text(tmp_path)
    assert not any(s in text for s in secrets)
    assert [list(json.loads(ln)) for ln in text.splitlines()] == [["env"]] * 3  # still one JSON object a line
    assert stat.S_IMODE((tmp_path / st.TRANSCRIPTS_DIR / f"{SID}.jsonl.gz").stat().st_mode) == 0o600


def test_nothing_is_written_unscreened(tmp_path, monkeypatch):
    def no(*_a, **_k):
        raise secret_screen.ScreenUnavailable("no detector")

    monkeypatch.setattr(secret_screen, "screen_text", no)
    src = tmp_path / f"{SID}.jsonl"
    src.write_text("{}\n")
    assert not st.keep(src, tmp_path, SID) and not list((tmp_path / "pack_loop").rglob("*.gz"))


def test_subagents_are_kept_beside_their_session(tmp_path):
    src = tmp_path / "p" / f"{SID}.jsonl"
    subs = src.parent / SID / "subagents"
    subs.mkdir(parents=True)
    src.write_text("main\n")
    (subs / "agent-a1.jsonl").write_text("sub\n")
    assert st.keep(src, tmp_path, SID)
    assert _text(tmp_path, f"{SID}.agent-a1") == "sub\n"


@pytest.mark.parametrize("what", ["file", "dir", "subagents", "fifo"])
def test_a_link_out_of_the_box_is_never_read(tmp_path, what):
    host = tmp_path / "host"
    host.mkdir()
    (host / f"{SID}.jsonl").write_text("host secret\n")
    (host / "agent-a1.jsonl").write_text("host secret\n")
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="b", slug="o/r")
    proj = box.state / "projects" / "-work"
    proj.parent.mkdir(parents=True)
    if what == "dir":
        proj.symlink_to(host)
    else:
        proj.mkdir()
    src = proj / f"{SID}.jsonl"
    if what == "file":
        src.symlink_to(host / f"{SID}.jsonl")
    elif what == "fifo":
        os.mkfifo(src)
    elif what == "subagents":
        src.write_text("mine\n")
        (proj / SID).mkdir()
        (proj / SID / "subagents").symlink_to(host)
    st.keep(src, tmp_path / "out", SID, base=box.state)
    kept = [gzip.decompress(p.read_bytes()) for p in (tmp_path / "out").rglob("*.gz")]
    assert kept == ([b"mine\n"] if what == "subagents" else [])


def test_catch_up_takes_kept_boxes_and_logged_sessions_once(tmp_path):
    out, home = tmp_path / "out", tmp_path / "home"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "ci-2026-12-18.jsonl").write_text(json.dumps({"session_id": "host-1"}) + "\nnot json\n")
    proj = home / ".claude" / "projects" / "-x"
    proj.mkdir(parents=True)
    (proj / "host-1.jsonl").write_text("ours\n")
    (proj / "host-2.jsonl").write_text("a person's own session\n")
    box = _box(tmp_path)
    boxes = box.dir.parent
    assert catch_up(out, home=home, boxes=boxes) == 1  # a live box is left alone: its session may still be writing
    (box.dir / agent_box.KEPT).write_text("x")
    assert catch_up(out, home=home, boxes=boxes) == 1
    assert catch_up(out, home=home, boxes=boxes) == 0
    names = sorted(p.name for p in (out / st.TRANSCRIPTS_DIR).iterdir())
    assert names == sorted([f"{SID}.jsonl.gz", "host-1.jsonl.gz"])
