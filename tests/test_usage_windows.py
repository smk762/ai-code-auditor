"""Tests for the argus-tally client's plan windows and readings paths (#1837)."""
from __future__ import annotations

import io
import json
import urllib.error
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

import cli
from auditor import audit_api, tally_client, ui_contract
from auditor.api_models.spend import PlanWindows

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
BASE = "http://127.0.0.1:8410"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "ARGUS_TALLY_URL",
        "AI_AUDIT_TALLY_URL",
        "ARGUS_TALLY_API_TOKEN",
        "AI_AUDIT_TALLY_API_TOKEN",
        "ARGUS_PLAIN_HTTP_KEY_HOSTS",
    ):
        monkeypatch.delenv(name, raising=False)


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            data, self._body = self._body, b""
            return data
        data, self._body = self._body[:n], self._body[n:]
        return data

    read1 = read

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _http_error(code: int, body: dict | str, url: str = f"{BASE}/v1/windows/readings") -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs=None, fp=io.BytesIO(raw))


def _sample_windows_payload(*, version: str = "1.0") -> dict:
    return {
        "tally_version": version,
        "generated_at": "2026-12-16T12:00:00Z",
        "rules": {
            "min_readings": 3,
            "min_span_share": 0.25,
            "min_span_hours": 0.5,
            "recent_hours": 24.0,
            "spare_below_pct": 80.0,
            "stale_after_minutes": {"collector": 60.0, "person": 1440.0},
        },
        "windows": [
            {
                "provider": "anthropic",
                "group": "Claude plan",
                "window": "weekly",
                "window_hours": 168.0,
                "used_pct": 26.0,
                "left_pct": 74.0,
                "resets_at": "2026-12-19T12:00:00Z",
                "resets_in_hours": 72.0,
                "window_left_pct": 42.9,
                "stale": False,
                "reading": {
                    "used_pct": 26.0,
                    "resets_at": "2026-12-19T12:00:00Z",
                    "read_at": "2026-12-16T12:00:00Z",
                    "age_minutes": 0.0,
                    "source": "person",
                    "note": "checked settings page",
                },
                "so_far": {
                    "pct_per_hour": 0.2708,
                    "started_at": "2026-12-12T12:00:00Z",
                    "elapsed_hours": 96.0,
                    "reason": None,
                },
                "recent": {
                    "pct_per_hour": 0.5,
                    "readings": 3,
                    "span_hours": 12.0,
                    "since": "2026-12-16T00:00:00Z",
                    "until": "2026-12-16T12:00:00Z",
                    "used_from_pct": 20.0,
                    "used_to_pct": 26.0,
                    "period_hours": 24.0,
                    "min_readings": 3,
                    "min_span_hours": 6.0,
                    "reason": None,
                },
                "projection": {
                    "basis": "recent",
                    "hours_to_reset": 72.0,
                    "projected_used_pct": 62.0,
                    "spare_pct": 38.0,
                    "use_all_pct_per_hour": 1.0278,
                    "runs_out_at": None,
                    "runs_out_hours_before_reset": None,
                    "at_so_far_rate": {
                        "projected_used_pct": 45.5,
                        "runs_out_at": None,
                        "verdict": "spare",
                        "agrees": True,
                    },
                },
                "no_projection": None,
                "verdict": "spare",
                "summary": "At the recent rate 38% is left unused at the reset.",
            }
        ],
    }


def test_plan_windows_fetches_strips_version_and_matches_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    seen: list[str] = []

    def fake_open_peer(req, timeout=30.0):
        seen.append(req.full_url)
        return _FakeResp(_sample_windows_payload())

    monkeypatch.setattr(tally_client, "open_peer", fake_open_peer)
    rep = tally_client.plan_windows(now=NOW)

    assert seen == [f"{BASE}/v1/windows"]
    assert "tally_version" not in rep
    PlanWindows.model_validate(rep)


