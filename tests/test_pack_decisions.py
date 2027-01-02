"""The decision page's store and routes (``auditor/pack_decisions.py``): what waits, each answer, who may give one."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from auditor import (
    agent_tokens,
    api_app,
    clear_packs,
    comparisons,
    pack_decisions,
    pack_feedback,
    pack_loop,
    ui_overview,
)
from auditor.agent_pack import (
    index_path,
    load_pack,
    pack_file_path,
    rebuild_index,
    record_validation_attempt,
    update_pack_status,
    wontfix_closes,
    write_pack,
)
from tests.test_agent_pack import _mk_pack

REPO, SHARED, OPUS = "demo", "shared-person-token", "claude-code:claude-opus-5.6"
ASK = "1. Keep the route. 2. Drop it. Which one?"
NOTE = "Keep the route, and log each call."


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    out = tmp_path / "out"
    for pid, sev in (("low", "LOW"), ("high", "HIGH"), ("med", "MEDIUM"), ("quiet", "HIGH")):
        write_pack(_mk_pack(pid, repo=REPO, kind="nightly", severity=sev), out)
    rebuild_index(out)
    mirror = tmp_path / "mirrors" / REPO
    mirror.mkdir(parents=True)
    (mirror / "pyproject.toml").write_text("[project]\nname='demo'\n")
    monkeypatch.setattr("auditor.repo_paths.mirror_paths", lambda *a, **k: {REPO: mirror})
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKENS", str(tmp_path / "tokens.yaml"))
    monkeypatch.setattr(agent_tokens, "SESSION_STORE_PATH", str(tmp_path / "sessions" / "tokens.yaml"))
    monkeypatch.delenv("AI_AUDIT_AUTH_OPEN", raising=False)
    return out


@pytest.fixture
def api(out: Path) -> TestClient:
    return TestClient(api_app.app)


def refuse(out: Path, pid: str, category: str = "needs_human", message: str = ASK, days: int = 0, **kw) -> None:
    at = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    path = out / pack_feedback.DIR_NAME / f"{pid}.jsonl"
    path.parent.mkdir(exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:  # not record(): it stamps its own time
        fh.write(json.dumps({"pack_id": pid, "category": category, "message": message, "agent": OPUS, "at": at, **kw}) + "\n")


def post(api: TestClient, pid: str, answer: str, note: str = NOTE, token: str = SHARED, version: str | None = None):
    v = version if version is not None else api.get(f"/audit/packs/{pid}/decision").json()["version"]
    return api.post(f"/audit/packs/{pid}/decision", headers={"X-API-Token": token}, json={"answer": answer, "note": note, "version": v})


def status(out: Path, pid: str) -> str:
    return load_pack(out, pid)["status"]


def log(out: Path, pid: str) -> list[str]:
    return [e["category"] for e in pack_feedback.for_pack(out, pid)]


# ── the queue ────────────────────────────────────────────────────────────────

def test_the_queue_is_most_severe_then_longest_waiting_and_counts_everything(out: Path, api: TestClient) -> None:
    write_pack(_mk_pack("med-old", repo="other", kind="nightly", severity="MEDIUM"), out)
    rebuild_index(out)
    for pid, days in (("low", 90), ("med", 2), ("med-old", 20), ("high", 0)):
        refuse(out, pid, days=days)
    got = api.get("/audit/decisions.json").json()
    assert [r["id"] for r in got["rows"]] == ["high", "med-old", "med", "low"]  # never "quiet": nobody refused it
    assert got["total"] == 4 and got["by_severity"] == {"HIGH": 1, "MEDIUM": 2, "LOW": 1} and got["long_wait"] == 2
    assert got["repos"] == [{"repo": "demo", "waiting": 3}, {"repo": "other", "waiting": 1}]
    one = api.get("/audit/decisions.json?repo=other").json()
    assert [r["id"] for r in one["rows"]] == ["med-old"] and one["repos"] == got["repos"]


def test_the_wait_counts_from_the_first_refusal_that_still_stands(out: Path) -> None:
    refuse(out, "med", "too_big", days=12)
    refuse(out, "med", days=1)
    (row,) = pack_decisions.waiting(out)
    assert row["days"] == 12 and row["reported"] == ["needs_human", "too_big"] and row["asked"] == ASK


def test_an_empty_queue_is_empty_and_an_unreadable_one_says_so(out: Path, api: TestClient, monkeypatch) -> None:
    got = api.get("/audit/decisions.json")
    assert got.status_code == 200 and got.json()["rows"] == [] and got.json()["total"] == 0
    refuse(out, "med")

    def unreadable(*_a, **_k):
        raise comparisons.ComparisonsError("bad yaml")
    monkeypatch.setattr(comparisons, "load", unreadable)
    assert api.get("/audit/decisions.json").status_code == 503  # which packs a sample holds is unknown
    assert api.get("/audit/packs/med/decision").status_code == 503
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [])
    index_path(out).write_text("{", encoding="utf-8")
    got = api.get("/audit/decisions.json")
    assert got.status_code == 503 and "INDEX.json could not be read" in got.json()["detail"]


def test_a_pack_shows_every_report_rendered_with_raw_html_escaped(out: Path, api: TestClient) -> None:
    refuse(out, "med", "too_big", "Touches **nine** files.", days=3)
    refuse(out, "med", message="Which one?\n\n<img src=x onerror=alert(1)>")
    got = api.get("/audit/packs/med/decision").json()
    assert got["waiting"] and got["days"] == 3 and got["path"] == "med.py" and got["line"] == 1
    assert [(r["category"], r["who"]) for r in got["reports"]] == [("too_big", OPUS), ("needs_human", OPUS)]
    assert "<strong>nine</strong>" in got["reports"][0]["message_html"]
    assert "<img" not in got["reports"][1]["message_html"] and "<img" in got["reports"][1]["message"]
    assert "desc" in got["brief_html"]
    assert api.get("/audit/packs/nope/decision").status_code == 404


# ── the answers ──────────────────────────────────────────────────────────────

def test_fix_puts_the_pack_back_with_the_note_in_its_brief(out: Path, api: TestClient) -> None:
    refuse(out, "high")
    assert clear_packs.next_pack(out, REPO)["pack"]["id"] == "quiet"
    got = post(api, "high", "fix")
    assert got.status_code == 200 and got.json()["status"] == "open" and got.json()["kept_off"] == ""
    entry = pack_feedback.for_pack(out, "high")[-1]
    assert (entry["category"], entry["by"], entry["agent"], entry["answer"]) == (
        "decided", "token", "", {"answer": "fix", "was": "open"})
    assert pack_feedback.refused(out, "high") is None and pack_decisions.waiting(out) == []
    brief = api.get("/audit/packs/high/brief").text
    assert NOTE in brief and "(a person)" in brief
    assert clear_packs.next_pack(out, REPO)["remaining"]["total"] == 4


@pytest.mark.parametrize("answer, category", [("not_a_defect", "false_positive"), ("leave", "decided")])
def test_closing_goes_to_wontfix_with_the_reason_and_who_gave_it(out: Path, api: TestClient, answer: str, category: str) -> None:
    refuse(out, "med")
    got = post(api, "med", answer, "The caller checks it first.")
    assert got.status_code == 200 and got.json()["status"] == "wontfix" == status(out, "med")
    assert load_pack(out, "med")["status_note"] == "The caller checks it first."
    entry = pack_feedback.for_pack(out, "med")[-1]
    assert (entry["category"], entry["by"], entry["answer"]["answer"]) == (category, "token", answer)
    assert pack_decisions.waiting(out) == []


@pytest.mark.parametrize("answer, note, code", [
    ("fix", "<which way>", 422), ("leave", " <why not to fix it> ", 422), ("fix", "short", 422), ("fix", "   \n      ", 422), ("fix", "x" * 2001, 422), ("later", NOTE, 422), ("", NOTE, 422)])
def test_a_bad_answer_changes_nothing(out: Path, api: TestClient, answer: str, note: str, code: int) -> None:
    refuse(out, "med")
    version = api.get("/audit/packs/med/decision").json()["version"]
    got = api.post("/audit/packs/med/decision", headers={"X-API-Token": SHARED, "Content-Type": "application/json"},
                   content=json.dumps({"answer": answer, "note": note, "version": version}))
    assert got.status_code == code
    assert log(out, "med") == ["needs_human"] and status(out, "med") == "open"


def test_a_note_that_is_no_text_is_refused_before_the_pack_closes(out: Path) -> None:
    refuse(out, "med")
    with pytest.raises(ValueError):
        pack_decisions.answer(out, "med", answer="leave", note="a lone \ud800 surrogate", by="token",
                              version=pack_decisions.item(out, "med")["version"])
    assert status(out, "med") == "open" and log(out, "med") == ["needs_human"]


def test_a_close_the_pack_store_refuses_leaves_the_pack_waiting(out: Path, api: TestClient, monkeypatch) -> None:
    def no(*_a, **_k):
        raise ValueError("this note closed too many packs")
    refuse(out, "med")
    monkeypatch.setattr(pack_decisions.agent_pack, "update_pack_status", no)
    got = post(api, "med", "leave")
    assert got.status_code == 422 and "too many packs" in got.json()["detail"]
    assert log(out, "med") == ["needs_human"] and len(pack_decisions.waiting(out)) == 1


def test_an_answered_pack_takes_no_second_answer(out: Path, api: TestClient) -> None:
    refuse(out, "med")
    assert post(api, "med", "leave").status_code == 200
    got = post(api, "med", "fix")
    assert got.status_code == 409 and "already answered" in got.json()["detail"]
    assert log(out, "med") == ["needs_human", "decided"] and status(out, "med") == "wontfix"


def test_a_pack_that_changed_since_the_page_loaded_takes_no_answer(out: Path, api: TestClient) -> None:
    refuse(out, "med")
    seen = api.get("/audit/packs/med/decision").json()["version"]
    refuse(out, "med", "too_big", "And it spans three services.")
    got = post(api, "med", "fix", version=seen)
    assert got.status_code == 409 and "changed since you opened it" in got.json()["detail"]
    assert post(api, "med", "fix").status_code == 200  # read again
    refuse(out, "low")
    seen = api.get("/audit/packs/low/decision").json()["version"]
    update_pack_status(out, "low", "claimed")
    got = post(api, "low", "leave", version=seen)
    assert got.status_code == 409 and "claimed now" in got.json()["detail"] and status(out, "low") == "claimed"


def test_a_pack_nobody_refused_takes_no_answer(out: Path, api: TestClient) -> None:
    got = post(api, "quiet", "leave")
    assert got.status_code == 409 and status(out, "quiet") == "open" and log(out, "quiet") == []


# ── taking an answer back ────────────────────────────────────────────────────

def undo(api: TestClient, pid: str, token: str = SHARED):
    return api.delete(f"/audit/packs/{pid}/decision", headers={"X-API-Token": token})


@pytest.mark.parametrize("answer", pack_decisions.ANSWERS["refused"])
def test_an_answer_taken_back_leaves_the_pack_waiting_as_before(out: Path, api: TestClient, answer: str) -> None:
    refuse(out, "med", days=9)
    before = pack_decisions.waiting(out)
    assert post(api, "med", answer).status_code == 200
    (said,) = api.get("/audit/decisions.json").json()["answered"]
    assert said["id"] == "med" and said["answer"] == answer and said["can_undo"]
    assert undo(api, "med").status_code == 200
    drop = lambda rows: [{k: v for k, v in r.items() if k != "version"} for r in rows]  # its state has a new time
    assert drop(pack_decisions.waiting(out)) == drop(before) and status(out, "med") == "open"
    assert api.get("/audit/decisions.json").json()["answered"] == []
    assert undo(api, "med").status_code == 409
    assert post(api, "med", "fix", "Another way after all.").status_code == 200  # corrected


def test_an_answer_something_acted_on_stays(out: Path, api: TestClient) -> None:
    refuse(out, "med")
    post(api, "med", "fix")
    update_pack_status(out, "med", "claimed")
    got = undo(api, "med")
    assert got.status_code == 409 and "acted on" in got.json()["detail"]
    assert api.get("/audit/packs/med/decision").json()["answered"]["can_undo"] is False
    update_pack_status(out, "med", "open")
    refuse(out, "med", "unclear", "Log it where? Two places fit.")
    assert undo(api, "med").status_code == 409 and log(out, "med") == ["needs_human", "decided", "unclear"]


def _attempt(out: Path, pid: str) -> None:
    at = datetime.now(UTC).isoformat(timespec="seconds")  # as the validate route stamps it
    record_validation_attempt(out, pid, {"at": at, "outcome": "failed", "reason": "1 failed"})


def _tried_and_released(out: Path) -> None:
    update_pack_status(out, "med", "claimed")
    update_pack_status(out, "med", "open")


def _reopened_and_closed(out: Path) -> None:
    update_pack_status(out, "med", "open", person="token")  # on the pack's own page
    update_pack_status(out, "med", "wontfix", "An agent's own reason for this close.")


@pytest.mark.parametrize("answer, acts", [
    ("fix", _tried_and_released), ("fix", lambda out: _attempt(out, "med")),
    ("leave", _reopened_and_closed), ("not_a_defect", _reopened_and_closed), ("leave", lambda out: _attempt(out, "med"))])
def test_an_answer_acted_on_stays_though_the_pack_looks_as_it_left_it(out: Path, api: TestClient, answer: str, acts) -> None:
    refuse(out, "med")
    assert post(api, "med", answer).status_code == 200
    left = status(out, "med")
    acts(out)
    assert status(out, "med") == left
    was, said = load_pack(out, "med"), log(out, "med")
    assert api.get("/audit/packs/med/decision").json()["answered"]["can_undo"] is False
    assert [a["can_undo"] for a in api.get("/audit/decisions.json").json()["answered"]] == [False]
    got = undo(api, "med")
    assert got.status_code == 409 and "acted on" in got.json()["detail"]
    assert load_pack(out, "med") == was and log(out, "med") == said


def test_a_scan_that_reports_a_closed_pack_again_does_not_settle_the_answer(out: Path, api: TestClient) -> None:
    refuse(out, "med")
    post(api, "med", "leave")
    write_pack(_mk_pack("med", repo=REPO, kind="nightly", severity="MEDIUM"), out, wontfix_closes=wontfix_closes(out))
    assert "status" not in load_pack(out, "med")["status_history"][-1]  # noted, and still closed
    assert undo(api, "med").status_code == 200 and status(out, "med") == "open"


def test_taking_back_a_close_as_a_duplicate_drops_the_link(out: Path, api: TestClient) -> None:
    write_pack(_mk_pack("pack-keeper", repo=REPO, kind="nightly", severity="LOW"), out)
    rebuild_index(out)
    refuse(out, "med")
    assert post(api, "med", "leave", "Duplicate of pack-keeper, which has the fix.").status_code == 200
    assert load_pack(out, "med")["governance"]["duplicate_of"] == "pack-keeper"
    assert undo(api, "med").status_code == 200
    assert "duplicate_of" not in load_pack(out, "med")["governance"]
    (e,) = [e for e in json.loads(index_path(out).read_text())["packs"] if e["id"] == "med"]
    assert e["duplicate_of"] == "" and e["status"] == "open"


# ── both halves of an answer, or neither ─────────────────────────────────────

def _no_log(monkeypatch, name: str, before=lambda: None) -> None:
    def full(*_a, **_k):
        before()
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(pack_decisions.pack_feedback, name, full)


def _state(out: Path) -> tuple:
    (e,) = [e for e in json.loads(index_path(out).read_text())["packs"] if e["id"] == "med"]
    e.pop("url")  # written again from the server's address by any change
    closes = out / "agent_packs" / ".wontfix_notes.jsonl"  # what a bulk close is counted from
    return load_pack(out, "med"), e, log(out, "med"), closes.read_text().splitlines() if closes.exists() else []


@pytest.mark.parametrize("answer", pack_decisions.ANSWERS["refused"])
@pytest.mark.parametrize("note", [NOTE, "Duplicate of pack-keeper, which has the fix."])
def test_an_answer_that_can_not_be_recorded_changes_nothing(out: Path, api: TestClient, monkeypatch, answer: str, note: str) -> None:
    write_pack(_mk_pack("pack-keeper", repo=REPO, kind="nightly", severity="LOW"), out)
    rebuild_index(out)
    refuse(out, "med")
    before = _state(out)
    with monkeypatch.context() as m:
        _no_log(m, "record")
        got = post(api, "med", answer, note)
    assert got.status_code == 503 and _state(out) == before
    assert post(api, "med", answer, note).status_code == 200  # and it still takes one


@pytest.mark.parametrize("answer", pack_decisions.ANSWERS["refused"])
def test_an_answer_that_can_not_be_taken_back_still_stands(out: Path, api: TestClient, monkeypatch, answer: str) -> None:
    refuse(out, "med")
    post(api, "med", answer)
    before = _state(out)
    with monkeypatch.context() as m:
        _no_log(m, "take_back")
        assert undo(api, "med").status_code == 503
    assert _state(out) == before and undo(api, "med").status_code == 200


@pytest.mark.parametrize("left", [0.5, 1, 2], ids=["half the row", "all but its newline", "the whole row"])
@pytest.mark.parametrize("answer", ["fix", "leave", "undo"])
def test_a_log_line_that_is_only_part_written_is_no_answer_and_spoils_none(out: Path, api: TestClient, monkeypatch,
                                                                           answer: str, left: float) -> None:
    """A disk that fills up, or fails to sync, part-way: nothing was saved, and the retry is."""
    from auditor import pack_feedback

    def torn(path, line: str, *_a) -> None:
        row = line.encode()
        with Path(path).open("ab") as fh:
            fh.write(row[:len(row) // 2] if left < 1 else row + b"\n" * (left == 2))
        raise OSError(28, "No space left on device")

    refuse(out, "med")
    if answer == "undo":
        post(api, "med", "leave")
    act = (lambda: undo(api, "med")) if answer == "undo" else (lambda: post(api, "med", answer))
    before, said = _state(out), pack_feedback.for_pack(out, "med")
    with monkeypatch.context() as m:
        m.setattr(pack_feedback, "append_line", torn)
        assert act().status_code == 503
    assert _state(out) == before and pack_feedback.for_pack(out, "med") == said
    assert act().status_code == 200
    now = pack_feedback.for_pack(out, "med")
    if answer == "undo":
        assert now == said[:-1]
    else:
        assert now[:-1] == said and now[-1]["answer"] and now[-1]["message"] == NOTE
    assert status(out, "med") == ("wontfix" if answer == "leave" else "open")


def test_putting_a_pack_back_overwrites_no_later_change(out: Path, api: TestClient, monkeypatch) -> None:
    refuse(out, "med")
    _no_log(monkeypatch, "record", lambda: update_pack_status(out, "med", "claimed", "someone else", person="token"))
    got = post(api, "med", "leave")
    assert got.status_code == 503 and "changed again meanwhile" in got.json()["detail"]
    assert status(out, "med") == "claimed" and load_pack(out, "med")["status_note"] == "someone else"


def test_a_pack_that_can_not_be_put_back_is_named_with_the_state_it_was_left_in(out: Path, api: TestClient, monkeypatch) -> None:
    def full(*_a, **_k):
        raise OSError(28, "No space left on device")
    refuse(out, "med")
    _no_log(monkeypatch, "record")
    monkeypatch.setattr(pack_decisions.agent_pack, "put_back_status", full)
    got = post(api, "med", "leave")
    assert got.status_code == 503 and "med was set to wontfix" in got.json()["detail"]


def _full_disk(m, file: str) -> None:
    """Every write of *file* fails: INDEX.json alone over a size limit, say, or the bulk-close log."""
    from auditor import agent_pack
    write = agent_pack.atomic_write_text

    def full(path, *a, **k):
        if Path(path).name == file:
            raise OSError(28, "No space left on device")
        write(path, *a, **k)
    m.setattr(agent_pack, "atomic_write_text", full)


@pytest.mark.parametrize("note", [NOTE, "Duplicate of pack-keeper, which has the fix."])
@pytest.mark.parametrize("file", ["med.yaml", "med.md", "INDEX.json", ".wontfix_notes.jsonl"])
def test_a_close_that_is_only_part_written_is_taken_back(out: Path, api: TestClient, monkeypatch, file: str, note: str) -> None:
    write_pack(_mk_pack("pack-keeper", repo=REPO, kind="nightly", severity="LOW"), out)
    rebuild_index(out)
    update_pack_status(out, "med", "wontfix", "An earlier close of this pack.")  # its line in the log must stay
    update_pack_status(out, "med", "open")
    refuse(out, "med")
    before = _state(out)
    with monkeypatch.context() as m:
        _full_disk(m, file)
        got = post(api, "med", "leave", note)
    assert got.status_code == 503 and "can't write the answer" in got.json()["detail"]
    assert _state(out) == before
    assert post(api, "med", "leave", note).status_code == 200 and status(out, "med") == "wontfix"
    assert undo(api, "med").status_code == 200


@pytest.mark.parametrize("answer", ["leave", "not_a_defect"])
@pytest.mark.parametrize("file", ["med.yaml", "med.md", "INDEX.json"])  # taking a close back writes no notes line
def test_a_take_back_that_is_only_part_written_leaves_the_answer(out: Path, api: TestClient, monkeypatch, file: str,
                                                                 answer: str) -> None:
    refuse(out, "med")
    post(api, "med", answer)
    before = _state(out)
    with monkeypatch.context() as m:
        _full_disk(m, file)
        assert undo(api, "med").status_code == 503
    assert _state(out) == before
    rebuild_index(out)
    assert status(out, "med") == "wontfix"
    assert undo(api, "med").status_code == 200 and status(out, "med") == "open"


@pytest.mark.parametrize("then, why", [("claimed", "changed again meanwhile"), ("", "No space left")])
def test_a_part_written_close_that_can_not_be_taken_back_is_named(out: Path, api: TestClient, monkeypatch, then: str,
                                                                  why: str) -> None:
    from auditor import agent_pack
    real = agent_pack.upsert_index_entries
    refuse(out, "med")

    def index(*_a, **_k):
        monkeypatch.setattr(agent_pack, "upsert_index_entries", real)
        if then:
            update_pack_status(out, "med", then, "someone else", person="token")
        else:
            _full_disk(monkeypatch, "med.yaml")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(agent_pack, "upsert_index_entries", index)
    got = post(api, "med", "leave")
    assert got.status_code == 503 and "med was set to wontfix" in got.json()["detail"] and why in got.json()["detail"]
    assert log(out, "med") == ["needs_human"] and load_pack(out, "med")["status"] == (then or "wontfix")


def test_an_answer_is_saved_whatever_the_check_after_it_does(out: Path, api: TestClient, monkeypatch) -> None:
    refuse(out, "med")

    def broken(*_a, **_k):
        raise OSError(5, "I/O error")
    v = pack_decisions.item(out, "med")["version"]
    monkeypatch.setattr(pack_decisions, "kept_off", broken)
    got = post(api, "med", "fix", version=v)
    assert got.status_code == 200 and got.json()["kept_off"] == "" and log(out, "med") == ["needs_human", "decided"]


def test_a_pack_with_no_file_and_no_mirror_on_disk_still_opens(out: Path, api: TestClient, tmp_path: Path, monkeypatch) -> None:
    pack = _mk_pack("nofile", repo=REPO, kind="nightly", severity="HIGH")
    pack.location = {}
    write_pack(pack, out)
    rebuild_index(out)
    refuse(out, "nofile")
    monkeypatch.setattr("auditor.repo_paths.mirror_paths", lambda *a, **k: {REPO: tmp_path / "gone"})
    got = api.get("/audit/packs/nofile/decision")
    assert got.status_code == 200 and "no Python or TS/JS project" in got.json()["kept_off"]


# ── who may answer ───────────────────────────────────────────────────────────

def _token(scope: str) -> str:
    agent = "claude-code:claude-opus-5.5"  # one the test's limits let hold admin
    return agent_tokens.session_token(agent) if scope == "session" else agent_tokens.add(agent, scope)


@pytest.mark.parametrize("scope", [*agent_tokens.SCOPES, "session", "none", "wrong"])
def test_no_agent_token_answers_or_takes_back(out: Path, api: TestClient, set_limits, scope: str) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-opus-5.5": "admin"}})
    refuse(out, "med")
    refuse(out, "low")
    post(api, "low", "fix")
    token = {"none": "", "wrong": "not-a-token"}[scope] if scope in ("none", "wrong") else _token(scope)
    for got in (post(api, "med", "fix", token=token), undo(api, "low", token=token)):
        assert got.status_code in ({401} if scope in ("none", "wrong") else {401, 403}), got.text
        if scope in agent_tokens.SCOPES:
            assert got.status_code == 403 and got.headers["X-Person-Only"]
    assert log(out, "med") == ["needs_human"] and log(out, "low") == ["needs_human", "decided"]


def test_an_answer_records_who_gave_it_and_never_an_agent(out: Path) -> None:
    refuse(out, "med")
    v = pack_decisions.item(out, "med")["version"]
    for by in ("", "agent:x", "agent"):
        with pytest.raises(ValueError, match="only a person"):
            pack_decisions.answer(out, "med", answer="fix", note=NOTE, by=by, version=v)
    assert log(out, "med") == ["needs_human"] and status(out, "med") == "open"


def test_a_persons_own_cli_answers_lists_and_takes_back(out: Path, capsys, monkeypatch) -> None:
    import cli

    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("USER", "someone")
    refuse(out, "med")

    def run(*argv: str) -> None:
        monkeypatch.setattr("sys.argv", ["ai-audit", "decide", *argv])
        cli.main()

    def listed() -> str:
        capsys.readouterr()
        run("list", "--json")
        (row,) = json.loads(capsys.readouterr().out)
        run("list")
        assert f"| version {row['version']}" in capsys.readouterr().out
        return row["version"]

    seen = listed()
    with pytest.raises(SystemExit, match="--version is missing"):
        run("answer", "med", "fix", "--note", NOTE)
    refuse(out, "med", message="And which of the two callers?")
    with pytest.raises(SystemExit, match="changed since you opened it"):
        run("answer", "med", "fix", "--version", seen, "--note", NOTE)
    assert log(out, "med") == ["needs_human"] * 2
    seen = listed()
    with monkeypatch.context() as m:
        _no_log(m, "record")
        with pytest.raises(SystemExit, match="nothing was saved"):
            run("answer", "med", "leave", "--version", seen, "--note", NOTE)
    assert status(out, "med") == "open"
    run("answer", "med", "fix", "--version", seen, "--note", NOTE)
    assert pack_feedback.for_pack(out, "med")[-1]["by"].startswith("cli:")
    run("undo", "med")
    assert len(pack_decisions.waiting(out)) == 1
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKEN", "an-agents")
    with pytest.raises(SystemExit):
        run("answer", "med", "fix", "--version", listed(), "--note", NOTE)
    assert log(out, "med") == ["needs_human"] * 2


# ── what an answer can and can't do ──────────────────────────────────────────

def _fail(out: Path, pid: str, at: list[datetime]) -> None:
    path = pack_file_path(out, pid)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.setdefault("verification", {})["attempts"] = [{"ok": False, "status": "failed", "at": t.isoformat()} for t in at]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    rebuild_index(out)


def test_fix_gives_a_pack_its_tries_again_and_keeps_the_record_of_the_old_ones(out: Path, api: TestClient) -> None:
    now = datetime.now(UTC)
    _fail(out, "high", [now - timedelta(days=3), now - timedelta(days=2)])
    tried = lambda: len(load_pack(out, "high")["verification"]["attempts"])
    assert tried() == pack_loop.MAX_FAILED_ATTEMPTS == 2
    picks = lambda: {p.id for p in pack_loop.select(out, ids=["high"], checkout_map=_mirrors(), interactive=True)[0]}
    assert picks() == set()
    refuse(out, "high")
    assert post(api, "high", "fix").json()["kept_off"] == ""
    assert picks() == {"high"} and clear_packs.next_pack(out, REPO, severity="high")["remaining"]["total"] == 2
    assert tried() == 2  # still on record
    later = datetime.now(UTC) + timedelta(minutes=1)
    _fail(out, "high", [now - timedelta(days=3), now - timedelta(days=2), later, later])
    assert picks() == set()  # two more, and it stops again


def _mirrors() -> dict[str, Path]:
    from auditor.repo_paths import mirror_paths
    return mirror_paths()


def test_what_still_keeps_agents_off_is_said_before_and_after_the_answer(out: Path, api: TestClient, monkeypatch) -> None:
    monkeypatch.setattr("auditor.repo_paths.mirror_paths", lambda *a, **k: {})
    refuse(out, "med")
    why = api.get("/audit/packs/med/decision").json()["kept_off"]
    assert why and "feedback" not in why
    assert post(api, "med", "fix").json()["kept_off"] == why
    assert api.get("/audit/packs/med/decision").json()["kept_off"] == why


def test_a_block_on_another_repo_is_never_lifted_by_an_answer(out: Path, api: TestClient) -> None:
    refuse(out, "med", "blocked_on_repo", "waits for the helper there", blocked_on="a/b#1", owner_repo="a/b")
    assert pack_decisions.waiting(out) == []
    got = post(api, "med", "fix")
    assert got.status_code == 409 and "waits on another repo" in got.json()["detail"]
    refuse(out, "med")  # a question on top of it: still not answerable while the block stands
    assert post(api, "med", "fix").status_code == 409 and pack_feedback.refused(out, "med")


def test_a_refused_pack_held_for_a_sample_is_listed_apart_and_takes_no_answer(out: Path, api: TestClient, monkeypatch) -> None:
    arm = comparisons.Arm("claude-code:claude-haiku-5.5", "claude-haiku-5-5")
    c = comparisons.Comparison(name="low-cheap-4way-1", tier="LOW", salt="s", arms=(arm,),
                               sample="samples/low-cheap-4way-1.json", sample_ids=(("med", arm.agent),))
    monkeypatch.setattr(comparisons, "load", lambda *a, **k: [c])
    refuse(out, "med")
    got = api.get("/audit/decisions.json").json()
    assert got["rows"] == [] and [(h["id"], h["comparison"]) for h in got["held"]] == [("med", "low-cheap-4way-1")]
    said = post(api, "med", "leave")
    assert said.status_code == 409 and "low-cheap-4way-1" in said.json()["detail"] and status(out, "med") == "open"


# ── who else reads the answers ───────────────────────────────────────────────

def test_a_fix_answer_leaves_the_earlier_verdict_readable_and_out_of_the_judges_sample(out: Path, api: TestClient) -> None:
    wrong = "The query takes no user input at all: line 12 builds it from constants."
    refuse(out, "med", "false_positive", wrong)
    refuse(out, "low", "false_positive", wrong)
    post(api, "med", "fix")
    entries = pack_feedback.for_pack(out, "med")
    assert pack_feedback.last_verdict(entries)["message"] == wrong  # what the findings page quotes
    assert pack_feedback.verdicts(entries)[-1]["category"] == "decided"  # and would otherwise quote instead


def test_the_overview_says_how_many_wait(out: Path) -> None:
    refuse(out, "high")
    refuse(out, "med", days=20)
    (line,) = [a for a in ui_overview.overview_data(out)["attention"] if a["kind"] == "pack_decisions"]
    assert line["text"] == "2 refused packs wait for your decision, 1 critical or high, 1 for over 14 days"
    index_path(out).write_text("{", encoding="utf-8")
    got = ui_overview.overview_data(out)
    assert not [a for a in got["attention"] if a["kind"] == "pack_decisions"]
    assert any("decision" in json.dumps(e) for e in got["errors"])


def test_the_chancellors_feed_reads_the_same_queue(out: Path) -> None:
    from auditor.chancellor import build_digest

    refuse(out, "med", days=20)
    refuse(out, "high")
    digest = build_digest(out, feed="pack_decisions")
    assert [c.item_id for c in digest.cards] == ["pack:high", "pack:med"] and digest.feed_counts["pack_decisions"] == 2
    version = pack_decisions.item(out, "high")["version"]
    assert digest.cards[0].metadata["version"] == version
    assert f"decide answer high fix --version {version} " in digest.cards[0].options[0].action


# ── the ways to go a pack's own text offers ──────────────────────────────────

def test_an_offered_option_is_an_answer_as_it_stands_and_reaches_the_brief_as_data(out: Path, api: TestClient) -> None:
    pack = _mk_pack("med", repo=REPO, kind="nightly", severity="MEDIUM")
    pack.narrative["recommendation"] = "Pass the address in, or document the token as the only gate."
    write_pack(pack, out)
    rebuild_index(out)
    assert api.get("/audit/packs/med/decision").json()["options"] == []  # nobody refused it: no answer to give
    refuse(out, "med", "false_positive", "1. It holds. 2. It is tested. Which guard is missing?")
    first, second = api.get("/audit/packs/med/decision").json()["options"]  # a report that asks nothing offers nothing
    assert (first["text"], second["text"]) == ("Pass the address in", "Document the token as the only gate.")
    assert post(api, "med", second["answer"], second["note"]).status_code == 200
    brief = api.get("/audit/packs/med/brief").text
    fence = brief.rindex("```untrusted-repo-data", 0, brief.index("take this one"))
    assert "```" not in brief[fence + 3:brief.index("take this one")]
    assert api.get("/audit/packs/med/decision").json()["options"] == []  # answered


def test_an_agents_question_offers_its_options_too(out: Path, api: TestClient) -> None:
    refuse(out, "med")
    got = [o for o in api.get("/audit/packs/med/decision").json()["options"] if o["source"] == "agent"]
    assert [(o["text"], o["answer"]) for o in got] == [("Keep the route.", "fix"), ("Drop it.", "fix")]
