"""Read Google's bill, live API usage and Antigravity's quotas into ``auditor/provider_usage.py`` (#1019).

``ai-audit provider-usage sync`` runs every source that is configured and due. Each is off until it is set up, and
one failing never stops another: its error is stored and shown, and the figures it last read stay.

- **billing**, every :data:`EVERY_MINUTES` minutes: the Cloud Billing export table ``GCP_BILLING_BQ_TABLE``
  (``project.dataset.gcp_billing_export_v1_…``). It sums the last :data:`BILL_DAYS` days again each time and replaces
  them, since rows arrive up to a day late and a correction is a new row. Cost and credits are summed apart: joining a
  line to its credits would count its cost once per credit. The query is refused by Google over
  :data:`MAX_BYTES` scanned, so a wrong table can't run up a bill.
- **monitoring**: requests, output tokens and Gemini quotas of the projects in ``GCP_MONITORING_PROJECTS``, a value
  per minute. Google shows a minute about 3 minutes late and may still add to it, so each run reads the last
  :data:`OVERLAP_S` seconds again. Each project's usage and quotas are read and resumed apart, so one that fails
  costs no other its figures, and its missed minutes are read once it answers again.
- **antigravity**: ``agy usage --json`` (1.5.22 or later), which asks no model. ``AGY_CLI_PATH`` names the program,
  else ``agy`` on the PATH, in ``~/.local/bin`` or ``~/.gemini/bin``. The login is the machine's own, so it runs where
  someone signed in. There is no fallback to Antigravity's token files or private endpoints.

Google credentials are Application Default Credentials (``GOOGLE_APPLICATION_CREDENTIALS`` or ``gcloud auth
application-default login``) and the libraries are the ``google`` extra. Roles: BigQuery Job User, BigQuery Data Viewer
on the export's dataset, and Monitoring Viewer.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import usage_windows
from auditor.git_ops import redact_secrets
from auditor.provider_usage import DAY, SOURCES, BillRow, LiveRow, QuotaRow, UsageStore

logger = logging.getLogger(__name__)

EVERY_MINUTES = {"billing": 60, "monitoring": 10, "antigravity": 10}  # AI_AUDIT_USAGE_<SOURCE>_MINUTES
BILL_DAYS = 62  # this month and last, for the corrections that arrive after a month ends
MAX_BYTES = 1024**3  # an hourly query at this size stays inside BigQuery's free TiB a month
OVERLAP_S = 900
FIRST_READ_S = DAY
MAX_READ_S = 7 * DAY  # after a longer gap the minutes before it are lost
AGY_TIMEOUT_S = 30
_END_OF_1970 = datetime(1971, 1, 1, tzinfo=UTC).timestamp()
GEMINI = "generativelanguage.googleapis.com"
# [domain:]project.dataset.table: it goes into the query's text, where a parameter can't name a table
_TABLE = re.compile(r"(?:[a-z0-9.-]+:)?[a-z][a-z0-9-]{4,61}[a-z0-9]\.\w{1,1024}\.[\w-]{1,1024}")
_PROJECT = re.compile(r"(?:[a-z0-9.-]+:)?[a-z][a-z0-9-]{4,61}[a-z0-9]")
# What agy needs to start and find its login. Not the provider keys and work tokens this process may hold.
_AGY_ENV = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK", "SSH_CONNECTION",
            "HTTPS_PROXY", "NO_PROXY", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE")

BILL_SQL = """
WITH line AS (
  SELECT TIMESTAMP_TRUNC(usage_start_time, HOUR) AS hour, IFNULL(service.description, '') AS service,
         IFNULL(project.id, '') AS project, IFNULL(currency, '') AS currency, cost, credits,
         IF(currency = 'USD', 1, NULLIF(currency_conversion_rate, 0)) AS rate
  FROM `{table}`
  WHERE usage_start_time >= @since AND (_PARTITIONTIME >= @since OR _PARTITIONTIME IS NULL)
)
SELECT hour, service, project, currency, '' AS credit_id, '' AS credit_type,
       SUM(cost) AS amount, SUM(cost / rate) AS usd, COUNTIF(rate IS NULL) AS unpriced
