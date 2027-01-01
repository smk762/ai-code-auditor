"""The API action log (#269): every write request, refused ones included, one append-only line, nothing secret."""
from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, api_app, api_evidence, validate_client
from auditor.agent_pack import (
    load_pack,
    rebuild_index,
    record_validation_attempt,
    write_pack,
)
from tests.test_agent_pack import _mk_pack
from tests.test_api_auth_sweep import _non_get_routes

TOKEN = "tok-" + "s" * 28


@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", TOKEN)
    return TestClient(api_app.app, raise_server_exceptions=False)


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def test_every_non_get_route_writes_one_line_refused_ones_included(api: TestClient) -> None:
    """No token: every guarded route refuses, and each refusal is still one line naming its route."""
    routes = sorted({(m, r.path) for m, r in _non_get_routes()})
    assert len(routes) > 20
    for method, path in routes:
        before = len(action_log.read())
        r = api.request(method, _fill(path), json={})
        rows = action_log.read()
        assert len(rows) == before + 1, f"{method} {path} wrote {len(rows) - before} lines"
        row = rows[-1]
        assert (row["method"], row["route"], row["status"]) == (method, path, r.status_code)
        assert row["id"] and r.headers.get("X-Request-Id") == row["id"]
        if path != "/mcp":  # the MCP endpoint authenticates each tool call itself
            assert r.status_code in (401, 422) and row["caller"] == "none", (method, path, r.status_code)
        if 400 <= r.status_code < 500:
            assert action_log.label(row["detail"]["refusal"]), (method, path)


def test_reads_are_not_logged(api: TestClient) -> None:
    assert api.get("/audit/packs/pack-a").status_code == 200
    assert action_log.read() == []


def test_nothing_secret_is_written(api: TestClient) -> None:
    patch = "diff --git a/x.py b/x.py\n+SECRET_PATCH_BODY = 1\n"
    ua = {"User-Agent": "curl/8.5.0 (x86_64) UA_TAIL_SECRET"}  # the test client's own names the host it fakes
    api.post("/audit/validate_patch?debug=QUERY_SECRET", json={"repo": "r", "patch": patch, "pack_id": "pack-a"},
             headers={"X-API-Token": TOKEN, "Authorization": "Bearer JWT_SECRET", "X-Other": "OTHER_HEADER_SECRET",
                      "Cookie": "COOKIE_SECRET=1", **ua})
    api.post("/audit/packs/pack-a/status", headers={"X-API-Token": "wrong-" + TOKEN, **ua},
             json={"status": "claimed", "note": "NOTE_SECRET"})
    raw = action_log.log_path().read_text()
    for secret in (TOKEN, "SECRET_PATCH_BODY", "QUERY_SECRET", "JWT_SECRET", "testclient", "OTHER_HEADER_SECRET",
                   "COOKIE_SECRET", "UA_TAIL_SECRET", "NOTE_SECRET"):
        assert secret not in raw
    rows = action_log.read()
    assert [r["caller"] for r in rows] == ["token", "none"]
    assert set(rows[0]) == {"at", "id", "method", "route", "ids", "caller", "client", "status", "ms", "ua", "detail"}
    assert rows[0]["ua"] == "curl"


def test_a_request_says_where_it_came_from(api: TestClient) -> None:
    """The origin and session labels and the client's product name, and nothing else of a header."""
    api.post("/audit/packs/pack-a/status", json={"status": "open"},
             headers={"X-API-Token": TOKEN, "X-Audit-Origin": "pack-loop", "X-Audit-Session": "night-20261208:7",
                      "User-Agent": "python-httpx/0.28"})
    row = action_log.read()[-1]
    assert (row["origin"], row["session"], row["ua"]) == ("pack-loop", "night-20261208:7", "python-httpx")
    assert row["detail"] == {"force": False, "override": False, "to": "open"}
    assert action_log.summary()["by_origin"] == {"pack-loop": 1}


@pytest.mark.parametrize("value", ["two words", "a\tb", "x" * 81, "", "-leading", "né", "a;b", '{"k":1}'])
def test_an_origin_that_is_not_a_label_is_dropped_whole(api: TestClient, value: str) -> None:
    api.post("/audit/packs/pack-a/status", json={"status": "claimed"},
             headers={"X-API-Token": TOKEN, "X-Audit-Origin": value.encode("utf-8"), "X-Audit-Session": value.encode()})
    row = action_log.read()[-1]
    assert "origin" not in row and "session" not in row


def test_patch_sha_distinguishes_lone_surrogates_from_replacement_characters() -> None:
    assert action_log.patch_sha("patch\udc80") != action_log.patch_sha("patch?")


