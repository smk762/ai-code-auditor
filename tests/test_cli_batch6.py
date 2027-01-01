"""cli: deadlines across a DST change, id lists with spaces, and flags checked before the work they guard."""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli


def _argv(monkeypatch, tmp_path: Path, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["ai-audit", *argv])
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=False, auth_code_env="X", repos=[], output_dir=str(tmp_path)))


def _pack_loop_run(monkeypatch) -> dict:
    """What ``ai-audit pack-loop`` hands ``pack_loop.run``."""
    from auditor import pack_loop

    seen: dict = {}
    monkeypatch.setattr(pack_loop, "run",
                        lambda out, **kw: seen.update(kw) or pack_loop.Report(started_at="x", stopped="dry run"))
    return seen


@pytest.fixture
def dst_tonight(monkeypatch):
    """The host's clocks change 12 hours from now, by an hour forward ("spring") or back ("autumn")."""
    def set_zone(change: str) -> None:
        at = datetime.now().astimezone() + timedelta(hours=12)  # in UTC, which XST is too
        later = at + timedelta(days=120)
        start, end = (at, later) if change == "spring" else (later, at)
        end += timedelta(hours=1)  # a rule's time is on the clock it ends: summer time's, an hour ahead
        start, end = (f"{t.timetuple().tm_yday - 1}/{t:%H:%M:%S}" for t in (start, end))
        monkeypatch.setenv("TZ", f"XST0XDT,{start},{end}")
        time.tzset()

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield set_zone
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(("change", "by"), [("spring", 3600), ("autumn", -3600)])
def test_the_clocks_change_twelve_hours_from_now(dst_tonight, change, by) -> None:
    now = time.time()
    dst_tonight(change)
    before, after = (time.localtime(now + 12 * 3600 + s).tm_gmtoff for s in (-60, 60))
    assert after - before == by


@pytest.mark.parametrize("change", ["spring", "autumn"])
def test_the_pack_loops_until_is_the_clock_time_asked_for_across_a_dst_change(monkeypatch, tmp_path, dst_tonight,
                                                                              change) -> None:
    dst_tonight(change)
    until = (datetime.now() - timedelta(minutes=5)).strftime("%H:%M")  # just past: tomorrow's
    seen = _pack_loop_run(monkeypatch)
    _argv(monkeypatch, tmp_path, "pack-loop", "--dry-run", "--until", until)
    cli.main()
    assert seen["deadline"].astimezone().strftime("%H:%M") == until
    assert seen["deadline"] > datetime.now().astimezone() + timedelta(hours=20)


@pytest.mark.parametrize("change", ["spring", "autumn"])
def test_a_compare_runs_until_is_the_clock_time_asked_for_across_a_dst_change(monkeypatch, tmp_path, capsys,
                                                                              dst_tonight, change) -> None:
    from auditor import comparison_report, comparison_sample, comparisons

    dst_tonight(change)
    until = (datetime.now() - timedelta(minutes=5)).strftime("%H:%M")
    monkeypatch.setattr(comparisons, "by_name", lambda *a, **k: SimpleNamespace(name="t", sample_ids=[]))
    monkeypatch.setattr(comparison_sample, "plan", lambda *a, **k: {"complete": False})
    monkeypatch.setattr(comparison_report, "sample", lambda *a, **k: {})
    monkeypatch.setattr(comparison_sample, "night_budgets", lambda *a, **k: {})
    monkeypatch.setattr(comparison_sample, "lanes", lambda *a, **k: {})
    _argv(monkeypatch, tmp_path, "compare", "run", "t", "--dry-run", "--json", "--until", until)
    cli.main()
    stop = datetime.fromisoformat(json.loads(capsys.readouterr().out)["deadline"])
    assert stop.astimezone().strftime("%H:%M") == until


def test_pack_loop_ids_may_have_spaces_after_the_commas(monkeypatch, tmp_path) -> None:
    seen = _pack_loop_run(monkeypatch)
    _argv(monkeypatch, tmp_path, "pack-loop", "--dry-run", "--ids", "pack-a, pack-b , ")
    cli.main()
    assert seen["ids"] == ["pack-a", "pack-b"]


@pytest.mark.parametrize("note", [[], ["--note", "  "]])
def test_an_exemption_without_its_reason_says_what_is_missing(monkeypatch, tmp_path, note) -> None:
    _argv(monkeypatch, tmp_path, "packs", "--exempt", "--id", "pack-class-x", "--repo", "r", *note)
    with pytest.raises(SystemExit, match="--note <reason>"):
        cli.main()


def test_readiness_dry_run_without_packs_is_refused_before_the_scan(monkeypatch, tmp_path) -> None:
    from auditor import repo_readiness

    ran: list = []
    monkeypatch.setattr(repo_readiness, "run", lambda *a, **k: ran.append(a) or {"repos": {}})
    _argv(monkeypatch, tmp_path, "readiness", "--dry-run")
    with pytest.raises(SystemExit, match="--dry-run goes with --packs"):
        cli.main()
    assert ran == []


