"""When a model is out for the night, and when a failed request may be sent to another (auditor/model_outage.py)."""
from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Iterator
from typing import Any

import anthropic
import httpx
import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from auditor import batch_review as br
from auditor import model_outage as mo
from auditor.llm_client import anthropic_sdk_client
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


# ── the installed SDK against real sockets: a change of its HTTP library must not change what its errors mean ─────

def _real(port: int, max_retries: int = 0) -> Any:
    return anthropic_sdk_client(api_key="k", base_url=f"http://127.0.0.1:{port}", timeout=0.5, max_retries=max_retries)


def _raised(client: Any) -> Exception:
    with pytest.raises(anthropic.APIConnectionError) as got:
        br.create_batch(client, [{"custom_id": "k", "params": {}}])
    return got.value


def refused_connection() -> Exception:
    """The error of a real send to a port nobody listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))  # bound and not listening: refused, and nobody else can take the port
        with pytest.raises(anthropic.APIConnectionError) as got:
            _real(s.getsockname()[1]).messages.batches.create(requests=[])
    return got.value


@pytest.fixture
def server() -> Iterator[Callable[[bool], tuple[int, list[bytes]]]]:
    """A server that reads a request, and then hangs up or never answers. Gives its port and what it was sent."""
    done, socks, threads = threading.Event(), [], []

    def start(stall: bool) -> tuple[int, list[bytes]]:
        listener, got = socket.create_server(("127.0.0.1", 0)), []
        socks.append(listener)

        def run() -> None:
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    got.append(conn.recv(65536))
                    if stall:
                        done.wait(5)

        threads.append(threading.Thread(target=run, daemon=True))
        threads[-1].start()
        return listener.getsockname()[1], got

    yield start
    done.set()
    for s in socks:
        s.shutdown(socket.SHUT_RDWR)
        s.close()
    for t in threads:
        t.join(5)


def test_a_refused_connection_of_the_real_sdk_was_never_sent() -> None:
    exc = refused_connection()
    assert mo.not_connected(exc) and mo.never_sent(exc) and not mo.unclear(exc)
    assert mo.out(exc) == "offline"


@pytest.mark.parametrize("stall", [False, True])
def test_a_request_the_real_sdk_lost_after_sending_may_have_been_taken_and_goes_once(server, stall: bool) -> None:
    port, got = server(stall)
    exc = _raised(_real(port, max_retries=4))
    assert mo.unclear(exc) and not mo.never_sent(exc) and mo.out(exc) == ""
    assert len(got) == 1 and got[0].startswith(b"POST ")


def test_a_batch_send_is_tried_again_only_while_nothing_was_sent(server, monkeypatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr("auditor.retry.time.sleep", waits.append)
    exc, calls = refused_connection(), []

    class Batches:
        messages = property(lambda self: self)
        batches = property(lambda self: self)

        def with_options(self, **kw: Any) -> Any:
            return self

        def create(self, **kw: Any) -> Any:
            calls.append(kw)
            raise exc if len(calls) < 3 else lost

    lost = _raised(_real(server(False)[0]))
    with pytest.raises(anthropic.APIConnectionError) as got:
        br.create_batch(Batches(), [])
    assert got.value is lost and len(calls) == 3 and len(waits) == 2
