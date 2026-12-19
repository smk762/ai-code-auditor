"""Services and schedules that are down reach the web app (auditor/service_checks.py, auditor/alerts.py). Wiki search
answered 502 on 2026-12-19 after its address changed, and only a person trying it found out."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

from auditor import alerts, service_checks, ui, ui_overview, watchdog
from auditor.service_checks import Dependency

NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)


def _dep(answers: list[str], **kw) -> Dependency:
    left = list(answers)
    return Dependency(**{"id": "x", "label": "X", "probe": lambda: left.pop(0), "affects": ("batch-review",),
                         "next_step": "Start X", **kw})


def _unit(name: str, **kw) -> dict:
    return {"unit": f"ai-audit-{name}", "health": "ok", "enabled": True, "schedule": "*-*-* 01:00:00", "paused": "",
            "next_run": (NOW + timedelta(hours=1)).isoformat(), "started_by": "", "state": "inactive", "runs": [], **kw}


def _jobs(tmp_path: Path, *units: dict, at: datetime = NOW) -> dict[str, dict]:
    (tmp_path / "timers.json").write_text(json.dumps({"generated_at": at.isoformat(), "units": list(units)}))
    return {c["name"]: c for c in service_checks.check_jobs(tmp_path, now=NOW)}


def _report(tmp_path: Path, *checks: watchdog.Check) -> None:
    watchdog.write_report(list(checks), tmp_path)


def test_a_service_that_is_down_fails_and_names_the_jobs_that_need_it() -> None:
    (c,) = service_checks.check_services(deps=[_dep(["refused", "refused"])], retry_after_s=0)
    assert c["status"] == "fail" and "X is down: refused" in c["detail"]
    assert c["affects"] == ["batch-review"] and c["next_step"] == "Start X"


def test_one_bad_answer_is_tried_again_and_an_optional_service_only_warns() -> None:
    assert service_checks.check_services(deps=[_dep(["blip", ""])], retry_after_s=0)[0]["status"] == "ok"
    (c,) = service_checks.check_services(deps=[_dep(["no", "no"], needed=False)], retry_after_s=0)
    assert c["status"] == "warn" and c["alert_key"]


def test_a_probe_that_raises_is_a_service_down_not_a_crash() -> None:
    def boom() -> str:
        raise OSError("no route")

    (c,) = service_checks.check_services(deps=[_dep([], probe=boom)], retry_after_s=0)
    assert c["status"] == "fail" and "no route" in c["detail"]


@pytest.mark.parametrize(("status", "up"), [(401, True), (403, True), (405, True), (404, False), (502, False)])
def test_a_webhook_is_up_when_its_route_answers_and_is_never_posted_to(monkeypatch, status: int, up: bool) -> None:
    reply = requests.Response()
    reply.status_code = status
    monkeypatch.setattr(requests, "get", lambda *a, **k: reply)
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("posted to a webhook"))
    assert (service_checks.http_problem("https://hook.example/secret-path", any_answer=True) == "") is up


def test_a_webhooks_path_never_reaches_the_report(monkeypatch) -> None:
    def refuse(url: str, **_: object) -> None:
        raise requests.ConnectionError(f"refused: {url}")

    monkeypatch.setattr(requests, "get", refuse)
    why = service_checks.http_problem("https://hook.example/secret-path")
    assert "hook.example" in why and "secret" not in why


def test_only_configured_services_are_probed(monkeypatch) -> None:
    for k in ("REDIS_URL", "RAG_CHAT_URL", "AI_AUDIT_RAG_INGEST_URL", "RAG_INGEST_URL", "GITHUB_TOKEN", "GH_TOKEN",
              "AI_AUDIT_GITHUB_TOKEN", "AI_AUDIT_PUBLIC_BASE_URL", "AI_AUDIT_MITHRANDIR_WEBHOOK_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AI_AUDIT_STATUS_WEBHOOKS", "")
    ids = {d.id for d in service_checks.dependencies()}
    assert "database" in ids and not ids & {"redis", "rag-search", "rag-ingest", "github", "api", "webhook-mithrandir"}
    monkeypatch.setenv("RAG_CHAT_URL", "https://search.example")
    assert "rag-search" in {d.id for d in service_checks.dependencies()}


def test_a_failed_job_names_the_job_it_starts(tmp_path: Path) -> None:
    got = _jobs(tmp_path, _unit("batch-review", health="fail", result="exit-code", exit_status="1"),
                _unit("pack-loop", started_by="ai-audit-batch-review", enabled=True, schedule="", next_run=""))
    assert list(got) == ["jobs:ai-audit-batch-review"]
    assert got["jobs:ai-audit-batch-review"]["affects"] == ["batch-review", "pack-loop"]


def test_a_schedule_that_will_not_fire_fails(tmp_path: Path) -> None:
    got = _jobs(tmp_path, _unit("off", enabled=False, health="warn"), _unit("unset", next_run=""),
                _unit("late", next_run=(NOW - timedelta(hours=2)).isoformat()), _unit("fine"))
    assert {n.removeprefix("jobs:ai-audit-"): c["alert_key"] for n, c in got.items()} == {
        "off": "off", "unset": "no-next", "late": "late"}
    assert all(c["status"] == "fail" for c in got.values())


def test_a_paused_running_or_hand_started_job_and_the_watchdog_itself_are_not_alerts(tmp_path: Path) -> None:
    got = _jobs(tmp_path, _unit("wiki-refresh", health="paused", paused="on purpose", enabled=False),
                _unit("merge-bot", state="activating", next_run=""), _unit("sshfs", enabled=False, schedule="", next_run=""),
                _unit("watchdog", health="fail"))
    assert list(got) == ["jobs"] and got["jobs"]["status"] == "ok"


def test_an_old_snapshot_is_a_failure_not_all_clear(tmp_path: Path) -> None:
    assert _jobs(tmp_path, _unit("fine"), at=NOW - timedelta(hours=4))["jobs:snapshot"]["status"] == "fail"


def test_both_checks_run_hourly() -> None:
    assert {"services", "jobs"} <= set(watchdog.CHECKS) and {"services", "jobs"} <= set(watchdog.RUNNERS)


def test_since_is_when_it_was_first_found_and_starts_again_after_a_recovery(tmp_path: Path) -> None:
    def since() -> str:
        return json.loads((tmp_path / "watchdog.json").read_text())["checks"][0]["since"]

    down, up = watchdog.Check("services:x", "fail", "down"), watchdog.Check("services:x", "ok", "up")
    _report(tmp_path, down)
    first = since()
    _report(tmp_path, down)
    assert first and since() == first
    _report(tmp_path, up)
    assert since() == ""
    _report(tmp_path, down)
    assert since() > first


def test_every_failure_is_an_alert_and_services_come_before_other_checks(tmp_path: Path) -> None:
    _report(tmp_path, watchdog.Check("spend:xai:credit", "fail", "out of credit"),
            watchdog.Check("prices:m", "warn", "no price", alert_key="unpriced"),
            watchdog.Check("services:redis", "warn", "Redis is down"), watchdog.Check("jobs:ai-audit-rest", "fail", "rest: off"),
            watchdog.Check("audit-api: reachable", "fail", "no container"), watchdog.Check("poll", "ok", "fine"))
    got = alerts.open_alerts(tmp_path)["alerts"]
    assert [(a["name"], a["kind"]) for a in got] == [
        ("audit-api: reachable", "service"), ("jobs:ai-audit-rest", "job"), ("spend:xai:credit", "check"),
        ("services:redis", "service")]


def test_a_stopped_watchdog_is_the_first_alert(tmp_path: Path) -> None:
    _report(tmp_path, watchdog.Check("services:x", "fail", "down"))
    got = alerts.open_alerts(tmp_path, now=datetime.now(UTC) + timedelta(hours=4))["alerts"]
    assert [a["kind"] for a in got] == ["watchdog", "service"]


def test_the_route_never_reads_a_broken_report_as_all_clear(tmp_path: Path, monkeypatch) -> None:
    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(audit_api.app)
    assert client.get("/audit/alerts.json").json() == {"ran_at": None, "alerts": []}
    (tmp_path / "watchdog.json").write_text("{half")
    assert client.get("/audit/alerts.json").status_code == 500


def test_the_overview_lists_what_is_down_once(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(ui, "summary_data", lambda _: {"errors": [], "last_run": None, "packs": None, "spend": None})
    (tmp_path / "timers.json").write_text(json.dumps({"units": [
        {"unit": "ai-audit-rest", "health": "fail"}, {"unit": "ai-audit-watchdog", "health": "fail"}]}))
    _report(tmp_path, watchdog.Check("jobs:ai-audit-rest", "fail", "rest: its last run failed"),
            watchdog.Check("services:x", "fail", "X is down", "Start X", affects=["batch-review"]))
    got = ui_overview.overview_data(tmp_path)["attention"]
    assert [a["text"] for a in got] == ["X is down. Affects batch-review. Next: Start X", "1 job failed on the host: ai-audit-rest"]


def test_an_outside_providers_key_is_probed_without_a_paid_call_and_a_dead_one_is_said(monkeypatch) -> None:
    from auditor.llm_client import probe_provider_key

    monkeypatch.setenv("AI_AUDIT_XAI_API_KEY", "k-secret")
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("a model was called"))
    reply = requests.Response()
    monkeypatch.setattr(requests, "get", lambda *a, **k: reply)
    reply.status_code = 200
    assert probe_provider_key("xai") == ""
    reply.status_code = 401
    why = probe_provider_key("xai")
    assert "401" in why and "k-secret" not in why