@pytest.mark.parametrize(("argv", "inner"), [(["assign", "pack-r-1"], "auditor.pack_loop.use_task_routing"),
                                             (["sample", "t", "--dry-run"], "auditor.pack_loop.select")])
def test_compare_reports_a_missing_key_inside_as_itself_not_as_a_name_not_found(monkeypatch, tmp_path, argv,
                                                                                inner) -> None:
    from auditor import comparisons

    def broken(*a, **k):
        raise KeyError("severity")

    (tmp_path / "agent_packs").mkdir()
    (tmp_path / "agent_packs/INDEX.json").write_text(json.dumps({"packs": [{"id": "pack-r-1", "severity": "LOW"}]}))
    monkeypatch.setattr(comparisons, "by_name", lambda *a, **k: SimpleNamespace(name="t", tier="LOW", arms=[]))
    monkeypatch.setattr(inner, broken)
    _argv(monkeypatch, tmp_path, "compare", *argv)
    with pytest.raises(KeyError, match="severity"):
        cli.main()


@pytest.mark.parametrize(("argv", "said"), [(["assign", "pack-nope"], "no pack 'pack-nope'"),
                                            (["sample", "nope", "--dry-run"], "no comparison 'nope'")])
def test_compare_still_names_a_pack_or_comparison_it_does_not_know(monkeypatch, tmp_path, argv, said) -> None:
    _argv(monkeypatch, tmp_path, "compare", *argv)
    with pytest.raises(SystemExit, match=said):
        cli.main()


@pytest.mark.parametrize("error", [KeyError("units"), AttributeError("no get"), RuntimeError("odd")])
def test_the_watchdog_runs_its_checks_whatever_breaks_the_timers_snapshot(monkeypatch, tmp_path, caplog,
                                                                          error) -> None:
    from auditor import timers, watchdog

    def broken(*a, **k):
        raise error

    ran: list = []
    monkeypatch.setattr(timers, "write", broken)
    monkeypatch.setattr(watchdog, "run_checks", lambda *a, **k: ran.append("checks") or [])
    monkeypatch.setattr(watchdog, "write_report", lambda *a, **k: ran.append("report"))
    monkeypatch.setattr(watchdog, "alert", lambda *a, **k: ran.append("alert"))
    _argv(monkeypatch, tmp_path, "watchdog", "--no-container", "--json")
    cli.main()
    assert ran == ["checks", "report", "alert"]
    (said,) = [r for r in caplog.records if "timers snapshot not written" in r.getMessage()]
    assert said.exc_info and said.exc_info[1] is error  # reported with its traceback


def test_a_council_dry_run_says_what_the_outside_models_add(monkeypatch, tmp_path, capsys) -> None:
    from auditor import finding_class_council, outside_models

    monkeypatch.setattr(finding_class_council, "run",
                        lambda *a, **k: {"n": 21, "requests": 9, "est_usd": 0.5} if k["dry_run"] else pytest.fail("sent"))
    monkeypatch.setattr(outside_models, "configured_models", lambda: ["gemini/a", "xai/b"])
    _argv(monkeypatch, tmp_path, "eval", "classes", "--council", "--outside", "--dry-run")
    cli.main()
    out = capsys.readouterr().out
    assert "estimated $0.5000" in out
    assert "not in that estimate: gemini/a, xai/b, up to 3 requests each" in out
    monkeypatch.setattr(outside_models, "configured_models", list)
    with pytest.raises(SystemExit, match="no outside model has its key set"):  # as the real run would
        cli.main()


@pytest.mark.parametrize("argv", [["search", "q", "--top-k", "0"], ["search", "q", "--top-k", "21"],
                                  ["ask", "q", "--iterations", "0"], ["ask", "q", "--max-context-tokens", "-5"]])
def test_a_limit_outside_its_range_is_a_usage_error(monkeypatch, tmp_path, capsys, argv) -> None:
    from auditor import rag_client

    monkeypatch.setattr(rag_client, "search", lambda *a, **k: pytest.fail("searched"))
    monkeypatch.setattr(cli, "CopilotEngine", lambda *a, **k: pytest.fail("asked"))
    _argv(monkeypatch, tmp_path, *argv)
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 2 and argv[2] in capsys.readouterr().err


def test_search_takes_both_ends_of_its_range(monkeypatch, tmp_path) -> None:
    from auditor import rag_client

    seen: list = []
    monkeypatch.setattr(rag_client, "search", lambda *a, **k: seen.append(k["top_k"]) or {})
    for k in ("1", "20"):
        _argv(monkeypatch, tmp_path, "search", "q", "--json", "--top-k", k)
        cli.main()
    assert seen == [1, 20]
