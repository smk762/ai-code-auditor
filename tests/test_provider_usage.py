"""Google's bill, live usage and Antigravity's quotas (#1019). The fakes answer with Google's own types."""
from __future__ import annotations

import json
import sqlite3
import stat
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.api import metric_pb2
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.api_core.exceptions import NotFound, PermissionDenied
from google.cloud import monitoring_v3 as m

from auditor import audit_api
from auditor import google_collectors as gc
from auditor.provider_usage import BillRow, LiveRow, QuotaRow, UsageStore, lines, report
from auditor.spend_ledger import SpendLedger

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
AT = NOW.timestamp()
HOUR = 3600
TABLE = "my-project.billing.gcp_billing_export_v1_AAAAAA_BBBBBB_CCCCCC"


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "ledger.db"


@pytest.fixture()
def store(db: Path) -> UsageStore:
    return UsageStore(db)


@pytest.fixture(autouse=True)
def _unconfigured(monkeypatch) -> None:
    for name in ("GCP_BILLING_BQ_TABLE", "GCP_MONITORING_PROJECTS", "AGY_CLI_PATH", "AI_AUDIT_USAGE_BILLING_MINUTES"):
        monkeypatch.delenv(name, raising=False)


def _hour(day: int, hour: int) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=UTC)


def _line(at: datetime, amount: float, *, service="Gemini API", credit="", kind="", rate=1.0, project="p-main", unpriced=0):
    return {"hour": at, "service": service, "project": project, "currency": "USD" if rate == 1.0 else "AUD",
            "credit_id": credit, "credit_type": kind, "amount": amount, "usd": amount / rate, "unpriced": unpriced}


class FakeBigQuery:
    def __init__(self, rows: list[dict]):
        self.rows, self.asked = rows, []

    def query(self, sql, job_config, timeout):
        self.asked.append((sql, job_config))
        return SimpleNamespace(result=lambda timeout: iter(self.rows))


# ── the bill ─────────────────────────────────────────────────────────────────