FROM line GROUP BY hour, service, project, currency
UNION ALL
SELECT hour, service, project, currency, COALESCE(NULLIF(c.id, ''), NULLIF(c.name, ''), 'credit'), COALESCE(NULLIF(c.type, ''), 'UNSPECIFIED'),
       SUM(c.amount), SUM(c.amount / rate), COUNTIF(rate IS NULL)
FROM line, UNNEST(credits) AS c GROUP BY 1, 2, 3, 4, 5, 6
"""


class Off(Exception):
    """The source isn't set up here: not an error."""


class SourceError(RuntimeError):
    """The source answered something that can't be used."""


# ── the bill ─────────────────────────────────────────────────────────────────

def _bigquery(project: str) -> Any:
    try:
        from google.cloud import bigquery
    except ImportError as exc:
        raise SourceError("google-cloud-bigquery isn't installed: pip install -e .[google]") from exc
    return bigquery.Client(project=project)


def collect_billing(store: UsageStore, *, now: float, client: Any = None) -> str:
    table = os.getenv("GCP_BILLING_BQ_TABLE", "").strip()
    if not table:
        raise Off("GCP_BILLING_BQ_TABLE is not set")
    if not _TABLE.fullmatch(table):
        raise SourceError("GCP_BILLING_BQ_TABLE is not project.dataset.table")
    client = client or _bigquery(table.rsplit(".", 2)[0])
    from google.cloud import bigquery

    since = (datetime.fromtimestamp(now, UTC) - timedelta(days=BILL_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    config = bigquery.QueryJobConfig(maximum_bytes_billed=MAX_BYTES, query_parameters=[
        bigquery.ScalarQueryParameter("since", "TIMESTAMP", since)])
    rows = []
    for r in client.query(BILL_SQL.format(table=table), job_config=config, timeout=60).result(timeout=300):
        if r["unpriced"]:
            raise SourceError(f"{r['unpriced']} bill lines in {r['currency']} have no exchange rate to USD")
        rows.append(BillRow(hour=r["hour"].timestamp(), service=r["service"], project=r["project"],
                            currency=r["currency"], amount=float(r["amount"]), usd=float(r["usd"]),
                            credit_id=r["credit_id"], credit_type=r["credit_type"]))
    if not rows:
        if store.has_bill(since.timestamp()):
            raise SourceError("the billing export answered no rows where it had some: the stored bill is kept")
        return "no rows yet: a new export takes up to a day to fill"
    store.replace_bill(since.timestamp(), rows)
    return ""


# ── live usage ───────────────────────────────────────────────────────────────

def _monitoring() -> Any:
    try:
        from google.cloud import monitoring_v3
    except ImportError as exc:
        raise SourceError("google-cloud-monitoring isn't installed: pip install -e .[google]") from exc
    return monitoring_v3.MetricServiceClient()


def _points(client: Any, project: str, metric: str, span: tuple[int, int], *, by: tuple[str, ...], gauge: bool = False,
            where: str = "") -> Iterator[tuple[dict[str, str], float, float]]:
    """(labels, the minute's end, value) of *metric* a minute, summed over every label but *by* (a gauge: its max)."""
    from google.cloud import monitoring_v3 as m

    agg = m.Aggregation
    request = m.ListTimeSeriesRequest(
        name=f"projects/{project}", filter=f'metric.type = "{metric}"{where}', view=m.ListTimeSeriesRequest.TimeSeriesView.FULL,
        interval=m.TimeInterval(start_time={"seconds": span[0]}, end_time={"seconds": span[1]}),
        aggregation=agg(alignment_period={"seconds": 60},
                        per_series_aligner=agg.Aligner.ALIGN_MAX if gauge else agg.Aligner.ALIGN_DELTA,
                        cross_series_reducer=agg.Reducer.REDUCE_MAX if gauge else agg.Reducer.REDUCE_SUM,
                        group_by_fields=list(by)))
    for series in client.list_time_series(request=request, timeout=60):
        labels = {**dict(series.resource.labels), **dict(series.metric.labels)}
        for p in series.points:
            value = float(p.value.int64_value or p.value.double_value)
            if value or gauge:  # a limit of 0 is a limit
                yield labels, p.interval.end_time.timestamp(), value


def _usage(client: Any, project: str, span: tuple[int, int]) -> Iterator[LiveRow]:
    """Requests per service and key, and Gemini output tokens per model."""
    from google.api_core.exceptions import NotFound

    for labels, at, v in _points(
            client, project, "serviceruntime.googleapis.com/api/request_count", span,
            by=("resource.labels.service", "resource.labels.credential_id", "metric.labels.response_code_class"),
            where=' AND resource.type = "consumed_api"'):
        yield LiveRow(minute=at, metric="requests", value=v, project=project, service=labels.get("service", ""),
                      credential=labels.get("credential_id", ""), code_class=labels.get("response_code_class", ""))
    try:
        token_points = list(_points(client, project, f"{GEMINI}/generate_content_usage_output_token_count", span,
                                    by=("metric.labels.model",)))
    except NotFound:
        logger.debug("provider usage: %s has no Gemini output token metric yet", project)
        token_points = []
    for labels, at, v in token_points:
        yield LiveRow(minute=at, metric="output_tokens", value=v, project=project, service=GEMINI,
                      model=labels.get("model", ""))


def _quotas(client: Any, project: str, span: tuple[int, int]) -> Iterator[LiveRow]:
    """Usage, limit and refusals of each Gemini quota with any, per model."""
    from google.api import metric_pb2
    from google.api_core.exceptions import NotFound
    from google.cloud import monitoring_v3 as m

    by = ("metric.labels.model", "metric.labels.limit_name")
    prefix = f"{GEMINI}/quota/"
    found = client.list_metric_descriptors(request=m.ListMetricDescriptorsRequest(
        name=f"projects/{project}", filter=f'metric.type = starts_with("{prefix}generate_")'), timeout=60)
    # the paid tier's requests are generate_requests_per_model, its tokens and the other tiers generate_content_*
    # MetricDescriptor.metric_kind is a protobuf int enum (DELTA == 2), not a Python Enum with .name.
    delta = metric_pb2.MetricDescriptor.MetricKind.DELTA
    names = sorted({d.type.removeprefix(prefix).rsplit("/", 1)[0] for d in found
                    if d.type.startswith((f"{prefix}generate_content", f"{prefix}generate_requests"))
                    and d.type.endswith("/usage") and d.metric_kind == delta and "_internal/" not in d.type})
    for name in names:
        rows: list[LiveRow] = []
        for kind in ("usage", "exceeded"):
            try:
                pts = list(_points(client, project, f"{prefix}{name}/{kind}", span, by=by))
            except NotFound:
                logger.debug("provider usage: %s has no %s/%s quota metric", project, name, kind)
                continue
            rows.extend(LiveRow(minute=at, metric=f"quota_{kind}", value=v, service=name, project=project,
                                model=labels.get("model", ""), limit_name=labels.get("limit_name", ""))
                        for labels, at, v in pts)
        yield from rows
        if rows:
            latest: dict[tuple[str, str], LiveRow] = {}
            try:
                limit_pts = list(_points(client, project, f"{prefix}{name}/limit", span, by=by, gauge=True))
            except NotFound:
                logger.debug("provider usage: %s has no %s/limit quota metric", project, name)
                limit_pts = []
            for labels, at, v in limit_pts:
                key = (labels.get("model", ""), labels.get("limit_name", ""))
                if key not in latest or at > latest[key].minute:
                    latest[key] = LiveRow(minute=at, metric="quota_limit", value=v, service=name, project=project,
                                          model=key[0], limit_name=key[1])
            yield from latest.values()


def collect_monitoring(store: UsageStore, *, now: float, client: Any = None) -> str:
    projects = [p.strip() for p in os.getenv("GCP_MONITORING_PROJECTS", "").split(",") if p.strip()]
    if not projects:
        raise Off("GCP_MONITORING_PROJECTS is not set")
    if bad := [p for p in projects if not _PROJECT.fullmatch(p)]:
        raise SourceError(f"GCP_MONITORING_PROJECTS: not a project id: {', '.join(bad)[:80]}")
    client = client or _monitoring()
    from google.api_core.exceptions import GoogleAPIError

    store.keep_projects(projects)
    end = int(now // 60) * 60  # Google counts the minutes back from the end, so a whole one keeps them the same each run
    failed, notes = [], []
    for project in projects:
        for part, read in (("usage", _usage), ("quotas", _quotas)):
            last = store.live_read_at(part, project)
            back = FIRST_READ_S if last is None else min(now - last + OVERLAP_S, MAX_READ_S)
            try:
                rows = list(read(client, project, (end - math.ceil(back / 60) * 60, end)))
            except GoogleAPIError as exc:
                if part == "usage":
                    failed.append(f"{project}: {_said(exc)}")
                    break  # its quotas would fail the same way
                notes.append(f"no Gemini quotas for {project}: {_said(exc)}")  # the rest stands without them
            else:
                store.add_live(rows, part=part, project=project, now=now)
    if failed:
        raise SourceError("; ".join(failed + notes))
    return "; ".join(notes)


# ── Antigravity ──────────────────────────────────────────────────────────────

def _agy() -> str:
    named = os.getenv("AGY_CLI_PATH", "").strip()
    if named:
        found = shutil.which(os.path.expanduser(named))
    else:
        home = Path.home()
        candidates = ("agy", str(home / ".local/bin/agy"), str(home / ".gemini/bin/agy"))
        found = next((p for c in candidates if (p := shutil.which(c))), None)
    if found is None:
        raise Off(f"AGY_CLI_PATH names no program: {named}" if named else "agy isn't on this machine (AGY_CLI_PATH)")
    return found


def _reset(text: Any) -> float | None:
    """The reset time, or None: an unused window has none, and an enterprise login answers 1970."""
    if text is None or text == "":
        return None
    if not isinstance(text, str):
        raise SourceError("agy usage: a reset time that isn't a date")
    try:
        at = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SourceError("agy usage: a reset time that isn't a date") from exc
    ts = (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp()
    # Compared to the end of 1970, not to 0: the sentinel written with an offset (1970-01-01T00:00:00-05:00) is hours
    # after the epoch.
    return ts if ts >= _END_OF_1970 else None


def parse_agy(text: str) -> list[QuotaRow]:
    """The quota windows of ``agy usage --json``. Anything but a successful answer of the known shape raises: a guess
    here would show a quota nobody has."""
    try:
        data = json.loads(text)
        groups = data["command"]["data"]["groups"]
        if data.get("status", "SUCCESS") != "SUCCESS" or not isinstance(groups, list):
            raise SourceError("agy usage didn't succeed")
        rows = {}
        for g in groups:
            for b in g.get("buckets") or []:
                part = b.get("remaining_fraction")
                if part is not None and not (isinstance(part, (int, float)) and not isinstance(part, bool) and 0 <= part <= 1):
                    raise SourceError("agy usage: a remaining share that isn't between 0 and 1")
                if b.get("disabled"):  # it comes with a full share that can't be used
                    part = None
                label = str(g.get("name") or "")
                bucket = str(b.get("id") or f"{label}:{b.get('window') or b.get('name')}")
                rows[bucket] = QuotaRow(bucket=bucket, label=label, span=str(b.get("window") or ""),
                                        remaining_pct=None if part is None else round(part * 100, 2),
                                        resets_at=_reset(b.get("reset_time")))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SourceError("agy usage answered in a shape this version doesn't know") from exc
    if not rows:
        raise SourceError("agy usage answered no quota: is it signed in?")
    return list(rows.values())


def collect_antigravity(store: UsageStore, *, now: float) -> str:
    agy = _agy()
    env = {k: v for k in _AGY_ENV if (v := os.environ.get(k))}
    with tempfile.TemporaryDirectory(prefix="agy-usage-") as cwd:  # agy reads its working folder: give it an empty one
        try:
            r = subprocess.run([agy, "usage", "--json"], cwd=cwd, env=env, capture_output=True, check=False,
                               stdin=subprocess.DEVNULL, timeout=AGY_TIMEOUT_S, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            raise SourceError(f"agy usage didn't answer in {AGY_TIMEOUT_S} s") from exc
        except OSError as exc:
            raise SourceError(f"agy couldn't be started ({type(exc).__name__})") from exc
    if r.returncode != 0:
        raise SourceError(f"agy usage exited {r.returncode}: signed out, or older than 1.5.22?")
    rows = parse_agy(r.stdout)
    store.replace_quota("antigravity", rows, now=now)
    # Two buckets of one group with the same window (or none given) are two windows: each is named by its bucket too,
    # or their readings would alternate in one history and no rate could be worked out from either.
    shared = Counter((q.label, q.span) for q in rows)
    try:  # the history burn rates are worked out from (auditor/usage_windows.py); the quota itself is already stored
        usage_windows.record(
            [usage_windows.Reading(at=now, provider="antigravity", window=q.span, resets_at=q.resets_at,
                                   group=q.label if shared[(q.label, q.span)] == 1 else f"{q.label} ({q.bucket})",
                                   used_pct=None if q.remaining_pct is None else round(100 - q.remaining_pct, 2))
             for q in rows], path=usage_windows.history_path(store.path), now=now)
    except OSError as exc:
        logger.warning("antigravity: the quota history couldn't be written: %s", exc)
        return f"read, but its history for burn rates couldn't be written ({type(exc).__name__})"
    return ""


# ── the run ──────────────────────────────────────────────────────────────────

COLLECTORS: dict[str, Callable[..., str]] = {
    "billing": collect_billing, "monitoring": collect_monitoring, "antigravity": collect_antigravity}


def _said(exc: Exception) -> str:
    """An error short enough for a page, with no credential in it."""
    text = " ".join(redact_secrets(str(exc)).split())[:200]
    return text if isinstance(exc, SourceError) else f"{type(exc).__name__}: {text}"


def every_minutes(source: str) -> float:
    raw = os.getenv(f"AI_AUDIT_USAGE_{source.upper()}_MINUTES", "").strip()
    try:
        minutes = float(raw) if raw else float(EVERY_MINUTES[source])
    except ValueError:
        minutes = math.nan
    if not (math.isfinite(minutes) and minutes >= 1):
        raise SourceError(f"AI_AUDIT_USAGE_{source.upper()}_MINUTES is not a number of minutes of at least 1")
    return minutes


def sync(sources: list[str] | None = None, *, force: bool = False, store: UsageStore | None = None,
         now: float | None = None) -> dict[str, dict[str, str]]:
    """Run each of *sources* (default all) that is due, or all of them with *force*. Returns each one's outcome:
    ``ok``, ``error``, ``off`` or ``not_due``."""
    store = store or UsageStore()
    out = {}
    # one time for the whole run: a slow source must not date the next one's try later, or that one misses its next turn
    at = time.time() if now is None else now
    for source in sources or list(SOURCES):
        try:
            last = store.last_sync(source)
            # half a minute of slack: a timer that fires a second early must not skip its turn
            if not force and last and last["status"] != "off" and at - last["tried_at"] < every_minutes(source) * 60 - 30:
                out[source] = {"status": "not_due", "detail": ""}
                continue
            status, detail = "ok", COLLECTORS[source](store, now=at)
        except Off as exc:
            status, detail = "off", str(exc)
        except Exception as exc:  # one source's failure is shown, and never stops the next
            status, detail = "error", _said(exc)
            logger.exception("provider usage: %s failed", source)
        try:
            store.synced(source, status, detail, now=at)
        except Exception as exc:  # the store's failure is this source's too, and never stops the next either
            logger.exception("provider usage: %s's outcome (%s) couldn't be recorded", source, status)
            status, detail = "error", f"its outcome ({status}) couldn't be recorded: {_said(exc)}"
        out[source] = {"status": status, "detail": detail}
    return out
