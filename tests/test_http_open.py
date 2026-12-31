"""auditor.http_open: urlopen for http(s) only, and the callers whose URL base comes from config use it."""

from __future__ import annotations

import urllib.request

import pytest

# auditor.http_open is imported inside each test, so this file still collects on a tree without it


class _Resp:
    def __init__(self, body: bytes = b"{}") -> None:
        self.body = body

    def read(self, n: int = -1) -> bytes:
        return self.body if n is None or n < 0 else self.body[:n]

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every URL that reached urllib's urlopen; nothing goes on the wire."""
    seen: list[str] = []

    def fake(req, timeout=None):  # urllib's signature
        seen.append(req.full_url if isinstance(req, urllib.request.Request) else req)
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return seen


@pytest.mark.parametrize("url", ["file:///etc/passwd", "FILE:///etc/passwd", "ftp://example.com/x",
                                 "data:text/plain,hi"])
def test_refuses_non_http_urls(url: str, opened: list[str]) -> None:
    from auditor import http_open

    with pytest.raises(ValueError, match="only http"):
        http_open.urlopen(url, timeout=1)
    with pytest.raises(ValueError, match="only http"):
        http_open.urlopen(urllib.request.Request(url), timeout=1)
    assert opened == []


@pytest.mark.parametrize("url", ["https://api.github.com/x", "http://127.0.0.1:8765/audit/x", "HTTPS://example.com"])
def test_opens_http_urls(url: str, opened: list[str]) -> None:
    from auditor import http_open

    with http_open.urlopen(urllib.request.Request(url), timeout=1) as resp:
        assert resp.read() == b"{}"
    assert opened == [url]


def test_pack_loop_api_refuses_a_file_base(opened: list[str]) -> None:
    from auditor.pack_loop import Api

    with pytest.raises(ValueError, match="only http"):
        Api("file:///home/someone/.ssh", "tok").handoff("repo", "pack-x")
    assert opened == []
    Api("https://audit.example", "tok").handoff("repo", "pack-x")
    assert opened and opened[0].startswith("https://audit.example/audit/work/handoff?")


def test_awaiting_evidence_hub_refuses_a_file_api_base(opened: list[str]) -> None:
    from auditor.awaiting_evidence import GitHubHub

    with pytest.raises(ValueError, match="only http"):
        GitHubHub(token="t", api="file:///etc")._call("GET", "/passwd")
    assert opened == []


def test_awaiting_evidence_hub_sends_no_token_over_plain_http_to_another_host(opened: list[str], monkeypatch) -> None:
    from auditor.awaiting_evidence import GitHubHub

    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)
    with pytest.raises(ValueError, match="ARGUS_PLAIN_HTTP_KEY_HOSTS"):
        GitHubHub(token="t", api="http://github.example").pr_head("o/r", 1)
    assert opened == []


def test_cli_merge_refresh_refuses_a_file_base(opened: list[str]) -> None:
    import cli

    with pytest.raises(ValueError, match="only http"):
        cli._post_merge_refresh("file:///etc", {"repo": "x"})
    assert opened == []
    assert cli._post_merge_refresh("http://127.0.0.1:8765", {"repo": "x"}) == {}
    assert opened == ["http://127.0.0.1:8765/audit/merge"]


def test_a_redirect_to_ftp_is_refused() -> None:
    """The way in is ``http_open.urlopen``: an http response whose Location is ``ftp:`` (what urllib's own
    redirect handler would fetch). The allowlist has to hold for that hop too, on a plain request and on one
    that carries ``same_origin_headers``."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from auditor import http_open

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.close_connection = True
            self.send_response(302)
            self.send_header("Location", "ftp://127.0.0.1:1/secret")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/start"
        with pytest.raises(ValueError, match="only http"):
            http_open.urlopen(url, timeout=2)
        req = urllib.request.Request(url)
        setattr(req, "same_origin_headers", {"Authorization": "Bearer t0ken"})
        with pytest.raises(ValueError, match="only http"):
            http_open.urlopen(req, timeout=2)
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(ValueError, match="only http"):
        http_open.SameOriginRedirect().redirect_request(
            urllib.request.Request("http://127.0.0.1/start"), None, 302, "Found", {},
            "ftp://127.0.0.1:1/secret")


def test_credentialed_urlopen_does_not_replace_the_process_opener() -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from auditor import http_credential, http_open

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    custom_seen: list[str] = []

    class CustomHandler(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request):
            import io
            import urllib.response

            custom_seen.append(req.full_url)
            r = urllib.response.addinfourl(io.BytesIO(b"custom"), {}, req.full_url, 200)
            r.msg = "OK"
            return r

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    custom = urllib.request.build_opener(CustomHandler)
    urllib.request.install_opener(custom)
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        req = http_credential.request(f"{base}/check", bearer="t0ken")
        with http_open.urlopen(req, timeout=5) as resp:
            assert resp.read() == b"ok"
        with urllib.request.urlopen(f"{base}/still-installed", timeout=5) as resp:
            assert resp.read() == b"custom"
        assert custom_seen == [f"{base}/still-installed"]
    finally:
        urllib.request.install_opener(None)
        server.shutdown()
        server.server_close()