def test_a_line_with_two_credits_counts_its_cost_once(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_BILLING_BQ_TABLE", TABLE)
    fake = FakeBigQuery([_line(_hour(10, 5), 10.0), _line(_hour(10, 5), -2.0, credit="promo-1", kind="PROMOTION"),
                         _line(_hour(10, 5), -1.0, credit="free", kind="FREE_TIER"),
                         _line(_hour(10, 5), 4.0, service="Vertex AI"), _line(_hour(11, 1), 0.5, service="BigQuery")])
    gc.collect_billing(store, now=AT, client=fake)
    b = report(store, SpendLedger(db), now=NOW)["billing"]
    assert {s["service"]: (s["gross"], s["credits"], s["net"]) for s in b["services"]} == {
        "Gemini API": (10.0, -3.0, 7.0), "Vertex AI": (4.0, 0.0, 4.0), "BigQuery": (0.5, 0.0, 0.5)}
    assert (b["gross"], b["credits"], b["net"]) == (14.5, -3.0, 11.5)
    assert b["through"] == "2026-12-11T02:00:00Z"
    sql, config = fake.asked[0]
    # the cost is summed from the lines alone: UNNEST(credits) is only in the credits' own half
    cost_half, credit_half = sql.split("UNION ALL")
    assert "SUM(cost)" in cost_half and "UNNEST" not in cost_half
    assert "SUM(c.amount)" in credit_half and "SUM(cost" not in credit_half
    assert TABLE in sql and config.maximum_bytes_billed == gc.MAX_BYTES


def test_reading_the_bill_again_changes_nothing_and_a_correction_replaces(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_BILLING_BQ_TABLE", TABLE)
    fake = FakeBigQuery([_line(_hour(10, 5), 10.0), _line(_hour(10, 5), -2.0, credit="promo-1", kind="PROMOTION")])
    for _ in range(3):
        gc.collect_billing(store, now=AT, client=fake)
    assert report(store, SpendLedger(db), now=NOW)["billing"]["net"] == 8.0
    fake.rows = [_line(_hour(10, 5), 6.0)]  # the cost corrected, the credit withdrawn
    gc.collect_billing(store, now=AT, client=fake)
    assert report(store, SpendLedger(db), now=NOW)["billing"]["net"] == 6.0


def test_another_currency_is_converted_at_its_own_rate_and_never_guessed(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_BILLING_BQ_TABLE", TABLE)
    gc.collect_billing(store, now=AT, client=FakeBigQuery([_line(_hour(10, 5), 15.5, rate=1.55)]))
    assert report(store, SpendLedger(db), now=NOW)["billing"]["net"] == 10.0
    bad = FakeBigQuery([_line(_hour(10, 5), 99.0, rate=1.55, unpriced=2)])
    with pytest.raises(gc.SourceError, match="no exchange rate"):
        gc.collect_billing(store, now=AT, client=bad)
    assert report(store, SpendLedger(db), now=NOW)["billing"]["net"] == 10.0


def test_an_export_that_answers_nothing_keeps_the_bill_it_had(store, monkeypatch) -> None:
    monkeypatch.setenv("GCP_BILLING_BQ_TABLE", TABLE)
    assert "no rows yet" in gc.collect_billing(store, now=AT, client=FakeBigQuery([]))
    gc.collect_billing(store, now=AT, client=FakeBigQuery([_line(_hour(10, 5), 1.0)]))
    with pytest.raises(gc.SourceError, match="kept"):
        gc.collect_billing(store, now=AT, client=FakeBigQuery([]))
    assert store.has_bill(0)


@pytest.mark.parametrize("table", ["x`; DROP TABLE y; --", "just_a_table", "my-project.ds.t` WHERE 1=1 --", "a.b"])
def test_a_table_name_that_is_not_one_never_reaches_the_query(store, monkeypatch, table: str) -> None:
    monkeypatch.setenv("GCP_BILLING_BQ_TABLE", table)
    fake = FakeBigQuery([])
    with pytest.raises(gc.SourceError, match="project.dataset.table"):
        gc.collect_billing(store, now=AT, client=fake)
    assert fake.asked == []


# ── the balance ──────────────────────────────────────────────────────────────

def test_the_balance_is_the_reading_minus_the_net_bill_of_the_hours_after_it(store, db) -> None:
    ledger = SpendLedger(db)
    ledger.record_credit("gemini", 50.0, ts=_hour(10, 5).timestamp() + 600)
    store.replace_bill(0, [
        BillRow(_hour(9, 1).timestamp(), "Gemini API", "p", "USD", 30.0, 30.0),       # before the reading
        BillRow(_hour(10, 5).timestamp(), "Gemini API", "p", "USD", 8.0, 8.0),        # the hour it was read in
        BillRow(_hour(10, 6).timestamp(), "Gemini API", "p", "USD", 12.0, 12.0),
        BillRow(_hour(10, 6).timestamp(), "Gemini API", "p", "USD", -2.0, -2.0, "promo", "PROMOTION"),
        BillRow(_hour(11, 6).timestamp(), "Generative Language API", "p", "USD", 1.0, 1.0),  # its older name
        BillRow(_hour(11, 6).timestamp(), "BigQuery", "p", "USD", 100.0, 100.0)])     # not the Gemini balance's
    (b,) = report(store, ledger, now=NOW)["balances"]
    assert (b["provider"], b["net_since"], b["left"]) == ("gemini", 11.0, 39.0)


def test_a_bill_that_starts_after_the_reading_gives_no_balance(store, db) -> None:
    ledger = SpendLedger(db)
    ledger.record_credit("gemini", 50.0, ts=_hour(8, 5).timestamp())
    store.replace_bill(0, [BillRow(_hour(10, 6).timestamp(), "Gemini API", "p", "USD", 12.0, 12.0)])
    assert report(store, ledger, now=NOW)["balances"] == []  # what was used on the 8th and 9th is on no bill we have
    ledger.record_credit("gemini", 40.0, ts=_hour(10, 7).timestamp())
    assert [b["left"] for b in report(store, ledger, now=NOW)["balances"]] == [40.0]


def test_nothing_read_is_null_never_zero(store, db) -> None:
    ledger = SpendLedger(db)
    ledger.record_credit("gemini", 50.0)
    rep = report(store, ledger, now=NOW)
    assert rep["billing"] is None and rep["live"] is None and rep["balances"] == [] and rep["quotas"] == []
    assert {s["status"] for s in rep["sources"]} == {"never"}
    assert "$0" not in "\n".join(lines(rep))


# ── live usage ───────────────────────────────────────────────────────────────

def _series(labels: dict, resource: dict, points: dict[float, int]) -> m.TimeSeries:
    return m.TimeSeries(metric={"labels": labels}, resource={"labels": resource}, points=[
        m.Point(interval=m.TimeInterval(end_time=DatetimeWithNanoseconds.fromtimestamp(at, UTC)),
                value=m.TypedValue(int64_value=v)) for at, v in points.items()])


class FakeMonitoring:
    def __init__(self, series: dict[str, list[m.TimeSeries]], descriptors=()):
        self.series, self.descriptors, self.asked = series, descriptors, []

    def list_time_series(self, request, timeout):
        self.asked.append(request)
        hit = next((v for k, v in self.series.items() if f'"{k}"' in request.filter), [])
        if isinstance(hit, Exception):
            raise hit
        return iter(hit)

    def list_metric_descriptors(self, request, timeout):
        if isinstance(self.descriptors, Exception):
            raise self.descriptors
        return iter(self.descriptors)


REQUESTS = "serviceruntime.googleapis.com/api/request_count"
TOKENS = "generativelanguage.googleapis.com/generate_content_usage_output_token_count"
QUOTA = "generativelanguage.googleapis.com/quota/generate_content_paid_tier_input_token_count"


def _live(**more) -> dict:
    key = {"service": "generativelanguage.googleapis.com", "credential_id": "apikey:abc"}
    return {REQUESTS: [_series({"response_code_class": "2xx"}, key, {AT - 120: 5, AT - 5 * HOUR: 20}),
                       _series({"response_code_class": "4xx"}, key, {AT - 120: 2})],
            TOKENS: [_series({"model": "gemini-4-neon"}, {}, {AT - 120: 900})], **more}


def test_live_requests_and_tokens_are_stored_by_minute(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    fake = FakeMonitoring(_live())
    for _ in range(2):  # the overlap read again must not add up
        gc.collect_monitoring(store, now=AT, client=fake)
    live = report(store, SpendLedger(db), now=NOW)["live"]
    assert live["requests"] == [{"service": "generativelanguage.googleapis.com", "project": "my-project",
                                 "credential": "apikey:abc", "day": 27.0, "hour": 7.0, "failed": 2.0}]
    assert live["output_tokens"] == [{"model": "gemini-4-neon", "day": 900.0, "hour": 900.0}]
    asked = fake.asked[0]
    assert list(asked.aggregation.group_by_fields) == [
        "resource.labels.service", "resource.labels.credential_id", "metric.labels.response_code_class"]


def test_each_read_overlaps_the_last_and_ends_on_a_whole_minute(store, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    fake = FakeMonitoring({})

    def span(now: float) -> tuple[float, float]:
        fake.asked.clear()
        gc.collect_monitoring(store, now=now, client=fake)
        i = fake.asked[0].interval
        return i.start_time.timestamp(), i.end_time.timestamp()

    start, end = span(AT + 17)
    assert end == AT and end - start == gc.FIRST_READ_S
    start, end = span(AT + 617)
    assert end == AT + 600 and start <= AT - gc.OVERLAP_S + 60
    start, end = span(AT + 30 * gc.DAY)
    assert end - start == gc.MAX_READ_S


def _desc(metric_type: str, kind: int = metric_pb2.MetricDescriptor.MetricKind.DELTA) -> metric_pb2.MetricDescriptor:
    """Real protobuf MetricDescriptor, where ``metric_kind`` is an int (not an Enum with ``.name``)."""
    return metric_pb2.MetricDescriptor(type=metric_type, metric_kind=kind)


def test_a_per_minute_limit_pairs_its_busiest_minute_with_the_latest_limit(store, db, monkeypatch) -> None:
    """Usage is taken from the busiest minute in the last hour, paired with the latest limit."""
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    per_minute = {"model": "gemini-4-neon", "limit_name": "InputTokensPerModelPerMinute"}
    fake = FakeMonitoring(
        _live(**{f"{QUOTA}/usage": [_series(per_minute, {}, {AT - 60: 400, AT - 180: 700, AT - 3 * HOUR: 999})],
                 f"{QUOTA}/limit": [_series(per_minute, {}, {AT - 60: 1000, AT - 180: 500})],
                 f"{QUOTA}/exceeded": [_series(per_minute, {}, {AT - 180: 3})]}),
        [_desc(f"{QUOTA}/usage", metric_pb2.MetricDescriptor.MetricKind.DELTA),
         _desc(f"{QUOTA}/limit", metric_pb2.MetricDescriptor.MetricKind.GAUGE)])
    assert gc.collect_monitoring(store, now=AT, client=fake) == ""
    (limit,) = report(store, SpendLedger(db), now=NOW)["live"]["limits"]
    assert (limit["used"], limit["limit"], limit["refused"]) == (700.0, 1000.0, 3.0)


def test_the_paid_tiers_request_limits_are_read(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    quota = "generativelanguage.googleapis.com/quota/generate_requests_per_model"
    per_minute = {"model": "gemini-4-neon", "limit_name": "GenerateRequestsPerMinutePerProjectPerModel"}
    fake = FakeMonitoring(_live(**{f"{quota}/usage": [_series(per_minute, {}, {AT - 60: 12})],
                                   f"{quota}/limit": [_series(per_minute, {}, {AT - 60: 150})]}),
                          [_desc(t) for t in (
                              f"{quota}/usage", f"{quota}_per_day_internal/usage",
                              "generativelanguage.googleapis.com/quota/generate_gemini_connect_pro_tier_requests/usage")])
    gc.collect_monitoring(store, now=AT, client=fake)
    (limit,) = report(store, SpendLedger(db), now=NOW)["live"]["limits"]
    assert (limit["used"], limit["limit"]) == (12.0, 150.0)
    # one filter asks for every generate_ quota; the ones with no limit of their own are never asked for
    assert not any("_internal" in r.filter or "gemini_connect" in r.filter for r in fake.asked)


def test_live_usage_stays_as_last_read_while_reads_fail(store, db) -> None:
    per_day = "GenerateRequestsPerDayPerProjectPerModel"
    store.add_live([LiveRow(AT - 120, "requests", 5, service="s", project="p", code_class="2xx")],
                   part="usage", project="p", now=AT)
    store.add_live([LiveRow(AT - 120, "quota_usage", 5, service="q", project="p", model="g", limit_name=per_day)],
                   part="quotas", project="p", now=AT)
    store.synced("monitoring", "error", "denied", now=AT + 30 * HOUR)
    live = report(store, SpendLedger(db), now=datetime.fromtimestamp(AT + 30 * HOUR, UTC))["live"]
    assert [(r["day"], r["hour"]) for r in live["requests"]] == [(5.0, 5.0)]
    assert [x["used"] for x in live["limits"]] == [None]  # not read since midnight: unknown, not 0


class DeniedIn(FakeMonitoring):
    """Refuses the project *denied* names."""

    denied = ""

    def list_time_series(self, request, timeout):
        if self.denied and self.denied in request.name:
            raise PermissionDenied("no")
        return super().list_time_series(request, timeout)


def test_a_project_that_cannot_be_read_costs_no_other_its_usage(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "bad-project,my-project")
    fake = DeniedIn(_live())
    fake.denied = "bad-project"
    monkeypatch.setattr(gc, "COLLECTORS", {"monitoring": partial(gc.collect_monitoring, client=fake)})
    done = gc.sync(["monitoring"], store=store, now=AT)["monitoring"]
    assert done["status"] == "error" and "bad-project: PermissionDenied" in done["detail"]
    assert [r["project"] for r in report(store, SpendLedger(db), now=NOW)["live"]["requests"]] == ["my-project"]
    # once it answers, it is read from where it stopped (here: a whole first day), the other only from its last read
    fake.denied = ""
    fake.asked.clear()
    gc.collect_monitoring(store, now=AT + 600, client=fake)
    back = {r.name: r.interval.end_time.timestamp() - r.interval.start_time.timestamp() for r in fake.asked}
    assert back == {"projects/bad-project": gc.FIRST_READ_S, "projects/my-project": 600 + gc.OVERLAP_S}
    # one no longer watched leaves the page
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    gc.collect_monitoring(store, now=AT + 1200, client=fake)
    live = report(store, SpendLedger(db), now=datetime.fromtimestamp(AT + 1200, UTC))["live"]
    assert [r["project"] for r in live["requests"]] == ["my-project"]


def test_quota_minutes_missed_by_failed_reads_are_read_later(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    descriptors = [_desc(f"{QUOTA}/usage")]
    fake = FakeMonitoring(_live(), descriptors)
    gc.collect_monitoring(store, now=AT, client=fake)
    fake.descriptors = PermissionDenied("no")
    for n in range(1, 7):  # an hour of quota reads that fail while the usage beside them is read
        assert "no Gemini quotas" in gc.collect_monitoring(store, now=AT + n * 600, client=fake)
    fake.descriptors = descriptors
    fake.asked.clear()
    gc.collect_monitoring(store, now=AT + 4200, client=fake)
    (start,) = {r.interval.start_time.timestamp() for r in fake.asked if QUOTA in r.filter}
    assert start == AT - gc.OVERLAP_S


def test_a_limit_of_zero_is_a_limit(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    per_minute = {"model": "gemini-4-neon", "limit_name": "InputTokensPerModelPerMinute"}
    fake = FakeMonitoring(_live(**{f"{QUOTA}/limit": [_series(per_minute, {}, {AT - 60: 0})],
                                   f"{QUOTA}/exceeded": [_series(per_minute, {}, {AT - 60: 3})]}),
                          [_desc(f"{QUOTA}/usage")])
    gc.collect_monitoring(store, now=AT, client=fake)
    (limit,) = report(store, SpendLedger(db), now=NOW)["live"]["limits"]
    assert (limit["limit"], limit["refused"]) == (0.0, 3.0)


def test_a_per_day_limit_counts_from_midnight_pacific(store, db) -> None:
    name = "RequestsPerDayPerModel"
    midnight = datetime(2026, 12, 16, 8, 0, tzinfo=UTC).timestamp()
    store.add_live([LiveRow(midnight - 60, "quota_usage", 50, service="q", model="g", limit_name=name),
                    LiveRow(midnight + 60, "quota_usage", 4, service="q", model="g", limit_name=name)], part="quotas", project="", now=AT)
    store.add_live([], part="usage", project="", now=AT)
    (limit,) = report(store, SpendLedger(db), now=NOW)["live"]["limits"]
    assert limit["used"] == 4.0 and limit["limit"] is None


def test_without_the_alpha_quota_metrics_the_rest_is_stored(store, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    note = gc.collect_monitoring(store, now=AT, client=FakeMonitoring(_live(), PermissionDenied("no")))
    assert "no Gemini quotas for my-project" in note
    assert (store.live(AT) or {})["requests"]


def test_missing_optional_gemini_metrics_do_not_drop_project_usage_or_quotas(store, db, monkeypatch) -> None:
    monkeypatch.setenv("GCP_MONITORING_PROJECTS", "my-project")
    per_minute = {"model": "gemini-4-neon", "limit_name": "InputTokensPerModelPerMinute"}
    fake = FakeMonitoring(
        _live(**{TOKENS: NotFound("no gemini api"),
                 f"{QUOTA}/usage": [_series(per_minute, {}, {AT - 60: 250})],
                 f"{QUOTA}/exceeded": NotFound("no exceeded"),
                 f"{QUOTA}/limit": NotFound("no limit")}),
        [_desc(f"{QUOTA}/usage")])
    assert gc.collect_monitoring(store, now=AT, client=fake) == ""
    live = report(store, SpendLedger(db), now=NOW)["live"]
    assert len(live["requests"]) == 1 and live["output_tokens"] == []
    assert [(x["used"], x["limit"], x["refused"]) for x in live["limits"]] == [(250.0, None, 0.0)]


# ── Antigravity ──────────────────────────────────────────────────────────────

# Verified against agy 1.5.32 (`agy usage --json`); the numbers and timestamps are made up.
AGY = {"conversation_id": "", "status": "SUCCESS", "duration_seconds": 0, "num_turns": 0,
       "command": {"name": "usage", "data": {"groups": [
           {"name": "Gemini Models", "buckets": [
               {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                "remaining_fraction": 0.925, "reset_time": "2026-12-21T10:54:28Z"},
               {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
                "remaining_fraction": 0.25, "reset_time": "2026-12-16T11:00:00Z"}]},
           {"name": "Claude and GPT models", "buckets": [
               {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 1}]}]}}}


def _agy(tmp_path: Path, monkeypatch, body: str) -> None:
    exe = tmp_path / "agy"
    exe.write_text(f"#!/bin/sh\n{body}\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("AGY_CLI_PATH", str(exe))


def test_agy_quotas_and_resets_are_read(store, db, tmp_path, monkeypatch) -> None:
    (tmp_path / "answer.json").write_text(json.dumps(AGY))
    _agy(tmp_path, monkeypatch, f'[ "$*" = "usage --json" ] || exit 9\ncat {tmp_path}/answer.json')
    gc.collect_antigravity(store, now=AT)
    got = {(q["group"], q["window"]): q for q in report(store, SpendLedger(db), now=NOW)["quotas"]}
    weekly = got["Gemini Models", "weekly"]
    assert (weekly["remaining_pct"], weekly["resets_at"], weekly["stale"]) == (92.5, "2026-12-21T10:54:28Z", False)
    assert got["Gemini Models", "5h"]["stale"] is True  # its window started again an hour ago
    (text,) = [x for x in lines(report(store, SpendLedger(db), now=NOW)) if "Gemini Models 5h" in x]
    assert "unknown" in text and "25%" not in text
    unused = got["Claude and GPT models", "weekly"]
    assert unused["remaining_pct"] == 100.0 and unused["resets_at"] is None and unused["stale"] is False


def test_agy_is_not_handed_this_processs_keys(store, tmp_path, monkeypatch) -> None:
    (tmp_path / "answer.json").write_text(json.dumps(AGY))
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKEN", "work-token")
    monkeypatch.setenv("GEMINI_API_KEY", "provider-key")
    _agy(tmp_path, monkeypatch, f"env > {tmp_path}/env\ncat {tmp_path}/answer.json")
    gc.collect_antigravity(store, now=AT)
    seen = (tmp_path / "env").read_text()
    assert "PATH=" in seen and "work-token" not in seen and "provider-key" not in seen


def test_a_disabled_window_is_not_shown_as_full() -> None:
    """A 5h window is switched off while the weekly one is spent, and still answers a whole share."""
    (q,) = gc.parse_agy(json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "g", "buckets": [{"id": "3p-5h", "window": "5h", "disabled": True, "remaining_fraction": 1}]}]}}}))
    assert q.remaining_pct is None


@pytest.mark.parametrize("reset", ["1970-01-01T00:00:00Z", "1970-01-01T00:00:00-05:00", "1970-01-01T01:00:00+01:00",
                                   "1970-01-01T00:00:00"])
def test_an_enterprise_login_has_no_reset_in_1970(reset: str) -> None:
    (q,) = gc.parse_agy(json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "All Models", "buckets": [{"id": "m", "remaining_fraction": 1, "reset_time": reset}]}]}}}))
    assert q.resets_at is None and q.span == ""


