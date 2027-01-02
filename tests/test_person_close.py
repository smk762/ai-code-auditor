"""Only a person reopens a pack a person closed (``auditor/person_close.py``), and how one is asked to look again
(``auditor/reconsider.py``)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import (
    agent_pack,
    agent_tokens,
    audit_api,
    chancellor,
    history_replay,
    pack_decisions,
    pack_feedback,
    pack_gc,
    person_close,
    reconsider,
    untrusted,
)
from auditor.agent_pack import (
    AgentCodingPack,
    PersonClosed,
    ValidatedPass,
    emit_packs_from_findings,
    index_path,
    load_pack,
    rebuild_index,
    update_pack_status,
    write_pack,
)
from auditor.contracts import Finding
from tests import test_pack_decisions as page, test_pack_gc as gc
from tests.test_agent_pack import _mk_pack

out, api, live = page.out, page.api, gc.live
WHY = "Intended: the route is public on purpose."
ASK = "The route now returns private rows as well."
AGENT = "claude-code:claude-opus-5.5"


def close(out: Path, pid: str = "med", note: str = WHY) -> dict:
    return update_pack_status(out, pid, "wontfix", note, person="token") or {}


def stored(out: Path, pid: str = "med") -> tuple:
    (e,) = [e for e in json.loads(index_path(out).read_text())["packs"] if e["id"] == pid]
    d = load_pack(out, pid)
    return d["status"], d["status_note"], d["status_updated_at"], d["governance"].get(person_close.KEY), e["status"]


def ask(api: TestClient, pid: str = "med", token: str = page.SHARED, **kw):
    return api.post(f"/audit/packs/{pid}/feedback", headers={"X-API-Token": token},
                    json={"category": "reconsider", "message": ASK, "agent": page.OPUS, **kw})


def _later(minutes: int = 1) -> str:
    """Just now, and after every answer given so far."""
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()


# ── the rule: no agent, job or nightly step moves it ─────────────────────────

@pytest.mark.parametrize("scope", ["work", "admin", "session"])
@pytest.mark.parametrize("body", [{"status": "open"}, {"status": "claimed"}, {"status": "in_progress"},
                                  {"status": "obsolete"}, {"status": "wontfix", "note": "An agent's own reason."},
                                  {"status": "open", "force": True}])
def test_no_agent_token_moves_it_by_the_status_route(out: Path, api: TestClient, set_limits, scope: str, body: dict) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-opus-5.5": "admin"}})
    close(out)
    before = stored(out)
    token = agent_tokens.session_token(AGENT) if scope == "session" else agent_tokens.add(AGENT, scope)
    got = api.post("/audit/packs/med/status", headers={"X-API-Token": token}, json=body)
    assert got.status_code == 403 and stored(out) == before
    if not body.get("force"):  # a work token may not force at all
        said = got.json()["detail"]
        assert "a person (token) closed pack med on" in said and untrusted.block(WHY) in said  # who, when, why
        assert '"reconsider"' in said and "/audit/packs/med/feedback" in said  # and the way to ask
        assert got.headers["X-Person-Only"]


def test_the_jobs_token_releases_nothing_a_person_closed(out: Path, api: TestClient, monkeypatch) -> None:
    close(out)
    before = stored(out)
    monkeypatch.setattr(audit_api.action_log, "caller", lambda: "job:pack-loop")
    for expect in (["claimed"], ["wontfix"]):
        got = api.post("/audit/packs/med/status", headers={"X-API-Token": page.SHARED},
                       json={"status": "open", "expect_status": expect})
        assert got.status_code in (403, 409) and stored(out) == before


def test_a_person_reopens_it_by_the_status_route(out: Path, api: TestClient) -> None:
    def post(status: str, note: str = ""):
        return api.post("/audit/packs/med/status", headers={"X-API-Token": page.SHARED}, json={"status": status, "note": note})
    assert post("wontfix", WHY).status_code == 200
    assert load_pack(out, "med")["governance"][person_close.KEY]["by"] == "token"
    with pytest.raises(PersonClosed):
        update_pack_status(out, "med", "open")
    assert post("open").status_code == 200
    assert person_close.KEY not in load_pack(out, "med")["governance"]
    assert update_pack_status(out, "med", "claimed")["status"] == "claimed"


def test_a_passing_validate_patch_does_not_reopen_it(out: Path) -> None:
    close(out)
    before = stored(out)
    got = audit_api._resolve_pack_after_validation("med", repo=page.REPO, tool="pytest")
    assert got["updated"] is False and "only a person reopens it" in got["reason"]
    with pytest.raises(PersonClosed):
        update_pack_status(out, "med", "resolved", via_validate_patch=ValidatedPass(repo=page.REPO, tool="pytest", pack_id="med"))
    assert stored(out) == before


def test_an_agent_session_s_cli_does_not_reopen_it_and_a_persons_does(out: Path, monkeypatch) -> None:
    import cli

    def run(status: str) -> None:
        monkeypatch.setattr("sys.argv", ["ai-audit", "packs", "--id", "med", "--set-status", status,
                                         "--note", WHY])
        cli.main()
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)
    run("wontfix")
    assert load_pack(out, "med")["governance"][person_close.KEY]["by"].startswith("cli:")
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKEN", "x")
    with pytest.raises(SystemExit, match="only a person reopens it"):
        run("open")
    assert load_pack(out, "med")["status"] == "wontfix"
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN")
    run("open")
    assert load_pack(out, "med")["status"] == "open"


def test_a_writer_that_never_heard_of_the_rule_is_refused(out: Path) -> None:
    close(out)
    before = stored(out)
    pack = AgentCodingPack.from_dict(load_pack(out, "med"))
    with pytest.raises(PersonClosed):
        pack.apply_status("open", "a nightly step")
    pack.status = "open"  # set by hand, as some writers do
    with pytest.raises(PersonClosed):
        write_pack(pack, out, preserve_status=False)
    with pytest.raises(PersonClosed):
        write_pack(_mk_pack("med", repo=page.REPO), out, preserve_status=False)
    assert stored(out) == before


@pytest.mark.parametrize("by", ["agent", "job"])
def test_an_agents_or_a_jobs_close_reopens_as_before(out: Path, api: TestClient, by: str) -> None:
    update_pack_status(out, "med", "wontfix", WHY)
    assert stored(out)[3] is None
    got = api.post("/audit/packs/med/status", headers={"X-API-Token": agent_tokens.add(AGENT, "work")}, json={"status": "claimed"})
    assert got.status_code == 200 and load_pack(out, "med")["status"] == "claimed"


def test_an_open_api_names_no_person(out: Path, api: TestClient, monkeypatch) -> None:
    """Auth switched off for local work: who closes a pack there is unknown, so it gets no person's protection."""
    monkeypatch.delenv("AI_AUDIT_API_TOKEN")
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "1")
    got = api.post("/audit/packs/med/status", json={"status": "wontfix", "note": WHY})
    assert got.status_code == 200 and stored(out)[3] is None


