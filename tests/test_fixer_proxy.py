"""The fixer eval's metering proxy (#167): caps and refusals, no network."""
import json

import pytest

from auditor import fixer_proxy as fp
from auditor.spend_ledger import SpendLedger

MODEL = "claude-opus-5-5"


@pytest.fixture
def meter(tmp_path):
    return fp.Meter(SpendLedger(tmp_path / "s.db"), total_usd=1.0, run_usd=0.6)


def _read_to_close(s) -> bytes:
    # The proxy answers as HTTP/1.0 and closes, so read to EOF: one recv() may return only part of the response.
    chunks = []
    while chunk := s.recv(4096):
        chunks.append(chunk)
    return b"".join(chunks)


def test_open_reservations_count_against_both_caps(meter):
    meter.reserve("a", 0.5)
    with pytest.raises(fp.Refused, match="run budget"):
        meter.reserve("a", 0.2)
    meter.reserve("b", 0.4)
    with pytest.raises(fp.Refused, match="total budget"):
        meter.reserve("c", 0.2)


def test_unreadable_usage_is_charged_in_full_and_survives_a_restart(meter):
    meter.settle(meter.reserve("a", 0.5), MODEL, None)
    again = fp.Meter(meter.ledger, total_usd=1.0, run_usd=0.6)
    with pytest.raises(fp.Refused, match="run budget"):
        again.reserve("a", 0.2)


def test_an_unsent_request_costs_nothing(meter):
    meter.settle(meter.reserve("a", 0.5), MODEL, None, sent=False)
    meter.reserve("a", 0.5)


@pytest.mark.parametrize("extra", [
    {"model": "claude-fable-5-2"}, {"mcp_servers": [{"url": "https://x"}]}, {"speed": "fast"},
    {"tools": [{"type": "web_search_20260209", "name": "web_search"}]},
    {"tools": [{"type": "code_execution_20260521", "name": "x"}]}, {"fallbacks": "default"}])
def test_what_could_reach_the_network_or_cost_more_is_refused(extra):
    with pytest.raises(fp.Refused):
        fp.check({"model": MODEL, "max_tokens": 10, **extra}, MODEL)


def test_output_is_capped():
    assert fp.check({"model": MODEL, "max_tokens": 128000}, MODEL)["max_tokens"] == fp.MAX_OUTPUT


def test_usage_needs_the_final_event():
    start = "data: " + json.dumps({"type": "message_start", "message": {"usage": {"input_tokens": 9}}})
    end = "data: " + json.dumps({"type": "message_delta", "usage": {"output_tokens": 4}})
    assert fp.read_usage(start.encode()) is None
    assert fp.read_usage(f"{start}\n\n{end}\n".encode()) == {"input_tokens": 9, "output_tokens": 4}


def test_each_listed_model_is_allowed_and_no_other():
    for m in ("claude-haiku-5-5", MODEL):
        fp.check({"model": m, "max_tokens": 1}, f"claude-haiku-5-5,{MODEL}")
    with pytest.raises(fp.Refused):
        fp.check({"model": "claude-haiku", "max_tokens": 1}, f"claude-haiku-5-5,{MODEL}")


def test_the_ledgers_monthly_lane_cap_holds_too(tmp_path, monkeypatch, set_limits):
    set_limits({"spend.lanes.fixer_eval_usd": 0.3})
    m = fp.Meter(SpendLedger(tmp_path / "s.db"), total_usd=100.0, run_usd=100.0)
    m.reserve("a", 0.2)
    with pytest.raises(fp.Refused, match="monthly"):
        m.reserve("b", 0.2)


