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
    """A whole run: the two checks every full run has are added as passing where *checks* has none."""
    ran = {c.name.split(":", 1)[0] for c in checks}
    watchdog.write_report([*checks, *(watchdog.Check(f, "ok", "fine") for f in ("services", "jobs") if f not in ran)], tmp_path)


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


def test_a_snapshot_entry_without_a_unit_name_is_skipped_not_a_crash(tmp_path: Path) -> None:
    got = _jobs(tmp_path, {"health": "fail", "state": "inactive", "runs": []}, _unit("batch-review", health="fail",
                                                                                    result="exit-code"))
    assert list(got) == ["jobs:ai-audit-batch-review"]


def test_an_old_snapshot_is_a_failure_not_all_clear(tmp_path: Path) -> None:
    assert _jobs(tmp_path, _unit("fine"), at=NOW - timedelta(hours=4))["jobs:snapshot"]["status"] == "fail"


def test_a_paused_job_whose_last_run_failed_is_not_an_alert(tmp_path: Path) -> None:
    assert list(_jobs(tmp_path, _unit("wiki-refresh", health="fail", paused="on purpose"))) == ["jobs"]


def test_a_job_failing_every_few_minutes_keeps_one_alert_key(tmp_path: Path) -> None:
    def key(start: str) -> str:
        run = {"result": "failed", "detail": "exit-code", "started_at": start}
        return _jobs(tmp_path, _unit("red-ci-bot", health="fail", runs=[run]))["jobs:ai-audit-red-ci-bot"]["alert_key"]

    assert key("2026-12-19T10:00:00+00:00") == key("2026-12-19T11:00:00+00:00")


def test_an_unusable_snapshot_never_clears_a_job_failure(tmp_path: Path) -> None:
    sent: list[dict] = []
    failed = watchdog.Check("jobs:ai-audit-rest", "fail", "rest: its last run failed")
    watchdog.alert([failed], tmp_path, notify=sent.append)
    stale = watchdog.Check(**_jobs(tmp_path, _unit("rest"), at=NOW - timedelta(hours=4))["jobs:snapshot"])
    assert watchdog.alert([stale], tmp_path, notify=sent.append)["recovered"] == []
    got = watchdog.alert([watchdog.Check("jobs", "ok", "fine")], tmp_path, notify=sent.append)
    assert got["recovered"] == ["jobs:ai-audit-rest", "jobs:snapshot"]


def test_an_only_run_keeps_what_the_other_checks_found(tmp_path: Path) -> None:
    def read() -> dict:
        return json.loads((tmp_path / "watchdog.json").read_text())

    _report(tmp_path, watchdog.Check("services:db", "fail", "down"), watchdog.Check("jobs:ai-audit-rest", "fail", "off"),
            watchdog.Check("audit-api: reachable", "fail", "no container"))
    ran_at = read()["ran_at"]
    watchdog.write_report([watchdog.Check("services:db", "ok", "up"), watchdog.Check("audit-api: model:scan (x)", "ok", "ok")],
                          tmp_path, partial=True)
    assert {c["name"]: c["status"] for c in read()["checks"]} == {
        "services:db": "ok", "audit-api: model:scan (x)": "ok", "jobs:ai-audit-rest": "fail"}
    assert read()["ran_at"] == ran_at  # a run of one check doesn't hide a stopped watchdog
    (tmp_path / "watchdog.json").unlink()
    watchdog.write_report([watchdog.Check("poll", "ok", "fine")], tmp_path, partial=True)
    assert alerts.open_alerts(tmp_path)["alerts"][0]["kind"] == "watchdog"


def test_unchecked_jobs_and_a_crashed_check_are_never_all_clear(tmp_path: Path) -> None:
    (missing,) = service_checks.check_jobs(tmp_path, now=NOW)
    _report(tmp_path, watchdog.Check(**missing), watchdog.Check("services", "fail", "the check crashed"))
    got = alerts.open_alerts(tmp_path)["alerts"]
    assert [(a["name"], a["kind"], a["level"]) for a in got] == [
        ("services", "service", "critical"), ("jobs:snapshot", "job", "warn")]


def test_a_report_without_the_service_and_job_checks_is_not_all_clear(tmp_path: Path) -> None:
    """The API is rebuilt before the host's checkout moves: the old watchdog's report has neither."""
    watchdog.write_report([watchdog.Check("poll", "ok", "fine")], tmp_path)
    got = alerts.open_alerts(tmp_path)["alerts"]
    assert [(a["name"], a["level"]) for a in got] == [("services", "warn"), ("jobs", "warn")]


