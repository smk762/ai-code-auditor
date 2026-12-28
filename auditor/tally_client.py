"""HTTP client for ``argus-tally`` (the suite's provider billing, usage, quota and plan-window service).

Replaces the in-process collectors and stores that moved to ``argus-tally`` (``smk762/ai-code-auditor#1837``):
this auditor keeps only its own spend ledger and credit readings (``auditor/spend_ledger.py``) and reads
provider-side figures from ``argus-tally`` over its v1 wire contract:

- ``GET /v1/google/usage`` — Google Cloud billing, balances against our credit readings, live API usage and
  Antigravity quotas, merged with this auditor's own ``ledger_gemini`` spend.
- ``GET /v1/windows`` — plan-window burn rates and projections.
- ``POST /v1/windows/readings`` — record a person's plan-window reading (bearer auth via ``peer_auth_headers``).
- ``POST /v1/sync`` — trigger source collection on ``argus-tally`` (bearer auth via ``peer_auth_headers``).

Read-only report calls (:func:`google_usage`, :func:`plan_windows`) fail open: when ``ARGUS_TALLY_URL`` (or
``AI_AUDIT_TALLY_URL``) is unset, ``off``, malformed or unreachable, they return valid empty/error shapes with
``null`` figures (never ``$0`` or ``0%``) and secret-redacted error details.
"""
from __future__ import annotations

import http.client
import json
import math
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

from argus_cortex.limits import read_response
from argus_cortex.net import open_peer
from argus_cortex.peers import PeerRefused, peer_auth_headers, peer_url
from argus_cortex.wire import VersionError, check_version
from pydantic import ValidationError

from auditor.api_models import Shape
from auditor.api_models.spend import GoogleUsage, PlanWindows
from auditor.git_ops import redact_secrets
from auditor.spend_ledger import SpendLedger, budget_month_start, get_ledger

MAX_BYTES = 16 * 1024 * 1024
ERROR_BODY_MAX_BYTES = 64 * 1024
TIMEOUT_S = 30.0
SYNC_TIMEOUT_S = 300.0
SUPPORTED_MAJORS = ("1",)

SOURCES = {
    "billing": "Google Cloud bill (BigQuery export)",
    "monitoring": "Live API usage (Cloud Monitoring)",
    "antigravity": "Antigravity quotas (agy)",
}
ACCOUNTS = ("gemini", "vertex")
EXPECTED = (
    ("anthropic", "Claude plan", "5h"),
    ("anthropic", "Claude plan", "weekly"),
    ("xai", "Grok plan", "weekly"),
)
WINDOW_HOURS: dict[str, float] = {"5h": 5.0, "weekly": 168.0}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _error_detail(exc: Exception) -> str:
    return " ".join(redact_secrets(f"argus-tally: {exc}").split())[:200]


def _base_url() -> str | None:
    return peer_url("tally", "AI_AUDIT_TALLY_URL")