def test_a_real_reset_time_with_an_offset_is_kept() -> None:
    (q,) = gc.parse_agy(json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "g", "buckets": [{"id": "m", "remaining_fraction": 1, "reset_time": "2026-12-17T01:00:00-05:00"}]}]}}}))
    assert q.resets_at == datetime(2026, 12, 17, 6, tzinfo=UTC).timestamp()


@pytest.mark.parametrize("body", [
    "exit 1", "echo not json", "echo '[]'", "echo '{\"status\": \"ERROR\", \"command\": {\"data\": {\"groups\": []}}}'",
    "echo '{\"command\": {\"data\": {\"groups\": []}}}'",
    "echo '{\"command\": {\"data\": {\"groups\": [{\"name\": \"g\", \"buckets\": [{\"id\": \"b\", \"remaining_fraction\": 7}]}]}}}'",
    "echo '{\"command\": {\"data\": {\"groups\": [{\"name\": \"g\", \"buckets\": [{\"id\": \"b\", \"remaining_fraction\": true}]}]}}}'"])
def test_a_failed_agy_is_an_error_that_keeps_the_last_quota(store, db, tmp_path, monkeypatch, body: str) -> None:
    store.replace_quota("antigravity", [QuotaRow("b", "Gemini Models", "weekly", 40.0, AT + HOUR)], now=AT - HOUR)
    _agy(tmp_path, monkeypatch, body)
    assert gc.sync(["antigravity"], store=store, now=AT)["antigravity"]["status"] == "error"
    (q,) = report(store, SpendLedger(db), now=NOW)["quotas"]
    assert q["remaining_pct"] == 40.0