def test_an_alert_says_which_check_failed(tmp_path: Path) -> None:
    _report(tmp_path, watchdog.Check("model:scan (m)", "fail", "AuthenticationError: 401"),
            watchdog.Check("lanes:audit", "fail", "nothing since 11-21"), watchdog.Check("services:x", "fail", "X is down"))
    assert {a["text"] for a in alerts.open_alerts(tmp_path)["alerts"]} == {
        "model:scan (m): AuthenticationError: 401", "lanes:audit: nothing since 11-21", "X is down"}


def test_a_webhook_the_sender_would_skip_is_down(monkeypatch) -> None:
    def whys() -> dict[str, str]:
        return {d.id: d.probe() for d in service_checks.dependencies() if d.id.startswith("webhook-s")}

    monkeypatch.delenv("SCOUT_TOKEN", raising=False)
    monkeypatch.setenv("AI_AUDIT_STATUS_WEBHOOKS", '[{"name": "scout", "url": "https://h.example/x", "token_env": "SCOUT_TOKEN"}]')
    assert "SCOUT_TOKEN is unset" in whys()["webhook-scout"]
    monkeypatch.setenv("AI_AUDIT_STATUS_WEBHOOKS", "[{half")
    assert "not JSON" in whys()["webhook-settings-0"]


def test_a_webhook_whose_token_the_sender_keeps_back_is_down_without_a_probe(monkeypatch) -> None:
    """The sender skips a target whose token would cross plain http to another host (``plain_http_token``): its route
    answering says nothing then, so the check reports the skip instead of asking the route."""
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("probed a webhook the sender skips"))
    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)
    monkeypatch.setenv("SCOUT_TOKEN", "t0ken")
    monkeypatch.setenv("AI_AUDIT_MITHRANDIR_WEBHOOK_URL", "http://192.0.2.11:8400/api/companion/events")
    monkeypatch.setenv("AI_AUDIT_MITHRANDIR_WEBHOOK_TOKEN", "t0ken")
    monkeypatch.setenv("AI_AUDIT_STATUS_WEBHOOKS",
                       '[{"name": "scout", "url": "http://192.0.2.10:8402/x", "token_env": "SCOUT_TOKEN"}]')
    whys = {d.id: d.probe() for d in service_checks.dependencies() if d.id.startswith("webhook-")}
    assert "SCOUT_TOKEN is not sent over plain http to 192.0.2.10:8402" in whys["webhook-scout"]
    assert "not sent over plain http to 192.0.2.11:8400" in whys["webhook-mithrandir"]
    assert "t0ken" not in str(whys) and all("nothing is sent" in why for why in whys.values())
    monkeypatch.setenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", "192.0.2.10:8402,192.0.2.11:8400")  # listed: probed as before
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("refused")))
    whys = {d.id: d.probe() for d in service_checks.dependencies() if d.id.startswith("webhook-")}
    assert all("ConnectionError" in why for why in whys.values()) and set(whys) == {"webhook-scout", "webhook-mithrandir"}


def test_a_bad_embedder_setting_is_its_own_failure_and_the_rest_are_still_probed(monkeypatch) -> None:
    """A bad embedder setting fails only that probe. Services registered before it (the database) and after it
    (a webhook the sender would skip) are still probed, and their results are not the embedder's."""
    monkeypatch.setenv("AI_AUDIT_FINDING_EMBEDDER", "olama")
    monkeypatch.delenv("SCOUT_TOKEN", raising=False)
    monkeypatch.setenv("AI_AUDIT_STATUS_WEBHOOKS", '[{"name": "scout", "url": "https://h.example/x", "token_env": "SCOUT_TOKEN"}]')
    deps = {d.id: d for d in service_checks.dependencies()}
    database, embedder, webhook = deps["database"].probe(), deps["embedder"].probe(), deps["webhook-scout"].probe()
    assert database == "" and "olama" in embedder and "olama" not in database
    assert "SCOUT_TOKEN is unset" in webhook and "olama" not in webhook and "settings can't be read" not in webhook


def test_a_redirect_is_followed_to_the_service_but_not_for_a_webhook(monkeypatch) -> None:
    asked: list[bool] = []

    def get(*_a: object, allow_redirects: bool, **_k: object) -> requests.Response:
        asked.append(allow_redirects)
        reply = requests.Response()
        reply.status_code = 502 if allow_redirects else 302
        return reply

    monkeypatch.setattr(requests, "get", get)
    assert "502" in service_checks.http_problem("http://api.example/audit/health")
    assert service_checks.http_problem("https://hook.example/x", any_answer=True) == ""
    assert asked == [True, False]


