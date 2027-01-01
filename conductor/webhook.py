"""Optional status webhooks at wrap-up: mithrandir's companion inbox, plus any extra targets.

The primary target is mithrandir (``AI_AUDIT_MITHRANDIR_WEBHOOK_URL``; unset or empty sends nothing), with
``AI_AUDIT_MITHRANDIR_WEBHOOK_TOKEN`` as its bearer token when set. Extra targets, such as an argus-scout webhook
source, come from ``AI_AUDIT_STATUS_WEBHOOKS``: a JSON list of objects

    [{"name": "scout", "url": "http://<HOST>:<PORT>/api/events/ai-code-auditor",
      "token_env": "AI_AUDIT_SCOUT_WEBHOOK_TOKEN"}]

``token_env`` names the variable holding the bearer token (the token itself never sits in the list). A target
whose ``token_env`` is set but empty is skipped rather than sent without its credentials. Every target gets the
same envelope, and a failing target never stops the others or the wrap-up.

An inbox keeps an event open until somebody acknowledges it or its ``expires_at`` passes, so every event nobody has to
answer is sent with one (:func:`default_expires_at`).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

from auditor import http_credential
from conductor.publish import latest_urls, public_base_url

logger = logging.getLogger(__name__)

STATUS_WEBHOOKS_ENV = "AI_AUDIT_STATUS_WEBHOOKS"


# How long an event stays open in an inbox. A failure that still holds is told again before this: a watchdog check and
# an audit model that can't be called every 24 hours, a failed mirror fetch nightly. A watchdog notice isn't: the
# watchdog's report still lists it.
EXPIRES_AFTER = timedelta(hours=48)
# The exceptions by ``type``; None never expires.
EXPIRES_AFTER_BY_TYPE: dict[str, timedelta | None] = {
    "pack_loop_error_signature": timedelta(days=7),  # told once, not repeated while it lasts
    "autonomy_suspended": None,  # told once, and it holds until it is lifted
}


MITHRANDIR_WEBHOOK_ENV = "AI_AUDIT_MITHRANDIR_WEBHOOK_URL"
MITHRANDIR_TOKEN_ENV = "AI_AUDIT_MITHRANDIR_WEBHOOK_TOKEN"


def mithrandir_webhook_url() -> str:
    """The companion inbox URL from ``AI_AUDIT_MITHRANDIR_WEBHOOK_URL``; unset or empty means no webhook.

    There is no built-in default: a deployment that wants the push sets the variable in its ``.env``. Without it,
    mithrandir still picks the run up by polling ``LATEST.json``.
    """
    return os.environ.get(MITHRANDIR_WEBHOOK_ENV, "").strip()


@dataclass(frozen=True, slots=True)
class WebhookTarget:
    name: str
    url: str
    token_env: str = ""


def extra_webhook_targets(raw: str | None = None) -> tuple[list[WebhookTarget], list[str]]:
    """Targets from ``AI_AUDIT_STATUS_WEBHOOKS`` and the errors for entries that were skipped.

    Unset or empty means no extra targets. A malformed value or entry is skipped with an error, never fatal.
    """
    if raw is None:
        raw = os.environ.get(STATUS_WEBHOOKS_ENV, "")
    raw = raw.strip()
    if not raw:
        return [], []
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        return [], [f"{STATUS_WEBHOOKS_ENV} is not JSON: {exc}"]
    if not isinstance(data, list):
        return [], [f"{STATUS_WEBHOOKS_ENV} must be a JSON list of targets"]
    targets: list[WebhookTarget] = []
    errors: list[str] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            errors.append(f"{STATUS_WEBHOOKS_ENV}[{index}]: expected an object")
            continue
        url = str(item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            errors.append(f"{STATUS_WEBHOOKS_ENV}[{index}]: url must be http(s)")
            continue
        token_env = str(item.get("token_env") or "").strip()
        name = str(item.get("name") or f"target-{index}").strip()
        targets.append(WebhookTarget(name=name, url=url, token_env=token_env))
    return targets, errors


def default_expires_at(event_type: str = "", *, requires_ack: bool = False, now: datetime | None = None) -> str | None:
    """When an event of *event_type* sent *now* stops being news, as ISO 8601 UTC. None (it never expires) for one a
    person must acknowledge and for a type :data:`EXPIRES_AFTER_BY_TYPE` says holds until it is lifted."""
    after = EXPIRES_AFTER_BY_TYPE.get(event_type, EXPIRES_AFTER)
    if requires_ack or after is None:
        return None
    return ((now or datetime.now(UTC)) + after).isoformat(timespec="seconds")


def build_payload(status: dict[str, Any] | None, artifact_url: str | None = None) -> dict[str, Any]:
    """The body every target receives.

    The full LATEST envelope when there is one, plus ``summary`` and ``link`` so a consumer of the argus status
    envelope (argus-scout's webhook source) reads it without a mapping. Mithrandir ignores both. An event without an
    ``expires_at`` gets the default one, unless it shouldn't expire.
    """
    json_url, md_url = latest_urls()
    expires_at = default_expires_at(str((status or {}).get("type") or ""),
                                    requires_ack=bool((status or {}).get("requires_ack")))
    if status:
        payload = dict(status)
        payload.setdefault("artifact_url", artifact_url or json_url)
        if payload.get("summary_one_liner"):
            payload.setdefault("summary", payload["summary_one_liner"])
        if payload.get("latest_md_url"):
            payload.setdefault("link", payload["latest_md_url"])
        if expires_at and not payload.get("expires_at"):
            payload["expires_at"] = expires_at
        return payload
    return {
        "type": "auditor_rest",
        "source": "ai-code-auditor",
        "artifact_url": artifact_url or json_url,
        "public_base_url": public_base_url(),
        "summary": "Auditor rest",
        "link": md_url,
        "expires_at": expires_at,
    }


def redact_url(url: str) -> str:
    """*url* safe to log or return: scheme and host only. Slack, Discord, Teams and ntfy webhooks carry their
    credential in the path or query, and a ``user:pass@`` part is dropped too."""
    try:
        parts = urlsplit(url)
        port = parts.port  # ValueError for a non-numeric or out-of-range port, e.g. an unexpanded ${PORT}
    except ValueError:
        return "<webhook url>"
    host = parts.hostname or ""
    if port:
        host = f"{host}:{port}"
    if not parts.scheme or not host:
        return "<webhook url>"
    tail = "/…" if (parts.path not in ("", "/") or parts.query or parts.fragment) else ""
    return f"{parts.scheme}://{host}{tail}"


def _spellings(url: str) -> list[str]:
    """*url* as it was given, as ``requests`` sends it and as urllib3 quotes it: they percent-encode characters, change
    the case of an escape and resolve ``..``."""
    out = [url]
    try:
        out.append(requests.Request("POST", url).prepare().url or "")
    except (requests.RequestException, ValueError):
        logger.debug("a webhook URL that requests can't prepare is masked as it was given")
    for known in tuple(out):
        try:
            out.append(parse_url(known).url)
        except LocationParseError:
            logger.debug("a webhook URL that urllib3 can't parse is masked as it was given")
    return list(dict.fromkeys(u for u in out if u))


def _redact_text(text: str, url: str) -> str:
    """*text* (an exception message) with *url*, and its path and query, masked in each of its :func:`_spellings`:
    requests and urllib3 quote either the whole URL or ``url: /path?query``."""
    spellings = _spellings(url)
    for known in spellings:
        text = text.replace(known, redact_url(known))
    masks: dict[str, str] = {}
    for known in spellings:
        try:
            parts = urlsplit(known)
        except ValueError:  # e.g. an unclosed "[" IPv6 host: no parts to mask, and the whole URL is masked above
            continue
        masks |= {f"{parts.path}?{parts.query}": "/…", parts.path: "/…", parts.query: "…"}
        if parts.username or parts.password:
            masks[parts.netloc] = parts.hostname or ""
    for secret in sorted(masks, key=len, reverse=True):  # the longest first: one can hold another
        if secret not in ("", "/", "?", "/?"):
            text = text.replace(secret, masks[secret])
    return text


def _post(url: str, payload: dict[str, Any], *, headers: dict[str, str] | None, timeout_s: float) -> dict[str, Any]:
    shown = redact_url(url)
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=timeout_s)
        ok = 200 <= resp.status_code < 300
        if not ok:
            logger.warning("status webhook %s HTTP %s: %s", shown, resp.status_code,
                           _redact_text((resp.text or "")[:500], url))
        return {"sent": ok, "skipped": False, "status_code": resp.status_code, "url": shown}
    except requests.RequestException as exc:
        error = _redact_text(str(exc), url)
        logger.warning("status webhook %s failed: %s", shown, error)
        return {"sent": False, "skipped": False, "error": error, "url": shown}


def _refused(url: str, exc: Exception) -> dict[str, Any]:
    """The result of a target that would have got its token over plain http, or whose URL can't be read: nothing
    was sent."""
    error = _redact_text(str(exc), url)
    logger.warning("status webhook %s not sent: %s", redact_url(url), error)
    reason = "unreadable_url" if isinstance(exc, http_credential.UnreadableURL) else "plain_http_token"
    return {"sent": False, "skipped": True, "reason": reason, "error": error, "url": redact_url(url)}


def notify_mithrandir(
    *,
    artifact_url: str | None = None,
    webhook_url: str | None = None,
    status: dict[str, Any] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """POST status-event envelope (or thin pointer). Non-fatal on failure.

    Prefer sending the full LATEST envelope so mithrandir can merge without
    an immediate GET. Poll-only still works if webhook unset/fails.
    """
    from auditor.profile import active

    if active() is not None:  # mithrandir is the suite's inbox; a profile reports only to its status_webhooks
        logger.info("mithrandir webhook not sent: audit profile %s", active().name)
        return {"sent": False, "skipped": True, "reason": "audit_profile"}
    url = (webhook_url if webhook_url is not None else mithrandir_webhook_url()).strip()
    if not url:
        logger.info("mithrandir webhook not sent: %s is unset", MITHRANDIR_WEBHOOK_ENV)
        return {"sent": False, "skipped": True, "reason": "webhook_unset"}
    token = os.environ.get(MITHRANDIR_TOKEN_ENV, "").strip()
    try:
        headers = http_credential.with_bearer(url, token, what=MITHRANDIR_TOKEN_ENV) or None
    except http_credential.CredentialRefused as exc:
        return _refused(url, exc)
    return _post(url, build_payload(status, artifact_url), headers=headers, timeout_s=timeout_s)


def notify_extra_targets(
    *,
    status: dict[str, Any] | None = None,
    targets: list[WebhookTarget] | None = None,
    timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    """POST the envelope to each extra target (``AI_AUDIT_STATUS_WEBHOOKS`` unless ``targets`` is given).

    One result per target, in order, plus one ``{"sent": False, "error": ...}`` per skipped entry. Never raises.
    """
    errors: list[str] = []
    if targets is None:
        targets, errors = extra_webhook_targets()
    results: list[dict[str, Any]] = []
    for error in errors:
        logger.warning("%s", error)
        results.append({"sent": False, "skipped": True, "reason": "bad_target", "error": error})
    if not targets:
        return results
    payload = build_payload(status)
    for target in targets:
        headers = None
        if target.token_env:
            token = os.environ.get(target.token_env, "").strip()
            if not token:
                logger.warning("status webhook %s skipped: %s is unset", target.name, target.token_env)
                results.append(
                    {"name": target.name, "sent": False, "skipped": True, "reason": "token_unset", "url": redact_url(target.url)}
                )
                continue
            try:
                headers = http_credential.with_bearer(target.url, token, what=target.token_env)
            except http_credential.CredentialRefused as exc:
                results.append({"name": target.name, **_refused(target.url, exc)})
                continue
        result = _post(target.url, payload, headers=headers, timeout_s=timeout_s)
        results.append({"name": target.name, **result})
    return results


def reached(results: Any) -> bool:
    """Whether a target took the event: some result of :func:`notify_extra_targets` (it never raises) is ``sent``. One
    taker is enough, so a retry doesn't send it twice to a target that has it. A notifier that answers no list counts
    as sent unless it says False."""
    if isinstance(results, list):
        return any(isinstance(r, dict) and r.get("sent") for r in results)
    return results is not False


def nothing_to_retry(results: Any) -> bool:
    """:func:`reached`, or no target is configured (an empty list): nobody asked to be told, so sending again later
    changes nothing. A configured target that is malformed or lacks its token has a result, and so is a failure."""
    return results == [] or reached(results)