def test_validate_patch_says_what_it_was_asked_without_the_patch(api: TestClient) -> None:
    """Refused before any work (an unknown repo), the line still names the repo, the packs and the patch's hash."""
    patch = "diff --git a/x.py b/x.py\n+SECRET_PATCH_BODY = 1\n"
    body = {"repo": "no-such-repo", "patch": patch, "pack_id": "pack-a", "pack_ids": ["pack-b"]}
    api.post("/audit/validate_patch", headers={"X-API-Token": TOKEN}, json=body)
    api.post("/audit/validate_patch", headers={"X-API-Token": TOKEN}, json=body)
    first, second = action_log.read()[-2:]
    assert first["detail"] == {"repo": "no-such-repo", "packs": ["pack-a", "pack-b"], "patch_bytes": len(patch),
                               "patch_sha": action_log.patch_sha(patch), "pinned": False, "revalidate": False,
                               "waiver": False, "refusal": "unknown_repo"}
    assert second["detail"]["patch_sha"] == first["detail"]["patch_sha"]  # a resend reads as one
    assert "SECRET_PATCH_BODY" not in action_log.log_path().read_text()


def test_a_note_keeps_labels_and_numbers_never_free_text() -> None:
    rid, token = action_log.new_request()
    try:
        action_log.note(repo="argus-lens", n=3, ok=True, took=1.26, kinds=["py", "has space", "ts"],
                        reason="tests failed: assert x == 1", blob={"a": 1}, nothing=None)
        action_log.note(**{"bad key": "x"})
        with action_log.phase("suite"):
            pass
        with pytest.raises(RuntimeError), action_log.phase("suite"):  # a step that raises is still timed
            raise RuntimeError("boom")
        detail = dict((action_log.current() or {})["detail"])
    finally:
        action_log.end_request(token)
    assert detail.pop("ms_suite") >= 0
    assert detail == {"repo": "argus-lens", "n": 3, "ok": True, "took": 1.3, "kinds": ["py", "ts"]}
    action_log.note(repo="outside-a-request")  # a no-op, never an error
    with action_log.phase("x"):
        pass


def test_repeated_fast_steps_add_up_instead_of_rounding_to_zero(monkeypatch) -> None:
    """A 0.4 ms step run 100 times is about 40 ms; rounding the running total to whole ms recorded 0."""
    clock = [0.0]

    def tick() -> float:  # every reading is 0.4 ms after the last, so each step takes 0.4 ms
        clock[0] += 0.0004
        return clock[0]

    monkeypatch.setattr(action_log.time, "perf_counter", tick)
    _, token = action_log.new_request()
    try:
        for _ in range(100):
            with action_log.phase("loop"):
                pass
        detail = dict((action_log.current() or {})["detail"])
    finally:
        action_log.end_request(token)
    assert detail["ms_loop"] == pytest.approx(40.0, abs=0.01)


def test_a_note_never_grows_past_its_cap() -> None:
    rid, token = action_log.new_request()
    try:
        action_log.note(**{f"k{i}": i for i in range(action_log.DETAIL_KEYS_MAX + 20)})
        action_log.note(k0=99, many=[f"p{i:03}" for i in range(60)])
        detail = (action_log.current() or {})["detail"]
        assert len(detail) == action_log.DETAIL_KEYS_MAX and detail["k0"] == 99 and "many" not in detail
    finally:
        action_log.end_request(token)
    assert action_log._fact([f"p{i:03}" for i in range(60)]) == [f"p{i:03}" for i in range(action_log.DETAIL_LIST_MAX)]


def test_this_repos_clients_name_their_origin() -> None:
    """Each job that calls the API says which it is, with a label the log keeps."""
    root = Path(action_log.__file__).resolve().parents[1]
    for rel, origin, call in (
            ("auditor/pack_loop.py", "pack-loop", r'origin_headers\("pack-loop"'),
            ("auditor/revalidate.py", "revalidate", r"api_poster\("),  # its own name is the default, checked below
            ("auditor/awaiting_evidence.py", "awaiting-evidence", r'api_poster\([^\n]*origin="awaiting-evidence"'),
            ("cli.py", "cli", r'origin_headers\("cli"'),
            ("auditor/mcp_server.py", "mcp", r'setdefault\("x-audit-origin", "mcp"\)')):
        assert origin in action_log.ORIGINS and action_log.label(origin) == origin
        src = (root / rel).read_text(encoding="utf-8")
        assert re.search(call, src), f"{rel} does not name {origin} as its origin"
        others = {o for o in re.findall(r'(?:api_poster\([^\n]*origin=|origin_headers\()"([^"]+)"', src)} - {origin}
        assert not others, f"{rel} also calls the API as {others}"
    assert inspect.signature(validate_client.api_poster).parameters["origin"].default == "revalidate"
    assert action_log.origin_headers("cli", "run 1") == {"X-Audit-Origin": "cli"}
    assert action_log.origin_headers("cli", "run-1") == {"X-Audit-Origin": "cli", "X-Audit-Session": "run-1"}


