"""Tests for the argus-tally client's Google usage, sync and CLI paths (#1837)."""
from __future__ import annotations

import io
import json
import time
import urllib.error
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

import cli
from auditor import audit_api, tally_client, ui_contract
from auditor.api_models.spend import GoogleUsage
from auditor.spend_ledger import SpendLedger, budget_month_start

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


def _http_error(code: int, body: dict | str, url: str = f"{BASE}/v1/sync") -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs=None, fp=io.BytesIO(raw))


def _sample_google_payload(*, version: str = "1.0") -> dict:
    return {
        "tally_version": version,
        "generated_at": "2026-12-16T12:00:00Z",
        "sources": [
            {
                "id": "billing",
                "label": "Google Cloud bill (BigQuery export)",
                "status": "ok",
                "detail": "",
                "tried_at": "2026-12-16T11:55:00Z",
                "ok_at": "2026-12-16T11:55:00Z",
            },
            {
                "id": "monitoring",
                "label": "Live API usage (Cloud Monitoring)",
                "status": "ok",
                "detail": "",
                "tried_at": "2026-12-16T11:55:00Z",
                "ok_at": "2026-12-16T11:55:00Z",
            },
            {
                "id": "antigravity",
                "label": "Antigravity quotas (agy)",
                "status": "ok",
                "detail": "",
                "tried_at": "2026-12-16T11:55:00Z",
                "ok_at": "2026-12-16T11:55:00Z",
            },
        ],
        "billing": {
            "month_start": budget_month_start(NOW.date()).isoformat(),
            "through": "2026-12-16T11:00:00Z",
            "services": [
                {"service": "Gemini API", "projects": ["p-main"], "gross": 12.5, "credits": -2.5, "net": 10.0}
            ],
            "gross": 12.5,
            "credits": -2.5,
            "net": 10.0,
            "ledger_gemini": 999.0,  # overwritten from SpendLedger
        },
        "balances": [
            {
                "provider": "gemini",
                "reading": 100.0,
                "read_at": "2026-12-01T00:00:00Z",
                "net_since": 10.0,
                "left": 90.0,
                "through": "2026-12-16T11:00:00Z",
            }
        ],
        "live": {
            "requests": [
                {"service": "Gemini API", "project": "p-main", "credential": "key-1", "day": 42.0, "hour": 5.0, "failed": 1.0}
            ],
            "output_tokens": [{"model": "gemini-2.5-pro", "day": 1234.0, "hour": 120.0}],
            "limits": [
                {
                    "model": "gemini-2.5-pro",
                    "project": "p-main",
                    "limit_name": "rpm",
                    "used": 5.0,
                    "limit": 60.0,
                    "refused": 0.0,
                }
            ],
        },
        "quotas": [
            {
                "group": "Gemini Models",
                "window": "weekly",
                "remaining_pct": 74.6,
                "resets_at": "2026-12-20T00:00:00Z",
                "read_at": "2026-12-16T11:55:00Z",
                "stale": False,
            },
            {
                "group": "Claude Models",
                "window": "5h",
                "remaining_pct": 20.0,
                "resets_at": "2026-12-16T10:00:00Z",
                "read_at": "2026-12-16T09:00:00Z",
                "stale": True,
            },
        ],
    }


def _ledger_with_credits(tmp_path: Path) -> SpendLedger:
    ledger = SpendLedger(tmp_path / "ledger.db")
    ledger.record_credit("gemini", 100.0, ts=datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp())
    ledger.record_credit("vertex", 50.0, ts=datetime(2026, 12, 2, 0, 0, tzinfo=UTC).timestamp())
    ledger.record("scan", "gemini/gemini-2.5-flash", 1_000_000, 500_000)
    return ledger