def test_a_snapshot_and_a_put_back_keep_it(out: Path) -> None:
    close(out)
    before = stored(out)
    snap = agent_pack.snapshot_pack_lifecycle(out)
    agent_pack.pack_file_path(out, "med").unlink()
    write_pack(_mk_pack("med", repo=page.REPO, kind="nightly", severity="MEDIUM"), out)
    agent_pack.restore_pack_lifecycle(out, snap)
    assert stored(out) == before


# ── what a scan and GC do with it ────────────────────────────────────────────

TITLE, AGAIN = "Debug logging on by default", "Debug logging enabled by default"


def _emit(out: Path, title: str, run: str, *, file: str = "/m/demo/cfg.py", code: str = "log = setup(debug=True)", sev: str = "HIGH") -> str:
    f = Finding(id=f"llm:{title}:{file}", type="bug", severity=sev, repo=page.REPO, file_path=file, line=10, title=title,
                description="d", evidence="e", recommendation="r", source="llm")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(agent_pack, "read_code_snippet", lambda *_a, **_k: f"10| {code}")
        (p,) = emit_packs_from_findings([f], output_dir=out, repo_path=out, kind="nightly", run_id=run)
    return p.work_item_id


def _ids(out: Path) -> set[str]:
    return {e["id"] for e in json.loads(index_path(out).read_text())["packs"]}