def _decode_reply(raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8")  # a bad byte is a ValueError, which every caller reports
    try:
        data = json.loads(text)
        json.dumps(data, allow_nan=False)  # NaN or Infinity is no figure, and would fail the route that passes it on
    except RecursionError as exc:
        raise ValueError("argus-tally answered JSON nested too deeply") from exc
    if not isinstance(data, dict):
        raise TypeError("argus-tally answered a non-object JSON payload")
    check_version(str(data.get("tally_version", "")), SUPPORTED_MAJORS, label="tally wire")
    data.pop("tally_version", None)
    return data


def _checked(rep: dict[str, Any], shape: type[Shape]) -> dict[str, Any]:
    """*rep* if it has every field of *shape*, else ``ValueError``: a page reads them all, and shows a missing count as
    0. A field *shape* doesn't name is let through: a newer argus-tally of the same major version may add one."""
    try:
        shape.model_validate(rep)
    except ValidationError as exc:
        wrong = [e for e in exc.errors(include_url=False, include_input=False) if e["type"] != "extra_forbidden"]
        if wrong:
            at = ".".join(str(part) for part in wrong[0]["loc"])
            raise ValueError(f"the reply has the wrong shape at {at}: {wrong[0]['msg']}") from None
    return rep


def _send(req: urllib.request.Request, timeout: float) -> dict[str, Any]:
    try:
        with open_peer(req, timeout=timeout) as resp:
            raw = read_response(resp, MAX_BYTES, deadline=timeout, what="argus-tally response")
    except http.client.HTTPException as exc:  # a reply cut short or not HTTP: neither an OSError nor a ValueError
        raise ConnectionError(f"the reply was cut short or malformed ({type(exc).__name__})") from exc
    return _decode_reply(raw)


def _get_json(url: str, *, timeout: float = TIMEOUT_S) -> dict[str, Any]:
    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("argus-tally URL must use http or https")
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    return _send(req, timeout)


def _post_json(base: str, path: str, payload: dict[str, Any], *, timeout: float = TIMEOUT_S) -> dict[str, Any]:
    target = f"{base}{path}"
    if urlsplit(target).scheme not in ("http", "https"):
        raise ValueError("argus-tally URL must use http or https")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        **peer_auth_headers("tally", base, "AI_AUDIT_TALLY_API_TOKEN"),
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(target, data=body, headers=headers, method="POST")
    return _send(req, timeout)


def _extract_http_detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(ERROR_BODY_MAX_BYTES)
    except (OSError, http.client.HTTPException):
        raw = b""
    if raw:
        try:
            body = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            body = None
        if isinstance(body, dict) and "detail" in body:
            detail = body["detail"]
            if isinstance(detail, str) and detail.strip():
                return " ".join(redact_secrets(detail.strip()).split())[:200]
            if isinstance(detail, list) and detail:
                parts = [str(item.get("msg", item)) if isinstance(item, dict) else str(item) for item in detail]
                return " ".join(redact_secrets("; ".join(parts)).split())[:200]
            if detail is not None and not isinstance(detail, (str, list)):
                rendered = " ".join(redact_secrets(str(detail)).split())[:200]
                if rendered:
                    return rendered
    return f"argus-tally HTTP {exc.code}"


def _google_fallback(at: float, *, status: str, detail: str) -> dict[str, Any]:
    return {
        "generated_at": _iso(at),
        "sources": [
            {"id": sid, "label": label, "status": status, "detail": detail, "tried_at": None, "ok_at": None}
            for sid, label in SOURCES.items()
        ],
        "billing": None,
        "balances": [],
        "live": None,
        "quotas": [],
    }


def _windows_fallback(at: float, detail: str) -> dict[str, Any]:
    return {
        "generated_at": _iso(at),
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
                "provider": provider,
                "group": group,
                "window": window,
                "window_hours": WINDOW_HOURS.get(window),
                "used_pct": None,
                "left_pct": None,
                "resets_at": None,
                "resets_in_hours": None,
                "window_left_pct": None,
                "stale": False,
                "reading": None,
                "so_far": None,
                "recent": None,
                "projection": None,
                "no_projection": {"code": "no_reading", "text": detail},
                "verdict": None,
                "summary": f"Unknown: {detail}.",
            }
            for provider, group, window in EXPECTED
        ],
    }