def test_google_usage_sends_readings_strips_version_and_overlays_ledger(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    seen: list[str] = []

    def fake_open_peer(req, timeout=30.0):
        seen.append(req.full_url)
        return _FakeResp(_sample_google_payload())

    monkeypatch.setattr(tally_client, "open_peer", fake_open_peer)
    ledger = _ledger_with_credits(tmp_path)
    rep = tally_client.google_usage(ledger=ledger, now=NOW)

    assert len(seen) == 1
    parsed = urlparse(seen[0])
    assert parsed.path == "/v1/google/usage"
    qs = parse_qs(parsed.query)
    start = budget_month_start(NOW.date())
    assert qs["month_start"] == [datetime(start.year, start.month, start.day).astimezone().isoformat()]
    assert qs["gemini_reading"] == ["100.0"]
    assert "gemini_read_at" in qs
    assert qs["vertex_reading"] == ["50.0"]
    assert "vertex_read_at" in qs

    assert "tally_version" not in rep
    expected_gemini = round(ledger.spent_by_provider().get("gemini", 0.0), 4) + 0.0
    assert expected_gemini > 0
    assert rep["billing"]["ledger_gemini"] == expected_gemini
    # Validate strictly against GoogleUsage(Shape) (extra="forbid")
    GoogleUsage.model_validate(rep)


def test_the_bill_starts_when_the_ledger_month_does(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """East of UTC a bare date would leave the month's first hours off the bill but in ``ledger_gemini`` beside it."""
    sent: list[str] = []

    def get(url: str, **_: object) -> dict:
        sent.append(parse_qs(urlparse(url).query)["month_start"][0])
        return {"billing": None}

    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "_get_json", get)
    ledger = _ledger_with_credits(tmp_path)
    monkeypatch.setenv("TZ", "Australia/Perth")
    time.tzset()
    try:
        tally_client.google_usage(ledger)
        ledger_since = ledger._since()
    finally:
        monkeypatch.undo()
        time.tzset()
    assert sent[0].endswith("T00:00:00+08:00")
    assert datetime.fromisoformat(sent[0]).timestamp() == ledger_since


@pytest.mark.parametrize("url_val", [None, "off"])
def test_google_usage_unset_or_off_fails_open_with_null_figures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url_val: str | None
) -> None:
    if url_val is not None:
        monkeypatch.setenv("ARGUS_TALLY_URL", url_val)
    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)

    assert all(s["status"] == "off" for s in rep["sources"])
    assert rep["billing"] is None
    assert rep["balances"] == []
    assert rep["live"] is None
    assert rep["quotas"] == []
    GoogleUsage.model_validate(rep)


def test_google_usage_peer_refused_returns_error_with_null_figures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", "http://example.invalid:8410")
    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)

    assert rep["sources"]
    assert all(s["status"] == "error" for s in rep["sources"])
    assert rep["billing"] is None
    assert rep["balances"] == []
    assert rep["live"] is None
    assert rep["quotas"] == []
    GoogleUsage.model_validate(rep)


def test_google_usage_connection_error_redacts_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    secret = "supersecret-token-value"

    def boom(req, timeout=30.0):
        raise OSError(f"boom https://user:{secret}@127.0.0.1:8410")

    monkeypatch.setattr(tally_client, "open_peer", boom)
    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)

    assert all(s["status"] == "error" for s in rep["sources"])
    assert secret not in rep["sources"][0]["detail"]
    assert "***@" in rep["sources"][0]["detail"]
    assert rep["billing"] is None
    GoogleUsage.model_validate(rep)


def test_google_usage_http_500_returns_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)

    def fail(req, timeout=30.0):
        raise _http_error(500, {"detail": "internal"}, req.full_url)

    monkeypatch.setattr(tally_client, "open_peer", fail)
    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)

    assert all(s["status"] == "error" for s in rep["sources"])
    assert rep["billing"] is None
    assert rep["live"] is None
    GoogleUsage.model_validate(rep)


def test_google_usage_unsupported_tally_version_returns_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda req, timeout=30.0: _FakeResp(_sample_google_payload(version="2.0")))

    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)
    assert all(s["status"] == "error" for s in rep["sources"])
    assert "2.0" in rep["sources"][0]["detail"]
    assert rep["billing"] is None
    GoogleUsage.model_validate(rep)


def test_sync_sends_bearer_token_and_parses_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setenv("ARGUS_TALLY_API_TOKEN", "loopback-secret-token")
    captured: list = []

    def fake_open_peer(req, timeout=30.0):
        captured.append(req)
        return _FakeResp(
            {
                "tally_version": "1.0",
                "results": {
                    "billing": {"status": "ok", "detail": "synced"},
                    "monitoring": {"status": "not_due", "detail": ""},
                },
            }
        )

    monkeypatch.setattr(tally_client, "open_peer", fake_open_peer)
    done = tally_client.sync(["billing", "monitoring"], force=True)

    assert done == {
        "billing": {"status": "ok", "detail": "synced"},
        "monitoring": {"status": "not_due", "detail": ""},
    }
    req = captured[0]
    assert req.full_url == f"{BASE}/v1/sync"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer loopback-secret-token"
    assert json.loads(req.data.decode("utf-8")) == {"sources": ["billing", "monitoring"], "force": True}


@pytest.mark.parametrize("code", [400, 401, 403, 422, 503])
def test_sync_converts_http_errors_to_redacted_value_error(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    secret = "supersecret-token-value"

    def fail(req, timeout=30.0):
        raise _http_error(code, {"detail": f"denied Authorization: Bearer {secret}"}, req.full_url)

    monkeypatch.setattr(tally_client, "open_peer", fail)
    with pytest.raises(ValueError) as exc_info:
        tally_client.sync()
    assert "denied" in str(exc_info.value)
    assert secret not in str(exc_info.value)


def test_sync_http_error_without_detail_uses_generic_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda req, timeout=30.0: (_ for _ in ()).throw(_http_error(503, "down")))

    with pytest.raises(ValueError, match="argus-tally HTTP 503"):
        tally_client.sync()