def test_a_missing_agy_is_off_not_an_error(store, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGY_CLI_PATH", str(tmp_path / "nope"))
    assert gc.sync(["antigravity"], store=store, now=AT)["antigravity"]["status"] == "off"


def test_agy_is_found_under_gemini_bin(store, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    exe = tmp_path / ".gemini/bin/agy"
    exe.parent.mkdir(parents=True)
    exe.write_text(f"#!/bin/sh\nprintf '%s\\n' '{json.dumps(AGY)}'\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert gc.sync(["antigravity"], store=store, now=AT)["antigravity"]["status"] == "ok"


# ── the run ──────────────────────────────────────────────────────────────────

def test_one_source_failing_never_stops_the_next_and_the_last_success_stays(store, db, monkeypatch) -> None:
    ran = []

    def billing(_store, *, now):
        ran.append(now)
        if len(ran) > 1:
            raise PermissionDenied("denied at https://user:hunter2@example.test/x")
        return ""

    monkeypatch.setattr(gc, "COLLECTORS", {"billing": billing, "monitoring": lambda s, *, now: "",
                                           "antigravity": lambda s, *, now: ""})
    gc.sync(store=store, now=AT - 2 * HOUR)
    done = gc.sync(store=store, now=AT)
    assert done["billing"]["status"] == "error" and done["monitoring"]["status"] == "ok"
    src = {s["id"]: s for s in report(store, SpendLedger(db), now=NOW)["sources"]}["billing"]
    assert src["status"] == "error" and src["ok_at"] == "2026-12-16T10:00:00Z"
    assert "hunter2" not in src["detail"] and "PermissionDenied" in src["detail"]


def test_a_source_runs_only_when_due_unless_forced(store, monkeypatch) -> None:
    ran = []
    monkeypatch.setattr(gc, "COLLECTORS", {"billing": lambda s, *, now: ran.append(now) or ""})

    def status(now: float, **kw) -> str:
        return gc.sync(["billing"], store=store, now=now, **kw)["billing"]["status"]

    assert [status(AT), status(AT + 600), status(AT + 600, force=True), status(AT + 601 + 3600)] == ["ok", "not_due", "ok", "ok"]
    monkeypatch.setenv("AI_AUDIT_USAGE_BILLING_MINUTES", "5")
    assert status(AT + 601 + 3600 + 300) == "ok"
    monkeypatch.setenv("AI_AUDIT_USAGE_BILLING_MINUTES", "often")
    assert status(AT + 9 * HOUR) == "error"


def test_a_slow_source_does_not_cost_the_next_one_its_turn(store, monkeypatch) -> None:
    clock = [AT]
    monkeypatch.setattr(gc.time, "time", lambda: clock[0])

    def billing(_store, *, now):
        clock[0] += 50
        return ""

    monkeypatch.setattr(gc, "COLLECTORS", {"billing": billing, "monitoring": lambda s, *, now: ""})
    gc.sync(["billing", "monitoring"], store=store)
    clock[0] = AT + 600
    assert gc.sync(["billing", "monitoring"], store=store)["monitoring"]["status"] == "ok"


def test_nothing_configured_is_off_and_the_command_succeeds(store, db, monkeypatch, capsys) -> None:
    import cli

    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(db))
    monkeypatch.setattr(gc.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setattr("sys.argv", ["ai-audit", "provider-usage", "sync"])
    cli.main()
    out = capsys.readouterr().out
    assert out.count(": off (") == 3


def test_an_older_ledger_gains_the_tables_and_keeps_its_rows(db) -> None:
    ledger = SpendLedger(db)
    ledger.record_credit("gemini", 5.0)
    UsageStore(db)
    assert ledger.latest_credit("gemini") is not None
    with sqlite3.connect(db) as con:
        assert {"gcp_bill", "live_usage", "agent_quota", "usage_sync"} <= {
            r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_the_route_serves_the_report(store, db, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(db))
    store.replace_bill(0, [BillRow(_hour(10, 5).timestamp(), "Gemini API", "p", "USD", 1.0, 1.0)])
    body = TestClient(audit_api.app).get("/audit/usage/google.json").json()
    assert body["billing"]["through"] == "2026-12-10T06:00:00Z" and len(body["sources"]) == 3


def test_an_outcome_that_cannot_be_recorded_is_that_sources_error_and_the_rest_still_run(store, monkeypatch) -> None:
    ran: list[str] = []
    monkeypatch.setattr(gc, "COLLECTORS", {name: lambda s, *, now, name=name: ran.append(name) or ""
                                           for name in ("billing", "monitoring", "antigravity")})
    real = store.synced

    def synced(source: str, *a, **k) -> None:
        if source == "billing":
            raise sqlite3.OperationalError("database is locked")
        real(source, *a, **k)

    monkeypatch.setattr(store, "synced", synced)
    done = gc.sync(store=store, now=AT)
    assert ran == ["billing", "monitoring", "antigravity"]
    assert done["billing"]["status"] == "error" and "database is locked" in done["billing"]["detail"]
    assert done["monitoring"]["status"] == done["antigravity"]["status"] == "ok"
    assert store.last_sync("billing") is None and store.last_sync("monitoring")["status"] == "ok"
