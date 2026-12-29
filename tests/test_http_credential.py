"""``auditor.http_credential``: a credential goes only to https, this machine or a listed host, and never on a redirect
to another origin. What keeps call sites from writing the header by hand is ``test_secret_exposure_guard``."""
from __future__ import annotations

import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from auditor import http_credential, http_open
from tests import test_secret_exposure_guard as guard


def test_the_guard_looks_for_every_header_the_helper_writes() -> None:
    assert guard.CREDENTIAL_HEADERS == http_credential.CREDENTIAL_HEADERS


PLAIN = ("http://10.0.0.5:9150/search", "http://rag.internal/x", "http://audit-api:8765/audit/merge",
         "http://[2001:db8::1]/x", "HTTP://Example.test/x")
SAFE = ("https://api.github.com/x", "https://10.0.0.5/x", "http://127.0.0.1:8765/audit/merge", "http://localhost/x",
        "http://[::1]:8765/x")


@pytest.fixture(autouse=True)
def _no_listed_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)


@pytest.mark.parametrize("url", PLAIN)
def test_no_credential_is_built_for_plain_http_to_another_host(url: str) -> None:
    for build in (lambda: http_credential.with_bearer(url, "t0ken"),
                  lambda: http_credential.with_header(url, "X-API-Token", "t0ken"),
                  lambda: http_credential.request(url, bearer="t0ken"),
                  lambda: http_credential.request(url, credential=("X-API-Token", "t0ken"))):
        with pytest.raises(http_credential.CredentialRefused) as refused:
            build()
        assert "t0ken" not in str(refused.value) and "ARGUS_PLAIN_HTTP_KEY_HOSTS" in str(refused.value)


@pytest.mark.parametrize("url", SAFE)
def test_https_and_this_machine_get_the_credential(url: str) -> None:
    assert http_credential.with_bearer(url, "t0ken", {"Accept": "j"}) == {"Accept": "j", "Authorization": "Bearer t0ken"}
    assert http_credential.with_header(url, "X-API-Token", "t0ken") == {"X-API-Token": "t0ken"}
    assert http_credential.request(url, bearer="t0ken").get_header("Authorization") == "Bearer t0ken"


def test_a_listed_host_gets_it_and_no_credential_means_no_judgement(monkeypatch: pytest.MonkeyPatch) -> None:
    assert http_credential.with_bearer(PLAIN[0], "", {"Accept": "j"}) == {"Accept": "j"}
    assert http_credential.request(PLAIN[0], headers={"Accept": "j"}).header_items() == [("Accept", "j")]
    monkeypatch.setenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", "10.0.0.5:9150")
    assert http_credential.with_bearer(PLAIN[0], "t0ken") == {"Authorization": "Bearer t0ken"}
    with pytest.raises(http_credential.CredentialRefused):
        http_credential.with_bearer(PLAIN[1], "t0ken")


@pytest.mark.parametrize("url", ("http://[::1/x", "https://[::1/x", "http://[not-an-address]/x",
                                 "http://user:s3cret@[::1/x", "http://scout:${PORT}/hook",
                                 "http://user:s3cret@scout:99999/hook"))
def test_a_url_whose_host_cant_be_read_gets_no_credential_and_the_same_refusal(url: str) -> None:
    """``urlsplit`` raises a bare ValueError on these, and its message can quote the netloc: a caller that turns a
    refusal into a result (the webhooks never raise) must get the refusal, without the URL's own secret in it."""
    for build in (lambda: http_credential.with_bearer(url, "t0ken"),
                  lambda: http_credential.with_header(url, "X-API-Token", "t0ken"),
                  lambda: http_credential.check(url)):
        with pytest.raises(http_credential.CredentialRefused) as refused:
            build()
        assert "t0ken" not in str(refused.value) and "s3cret" not in str(refused.value)
    assert http_credential.with_bearer(url, "", {"Accept": "j"}) == {"Accept": "j"}  # no credential, nothing to judge


@pytest.mark.parametrize("url", ("file:///etc/passwd", "ftp://example.test/x", "example.test/x", ""))
def test_a_request_is_built_for_http_and_https_only(url: str) -> None:
    """urllib's opener also opens ``file:`` and ``ftp:``, and the plain-http rule passes both. argus-ci's
    ``urllib-scheme-allowlist`` wants the check in the function that builds the Request, so it is here."""
    for build in (lambda: http_credential.request(url), lambda: http_credential.request(url, bearer="t0ken")):
        with pytest.raises(ValueError, match="only http"):
            build()


def test_every_credential_given_is_sent_and_an_empty_one_is_none() -> None:
    req = http_credential.request(SAFE[0], bearer="jwt", credential=("X-API-Token", ""),
                                  credentials=(("X-Auth-Code", "c0de"), ("X-Api-Key", "")), headers={"Accept": "j"})
    assert dict(req.unredirected_hdrs) == {"Authorization": "Bearer jwt", "X-auth-code": "c0de"}
    assert req.headers == {"Accept": "j"}
    assert http_credential.request(PLAIN[0], credentials=[("X-API-Token", "")]).unredirected_hdrs == {}
    with pytest.raises(http_credential.CredentialRefused):
        http_credential.request(PLAIN[0], credentials=[("X-Auth-Code", "c0de")])


