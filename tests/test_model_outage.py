"""When a model is out for the night, and when a failed request may be sent to another (auditor/model_outage.py)."""
from __future__ import annotations

from typing import Any

import anthropic
import httpx
import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from auditor import model_outage as mo
from auditor.spend_ledger import BudgetExceeded

# what Google and xAI answered a made-up key with on 2026-12-21 (tests/test_fix_loop.py)
DEAD = ('[{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}]',
        '{"code":"invalid-argument","error":"Incorrect API key provided. You can obtain an API key from"}')

REQ = httpx.Request("POST", "https://x")


def _http(status: int, text: str = "") -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code, resp._content = status, text.encode()
    return requests.HTTPError(f"{status} Client Error", response=resp)


def _sdk(status: int, text: str = "") -> Exception:
    return anthropic.APIStatusError(text, response=httpx.Response(status, request=REQ), body=None)


def _unreached(cause: Exception) -> Exception:
    exc = anthropic.APIConnectionError(request=REQ)
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize(("exc", "out", "never_sent"), [
    (BudgetExceeded("lane"), "", True),  # our own limit: the work waits
    (mo.NoKey("unset"), "offline", True),
    (_http(401), "offline", True), (_sdk(401), "offline", True),
    (_http(400, DEAD[0]), "offline", True), (_http(400, DEAD[1]), "offline", True),
    (_http(402), "exhausted", True),
    (_http(429, "used all available credits"), "exhausted", True),
    (_http(429, "You exceeded your current quota, check your plan and billing details"), "offline", True),  # a rate limit
    (_sdk(400, "Your credit balance is too low"), "exhausted", True),
    (_http(429, "slow down"), "offline", True),  # after its retries
    (_http(503), "offline", True), (_sdk(503), "offline", True), (_sdk(529), "offline", True),
    (requests.ConnectTimeout(), "offline", True),
    (requests.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "refused"))), "offline", True),
    (_unreached(httpx.ConnectError("no route")), "offline", True),
    # it may have been taken, or it is about this one request: nobody else gets it
    (_http(400, '{"error": "Messages cannot be empty"}'), "", False), (_http(408), "", False),
    (_http(400, "bad request"), "", False), (_sdk(400, "too long"), "", False),
    (_http(500), "", False), (_sdk(500), "", False), (_http(500, "credit service failed"), "", False),
    (requests.ReadTimeout(), "", False),
    (requests.ConnectionError(ProtocolError("Connection aborted")), "", False),
    (_unreached(httpx.ReadTimeout("slow")), "", False),
    (ValueError("not json"), "", False),
])
def test_what_counts_as_out_and_what_was_never_sent(exc: Any, out: str, never_sent: bool) -> None:
    assert (mo.out(exc), mo.never_sent(exc)) == (out, never_sent)


@pytest.mark.parametrize(("exc", "want"), [
    (_http(429, "You exceeded your current quota, check your plan and billing details"), ""),
    (_http(429, "insufficient quota for this minute"), ""), (_http(403, "billing"), ""), (BudgetExceeded("lane"), ""),
    # the account is why, not the request
    (_http(400, "FAILED_PRECONDITION: free tier is not available. Please enable billing on your project"), "exhausted"),
    (_http(403, "This API method requires billing to be enabled"), "exhausted"),
    (_http(403, "Billing is not enabled for project 1"), "exhausted"), (_http(400, "billing is disabled"), "exhausted"),
    (_http(403, "The billing account for the owning project is disabled in state closed"), "exhausted"),
    (_sdk(400, "You have reached your specified API usage limits. You will regain access on 2027-01-01"), "exhausted"),
    # a request is why, or a rate limit
    (_http(400, "invalid value at contents: file billing_account.py, symbol enable_billing"), ""),
    (_sdk(400, "prompt is too long: over the usage limits of this model"), ""),
    (_http(429, "quota exceeded, enable billing on your project for a higher rate"), ""),
    (_http(402), "exhausted"), (_http(429, "Your prepayment credits are depleted"), "exhausted"),
    (_sdk(400, "Your credit balance is too low"), "exhausted"), (_http(401), "offline")])
def test_only_plain_words_say_on_one_reply_that_credit_is_spent(exc: Any, want: str) -> None:
    assert mo.refused(exc) == want
