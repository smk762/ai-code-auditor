"""The night page's table of errors the pack loop's sessions ended in, per provider (auditor/provider_errors.py)."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor.provider_errors import provider_errors, signature

NOW = datetime(2026, 11, 20, 6, tzinfo=UTC)


@pytest.mark.parametrize(("one", "other", "shown"), [
    ("HTTPError: 402 Client Error: Payment Required for url: https://api.example.com/v1/chat?key=abc",
     "HTTPError: 402 Client Error: Payment Required for url: https://api.example.com/v1/chat?key=xyz",
     "HTTPError: 402 Client Error: Payment Required for url: https://api.example.com/v1/chat"),
    ("KeyError: 'choices'", "KeyError: 'message'", "KeyError: '…'"),
    ("FileNotFoundError: [Errno 2] no /home/ana/repo/forge/a.py", "FileNotFoundError: [Errno 2] no /srv/harbour/b.py",
     "FileNotFoundError: [Errno <n>] no <path>"),
    ("rate limited, retry in 12.5s (request 0f3a9c1be2)", "rate limited, retry in 3s (request 77b01aa934)",
     "rate limited, retry in <n>s (request <id>)"),
    ("bad tool_calls[3].function.arguments\nTraceback", "bad tool_calls[11].function.arguments",
     "bad tool_calls[<n>].function.arguments"),
])
def test_the_same_fault_reads_the_same_without_ids_paths_or_parameters(one: str, other: str, shown: str) -> None:
    assert signature(one) == signature(other) == shown


def test_distinct_faults_stay_distinct() -> None:
    texts = ["402 Client Error: Payment Required", "429 Client Error: Too Many Requests",
             "the model stopped calling tools", "didn't answer in 60s", "didn't start in 60s"]
    assert len({signature(t) for t in texts}) == len(texts)
    assert signature(" \n") == "no error text"
    assert signature("fetch https://ana:hunter2@example.com/x failed") == "fetch https://***@example.com/x failed"


def _log(out: Path, day: str, *rows: dict) -> None:
    d = out / "pack_loop"
    d.mkdir(exist_ok=True)
    (d / f"{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "{cut short\n", encoding="utf-8")


GROK = {"model": "xai/grok-4.7"}


def test_errors_are_counted_per_provider_with_the_days_they_were_seen(tmp_path: Path) -> None:
    _log(tmp_path, "2026-11-18", {**GROK, "cost_usd": 0.2},
         {**GROK, "is_error": True, "subtype": "error_silent", "error": "the model stopped calling tools"},
         {**GROK, "preflight": "code_gone"})  # no session ran
    _log(tmp_path, "2026-11-19", {"model": "claude-opus-5-5", "cost_usd": 0.4},
         {**GROK, "is_error": True, "subtype": "error_silent", "error": "the model stopped calling tools"},
         {**GROK, "is_error": True, "subtype": "error_error", "error": "HTTPError: 402 Payment Required"},
         {**GROK, "is_error": True, "subtype": "error_turns", "error": "30 turns"},  # its own limit, not a fault
         {**GROK, "error": "audit API: HTTP Error 423: Locked"})
    _log(tmp_path, "2026-01-02", {**GROK, "error": "long ago", "is_error": True})
    (tmp_path / "pack_loop" / "skips-2026-11-19.jsonl").write_text('{"error": "another log"}\n', encoding="utf-8")

    got = provider_errors(tmp_path, now=NOW)

    assert got["latest"] == "2026-11-19" and got["total"] == 3
    assert [(p["id"], p["sessions"], p["errors"], p["at_limit"]) for p in got["providers"]] == [
        ("anthropic", 1, 0, 0), ("xai", 6, 4, 1)]
    by = {s["text"]: s for s in got["signatures"]}
    silent = by["the model stopped calling tools"]
    assert (silent["sessions"], silent["nights"], silent["first_seen"], silent["last_seen"], silent["new"]) == (
        2, 2, "2026-11-18", "2026-11-19", False)
    assert by["HTTPError: 402 Payment Required"]["new"] and by["HTTPError: 402 Payment Required"]["started"]
    assert by["audit API: HTTP Error 423: Locked"]["started"] is False  # before the model was asked anything


def test_where_a_box_was_kept_is_not_an_error(tmp_path: Path) -> None:
    """The loop notes a kept box in ``error`` for any boxed session with no PR, one that reached a verdict included."""
    kept = "agent box kept at /home/ana/boxes/b1 (no PR; don't run git in it)"
    _log(tmp_path, "2026-11-19", {"model": "claude-opus-5-5", "subtype": "success", "error": kept},
         {"model": "claude-opus-5-5", "subtype": "error_x", "is_error": True, "error": f"API Error: 529; {kept}"})

    got = provider_errors(tmp_path, now=NOW)

    assert [(p["sessions"], p["errors"]) for p in got["providers"]] == [(2, 1)]
    assert [s["text"] for s in got["signatures"]] == ["API Error: 529"]


def test_on_the_first_day_on_record_nothing_is_called_new(tmp_path: Path) -> None:
    _log(tmp_path, "2026-11-19", {**GROK, "error": "boom"})
    assert [s["new"] for s in provider_errors(tmp_path, now=NOW)["signatures"]] == [False]


def test_the_route_answers_with_no_pack_loop_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    r = TestClient(audit_api.app).get("/audit/night/provider-errors.json")
    assert r.status_code == 200 and r.json() == {"days": 30, "latest": None, "providers": [], "signatures": [],
                                                 "total": 0}
