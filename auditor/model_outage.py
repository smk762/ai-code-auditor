"""When a model of a mix is out for the night, so its work goes to the others (#1636).

The owner's rule (2026-12-23): work moves to the other models only when the provider's own service is out. Our own
limits (a night share, a monthly cap, the ledger's ``BudgetExceeded``) move nothing: that work waits for its own model.
One failed reply moves nothing either: that item is retried by its own model the next night, because the reply may be
the item's fault, and handing it over would take the hard ones out of that model's results. What counts as out:

- **exhausted**: the provider says its credit is spent (a 402, or words as plain as :data:`_CREDIT_SPENT`), or that it
  won't serve the account (:data:`_ACCOUNT_SHUT`: billing off, its own usage limit reached), on the first refusal that
  says so. A rate limit's "quota" or "billing" is not that: it is out only when it outlasts the retries.
- **offline**: it has no key, or its key is refused, on the first refusal; or it can't be reached or turns requests away
  (:func:`never_sent`) after the retries of a batch send or of a hunt's first turn; or :data:`FAILURES_IN_A_ROW` calls in
  a row fail, each after its own retries, for a model called once per unit. At one failure in ten by chance, a given run
  of five calls all fails once in 100,000; a provider that is down costs at most that many plus the ones in flight.

A request that got no answer after it was sent (a read timeout, a 500) may have been taken. It is never handed over:
that would pay for the item twice.
"""
from __future__ import annotations

import logging
import math
import random
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

import requests

from auditor.spend_ledger import BudgetExceeded

logger = logging.getLogger(__name__)

EXHAUSTED, OFFLINE = "exhausted", "offline"
FAILURES_IN_A_ROW = 5
SEND_TRIES, SEND_WAIT_S = 4, 240.0
# Not "quota", "billing" or "insufficient" alone: a plain rate limit's words name all three.
_CREDIT_SPENT = re.compile(
    r"(?i)credit balance is too low|used (?:up )?all (?:of )?(?:its |your |the )?(?:available |remaining |prepaid )?credits"
    r"|(?:doesn't|does not|don't|do not) have any (?:remaining )?credits|out of credits|insufficient credits"
    r"|credits (?:are|have been) (?:depleted|exhausted|used up)")
# What a 400 or 403 says when the account, not the request, is why the provider won't serve us. Not read for a 429, whose
# rate limits point at billing too, nor for whether a pack-loop session ends its provider's night (session_end).
_ACCOUNT_SHUT = re.compile(
    r"(?i)\benable billing (?:on|for) (?:your |this |the )?(?:project|account)\b|\brequires billing to be enabled\b"
    r"|\bbilling (?:is |has been |has )?(?:not (?:been )?enabled|disabled)\b"
    r"|\bbilling account\b[^.\n]{0,80}\b(?:closed|disabled|suspended)\b"
    r"|\breached your specified (?:workspace )?API usage limits\b")
# A cap the account's owner set at the provider (Google's project spend cap, answered with a 429 as a rate limit is,
# or Anthropic's workspace API usage limits, answered with a 400).
_SPENDING_CAP = re.compile(
    r"(?i)\bexceeded (?:its|your|the) (?:monthly )?(?:spending|spend) cap\b"
    r"|\breached your specified (?:workspace )?API usage limits\b")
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


def refused(exc: BaseException) -> str:
    """:data:`EXHAUSTED` or :data:`OFFLINE` when *exc* says outright that the provider won't answer tonight, or ""."""
    status = _status(exc)
    body = str(getattr(getattr(exc, "response", None), "text", ""))
    if key_refused(exc):  # before the credit check: a dead key's answer may point at the billing page
        return OFFLINE
    words = f"{exc} {body}"
    if status == 402 or status in (400, 403, 429) and _CREDIT_SPENT.search(words) or (
            status in (400, 403) and _ACCOUNT_SHUT.search(words)):
        return EXHAUSTED
    return OFFLINE if isinstance(exc, NoKey) else ""


def not_connected(exc: BaseException) -> bool:
    """Whether the Anthropic SDK's *exc* proves that no connection was made, so nothing was sent. Its cause is read by
    name: the SDK moved from httpx to httpx2, whose errors are not httpx's, and only one of them may be installed.
    It speaks for the SDK's last try alone: see :func:`send_safely`."""
    import anthropic

    return isinstance(exc, anthropic.APIConnectionError) and any(
        c.__module__.startswith("httpx") and c.__name__ in ("ConnectError", "ConnectTimeout", "PoolTimeout")
        for c in type(exc.__cause__).__mro__)


def never_sent(exc: BaseException) -> bool:
    """Whether *exc* proves the provider did not take the request: no connection, or an answer that turned it away.
    Not for a Message Batch, which a 503 may have made all the same: see ``batch_review._unanswered``."""
    if status := _status(exc):
        return status in (401, 402, 403, 404, 429, 503, 529) or bool(refused(exc))
    if isinstance(exc, requests.exceptions.SSLError | requests.ConnectTimeout | NoKey | BudgetExceeded):
        return True
    if isinstance(exc, requests.ConnectionError):  # one that broke after it was made may have carried the request
        from urllib3.exceptions import NewConnectionError

        cause: Any = exc.args[0] if exc.args else None
        return isinstance(getattr(cause, "reason", cause), NewConnectionError)
    return not_connected(exc)


def worked_usd(row: Mapping[str, Any]) -> float:
    """What a run-log *row*'s session cost, as a sign that the model did something: $0 when no turn of it was ever
    answered (``unanswered``, from ``fix_loop.Chat``), though the tries were charged in case the provider bills them.
    Money (a cap, a night's spend, a report) is ``cost_usd`` itself."""
    if row.get("unanswered"):
        return 0.0
    try:
        return float(row.get("cost_usd") or 0)
    except OverflowError:  # an integer past what a float holds: a corrupt figure, but not a $0 session
        return math.inf