@pytest.mark.parametrize(("length", "code"), [("abc", 400), ("-1", 400), (str(33 * 1024 * 1024), 413)])
def test_a_bad_content_length_is_refused_before_the_body_is_read(meter, length, code):
    import socket
    import threading
    from http.server import ThreadingHTTPServer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), fp.handler(meter, MODEL, "k", None, "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(srv.server_address, timeout=5) as s:
            s.sendall(f"POST /run/r1/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: access-key\r\n"
                      f"Content-Length: {length}\r\n\r\n".encode())
            assert s.recv(4096).split(b"\r\n", 1)[0].split()[1] == str(code).encode()
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_status_line_is_read_whole_when_the_response_arrives_in_pieces():
    # TCP may split the response across segments: a single recv() would return only the first piece.
    import socket
    import threading
    import time

    def _fragmented(listener):
        conn, _ = listener.accept()
        with conn:
            conn.recv(4096)
            for piece in (b"HTTP/1.0 502 Bad Gateway\r\n", b"Content-Length: 0\r\n", b"\r\n"):
                conn.sendall(piece)
                time.sleep(0.2)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        threading.Thread(target=_fragmented, args=(listener,), daemon=True).start()
        with socket.create_connection(listener.getsockname(), timeout=5) as s:
            s.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n")
            got = _read_to_close(s)
    assert got.split(b"\r\n", 1)[0].split()[1:2] == [b"502"], got


@pytest.mark.parametrize("lost", ["ReadTimeout", "ReadError", "RemoteProtocolError"])
def test_a_request_upstream_never_answered_stays_charged(meter, lost):
    import threading
    from http.server import ThreadingHTTPServer

    import httpx

    class _Silent:
        def stream(self, *a, **kw):
            raise getattr(httpx, lost)("the request went out, no status came back")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), fp.handler(meter, MODEL, "k", _Silent(), "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        got = httpx.post(f"http://127.0.0.1:{srv.server_address[1]}/run/r1/v1/messages", timeout=5,
                         headers={"x-api-key": "access-key"},
                         json={"model": MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    finally:
        srv.shutdown()
        srv.server_close()
    assert got.status_code == 502
    rows = list(meter.ledger.rows_since(0))
    assert len(rows) == 1 and rows[0][-1] > 0, rows  # its whole reservation, as the usage is unknown


@pytest.mark.parametrize("usage", [None, {"input_tokens": 1000, "output_tokens": 10}])
def test_a_failed_ledger_write_keeps_the_reservation(meter, monkeypatch, usage):
    def full(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(meter.ledger, "record_usage", full)
    monkeypatch.setattr(meter.ledger, "record_manual", full)
    token = meter.reserve("a", 0.5)
    with pytest.raises(OSError, match="disk full"):
        meter.settle(token, MODEL, usage)
    with pytest.raises(fp.Refused, match="run budget"):  # spent and not recorded: it still counts
        meter.reserve("a", 0.2)


@pytest.mark.parametrize("never_sent", ["ConnectError", "ConnectTimeout", "PoolTimeout"])
def test_an_unreachable_upstream_is_answered_with_a_502_and_costs_nothing(meter, never_sent):
    import socket
    import threading
    from http.server import ThreadingHTTPServer

    import httpx

    class _Down:
        def stream(self, *a, **kw):
            raise getattr(httpx, never_sent)("no connection was made")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), fp.handler(meter, MODEL, "k", _Down(), "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    body = json.dumps({"model": MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    try:
        with socket.create_connection(srv.server_address, timeout=5) as s:
            s.sendall(f"POST /run/r1/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: access-key\r\n"
                      f"Content-Length: {len(body)}\r\n\r\n"
                      f"{body}".encode())
            got = _read_to_close(s)
    finally:
        srv.shutdown()
        srv.server_close()
    assert got.split(b"\r\n", 1)[0].split()[1:2] == [b"502"], got
    meter.reserve("r1", 0.6)  # the refused request's reservation was released, not charged


@pytest.mark.parametrize("failure", [OSError("transport failed before a connection is made"),
                                    RuntimeError("transport layer failed")], ids=["oserror", "non-httpx"])
def test_an_error_before_the_upstream_status_costs_nothing(meter, failure):
    # pack-ai-code-auditor-ad10cf98bb: 'sent' started at True, so an exception raised before a response
    # settled the reservation as if the request had reached the upstream.
    import socket
    import threading
    import time
    from http.server import ThreadingHTTPServer

    attempted: list[str] = []

    class _Broken:
        def stream(self, *a, **kw):
            attempted.append("stream")
            raise failure

    srv = ThreadingHTTPServer(("127.0.0.1", 0), fp.handler(meter, MODEL, "k", _Broken(), "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    body = json.dumps({"model": MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    try:
        with socket.create_connection(srv.server_address, timeout=5) as s:
            s.sendall(f"POST /run/r1/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: access-key\r\n"
                      f"Content-Length: {len(body)}\r\n\r\n{body}".encode())
            deadline = time.monotonic() + 5
            while meter._next == 0 and time.monotonic() < deadline:  # the reservation is made before the send
                time.sleep(0.02)
            while meter._open and time.monotonic() < deadline:  # settle pops the reservation
                time.sleep(0.02)
            time.sleep(0.5)  # settle records under its lock right after it pops: give the row time to land
    finally:
        srv.shutdown()
        srv.server_close()
    assert attempted, "the request never reached the upstream client"
    assert meter._open == {}, "the request's reservation was never settled"
    assert list(meter.ledger.rows_since(0)) == [], "a request that never reached the upstream was billed"


def _served_on(monkeypatch, tmp_path, **env) -> tuple:
    bound = []

    class _Server:
        def __init__(self, addr, _handler):
            bound.append(addr)

        def serve_forever(self):
            pass

    monkeypatch.setattr(fp, "ThreadingHTTPServer", _Server)
    for k in ("FIXER_PROXY_BIND", "FIXER_PROXY_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"FIXER_MODEL": MODEL, "AI_AUDIT_SPEND_DB": str(tmp_path / "s.db"), "FIXER_TOTAL_USD": "1",
                 "FIXER_RUN_USD": "1", "ANTHROPIC_API_KEY": "sk-test", **env}.items():
        monkeypatch.setenv(k, v)
    fp.serve(port=8123)
    return bound[0]


def test_the_proxy_holding_the_key_listens_on_loopback_unless_told_otherwise(monkeypatch, tmp_path):
    assert _served_on(monkeypatch, tmp_path, FIXER_PROXY_KEY="k" * 32) == ("127.0.0.1", 8123)
    assert _served_on(monkeypatch, tmp_path, FIXER_PROXY_BIND="0.0.0.0", FIXER_PROXY_KEY="k" * 32) == ("0.0.0.0", 8123)


def test_beyond_loopback_the_proxy_needs_an_access_key(monkeypatch, tmp_path):
    # pack-ai-code-auditor-99b5902cc7 / 166923e394: on 0.0.0.0 anyone on the default bridge could spend the key.
    with pytest.raises(SystemExit, match="FIXER_PROXY_KEY"):
        _served_on(monkeypatch, tmp_path, FIXER_PROXY_BIND="0.0.0.0")


def test_the_proxy_never_serves_without_an_access_key(monkeypatch, tmp_path, meter):
    # pack-ai-code-auditor-2ab664d643: an empty access key meant no check, so a request got the real key.
    # Loopback is every local user's, so it needs the key too, and the handler itself refuses an empty one.
    with pytest.raises(SystemExit, match="FIXER_PROXY_KEY"):
        _served_on(monkeypatch, tmp_path)
    with pytest.raises(SystemExit, match="FIXER_PROXY_KEY"):
        _served_on(monkeypatch, tmp_path, FIXER_PROXY_KEY="  ")


@pytest.mark.parametrize("empty", ["", None])
def test_the_handler_refuses_an_empty_access_key_before_it_can_forward(meter, empty):
    # pack-ai-code-auditor-4e027cd385: the empty-key guard is the handler's own ValueError, nothing else,
    # and no request may leave for upstream carrying the real key. A bare (ValueError, TypeError) here would
    # still pass with the guard gone (a None access_key dies later on ``access_key.encode()``).
    sent: list[tuple] = []

    class _Upstream:
        def stream(self, method, url, **kw):
            sent.append((method, url, kw.get("headers")))
            raise AssertionError("the real key must never be sent")

    with pytest.raises(ValueError, match="FIXER_PROXY_KEY"):
        fp.handler(meter, MODEL, "sk-real", _Upstream(), empty)
    assert sent == [], "a request went upstream with the real key"
    assert meter._open == {} and meter.ledger.rows_since(0) == []


def test_a_request_without_the_access_key_is_refused_unread(meter):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), fp.handler(meter, MODEL, "sk-real", None, "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for key in (None, "", "wrong", "sk-real"):
            conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
            conn.request("POST", "/run/r1/v1/messages", body=b"{}", headers={"x-api-key": key} if key is not None else {})
            assert conn.getresponse().status == 401, key
            conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert meter._open == {}


def test_a_client_hangup_before_headers_still_records_upstream_usage(meter):
    # A fixer that leaves before the status line is flushed must not drop usage upstream already accepted.
    import socket
    import threading
    from http.server import ThreadingHTTPServer

    payload = b'data: {"type":"message_delta","usage":{"input_tokens":3,"output_tokens":1}}\n'
    drained: list[bytes] = []

    class _Resp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        def iter_bytes(self):
            drained.append(payload)
            yield payload

    class _Ctx:
        def __enter__(self):
            return _Resp()

        def __exit__(self, *a):
            return False

    class _Upstream:
        def stream(self, *a, **k):
            return _Ctx()

    class _HungUp:
        """Accepted socket: the request reads, then every send fails as a fixer that already left."""

        def __init__(self, sock):
            self._sock = sock

        def __getattr__(self, name):
            return getattr(self._sock, name)

        def send(self, data, *a):
            raise BrokenPipeError(32, "Broken pipe")

        def sendall(self, data, *a):
            raise BrokenPipeError(32, "Broken pipe")

    class _Server(ThreadingHTTPServer):
        def get_request(self):
            sock, addr = super().get_request()
            return _HungUp(sock), addr

    srv = _Server(("127.0.0.1", 0), fp.handler(meter, MODEL, "k", _Upstream(), "access-key"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    body = json.dumps({"model": MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    try:
        with socket.create_connection(srv.server_address, timeout=5) as s:
            s.sendall(f"POST /run/r1/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: access-key\r\n"
                      f"Content-Length: {len(body)}\r\n\r\n{body}".encode())
            try:
                s.recv(4096)
            except OSError:
                pass
    finally:
        srv.shutdown()
        srv.server_close()
    rows = meter.ledger.rows_since(0)
    assert drained, "upstream body abandoned when the fixer hung up during response headers"
    assert rows and rows[0][2] != "manual" and rows[0][4:6] == (3, 1), rows