def test_a_request_to_a_url_that_cant_be_read_is_the_same_refusal() -> None:
    for build in (lambda: http_credential.request("http://[::1/x"),
                  lambda: http_credential.request("http://user:s3cret@[::1/x", bearer="t0ken")):
        with pytest.raises(http_credential.CredentialRefused) as refused:
            build()
        assert "t0ken" not in str(refused.value) and "s3cret" not in str(refused.value)


def test_a_redirect_carries_the_credential_to_the_same_origin_only() -> None:
    seen: list[tuple[str, str | None, str | None]] = []
    servers: list[HTTPServer] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("Authorization"), self.headers.get("Accept")))
            if self.path != "/second":
                other = "" if self.path == "/same" else f"http://127.0.0.1:{servers[1].server_port}"
                self.send_response(302)
                self.send_header("Location", f"{other}/second")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    for _ in range(2):  # two ports on this machine: two origins
        servers.append(HTTPServer(("127.0.0.1", 0), Handler))
        Thread(target=servers[-1].serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{servers[0].server_port}"

    def fetch(req: urllib.request.Request) -> None:
        with http_open.urlopen(req, timeout=10) as r:
            assert r.read() == b"ok"

    try:
        fetch(http_credential.request(f"{base}/away", bearer="t0ken", headers={"Accept": "j"}))
        fetch(http_credential.request(f"{base}/same", bearer="t0ken", headers={"Accept": "j"}))
        hand_made = urllib.request.Request(f"{base}/away", headers={"Accept": "j"})
        hand_made.add_header("Authorization", "Bearer t0ken")
        fetch(hand_made)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    assert seen[:2] == [("/away", "Bearer t0ken", "j"), ("/second", None, "j")]
    assert seen[2:4] == [("/same", "Bearer t0ken", "j"), ("/second", "Bearer t0ken", "j")]
    assert seen[4:] == [("/away", "Bearer t0ken", "j"), ("/second", "Bearer t0ken", "j")], "what the helper is for"


@pytest.mark.parametrize(("first", "then", "same"), (
    ("https://api.github.com/repos/o/old", "https://api.github.com/repositories/1", True),
    ("https://api.github.com/a", "https://API.github.com:443/b", True),
    ("https://api.github.com/a", "http://api.github.com/b", False),
    ("https://api.github.com/a", "https://api.github.com:8443/b", False),
    ("https://api.github.com/a", "https://api.github.com.evil.test/b", False),
    ("https://api.github.com/a", "https://api.github.com:0/b", False),
    ("https://api.github.com/a", "https://api.github.com:port/b", False),
    ("https://api.github.com/a", "https://api.github.com:99999/b", False),
    ("https://api.github.com/a", "https://user@evil.test/b", False),
))
def test_the_same_origin_is_the_same_scheme_host_and_port(first: str, then: str, same: bool) -> None:
    req = http_credential.request(first, bearer="t0ken")
    new = http_open.SameOriginRedirect().redirect_request(req, None, 302, "Found", {}, then)
    assert new is not None and (new.get_header("Authorization") == "Bearer t0ken") is same


@pytest.mark.parametrize("then", ("http:///second", "http://:80/second", "http:///elsewhere", "https://api.github.com/second",
                                 "https:///second"))
def test_a_host_less_redirect_gets_no_credential(then: str) -> None:
    """The way in urllib takes: a request carries ``same_origin_headers`` (what ``http_credential.request`` sets) and
    a 302 comes back. A URL whose host can't be read is no origin's, so it is never the same origin as anything —
    not as another host-less URL of the same scheme and port, and not as a named host either."""
    for first in ("http:///first", "http://:80/first"):
        req = urllib.request.Request(first)
        req.add_unredirected_header("Authorization", "Bearer t0ken")
        setattr(req, "same_origin_headers", {"Authorization": "Bearer t0ken"})
        new = http_open.SameOriginRedirect().redirect_request(req, None, 302, "Found", {}, then)
        assert new is not None and new.get_header("Authorization") is None

    same = urllib.request.Request("http://named.test/first")
    same.add_unredirected_header("Authorization", "Bearer t0ken")
    setattr(same, "same_origin_headers", {"Authorization": "Bearer t0ken"})
    kept = http_open.SameOriginRedirect().redirect_request(same, None, 302, "Found", {}, "http://named.test/second")
    assert kept is not None and kept.get_header("Authorization") == "Bearer t0ken", "a readable origin still is one"



def test_a_header_given_twice_is_refused_not_one_of_its_values_dropped() -> None:
    """Every credential given is sent: a name given twice (a bearer and an Authorization pair, or the same header
    twice in ``credentials``, in any case) would overwrite one silently, so it is refused."""
    url = "https://api.github.com/x"
    with pytest.raises(ValueError, match="given twice"):
        http_credential.request(url, bearer="t", credential=("Authorization", "Basic abc"))
    with pytest.raises(ValueError, match="given twice"):
        http_credential.request(url, credentials=(("X-API-Token", "a"), ("x-api-token", "b")))
    assert http_credential.request(url, credentials=(("X-API-Token", "a"), ("X-Auth-Code", "b"))).get_header("X-api-token") == "a"