def test_a_failed_job_renders_exit_status_zero_explicitly(tmp_path: Path) -> None:
    stopped = _jobs(tmp_path, _unit("merge-poll", health="fail", exit_status=0, runs=[{"result": "failed"}]))["jobs:ai-audit-merge-poll"]
    assert ", exit 0" in stopped["detail"]


def test_a_failed_job_that_is_running_again_has_not_cleared(tmp_path: Path) -> None:
    """merge-poll starts on the hour, as the watchdog does: seen mid-run every time, its failures were never said."""
    failed = {"result": "failed", "detail": "exit-code", "started_at": "2026-12-19T11:00:00+00:00"}
    again = [{"result": "running", "started_at": NOW.isoformat()}, failed]
    still = _jobs(tmp_path, _unit("merge-poll", health="running", state="activating", runs=again))["jobs:ai-audit-merge-poll"]
    stopped = _jobs(tmp_path, _unit("merge-poll", health="fail", exit_status="1", runs=[failed]))["jobs:ai-audit-merge-poll"]
    assert still["status"] == "fail" and "running again" in still["detail"]
    assert still["alert_key"] == stopped["alert_key"]  # one failure, so one alert
    again[1] = {"result": "success"}
    assert _jobs(tmp_path, _unit("merge-poll", health="running", state="activating", runs=again))["jobs"]["status"] == "ok"


def test_both_checks_are_registered() -> None:
    assert {"services", "jobs"} <= set(watchdog.CHECKS) and {"services", "jobs"} <= set(watchdog.RUNNERS)


def test_watchdog_timer_runs_hourly() -> None:
    timer = Path(__file__).resolve().parent.parent / "contrib/systemd/user/ai-audit-watchdog.timer"
    assert "OnCalendar=hourly" in timer.read_text().splitlines()


def test_since_is_when_it_was_first_found_and_starts_again_after_a_recovery(tmp_path: Path, monkeypatch) -> None:
    def since() -> str:
        return json.loads((tmp_path / "watchdog.json").read_text())["checks"][0]["since"]

    now = [NOW]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0] if tz is None else now[0].astimezone(tz)

    monkeypatch.setattr(watchdog, "datetime", _Clock)
    down, up = watchdog.Check("services:x", "fail", "down"), watchdog.Check("services:x", "ok", "up")
    _report(tmp_path, down)
    first = since()
    now[0] += timedelta(hours=1)
    _report(tmp_path, down)
    assert first and since() == first
    now[0] += timedelta(hours=1)
    _report(tmp_path, up)
    assert since() == ""
    now[0] += timedelta(hours=1)
    _report(tmp_path, down)
    assert since() == now[0].isoformat() and datetime.fromisoformat(since()) > datetime.fromisoformat(first)


def test_every_failure_is_an_alert_and_services_come_before_other_checks(tmp_path: Path) -> None:
    """Kind rank, not name: a service before a job before another check.

    ``prices:m`` warns with alert_key='unpriced' and is not a service or a job, so it is a notice the webhooks send
    once, not an alert (auditor/alerts.py). A failure outranks a warning; that order is
    ``test_every_failure_is_an_alert_and_fails_sort_before_warns_then_by_kind``.
    """
    _report(tmp_path, watchdog.Check("aaa:named-first", "fail", "a check that would lead a name sort"),
            watchdog.Check("prices:m", "warn", "no price", alert_key="unpriced"),
            watchdog.Check("services:redis", "fail", "Redis is down"),
            watchdog.Check("jobs:ai-audit-rest", "fail", "rest: off"),
            watchdog.Check("audit-api: reachable", "fail", "no container"),
            watchdog.Check("spend:xai:credit", "fail", "out of credit"), watchdog.Check("poll", "ok", "fine"))
    got = alerts.open_alerts(tmp_path)["alerts"]
    assert [(a["name"], a["kind"]) for a in got] == [
        ("services:redis", "service"), ("audit-api: reachable", "service"), ("jobs:ai-audit-rest", "job"),
        ("aaa:named-first", "check"), ("spend:xai:credit", "check")]
    assert "prices:m" not in {a["name"] for a in got}


