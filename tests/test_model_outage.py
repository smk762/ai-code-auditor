"""When a model is out for the night, and when a failed request may be sent to another (auditor/model_outage.py)."""
from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from auditor import batch_review as br
from auditor import model_outage as mo
from auditor.llm_cache import ReviewCache
from auditor.llm_client import anthropic_sdk_client
from auditor.spend_ledger import BudgetExceeded
from tests.fake_sdk import FakeSDK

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
    return anthropic_sdk_client(api_key="k", base_url=f"http://127.0.0.1:{port}", timeout=2.0, max_retries=max_retries)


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
                        done.wait(0.7)  # longer than the client waits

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


REQUESTS = [{"custom_id": "k", "params": {}}]


@pytest.mark.parametrize("stall", [False, True])
def test_a_request_the_real_sdk_lost_after_sending_may_have_been_taken_and_goes_once(
        server, tmp_path: Path, stall: bool) -> None:
    port, got = server(stall)
    with pytest.raises(br.BatchMaybeSent) as raised:
        br.create_batch(_real(port, max_retries=1), ReviewCache(tmp_path / "c.db"), REQUESTS)
    assert mo.out(raised.value) == "" and not mo.never_sent(raised.value)
    assert sum(r.startswith(b"POST ") for r in got) == 1 and any(r.startswith(b"GET ") for r in got)  # looked for
    with pytest.raises(anthropic.APIConnectionError) as lost:
        _real(port).messages.batches.create(requests=REQUESTS)
    assert mo.unclear(lost.value) and mo.out(lost.value) == ""


class _Api:
    """Anthropic's batch API on a local port. *sends*: what each send gets, a status and headers. *lists*: the ids each
    listing gives, or a status it fails with; the last of each repeats. ``log``: what was asked, and the waits."""

    def __init__(self, sends: list[Any], lists: list[Any]) -> None:
        self.log: list[Any] = []
        api, self.sends, self.lists = self, list(sends), list(lists)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def answer(self, status: int, body: Any, headers: dict[str, str]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                for k, v in {"content-type": "application/json", "content-length": str(len(data)), **headers}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["content-length"]))
                api.log.append("send")
                status, headers = api.next(api.sends)
                self.answer(status, api.batch("sent") if status == 200 else {}, headers)

            def do_GET(self) -> None:
                api.log.append("list")
                got = api.next(api.lists)
                if isinstance(got, int):
                    return self.answer(got, {}, {"x-should-retry": "false"})
                self.answer(200, {"data": [api.batch(i) for i in got], "has_more": False, "first_id": None,
                                  "last_id": None}, {})

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    @staticmethod
    def next(script: list[Any]) -> Any:
        return script.pop(0) if len(script) > 1 else script[0]

    @staticmethod
    def batch(bid: str) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        return {"id": bid, "type": "message_batch", "processing_status": "in_progress", "created_at": now,
                "expires_at": now, "request_counts": {"processing": 1, "succeeded": 0, "errored": 0, "canceled": 0,
                                                      "expired": 0}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., _Api]]:
    made: list[_Api] = []

    def start(sends: list[Any], lists: list[Any] | None = None) -> _Api:
        made.append(_Api(sends, lists or [[]]))
        monkeypatch.setattr(mo, "pause", lambda s: made[-1].log.append(round(s)))
        return made[-1]

    yield start
    for a in made:
        a.http.shutdown()
        a.http.server_close()


OK, LOOK, SEND = (200, {}), "list", "send"