def test_no_gate_reads_the_origin() -> None:
    """Origin, session, client and detail are what the client or the handler said: telemetry. What attributes,
    resolves or gates work takes the agent from the token (``action_log.agent``) and reads none of them."""
    root = Path(action_log.__file__).resolve().parent
    reads = re.compile(r"""(\[|get\()\s*["'](origin|session|ua|detail)["']|ORIGIN_HEADER|SESSION_HEADER""")
    for name in ("merge_trust", "autonomy", "evidence", "agent_pack", "trust_metrics", "agent_tokens", "auth",
                 "pack_gc", "revalidate", "awaiting_evidence", "decisions"):
        src = (root / f"{name}.py").read_text(encoding="utf-8")
        assert not reads.search(src), f"auditor/{name}.py reads the action log's origin fields"
    assert set(inspect.signature(action_log.set_caller).parameters) == {"caller", "agent", "scope", "token_sha"}


def test_the_log_is_append_only(api: TestClient) -> None:
    path = action_log.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"earlier": "line"}\n')
    api.post("/audit/packs/pack-a/status", json={"status": "claimed"})
    text = path.read_text()
    assert text.startswith('{"earlier": "line"}\n') and len(text.splitlines()) == 2
    # The module opens the log for append only, and nothing else writes it.
    src = inspect.getsource(action_log)
    modes = {m.split(",")[0].strip('"') for m in re.findall(r"\.open\(([^)]*)\)", src)}
    assert modes == {"a", "rb"}  # append to write, read-only to read
    assert "write_text" not in src and "unlink" not in src


def test_a_writes_request_id_is_on_the_pack_it_changed(api: TestClient, tmp_path: Path) -> None:
    r = api.post("/audit/packs/pack-a/status", headers={"X-API-Token": TOKEN}, json={"status": "wontfix",
                                                                                     "note": "not worth it here"})
    assert r.status_code == 200
    rid = r.headers["X-Request-Id"]
    assert load_pack(tmp_path, "pack-a")["status_history"][-1]["request"] == rid
    row = action_log.read()[-1]
    assert row["id"] == rid and row["ids"] == {"pack_id": "pack-a"} and row["caller"] == "token"


def test_a_validation_attempt_carries_its_requests_id(tmp_path: Path) -> None:
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rid, token = action_log.new_request()
    try:
        record_validation_attempt(tmp_path, "pack-a", {"passed": False, "reason": "tests failed"})
    finally:
        action_log.end_request(token)
    record_validation_attempt(tmp_path, "pack-a", {"passed": False, "reason": "from the CLI"})
    attempts = load_pack(tmp_path, "pack-a")["verification"]["attempts"]
    assert attempts[0]["request"] == rid and "request" not in attempts[1]


def test_address_classes_never_keep_the_address() -> None:
    assert [action_log.address_class(h) for h in ("127.0.0.1", "::1", "192.168.1.9", "10.0.0.2", "8.8.8.8",
                                                   "testclient", None)] == \
        ["loopback", "loopback", "private", "private", "public", "unknown", "unknown"]


def test_summary_counts_refusals_per_route_per_day(tmp_path: Path) -> None:
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    for days, status in ((0, 401), (0, 401), (0, 200), (1, 409), (30, 401)):
        action_log.append(action_log.entry(method="POST", route="/audit/packs/{pack_id}/status", path_params={},
                                           caller="none", client_host="127.0.0.1", status=status, ms=1, rid="r",
                                           at=now - timedelta(days=days)))
    s = action_log.summary(now=now)
    assert s["requests"] == 4  # the 30-day-old line is outside the window
    assert s["refused"] == [{"day": "2026-12-03", "route": "POST /audit/packs/{pack_id}/status", "count": 2},
                            {"day": "2026-12-02", "route": "POST /audit/packs/{pack_id}/status", "count": 1}]