def told_not_to_retry(exc: BaseException) -> bool:
    """Whether the provider's answer says that asking again is no use (Anthropic's ``x-should-retry: false``)."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    return str(headers.get("x-should-retry", "")).lower() == "false"


def may_resend(exc: BaseException) -> bool:
    """Whether the request that got *exc* was certainly not taken, and may be by a later try."""
    return (_status(exc) in (409, 429, 503, 529) or not_connected(exc)) and not refused(exc) and not told_not_to_retry(exc)


def pause(seconds: float) -> None:
    time.sleep(seconds)


def _asked_wait(exc: BaseException) -> float:
    """The seconds a refusal's ``retry-after`` asks for, 0 without one."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        return max(0.0, float(headers.get("retry-after", 0)))
    except ValueError:  # a date: the backoff will do
        return 0.0


def send_safely(call: Callable[[], Any], what: str, again: Callable[[BaseException], bool] = may_resend) -> Any:
    """*call* an Anthropic client whose own retries are off, up to :data:`SEND_TRIES` times while *again* says it may be
    repeated, waiting as long as the provider asks but :data:`SEND_WAIT_S` at most in all. The SDK's retries would send
    again after a lost answer, which can pay twice, and report only the last try: a lost answer and then a refused
    connection would read as never sent."""
    left = SEND_WAIT_S
    for n in range(SEND_TRIES):
        try:
            return call()
        except Exception as exc:
            wait = max(5.0 * 2 ** n * random.uniform(1.0, 1.5), _asked_wait(exc))
            if n == SEND_TRIES - 1 or wait > left or not again(exc):
                raise
            left -= wait
            logger.warning("%s was not taken (%s, HTTP %s), sending it again in %.0fs", what, type(exc).__name__,
                           _status(exc) or "none", wait)
        pause(wait)
    raise AssertionError("unreachable")


def unclear(exc: BaseException) -> bool:
    """Whether the provider may have taken the request though *exc* came back: a server error, or no answer."""
    return not never_sent(exc) and (not 400 <= _status(exc) < 500 or _status(exc) == 408)


def out(exc: BaseException) -> str:
    """Why the model is out, when *exc* ended a send that had its retries; "" when it may have been taken, is about
    this one request, or was stopped by our own budget."""
    if isinstance(exc, BudgetExceeded):
        return ""
    return refused(exc) or (OFFLINE if never_sent(exc) else "")


# ── what ended a pack-loop session (auditor/pack_loop.py) ────────────────────
#
# Its own reading, narrower than the one above, which is the nightly review's.
# A session's refusal there would end a provider's whole night, so only an answer that plainly says so does.

NO_CREDIT, KEY = "no_credit", "key_refused"  # the provider is down, on the first one
UNAVAILABLE = "unavailable"  # a server error (5xx): down after three sessions in a row
NO_ANSWER = "no_answer"  # no HTTP answer: never down, since our own network failing looks the same
RATE_LIMIT = "rate_limited"  # we are too fast: never down
UNKNOWN_MODEL = "unknown_model"  # our config names a model the provider doesn't have
OUR_BUDGET = "our_budget"  # our own ledger said no
SPENDING_CAP = "spending_cap"  # the owner's own cap at the provider is reached: ends its night, but never down
SPENDING_CAP_WHY = "the provider says its monthly spending cap, set on the account, is reached"
AT_ONCE = frozenset({NO_CREDIT, KEY})


# What a 403 must say to be about the key: any other is about what was asked, or what the key may do.
_KEY_IS_DEAD = re.compile(
    r"(?i)\b(?:incorrect|invalid|revoked|expired|disabled) API key\b"
    r"|\bAPI key (?:provided )?(?:is |was |has been |has )?(?:currently )?"
    r"(?:invalid|not valid|revoked|expired|disabled|blocked|deleted|reported as leaked)\b")


def session_end(status: int, words: str) -> str:
    """What the HTTP *status* and *words* that ended a session say of its provider, or "": nothing, the request's own
    fault (a 403 about its content, a 400)."""
    if status == 401 or status == 400 and dead_key(words) or status == 403 and _KEY_IS_DEAD.search(words[:2000]):
        return KEY
    if status == 402 or status in (400, 403, 429) and _CREDIT_SPENT.search(words[:2000]):
        return NO_CREDIT
    if status in (400, 403, 429) and _SPENDING_CAP.search(words[:2000]):
        return SPENDING_CAP
    if status == 429:
        return RATE_LIMIT
    if status == 404:
        return UNKNOWN_MODEL
    return UNAVAILABLE if status >= 500 else ""


def account_refused(status: int, words: str) -> bool:
    """Whether the HTTP *status* and *words* that ended a session say the provider won't serve the account at all: its
    key refused, its credit spent or its spending cap reached (:func:`session_end`), or the account shut or at its own
    usage limit. This says that
    nobody tried the pack (``pack_loop.refused_outright``); it ends no night and moves no work."""
    return session_end(status, words) in (*AT_ONCE, SPENDING_CAP) or status in (400, 403) and bool(_ACCOUNT_SHUT.search(words[:2000]))


def session_error(exc: BaseException) -> str:
    """:func:`session_end` for the error that ended a session's turn after its retries."""
    if isinstance(exc, BudgetExceeded):
        return OUR_BUDGET
    if isinstance(exc, NoKey):
        return KEY
    if status := _status(exc):
        return session_end(status, str(getattr(getattr(exc, "response", None), "text", "")))
    return NO_ANSWER if isinstance(exc, requests.ConnectionError | requests.Timeout) else ""
