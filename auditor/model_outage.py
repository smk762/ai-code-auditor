"""When a model of a mix is out for the night, so its work goes to the others (#1636).

The owner's rule (2026-12-22): a model that is offline or exhausted hands its share to the other models. One failed
reply is neither: that item is retried by its own model the next night, because the reply may be the item's fault, and
handing it over would take the hard ones out of that model's results. What counts as out:

- **exhausted**: its budget (ours) or its credit (the provider's) is spent, on the first refusal that says so.
- **offline**: it has no key, or its key is refused, on the first refusal; or it can't be reached or turns requests away
  (:func:`never_sent`) after the retries of a batch send or of a hunt's first turn; or :data:`FAILURES_IN_A_ROW` calls in
  a row fail, each after its own retries, for a model called once per unit. At one failure in ten by chance, a given run
  of five calls all fails once in 100,000; a provider that is down costs at most that many plus the ones in flight.

A request that got no answer after it was sent (a read timeout, a 500) may have been taken. It is never handed over:
that would pay for the item twice.
"""
from __future__ import annotations

import re
from typing import Any

import requests

from auditor.spend_ledger import BudgetExceeded

EXHAUSTED, OFFLINE = "exhausted", "offline"
UNCLEAR = "unclear"  # a server error or no answer: one says nothing, several in a row are an outage
# What an outage stops: every model of the provider (its credit, its key), this model, or only our own budget said no.
PROVIDER, MODEL, BUDGET = "provider", "model", "budget"
# Answers that turned the request away, so nothing was done for it.
TURNED_AWAY = frozenset({401, 402, 403, 404, 429, 503, 529})
FAILURES_IN_A_ROW = 5
_CREDIT = re.compile(r"credit|billing|spending limit|quota|insufficient", re.IGNORECASE)
# Google and xAI answer a dead key with 400, the status of a malformed request too: only the body tells them apart.
_DEAD_KEY = re.compile(r"(?i)\b(?:incorrect|invalid|valid) API key\b|\bAPI key (?:not valid|expired)\b")


class NoKey(RuntimeError):
    """The provider's key is not set."""


def dead_key(body: str) -> bool:
    """Whether the *body* of a 400 says the key is dead."""
    return bool(_DEAD_KEY.search(body[:2000]))


def _status(exc: BaseException) -> int:
    return int(getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None) or 0)


def key_refused(exc: BaseException) -> str:
    """The reason to record when *exc* says the key is dead, or "". Never the body: a provider may quote the key in it."""
    status = _status(exc)
    if status == 401 or status == 400 and dead_key(str(getattr(getattr(exc, "response", None), "text", ""))):
        return f"the provider refused its API key (HTTP {status})"
    return ""


def refused_answer(status: int, body: str, words: str = "") -> str:
    """:func:`refused` for an answer known only by its HTTP *status* and *body* (*words*: what else was said of it)."""
    if status == 401 or status == 400 and dead_key(body):  # first: a dead key's answer may point at the billing page
        return OFFLINE
    return EXHAUSTED if status == 402 or status in (400, 403, 429) and _CREDIT.search(f"{words} {body}") else ""


def refused(exc: BaseException) -> str:
    """:data:`EXHAUSTED` or :data:`OFFLINE` when *exc* says outright that the model won't answer tonight, or ""."""
    if isinstance(exc, BudgetExceeded):
        return EXHAUSTED
    if isinstance(exc, NoKey):
        return OFFLINE
    return refused_answer(_status(exc), str(getattr(getattr(exc, "response", None), "text", "")), str(exc))


def never_sent(exc: BaseException) -> bool:
    """Whether *exc* proves the provider did not take the request: no connection, or an answer that turned it away.
    Not for a Message Batch, which a 503 may have made all the same: see ``batch_review._unanswered``."""
    import anthropic
    import httpx

    if status := _status(exc):
        return status in TURNED_AWAY or bool(refused(exc))
    if isinstance(exc, requests.exceptions.SSLError | requests.ConnectTimeout | NoKey | BudgetExceeded):
        return True
    if isinstance(exc, requests.ConnectionError):  # one that broke after it was made may have carried the request
        from urllib3.exceptions import NewConnectionError

        cause: Any = exc.args[0] if exc.args else None
        return isinstance(getattr(cause, "reason", cause), NewConnectionError)
    return isinstance(exc, anthropic.APIConnectionError) and isinstance(
        exc.__cause__, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout)


def unclear(exc: BaseException) -> bool:
    """Whether the provider may have taken the request though *exc* came back: a server error, or no answer."""
    return not never_sent(exc) and (not 400 <= _status(exc) < 500 or _status(exc) == 408)


def out(exc: BaseException) -> str:
    """Why the model is out, when *exc* ended a send that had its retries; "" when it may have been taken or is about
    this one request."""
    return refused(exc) or (OFFLINE if never_sent(exc) else "")


def _said(reason: str, scope: str) -> dict[str, str]:
    return {"reason": reason, "scope": scope}


def of_answer(status: int, body: str) -> dict[str, str]:
    """What an answer known by its HTTP *status* and *body* says about its model: ``{"reason", "scope"}``, or {}."""
    if reason := refused_answer(status, body):
        return _said(reason, PROVIDER)
    if status in TURNED_AWAY:
        return _said(OFFLINE, MODEL)
    return _said(UNCLEAR, PROVIDER) if status >= 500 or status == 408 else {}


def of_error(exc: BaseException) -> dict[str, str]:
    """:func:`of_answer` for the error that ended a call after its retries."""
    if isinstance(exc, BudgetExceeded):
        return _said(EXHAUSTED, BUDGET)
    if reason := refused(exc):
        return _said(reason, PROVIDER)
    if never_sent(exc):
        return _said(OFFLINE, MODEL)
    return _said(UNCLEAR, PROVIDER) if isinstance(exc, requests.RequestException) and unclear(exc) else {}