@pytest.mark.parametrize(
    "setup",
    ["unset", "off", "peer_refused", "unreachable", "bad_version"],
)
def test_plan_windows_fails_open_with_null_expected_windows(monkeypatch: pytest.MonkeyPatch, setup: str) -> None:
    if setup == "off":
        monkeypatch.setenv("ARGUS_TALLY_URL", "off")
    elif setup == "peer_refused":
        monkeypatch.setenv("ARGUS_TALLY_URL", "http://example.invalid:8410")
    elif setup == "unreachable":
        monkeypatch.setenv("ARGUS_TALLY_URL", BASE)

        def boom(req, timeout=30.0):
            raise OSError("connection refused")

        monkeypatch.setattr(tally_client, "open_peer", boom)
    elif setup == "bad_version":
        monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
        monkeypatch.setattr(
            tally_client,
            "open_peer",
            lambda req, timeout=30.0: _FakeResp(_sample_windows_payload(version="2.0")),
        )

    rep = tally_client.plan_windows(now=NOW)
    PlanWindows.model_validate(rep)
    got = [(w["provider"], w["group"], w["window"]) for w in rep["windows"]]
    assert got == list(tally_client.EXPECTED)
    for w in rep["windows"]:
        assert w["used_pct"] is None
        assert w["left_pct"] is None
        assert w["no_projection"]["code"] == "no_reading"


@pytest.mark.parametrize("broken", [{"windows": None}, {"windows": [{"provider": "xai"}]}, {"rules": {}}])
def test_plan_windows_wrong_shape_is_unknown(monkeypatch: pytest.MonkeyPatch, broken: dict) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda *a, **k: _FakeResp({**_sample_windows_payload(), **broken}))
    rep = tally_client.plan_windows(now=NOW)

    assert rep["windows"] and all(w["used_pct"] is None and "wrong shape" in w["summary"] for w in rep["windows"])
    PlanWindows.model_validate(rep)


def test_record_window_reading_posts_with_bearer_and_returns_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setenv("ARGUS_TALLY_API_TOKEN", "loopback-reading-token")
    captured: list = []

    def fake_open_peer(req, timeout=30.0):
        captured.append(req)
        return _FakeResp(_sample_windows_payload())

    monkeypatch.setattr(tally_client, "open_peer", fake_open_peer)
    rep = tally_client.record_window_reading(
        "anthropic",
        "weekly",
        26.0,
        "2026-12-19T12:00:00Z",
        group="Claude plan",
        note="checked settings page",
    )

    assert "tally_version" not in rep
    PlanWindows.model_validate(rep)
    req = captured[0]
    assert req.full_url == f"{BASE}/v1/windows/readings"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer loopback-reading-token"
    assert json.loads(req.data.decode("utf-8")) == {
        "provider": "anthropic",
        "window": "weekly",
        "used_pct": 26.0,
        "resets_at": "2026-12-19T12:00:00Z",
        "group": "Claude plan",
        "note": "checked settings page",
    }


@pytest.mark.parametrize("code", [400, 422])
def test_record_window_reading_converts_http_400_422_to_value_error_and_cli_exit(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)

    def fail(req, timeout=30.0):
        raise _http_error(code, {"detail": "resets_at is too far away"}, req.full_url)

    monkeypatch.setattr(tally_client, "open_peer", fail)
    with pytest.raises(ValueError, match="resets_at is too far away"):
        tally_client.record_window_reading("anthropic", "5h", 10.0, "2026-12-30T00:00:00Z")

    monkeypatch.setattr(
        "sys.argv",
        [
            "ai-audit",
            "provider-usage",
            "reading",
            "anthropic",
            "5h",
            "--used-pct",
            "10",
            "--resets-at",
            "2026-12-30T00:00:00Z",
        ],
    )
    with pytest.raises(SystemExit, match="provider-usage reading: resets_at is too far away"):
        cli.main()


def test_window_lines_and_cli_windows(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda req, timeout=30.0: _FakeResp(_sample_windows_payload()))

    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "windows"])
    cli.main()
    out = capsys.readouterr().out
    assert "anthropic · Claude plan · weekly: At the recent rate 38% is left unused at the reset." in out
    assert "(read 2026-12-16T12:00:00Z)" in out

    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "windows", "--json"])
    cli.main()
    parsed = json.loads(capsys.readouterr().out)
    assert "tally_version" not in parsed
    PlanWindows.model_validate(parsed)


def test_usage_windows_route_matches_ui_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda req, timeout=30.0: _FakeResp(_sample_windows_payload()))

    client = TestClient(audit_api.app)
    resp = client.get("/audit/usage/windows.json")
    assert resp.status_code == 200
    route = ui_contract.route_for(audit_api.app, "GET", "/audit/usage/windows.json")
    assert route is not None
    assert ui_contract.mismatch(route, resp.json()) == ""