@pytest.mark.parametrize(("sends", "lists", "got", "log"), [
    ([OK], [[]], "sent", [SEND]),
    # a server error: looked for, and sent again only when the list doesn't have it, twice at most
    ([(503, {}), OK], [[]], "sent", [SEND, LOOK, 30, LOOK, SEND]),
    ([(500, {}), (502, {}), OK], [[]], "sent", [SEND, LOOK, 30, LOOK, SEND, LOOK, 60, LOOK, SEND]),
    ([(503, {})], [[]], None, [SEND, LOOK, 30, LOOK, SEND, LOOK, 60, LOOK, SEND, LOOK]),
    ([(503, {})], [["made"]], "made", [SEND, LOOK]),
    ([(503, {})], [[], ["late"]], "late", [SEND, LOOK, 30, LOOK]),
    ([(503, {})], [["a", "b"]], None, [SEND, LOOK]),
    ([(503, {})], [500], None, [SEND, LOOK]),
    ([(503, {"x-should-retry": "false"})], [[]], None, [SEND, LOOK]),
    # turned away for good after one that may have been taken: still nobody else's
    ([(503, {}), (401, {})], [[]], None, [SEND, LOOK, 30, LOOK, SEND, LOOK]),
    # a request timeout says neither yes nor no
    ([(408, {})], [[]], None, [SEND, LOOK]),
    # certainly not taken: sent again when the provider says, within SEND_WAIT_S
    ([(429, {"retry-after": "70"}), (529, {"retry-after": "80"}), OK], [[]], "sent", [SEND, 70, SEND, 80, SEND]),
])
def test_when_a_batch_is_sent_again(api, tmp_path: Path, sends: Any, lists: Any, got: str | None, log: Any) -> None:
    a = api(sends, lists)
    client, cache = _real(a.http.server_port, max_retries=4), ReviewCache(tmp_path / "c.db")
    if got:
        assert br.create_batch(client, cache, REQUESTS).id == got
    else:
        with pytest.raises(br.BatchMaybeSent) as raised:
            br.create_batch(client, cache, REQUESTS)
        assert mo.out(raised.value) == ""
    assert a.log == log


@pytest.mark.parametrize(("status", "headers", "sent"), [
    (403, {}, 1), (404, {}, 1), (401, {}, 1), (400, {}, 1), (409, {}, mo.SEND_TRIES), (429, {}, mo.SEND_TRIES),
    (429, {"x-should-retry": "false"}, 1), (429, {"retry-after": "100"}, 3), (429, {"retry-after": "3600"}, 1)])
def test_a_refused_batch_is_not_looked_for_and_waits_minutes_at_most(
        api, tmp_path: Path, status: int, headers: dict[str, str], sent: int) -> None:
    a = api([(status, headers)])
    with pytest.raises(anthropic.APIStatusError):
        br.create_batch(_real(a.http.server_port, max_retries=4), ReviewCache(tmp_path / "c.db"), REQUESTS)
    assert a.log.count(SEND) == sent and LOOK not in a.log
    assert sum(w for w in a.log if isinstance(w, int)) <= mo.SEND_WAIT_S


def test_a_refused_connection_is_tried_again(monkeypatch, tmp_path: Path) -> None:
    exc, calls = refused_connection(), []
    monkeypatch.setattr(mo, "pause", lambda s: None)

    def create(**kw: Any) -> Any:
        calls.append(kw)
        raise exc

    with pytest.raises(anthropic.APIConnectionError) as got:
        br.create_batch(FakeSDK(SimpleNamespace(batches=SimpleNamespace(create=create))),
                        ReviewCache(tmp_path / "c.db"), REQUESTS)
    assert got.value is exc and len(calls) == mo.SEND_TRIES


@pytest.mark.parametrize(("status", "words"), [
    (400, "You have reached your specified API usage limits. You will regain access on 2027-01-01"),
    (400, "You have reached your specified workspace API usage limits. You will regain access on 2027-01-01"),
    (429, "Your project has exceeded its monthly spending cap"),
])
def test_owner_usage_limit_maps_to_spending_cap_not_provider_down(status: int, words: str) -> None:
    assert mo.session_end(status, words) == mo.SPENDING_CAP
    assert mo.session_end(status, words) not in mo.AT_ONCE
    assert mo.account_refused(status, words) is True


def test_an_oversized_cost_is_no_crash_and_still_a_session_that_cost_something() -> None:
    """JSON holds integers no float does: reading one as a cost stopped the rankings, and $0 would call it no attempt."""
    assert model_outage.worked_usd({"cost_usd": int("9" * 400)})
    assert model_outage.worked_usd({"cost_usd": int("9" * 400), "unanswered": True}) == 0
