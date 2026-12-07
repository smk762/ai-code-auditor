"""The API action log (#269): every write request, refused ones included, one append-only line, nothing secret."""
from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, audit_api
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
    monkeypatch.setattr(audit_api, "_output_dir", lambda: str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", TOKEN)
    return TestClient(audit_api.app, raise_server_exceptions=False)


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
        if path != "/mcp":  # the MCP endpoint and the GitHub hook authenticate their own way
            assert r.status_code in (401, 422) and row["caller"] == "none", (method, path, r.status_code)


def test_reads_are_not_logged(api: TestClient) -> None:
    api.get("/audit/packs/pack-a")
    assert action_log.read() == []


def test_nothing_secret_is_written(api: TestClient) -> None:
    patch = "diff --git a/x.py b/x.py\n+SECRET_PATCH_BODY = 1\n"
    api.post("/audit/validate_patch?debug=QUERY_SECRET", headers={"X-API-Token": TOKEN, "Authorization": "Bearer JWT_SECRET"},
             json={"repo": "r", "patch": patch, "pack_id": "pack-a"})
    api.post("/audit/packs/pack-a/status", headers={"X-API-Token": "wrong-" + TOKEN}, json={"status": "claimed"})
    raw = action_log.log_path().read_text()
    for secret in (TOKEN, "SECRET_PATCH_BODY", "QUERY_SECRET", "JWT_SECRET", "testclient"):
        assert secret not in raw
    rows = action_log.read()
    assert [r["caller"] for r in rows] == ["token", "none"]
    assert set(rows[0]) == {"at", "id", "method", "route", "ids", "caller", "client", "status", "ms"}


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
    r = api.post("/audit/packs/pack-a/status", headers={"X-API-Token": TOKEN}, json={"status": "claimed"})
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