def test_summary_buckets_aware_rows_by_their_utc_day(tmp_path: Path) -> None:
    log = action_log.log_path(tmp_path)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"at": "2026-12-04T01:00:00+10:00", "method": "POST", "route": "/x", '
                   '"status": 401, "caller": "none"}\n', encoding="utf-8")

    s = action_log.summary(tmp_path, now=datetime(2026, 12, 3, 16, tzinfo=UTC))

    assert s["requests"] == 1
    assert s["refused"] == [{"day": "2026-12-03", "route": "POST /x", "count": 1}]


def test_summary_counts_a_row_without_a_utc_offset_and_takes_a_naive_now(tmp_path: Path) -> None:
    # pack-ai-code-auditor-b40d953c57: a naive `at` (legacy or hand-written row) used to raise TypeError
    # comparing against the aware window start, failing the whole /ui/trust summary.
    log = action_log.log_path(tmp_path)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"at": "2026-12-03T10:00:00", "method": "POST", "route": "/x", "status": 401, "caller": "none"}\n'
                   '{"at": "2026-12-03T11:00:00+00:00", "method": "POST", "route": "/x", "status": 200, '
                   '"caller": "none"}\n', encoding="utf-8")
    for now in (datetime(2026, 12, 3, 12, tzinfo=UTC), datetime(2026, 12, 3, 12)):
        s = action_log.summary(tmp_path, now=now)
        assert s["requests"] == 2
        assert s["refused"] == [{"day": "2026-12-03", "route": "POST /x", "count": 1}]


def test_a_tail_window_that_opens_on_a_line_boundary_keeps_its_first_line(tmp_path: Path) -> None:
    # pack-ai-code-auditor-c991be9147: the first line of a tail window was always dropped as a seek fragment,
    # even when the window began exactly after a newline and that line was whole.
    log = action_log.log_path(tmp_path)
    log.parent.mkdir(parents=True, exist_ok=True)
    first, second, third = (json.dumps({"n": i}) + "\n" for i in range(3))
    log.write_text(first + second + third, encoding="utf-8")
    assert action_log.read(tmp_path, tail_bytes=len(second + third)) == [{"n": 1}, {"n": 2}]
    assert action_log.read(tmp_path, tail_bytes=len(second + third) - 1) == [{"n": 2}]  # a cut line is dropped
    assert action_log.read(tmp_path, tail_bytes=len(second + third) + 1) == [{"n": 1}, {"n": 2}]


def test_a_non_numeric_status_skips_the_row_not_the_summary(tmp_path: Path) -> None:
    # pack-ai-code-auditor-f169145739: int("403 Forbidden") raised out of summary(), failing /ui/trust.
    log = action_log.log_path(tmp_path)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"at": "2026-12-03T10:00:00+00:00", "method": "POST", "route": "/x", "status": "403 Forbidden"}\n'
                   '{"at": "2026-12-03T11:00:00+00:00", "method": "POST", "route": "/x", "status": 401}\n',
                   encoding="utf-8")
    s = action_log.summary(tmp_path, now=datetime(2026, 12, 3, 12, tzinfo=UTC))
    assert s["requests"] == 2
    assert s["refused"] == [{"day": "2026-12-03", "route": "POST /x", "count": 1}]


def test_a_refusal_says_why_by_label_never_its_text(api: TestClient) -> None:
    """A claim on a held pack names the reason in the line and the way on in the answer, and the text stays out."""
    tok = agent_tokens.add("cursor", "work")  # a claim takes an agent's own token
    assert api.post("/audit/packs/pack-a/status", headers={"X-API-Token": tok},
                    json={"status": "claimed"}).status_code == 200
    r = api.post("/audit/packs/pack-a/status", headers={"X-API-Token": tok}, json={"status": "claimed"})
    assert r.status_code == 409 and "packs_bundle lists only packs a claim can take" in r.json()["detail"]["error"]
    refusal_text = r.json()["detail"]["error"]
    row = action_log.read()[-1]
    assert row["detail"]["refusal"] == "pack_held"
    assert refusal_text not in action_log.log_path().read_text()
    new_line = action_log.log_path().read_text().splitlines()[-1]
    assert "packs_bundle" not in new_line and "pick another pack" not in new_line


def test_a_rejected_body_names_its_fields_and_never_their_values(api: TestClient) -> None:
    r = api.post("/audit/packs/pack-a/feedback", headers={"X-API-Token": TOKEN},
                 json={"category": "VALUE_SECRET", "message": "MSG_SECRT"})
    assert r.status_code == 422 and r.json()["detail"]  # FastAPI's own answer, unchanged
    detail = action_log.read()[-1]["detail"]
    assert detail["refusal"] == "invalid_request"
    assert "body.message:string_too_short" in detail["invalid"]
    assert any(f.startswith("body.category:") for f in detail["invalid"])
    raw = action_log.log_path().read_text()
    assert "VALUE_SECRET" not in raw and "MSG_SECRT" not in raw