def google_usage(ledger: SpendLedger | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Fetch Google billing, balances, live API usage and Antigravity quotas from ``argus-tally``."""
    at = now.timestamp() if now is not None else time.time()
    try:
        url = _base_url()
    except PeerRefused as exc:
        return _google_fallback(at, status="error", detail=_error_detail(exc))
    if url is None:
        return _google_fallback(at, status="off", detail="ARGUS_TALLY_URL is not set")

    ledger = ledger or get_ledger()
    today = now.date() if now is not None else datetime.fromtimestamp(at).date()
    start = budget_month_start(today)
    # Local midnight with its offset, as the ledger counts: argus-tally reads a bare date as midnight UTC.
    since = datetime(start.year, start.month, start.day).astimezone()
    params: dict[str, str] = {"month_start": since.isoformat()}
    for account in ACCOUNTS:
        reading = ledger.latest_credit(account)
        if reading is not None:
            params[f"{account}_reading"] = str(reading[1])
            params[f"{account}_read_at"] = str(reading[0])

    try:
        rep = _get_json(f"{url}/v1/google/usage?{urlencode(params)}")
        billing = rep.get("billing")
        if isinstance(billing, dict):
            billing["ledger_gemini"] = round(ledger.spent_by_provider().get("gemini", 0.0), 4) + 0.0
        return _checked(rep, GoogleUsage)
    except (OSError, ValueError, TypeError, VersionError) as exc:
        return _google_fallback(at, status="error", detail=_error_detail(exc))


def plan_windows(*, now: datetime | None = None) -> dict[str, Any]:
    """Fetch plan-window burn rates and projections from ``argus-tally``."""
    at = now.timestamp() if now is not None else time.time()
    try:
        url = _base_url()
    except PeerRefused as exc:
        return _windows_fallback(at, _error_detail(exc))
    if url is None:
        return _windows_fallback(at, "ARGUS_TALLY_URL is not set")

    try:
        return _checked(_get_json(f"{url}/v1/windows"), PlanWindows)
    except (OSError, ValueError, TypeError, VersionError) as exc:
        return _windows_fallback(at, _error_detail(exc))


def record_window_reading(
    provider: str,
    window: str,
    used_pct: float,
    resets_at: str,
    *,
    group: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Post a person's plan-window reading to ``argus-tally`` and return the updated ``PlanWindows`` report."""
    url = _base_url()
    if url is None:
        raise ValueError("ARGUS_TALLY_URL is not set")
    payload = {
        "provider": provider,
        "window": window,
        "used_pct": used_pct,
        "resets_at": resets_at,
        "group": group,
        "note": note,
    }
    try:
        return _post_json(url, "/v1/windows/readings", payload, timeout=TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 422):
            raise ValueError(_extract_http_detail(exc)) from exc
        raise


def sync(sources: list[str] | None = None, *, force: bool = False) -> dict[str, dict[str, str]]:
    """Ask ``argus-tally`` to sync *sources* (or all sources) and return each source's status and detail. With no
    ``ARGUS_TALLY_URL`` each is ``off``, not an error: the 5-minute timer runs on hosts that have no tally."""
    url = _base_url()
    if url is None:
        return {s: {"status": "off", "detail": "ARGUS_TALLY_URL is not set"} for s in sources or SOURCES}
    try:
        reply = _post_json(url, "/v1/sync", {"sources": sources, "force": force}, timeout=SYNC_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403, 422, 503):
            raise ValueError(_extract_http_detail(exc)) from exc
        raise
    results = reply.get("results")
    if not isinstance(results, dict):
        raise TypeError("argus-tally sync reply is missing results")
    out: dict[str, dict[str, str]] = {}
    for source, entry in results.items():
        if not isinstance(entry, dict):
            raise TypeError(f"argus-tally sync reply has invalid entry for {source!r}")
        out[str(source)] = {"status": str(entry.get("status", "error")), "detail": str(entry.get("detail", ""))}
    return out


def google_lines(rep: dict[str, Any]) -> list[str]:
    """Plain text for ``ai-audit provider-usage show``."""
    out = ["Sources:"]
    for s in rep["sources"]:
        out.append(
            f"  {s['id']:12s} {s['status']:6s} last read {s['ok_at'] or 'never'}"
            + (f" · {s['detail']}" if s["detail"] else "")
        )
    if b := rep["billing"]:
        out.append(
            f"Google's bill from {b['month_start']}, through {b['through']} (USD): ${b['net']:,.2f} net = "
            f"${b['gross']:,.2f} cost, ${b['credits']:,.2f} credits"
        )
        out += [
            f"  {r['service'][:40]:40s} ${r['net']:>10,.2f} net  ${r['gross']:>10,.2f} cost  "
            f"${r['credits']:>10,.2f} credits"
            for r in b["services"]
        ]
        out.append(f"  (this auditor's ledger has ${b['ledger_gemini']:,.2f} of Gemini calls)")
    out += [
        f"Balance {x['provider']}: ${x['left']:,.2f} left = ${x['reading']:,.2f} read {x['read_at']} minus "
        f"${x['net_since']:,.2f} billed since, through {x['through']}"
        for x in rep["balances"]
    ]
    if live := rep["live"]:
        out.append("Live usage, the 24 h up to each project's last read:")
        out += [
            f"  {r['service']} {r['credential'] or '(no key)'}: {r['day']:,.0f} requests ({r['hour']:,.0f} in the last "
            f"hour), {r['failed']:,.0f} failed"
            for r in live["requests"]
        ]
        out += [
            f"  {r['model']}: {r['day']:,.0f} output tokens ({r['hour']:,.0f} in the last hour)"
            for r in live["output_tokens"]
        ]
        out += [
            f"  {r['model']} {r['limit_name']}: {'?' if r['used'] is None else format(r['used'], ',.0f')} of "
            f"{'?' if r['limit'] is None else format(r['limit'], ',.0f')}, refused {r['refused']:,.0f}"
            for r in live["limits"]
        ]
    for q in rep["quotas"]:
        left = "unknown" if q["stale"] or q["remaining_pct"] is None else f"{math.floor(q['remaining_pct'])}% left"
        when = (
            "has reset since it was read"
            if q["stale"]
            else f"resets {q['resets_at']}"
            if q["resets_at"]
            else "not started"
            if q["remaining_pct"] == 100
            else "reset time unknown"
        )
        out.append(f"Antigravity {q['group']} {q['window'] or '(window not given)'}: {left}, {when} (read {q['read_at']})")
    return out


def window_lines(rep: dict[str, Any]) -> list[str]:
    """Plain text for ``ai-audit provider-usage windows``."""
    out = []
    for w in rep["windows"]:
        read = w["reading"]
        when = f" (read {read['read_at']}{', stale' if w['stale'] else ''})" if read else ""
        out.append(f"{w['provider']} · {w['group']} · {w['window'] or '(window not given)'}: {w['summary']}{when}")
    return out