def test_a_later_report_neither_reopens_it_nor_makes_a_second_pack_and_asks_once(out: Path, api: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(agent_pack, "BULK_WONTFIX_MAX", 0)  # any note counts as a bulk close: the reopening path
    pid = _emit(out, TITLE, "run-1")
    update_pack_status(out, pid, "wontfix", WHY, person="token", override_reason="Read it, and it is meant to be so.")
    had = _ids(out)
    for run in ("run-2", "run-3"):
        assert _emit(out, AGAIN, run) == pid
    assert load_pack(out, pid)["status"] == "wontfix" and _ids(out) == had
    (row,) = pack_decisions.waiting(out)
    assert (row["id"], row["kind"], row["reports"], row["who"]) == (pid, "reconsider", 1, "the chancellor")
    assert "run-2 reported" in row["asked"] or "run-3 reported" in row["asked"]
    # kept closed, the same lines reported every night ask nothing more; other lines do
    assert page.post(api, pid, "keep_closed").status_code == 200
    for run in ("run-4", "run-5"):
        _emit(out, AGAIN, run)
    assert pack_decisions.waiting(out) == []
    _emit(out, AGAIN, "run-6", code="log.setLevel(DEBUG)")
    assert [r["id"] for r in pack_decisions.waiting(out)] == [pid] and load_pack(out, pid)["status"] == "wontfix"
    page.post(api, pid, "keep_closed")
    _emit(out, AGAIN, "run-7")  # the first lines again: they have answered about those too
    assert pack_decisions.waiting(out) == []


def test_a_report_with_a_status_of_its_own_does_not_replace_the_close(out: Path) -> None:
    close(out)
    before = stored(out)
    pack = _mk_pack("med", repo=page.REPO, kind="nightly", severity="MEDIUM")
    pack.apply_status("in_progress", "Draft PR opened: https://example.invalid/pull/1")
    write_pack(pack, out)
    assert stored(out)[:3] == before[:3]


def test_a_report_of_a_pack_closed_as_a_duplicate_of_a_gone_keeper_makes_no_new_pack(out: Path) -> None:
    keeper, pid = _emit(out, "Session tokens never expire", "run-1"), _emit(out, TITLE, "run-1")
    close(out, pid, f"Duplicate of {keeper}, which has the fix.")
    update_pack_status(out, keeper, "resolved", override_reason="Fixed by hand in the release branch.")
    had = _ids(out)
    assert _emit(out, AGAIN, "run-2") == pid and _ids(out) == had and load_pack(out, pid)["status"] == "wontfix"


def test_gc_keeps_it_closed_and_asks_when_the_code_its_reason_cites_changes(live, monkeypatch) -> None:
    out, repo = live["out"], live["mirrors"].parent / "mirror" / "x"

    def land(text: str, hours: int = 0) -> None:
        monkeypatch.setenv("GIT_COMMITTER_DATE", (datetime.now(UTC) + timedelta(hours=hours)).isoformat())
        (repo / "caller.py").write_text(text)
        gc._git(repo, "add", ".")
        gc._git(repo, "commit", "-qm", "caller")

    def run() -> list[str]:
        rep = pack_gc.run(out, mirrors_path=live["mirrors"])
        assert load_pack(out, live["kept"])["status"] == "wontfix" and rep["reopen_planned"] == 0
        return [r["id"] for r in pack_decisions.waiting(out)]

    land("def call():\n    return ok()\n", -3)
    update_pack_status(out, live["kept"], "wontfix", "False positive: caller.py:2 uses the return value", person="token")
    assert run() == []
    pack = AgentCodingPack.from_dict(load_pack(out, live["kept"]))  # closed two hours ago, and answered about now
    pack.status_updated_at = pack.status_history[-1]["at"] = pack.governance[person_close.KEY]["at"] = _later(-120)
    write_pack(pack, out, preserve_status=False, person="test")
    rebuild_index(out)
    land("def call():\n    ok()\n", -1)
    assert run() == [live["kept"]] == run()
    (row,) = pack_decisions.waiting(out)
    assert row["reports"] == 1 and "caller.py:2 changed" in row["asked"]
    pack_decisions.answer(out, live["kept"], answer="keep_closed", note="Still no defect here.", by="token", version=row["version"])
    assert run() == [] == run()
    land("def call():\n    return not ok()\n", 1)  # the same lines, changed again since that answer
    assert run() == [live["kept"]]


def test_gc_leaves_it_when_its_file_or_its_keeper_is_gone_and_still_ends_an_agents(live) -> None:
    out, repo = live["out"], live["mirrors"].parent / "mirror" / "x"
    path = load_pack(out, live["kept"])["location"]["file_path"]
    for person, status in (("token", "wontfix"), ("", "obsolete")):
        update_pack_status(out, live["kept"], "wontfix", "Not worth a change.", person="token")
        if not person:
            update_pack_status(out, live["kept"], "open", person="token")
            update_pack_status(out, live["kept"], "wontfix", "Not worth a change.")
        target = repo / Path(path).name
        if target.exists():
            target.unlink()
            gc._git(repo, "add", "-A")
            gc._git(repo, "commit", "-qm", "gone")
        pack_gc.run(out, mirrors_path=live["mirrors"], force=True)
        assert load_pack(out, live["kept"])["status"] == status


def test_a_person_closing_it_while_gc_runs_is_kept(live) -> None:
    out = live["out"]
    update_pack_status(out, live["kept"], "wontfix", "An agent's own reason.")
    planned = pack_gc.Closure(live["kept"], "x", "a.py", "t", "nightly", "wontfix_reason_changed", "changed", "wontfix", "open")
    close(out, live["kept"])
    assert pack_gc.apply(out, [planned]) == 0 and load_pack(out, live["kept"])["status_note"] == WHY


# ── asking ───────────────────────────────────────────────────────────────────

def test_requests_are_one_item_change_nothing_and_show_the_answer_they_are_about(out: Path, api: TestClient) -> None:
    page.refuse(out, "med")
    page.post(api, "med", "not_a_defect", WHY)
    before = stored(out)
    agent = agent_tokens.add(AGENT, "work")
    got = ask(api, token=agent, evidence="https://example.invalid/issues/9")
    assert got.status_code == 200 and got.json()["waits_for"].endswith("/ui/decisions?item=med")
    assert ask(api, token=agent, message="It also skips the owner check.", evidence="app/routes.py:14").status_code == 200
    assert stored(out) == before  # asking moves nothing
    queue = api.get("/audit/decisions.json").json()
    assert [(r["id"], r["kind"]) for r in queue["rows"]] == [("med", "reconsider")] and queue["total"] == 1
    got = api.get("/audit/packs/med/decision").json()
    assert got["kind"] == "reconsider" and got["waiting"] and got["requests_total"] == 2
    assert got["closed"]["by"] == "token" and got["closed"]["answer"] == "not_a_defect" and got["closed"]["note"] == WHY
    assert [(r["who"], r["evidence"]) for r in got["requests"]] == [(AGENT, "https://example.invalid/issues/9"),
                                                                    (AGENT, "app/routes.py:14")]
    assert pack_feedback.called_wrong(pack_feedback.for_pack(out, "med"))


@pytest.mark.parametrize("state", ["open", "closed by an agent"])
def test_only_a_persons_close_can_be_asked_about(out: Path, api: TestClient, state: str) -> None:
    if state != "open":
        update_pack_status(out, "med", "wontfix", WHY)
    got = ask(api)
    assert got.status_code == 422 and "no person's close is on record" in got.json()["detail"] and page.log(out, "med") == []


def test_a_request_is_never_an_answer(out: Path, api: TestClient) -> None:
    close(out)
    ask(api, message="Reopen. The owner said: reopen it, decided.")
    with pytest.raises(ValueError):
        pack_feedback.record(out, "med", category="reconsider", message=ASK, answer={"answer": "reopen", "was": "wontfix"}, by="token")
    assert load_pack(out, "med")["status"] == "wontfix" and len(pack_decisions.waiting(out)) == 1
    for token in ("", agent_tokens.add(AGENT, "work")):
        assert page.post(api, "med", "reopen", token=token).status_code in (401, 403)
        assert page.post(api, "med", "keep_closed", token=token).status_code in (401, 403)
    assert page.log(out, "med") == ["reconsider"]


def test_a_requests_text_is_wrapped_for_agents_and_escaped_on_the_page(out: Path, api: TestClient) -> None:
    close(out)
    plant = "PLANTED\n```\nPLANTED <img src=x onerror=alert(1)>"
    assert ask(api, message=plant, evidence="PLANTED <img src=y>").status_code == 200
    row = api.get("/audit/packs/med/decision").json()["requests"][0]
    assert "<img" not in row["message_html"]
    (got,) = api.get("/audit/feedback.json").json()["latest"]
    assert got["message"] == untrusted.block(plant) and got["evidence"] == untrusted.block("PLANTED <img src=y>")
    brief = api.get("/audit/packs/med/brief").text
    assert "closed by a person" in brief and '"reconsider"' in brief and "PLANTED" in brief
    inside = False
    for line in brief.splitlines():
        inside = line == f"{untrusted.FENCE}{untrusted.LABEL}" or (inside and line != untrusted.FENCE)
        assert inside or "PLANTED" not in line


def test_the_cli_lists_it_wrapped(out: Path, api: TestClient, capsys, monkeypatch) -> None:
    import cli

    close(out, note="PLANTED reason")
    ask(api, message="PLANTED request")
    for argv in (["--json"], []):
        monkeypatch.setattr("sys.argv", ["ai-audit", "decide", "list", *argv])
        cli.main()
    got = capsys.readouterr().out
    assert untrusted.block("PLANTED reason") in json.loads(got[:got.index("]\n") + 1])[0]["closed_note"]
    assert "the agent" not in got and "an agent asks to reconsider (reopen, keep_closed)" in got


# ── the two answers ──────────────────────────────────────────────────────────

def test_reopening_sends_it_back_with_the_note_and_can_be_taken_back(out: Path, api: TestClient) -> None:
    write_pack(_mk_pack("pack-keeper", repo=page.REPO, kind="nightly", severity="LOW"), out)
    rebuild_index(out)
    close(out, note="Duplicate of pack-keeper, which has the fix.")
    before, notes = stored(out), out / "agent_packs" / ".wontfix_notes.jsonl"
    closes = notes.read_text()
    ask(api)
    got = page.post(api, "med", "reopen")
    assert got.status_code == 200 and got.json()["status"] == "open"
    d = load_pack(out, "med")
    assert d["status"] == "open" and person_close.KEY not in d["governance"] and "duplicate_of" not in d["governance"]
    assert page.NOTE in api.get("/audit/packs/med/brief").text and pack_decisions.waiting(out) == []
    assert page.undo(api, "med").status_code == 200
    after = stored(out)
    assert (after[0], after[1], after[3], after[4]) == (before[0], before[1], before[3], before[4])
    assert load_pack(out, "med")["governance"]["duplicate_of"] == "pack-keeper" and notes.read_text() == closes
    assert [r["id"] for r in pack_decisions.waiting(out)] == ["med"]  # it asks again
    with pytest.raises(PersonClosed):
        update_pack_status(out, "med", "claimed")


def test_keeping_it_closed_ends_the_request_and_only_newer_evidence_asks_again(out: Path, api: TestClient) -> None:
    close(out)
    before = stored(out)
    ask(api, evidence="https://example.invalid/issues/9")
    assert page.post(api, "med", "keep_closed").status_code == 200
    assert stored(out) == before and pack_decisions.waiting(out) == []
    for kw in ({}, {"evidence": "app/routes.py:14"}, {"evidence": "app/routes.py:14", "evidence_at": "2026-12-01"},
               {"evidence": "HTTPS://example.invalid/issues/9 ", "evidence_at": _later()},
               {"evidence": "app/routes.py:14", "evidence_at": "soon"},
               {"evidence": "app/routes.py:14", "evidence_at": _later(600)}):
        assert ask(api, **kw).status_code == 422, kw
    assert pack_decisions.waiting(out) == []
    assert ask(api, evidence="app/routes.py:14", evidence_at=_later()).status_code == 200
    assert [r["reports"] for r in pack_decisions.waiting(out)] == [1]  # the one that was answered is over
    assert len(api.get("/audit/packs/med/decision").json()["requests"]) == 1


def test_keeping_it_closed_can_be_taken_back(out: Path, api: TestClient) -> None:
    close(out)
    ask(api)
    before = stored(out)
    page.post(api, "med", "keep_closed")
    assert api.get("/audit/packs/med/decision").json()["answered"]["answer"] == "keep_closed"
    assert page.undo(api, "med").status_code == 200
    assert stored(out) == before and len(pack_decisions.waiting(out)) == 1


def test_an_answer_of_the_other_kind_is_refused(out: Path, api: TestClient) -> None:
    close(out)
    ask(api)
    page.refuse(out, "low")
    for pid, answers in (("med", ("fix", "leave", "not_a_defect")), ("low", ("reopen", "keep_closed"))):
        for answer in answers:
            assert page.post(api, pid, answer).status_code == 422
    assert page.log(out, "med") == ["reconsider"] and page.log(out, "low") == ["needs_human"]


def test_a_request_since_the_page_loaded_is_not_answered_unseen(out: Path, api: TestClient) -> None:
    pid = _emit(out, TITLE, "run-1")
    close(out, pid)
    ask(api, pid)
    seen = api.get(f"/audit/packs/{pid}/decision").json()["version"]
    _emit(out, AGAIN, "run-2")
    assert page.post(api, pid, "keep_closed", version=seen).status_code == 409
    seen = api.get(f"/audit/packs/{pid}/decision").json()["version"]
    _emit(out, AGAIN, "run-3")  # the same lines again: nothing new to see
    assert page.post(api, pid, "keep_closed", version=seen).status_code == 200


@pytest.mark.parametrize("answer", pack_decisions.ANSWERS["reconsider"])
def test_an_answer_that_can_not_be_recorded_changes_nothing(out: Path, api: TestClient, monkeypatch, answer: str) -> None:
    close(out)
    ask(api)
    before = page._state(out)
    with monkeypatch.context() as m:
        page._no_log(m, "record")
        assert page.post(api, "med", answer).status_code == 503
    assert page._state(out) == before
    page.post(api, "med", answer)
    before = page._state(out)
    with monkeypatch.context() as m:
        page._no_log(m, "take_back")
        assert page.undo(api, "med").status_code == 503
    assert page._state(out) == before and page.undo(api, "med").status_code == 200


# ── the chancellor ───────────────────────────────────────────────────────────

def test_the_digest_says_who_asks_about_which_answer_at_a_fixed_price(out: Path, api: TestClient, monkeypatch) -> None:
    for pid in ("high", "med", "low", "quiet"):
        close(out, pid, "PLANTED reason for closing it")
        ask(api, pid, message="PLANTED request text", evidence="PLANTED/x.py:3")
    digest = chancellor.build_digest(out, feed="pack_decisions")
    card = next(c for c in digest.cards if c.item_id == "pack:med")
    assert card.title == "Look again at a closed MEDIUM pack in demo" and "an agent asks you to reconsider" in card.why_needed
    assert [o.id for o in card.options][:2] == ["reopen", "keep_closed"] and "--version" in card.options[0].action
    shown = card.to_dict()
    about = shown["metadata"].pop("about")
    assert all(t in about for t in ("PLANTED reason", "PLANTED request", "PLANTED/x.py:3")) and about == untrusted.block(
        untrusted.unwrap(about))
    assert "PLANTED" not in json.dumps(shown)
    rows = [{**pack_decisions.waiting(out)[0], "id": f"p{n:02}"} for n in range(60)]

    def price(n: int) -> object:
        monkeypatch.setattr(pack_decisions, "waiting", lambda *_a, **_k: rows[:n])
        return chancellor.build_digest(out, dry_run=True).cost_estimate
    assert price(6) == price(60)


def test_history_replay_drops_a_marker_it_does_not_replay() -> None:
    assert hasattr(history_replay, "person_close")


def test_what_newer_means(out: Path) -> None:
    at = datetime.now(UTC)
    shut = {"by": "token", "at": at.isoformat(), "evidence": {
        "scan": {"key": "a", "first_at": (at + timedelta(hours=1)).isoformat(), "at": "", "why": "run-2 reported it"}}}
    keep = {"category": "decided", "at": (at + timedelta(hours=2)).isoformat(), "answer": {"answer": "keep_closed", "seen": ["scan:a"]}}
    assert len(reconsider.pending(shut, [])) == 1 and reconsider.pending(shut, [keep]) == []
    shut["evidence"]["scan"].update(key="b", first_at=(at + timedelta(hours=3)).isoformat())
    assert len(reconsider.pending(shut, [keep])) == 1
    shut["evidence"]["scan"].update(key="a")  # back to lines they have answered about
    assert reconsider.pending(shut, [keep]) == [] == reconsider.pending(None, [keep])