def test_every_failure_is_an_alert_and_fails_sort_before_warns_then_by_kind(tmp_path: Path) -> None:
    """Worst first, not services-first and not by name: a failure before a warning, then service, job, check."""
    _report(tmp_path, watchdog.Check("aaa:would-lead-a-name-sort", "fail", "a check, not a service"),
            watchdog.Check("spend:xai:credit", "fail", "out of credit"),
            watchdog.Check("services:redis", "warn", "Redis is down"), watchdog.Check("jobs:ai-audit-rest", "fail", "rest: off"),
            watchdog.Check("audit-api: reachable", "fail", "no container"), watchdog.Check("poll", "ok", "fine"))
    got = alerts.open_alerts(tmp_path)["alerts"]
    # critical before warn, then _RANK (service, job, check). aaa would lead a name sort; it does not.
    assert [(a["name"], a["kind"], a["level"]) for a in got] == [
        ("audit-api: reachable", "service", "critical"), ("jobs:ai-audit-rest", "job", "critical"),
        ("aaa:would-lead-a-name-sort", "check", "critical"), ("spend:xai:credit", "check", "critical"),
        ("services:redis", "service", "warn")]


def test_alert_sort_key_orders_severity_before_kind() -> None:
    warn_watchdog = {"name": "watchdog", "kind": "watchdog", "level": "warn"}
    crit_service = {"name": "services:redis", "kind": "service", "level": "critical"}
    ordered = sorted([warn_watchdog, crit_service], key=alerts.alert_sort_key)
    assert [a["kind"] for a in ordered] == ["service", "watchdog"]


def test_a_stopped_watchdog_is_the_first_alert(tmp_path: Path) -> None:
    _report(tmp_path, watchdog.Check("services:x", "fail", "down"))
    got = alerts.open_alerts(tmp_path, now=datetime.now(UTC) + timedelta(hours=4))["alerts"]
    assert [a["kind"] for a in got] == ["watchdog", "service"]


def test_future_dated_watchdog_is_the_first_alert(tmp_path: Path) -> None:
    _report(tmp_path, watchdog.Check("services:x", "fail", "down"))
    got = alerts.open_alerts(tmp_path, now=datetime.now(UTC) - timedelta(hours=1))["alerts"]
    assert [a["kind"] for a in got] == ["watchdog", "service"]


def test_future_dated_watchdog_timestamp_alerts(tmp_path: Path, monkeypatch) -> None:
    from auditor import audit_api

    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    (tmp_path / "watchdog.json").write_text(json.dumps({
        "ran_at": future,
        "checks": [{"name": "services", "status": "ok"}, {"name": "jobs", "status": "ok"}]
    }))
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(audit_api.app)
    body = client.get("/audit/alerts.json").json()
    assert [a["kind"] for a in body["alerts"]] == ["watchdog"]
    assert body["alerts"][0]["level"] == "critical"


def test_a_few_seconds_of_publisher_clock_skew_is_not_a_stopped_watchdog(tmp_path: Path, monkeypatch) -> None:
    """A heartbeat published a few seconds ahead (the other host's clock) is still a running watchdog.

    ``GET /audit/alerts.json`` reads that ``watchdog.json``. ``_stopped`` used to require ``now >= ran_at``, so any
    future timestamp became a critical watchdog-stopped alert.
    """
    from auditor import audit_api

    now = datetime(2026, 12, 19, 12, tzinfo=UTC)
    skewed = now + timedelta(seconds=5)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(alerts, "datetime", _Clock)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    (tmp_path / "watchdog.json").write_text(json.dumps({
        "ran_at": skewed.isoformat(),
        "checks": [{"name": "services", "status": "ok"}, {"name": "jobs", "status": "ok"}],
    }))
    body = TestClient(audit_api.app).get("/audit/alerts.json").json()
    assert body["ran_at"] == skewed.isoformat()
    assert body["alerts"] == []
    # exactly the bound is fresh; one second further ahead is not a running watchdog
    assert alerts.open_alerts(tmp_path, now=skewed - timedelta(seconds=alerts.SKEW_S))["alerts"] == []
    past = alerts.open_alerts(tmp_path, now=skewed - timedelta(seconds=alerts.SKEW_S + 1))["alerts"]
    assert [a["kind"] for a in past] == ["watchdog"]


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


class _Reply:
    status_code = 200

    def __init__(self, body: str):
        self._body = body

    def json(self):
        return json.loads(self._body)


@pytest.mark.parametrize("body", ["<html>portal</html>", "[]", '"x"', '{"resources": []}'])
def test_github_check_survives_a_malformed_200(monkeypatch, body):
    import auditor.github_auth as ga

    monkeypatch.setattr(ga, "github_token", lambda: "t")
    monkeypatch.setattr(service_checks.requests, "get", lambda *a, **k: _Reply(body))
    probe = next(d for d in service_checks.dependencies() if d.id == "github").probe
    out = probe()
    assert isinstance(out, str)
    assert ("not JSON" in out or "not an object" in out) if body != '{"resources": []}' else out == ""