def test_sync_deeply_nested_json_error_uses_generic_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    nested = "[" * 10000 + "]" * 10000
    monkeypatch.setattr(
        tally_client,
        "open_peer",
        lambda req, timeout=30.0: (_ for _ in ()).throw(_http_error(503, nested)),
    )

    with pytest.raises(ValueError, match="argus-tally HTTP 503"):
        tally_client.sync()


@pytest.mark.parametrize("detail", ["", "   ", []])
def test_sync_http_error_blank_detail_uses_generic_fallback(
    monkeypatch: pytest.MonkeyPatch, detail: object,
) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(
        tally_client,
        "open_peer",
        lambda req, timeout=30.0: (_ for _ in ()).throw(_http_error(503, {"detail": detail})),
    )

    with pytest.raises(ValueError, match="argus-tally HTTP 503"):
        tally_client.sync()


def test_google_usage_reply_cut_short_returns_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)

    class CutShort(_FakeResp):
        length = 100  # what the connection still owed when it dropped

    monkeypatch.setattr(tally_client, "open_peer", lambda req, timeout=30.0: CutShort({}))
    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)

    assert all(s["status"] == "error" and "cut short" in s["detail"] for s in rep["sources"])
    assert rep["billing"] is None
    GoogleUsage.model_validate(rep)


@pytest.mark.parametrize(
    "broken",
    [
        {"sources": None},
        {"billing": {}},
        {"billing": []},
        {"live": {"requests": [{"service": "s", "project": "p", "credential": "c"}], "output_tokens": [], "limits": []}},
        {"balances": [{"provider": "gemini", "left": float("nan")}]},
        {"live": float("inf")},
    ],
)
def test_google_usage_wrong_shape_is_an_error_not_a_figure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: dict
) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda *a, **k: _FakeResp({**_sample_google_payload(), **broken}))
    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)

    assert all(s["status"] == "error" and s["detail"] for s in rep["sources"]) and rep["sources"]
    assert (rep["billing"], rep["live"], rep["balances"], rep["quotas"]) == (None, None, [], [])
    GoogleUsage.model_validate(rep)


def test_google_usage_lets_a_new_field_through(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    payload = {**_sample_google_payload(version="1.1"), "added_later": 1}
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda *a, **k: _FakeResp(payload))
    rep = tally_client.google_usage(ledger=SpendLedger(tmp_path / "ledger.db"), now=NOW)
    assert rep["billing"]["net"] == payload["billing"]["net"]


def test_cli_sync_exits_1_on_source_error_and_0_when_unset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "sync"])
    cli.main()  # the timer runs it on every host, so no tally is not a failure
    assert "billing: off (ARGUS_TALLY_URL is not set)" in capsys.readouterr().out

    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(
        tally_client,
        "sync",
        lambda sources, force=False: {"billing": {"status": "error", "detail": "bq failed"}},
    )
    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "sync"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 1
    assert "billing: error (bq failed)" in capsys.readouterr().out


def test_cli_sync_http_422_exits_with_clean_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(
        tally_client,
        "open_peer",
        lambda req, timeout=30.0: (_ for _ in ()).throw(_http_error(422, {"detail": "unknown source"})),
    )
    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "sync"])
    with pytest.raises(SystemExit, match="provider-usage sync: unknown source"):
        cli.main()


def test_google_lines_and_cli_show(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda req, timeout=30.0: _FakeResp(_sample_google_payload()))
    ledger = _ledger_with_credits(tmp_path)
    monkeypatch.setattr(tally_client, "get_ledger", lambda: ledger)

    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "show"])
    cli.main()
    out = capsys.readouterr().out
    assert "Sources:" in out
    assert "Google's bill" in out
    expected_gemini = round(ledger.spent_by_provider().get("gemini", 0.0), 4) + 0.0
    assert f"(this auditor's ledger has ${expected_gemini:,.2f} of Gemini calls)" in out
    assert "Balance gemini: $90.00 left" in out
    assert "74% left" in out  # floor(74.6)
    assert "unknown, has reset since it was read" in out  # stale quota

    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "show", "--json"])
    cli.main()
    parsed = json.loads(capsys.readouterr().out)
    assert "tally_version" not in parsed
    GoogleUsage.model_validate(parsed)


def test_google_usage_route_matches_ui_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARGUS_TALLY_URL", BASE)
    monkeypatch.setattr(tally_client, "open_peer", lambda req, timeout=30.0: _FakeResp(_sample_google_payload()))
    monkeypatch.setattr(tally_client, "get_ledger", lambda: _ledger_with_credits(tmp_path))

    client = TestClient(audit_api.app)
    resp = client.get("/audit/usage/google.json")
    assert resp.status_code == 200
    route = ui_contract.route_for(audit_api.app, "GET", "/audit/usage/google.json")
    assert route is not None
    assert ui_contract.mismatch(route, resp.json()) == ""