def test_a_rejected_dict_field_never_logs_the_callers_keys(api: TestClient) -> None:
    """A dict field's keys are the caller's words: a failing entry under one names its place as ``@key``."""
    r = api.post("/audit/validate_patch", headers={"X-API-Token": TOKEN},
                 json={"repo": "x", "patch": "p", "pack_tests": {"ghp_SECRETKEY123": [1]}})
    assert r.status_code == 422
    detail = action_log.read()[-1]["detail"]
    assert detail["refusal"] == "invalid_request"
    assert "body.pack_tests.@key.0:string_type" in detail["invalid"]
    assert "SECRETKEY" not in action_log.log_path().read_text()


def test_a_missing_pack_is_labelled(api: TestClient) -> None:
    r = api.post("/audit/packs/no-such-pack/status", headers={"X-API-Token": TOKEN}, json={"status": "open"})
    assert r.status_code == 404
    assert action_log.read()[-1]["detail"]["refusal"] == "pack_not_found"


def test_mcp_gives_the_pick_another_pack_advice_once() -> None:
    import httpx

    from auditor import mcp_server

    held = httpx.Response(409, json={"detail": {"error": "pack p is already claimed; pick another pack: "
                                                         "packs_bundle lists only packs a claim can take"}})
    assert mcp_server._explain(held).lower().count("pick another pack") == 1
    # pack-ai-code-auditor-1868e52950: a 409 whose own text never names packs_bundle must not send the agent to it
    other = httpx.Response(409, json={"detail": "conflict"})
    text = mcp_server._explain(other)
    assert "packs_bundle" not in text
    assert text.startswith("conflict") and "retry" in text.lower()


def test_a_busy_validator_is_logged_as_busy(api: TestClient, monkeypatch) -> None:
    import threading

    monkeypatch.setattr(api_evidence, "_validate_slots", threading.BoundedSemaphore(1))
    api_evidence._validate_slots.acquire()
    r = api.post("/audit/validate_patch", headers={"X-API-Token": TOKEN},
                 json={"repo": "r", "patch": "x", "pack_id": "pack-a"})
    assert r.status_code == 429
    assert action_log.read()[-1]["detail"]["refusal"] == "validate_busy"


def test_the_first_reason_stands_and_an_unnamed_refusal_reads_unlabelled() -> None:
    _, token = action_log.new_request()
    try:
        action_log.refuse("pack_held")
        action_log.refuse("invalid_request")
        action_log.refuse("two words")
        cur = action_log.current()
        action_log.close_refusal(cur, 409)
        assert cur["detail"] == {"refusal": "pack_held"}
    finally:
        action_log.end_request(token)
    for status, want in ((404, {"refusal": action_log.UNLABELLED}), (200, {}), (500, {})):
        cur = {"id": "x"}
        action_log.close_refusal(cur, status)
        assert cur.get("detail", {}) == want


def test_rejected_feedback_does_not_note_the_category(api: TestClient) -> None:
    """POST /audit/packs/{pack_id}/feedback notes the category only after record accepts it.

    A missing pack (404) or a body record rejects (422) must not leave the client category on the action line.
    """
    body = {"category": "false_positive", "message": "The cited query is parameterised; nothing to fix."}
    missing = api.post("/audit/packs/no-such-pack/feedback", headers={"X-API-Token": TOKEN}, json=body)
    assert missing.status_code == 404
    assert "category" not in action_log.read()[-1].get("detail", {})

    rejected = api.post(
        "/audit/packs/pack-a/feedback", headers={"X-API-Token": TOKEN},
        json={"category": "root_example", "message": "The cited query is parameterised; nothing to fix."},
    )
    assert rejected.status_code == 422
    assert "category" not in action_log.read()[-1].get("detail", {})

    ok = api.post("/audit/packs/pack-a/feedback", headers={"X-API-Token": TOKEN}, json=body)
    assert ok.status_code == 200, ok.text
    assert action_log.read()[-1]["detail"]["category"] == "false_positive"


def test_an_entry_json_cant_write_is_logged_not_raised(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setenv("AI_AUDIT_ACTION_LOG", str(tmp_path / "log.jsonl"))
    action_log.append({"detail": {1: "a", "b": 2}})  # keys of two types can't be sorted
    assert "could not append" in caplog.text
    action_log.append({"id": "next"})
    assert json.loads((tmp_path / "log.jsonl").read_text()) == {"id": "next"}