def test_a_next_steps_commands_are_apart_from_its_words(tmp_path: Path) -> None:
    """2026-12-20: "journalctl ... -n 100, fix the cause, then systemctl ..." was pasted whole, and journalctl refused it."""
    got = _jobs(tmp_path, _unit("rest", health="fail"), _unit("off", enabled=False, health="warn"))
    rest = got["jobs:ai-audit-rest"]
    assert rest["commands"] == ["journalctl --user -u ai-audit-rest.service -n 100 --no-pager",
                                "systemctl --user start ai-audit-rest.service"]
    assert got["jobs:ai-audit-off"]["commands"] == ["systemctl --user enable --now ai-audit-off.timer"]
    assert not any("systemctl" in c["next_step"] or "journalctl" in c["next_step"] for c in got.values())
    check = watchdog.Check(**rest)
    _report(tmp_path, check)
    (alert,) = (a for a in alerts.open_alerts(tmp_path)["alerts"] if a["name"] == rest["name"])
    assert alert["commands"] == rest["commands"]
    assert all(f"`{c}`" in watchdog.render([check]) for c in rest["commands"])  # the terminal and webhooks say them too


def test_the_nightly_loop_is_not_to_be_started_again_once_its_night_is_used(tmp_path: Path) -> None:
    from auditor import night_start

    def commands() -> str:
        return " ".join(_jobs(tmp_path, _unit("pack-loop", health="fail"))["jobs:ai-audit-pack-loop"]["commands"])

    assert "systemctl --user start" in commands()
    night_start.claim(tmp_path, now=NOW)
    assert "systemctl --user start" in commands()  # a start that failed before its work leaves the night free
    night_start.mark_worked(tmp_path, now=NOW)
    assert "journalctl" in commands() and "systemctl --user start" not in commands()


def test_database_probe_returns_a_status_for_a_bad_url(monkeypatch):
    import dataclasses

    from auditor import settings

    real = settings.get_settings()
    monkeypatch.setattr(settings, "get_settings",
                        lambda: dataclasses.replace(real, database_url="nosuchdialect://user:hunter2@host/db"))
    probe = next(d for d in service_checks.dependencies() if d.id == "database").probe
    out = probe()
    assert out and "hunter2" not in out


def test_database_probe_does_not_echo_a_url_its_error_quotes(monkeypatch):
    """The real dialect error does not quote the URL, so the test above could not fail on an echo. Here the error does
    quote it, password included, and the probe must still answer without the password."""
    import dataclasses

    import sqlalchemy
    from sqlalchemy.exc import ArgumentError

    from auditor import settings

    real = settings.get_settings()
    monkeypatch.setattr(settings, "get_settings",
                        lambda: dataclasses.replace(real, database_url="postgresql://user:hunter2@host/db"))

    def quoting_error(url, **_kwargs):
        raise ArgumentError(f"could not parse {url}")

    monkeypatch.setattr(sqlalchemy, "create_engine", quoting_error)
    probe = next(d for d in service_checks.dependencies() if d.id == "database").probe
    out = probe()
    assert "not usable" in out and "hunter2" not in out


def test_database_probe_returns_a_status_when_the_driver_is_not_installed(monkeypatch):
    """create_engine imports the URL's DBAPI driver (psycopg for a postgres URL): a missing one raises
    ModuleNotFoundError, which is not a SQLAlchemyError, so the probe has to report it instead of raising."""
    import dataclasses
    import sys

    from auditor import settings

    monkeypatch.setitem(sys.modules, "pymysql", None)  # the driver mysql+pymysql imports: absent, even if installed
    real = settings.get_settings()
    monkeypatch.setattr(settings, "get_settings",
                        lambda: dataclasses.replace(real, database_url="mysql+pymysql://user:hunter2@host/db"))
    probe = next(d for d in service_checks.dependencies() if d.id == "database").probe
    out = probe()
    assert "driver" in out and "hunter2" not in out


def test_empty_only_is_a_full_run_and_one_check_only_is_partial(tmp_path, monkeypatch) -> None:
    import cli
    from auditor import timers, watchdog

    partial: dict[str, bool] = {}
    monkeypatch.setattr(watchdog, "run_checks", lambda only, **_k: [])
    monkeypatch.setattr(watchdog, "write_report", lambda checks, out, **kw: partial.update(kw))
    monkeypatch.setattr(watchdog, "alert", lambda *_a, **_k: None)
    monkeypatch.setattr(timers, "write", lambda *_a, **_k: None)
    for only, expected in ((",", False), (" ", False), (watchdog.CHECKS[0], True)):
        monkeypatch.setattr("sys.argv", ["ai-audit", "watchdog", "--only", only, "--no-container"])
        cli.main()
        assert partial["partial"] is expected, only
