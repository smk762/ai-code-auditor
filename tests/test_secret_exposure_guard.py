"""Secret-exposure class guard (``pack-class-secret-exposure``, CWE-200, #1148).

The part of the class a check can hold: a request is given a credential only by :mod:`auditor.http_credential`,
which refuses a URL that is plain http to a host neither this machine nor listed in ``ARGUS_PLAIN_HTTP_KEY_HOSTS``
(the rule is ``argus_cortex.net.plaintext_credential_host``, the suite's one copy), and whose urllib requests carry
the credential on the first request and on a redirect to the same scheme, host and port, never to another.

:func:`findings` reports a credential header (:data:`auditor.http_credential.CREDENTIAL_HEADERS`) written anywhere
else: as a key of a dict, stored under its name, or passed to ``add_header``, ``add_unredirected_header`` or
``setdefault``. Reading one (``headers.get("Authorization")``) or naming one in text is not a hit.

A comment waives nothing here. The call sites not moved yet, and the few that write the header somewhere that is no
request, are listed in ``ALLOWED`` with their count and the reason; a stale entry fails, so the list only shrinks.

The suite rule recorded on the class pack is argus-ci's ``token-compare`` (a secret compared with ``==``), run over
this repo by the suite-rules workflow and never copied here; the baseline grandfathers none of its hits.

It fires on ``fixtures/secret_exposure_guard/unguarded.py`` and stays quiet on ``guarded.py``. Tests are out of
scope, as they are for the suite rules.
"""
from __future__ import annotations

import ast
import functools
import json
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from auditor import http_credential, http_open
from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "secret_exposure_guard"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures", "build", "dist",
             ".claude", "reports", "alembic", "tests"}
HELPER = "auditor/http_credential.py"
SUITE_RULE = "token-compare"
_SETTERS = {"add_header", "add_unredirected_header", "setdefault"}
_NOT_MOVED = "a call site not moved to auditor.http_credential yet (#1148)"
# path → (hits, why). A stale entry fails, so the list only shrinks.
ALLOWED: dict[str, tuple[int, str]] = {
    "auditor/agent_box.py": (1, "no request: the boxed session's MCP config file, which names the header its client "
                                "sends to the audit API"),
    "auditor/awaiting_evidence.py": (1, _NOT_MOVED),
    "auditor/bombadil.py": (2, _NOT_MOVED),
    "auditor/fix_loop.py": (1, _NOT_MOVED),
    "auditor/fixer_proxy.py": (1, _NOT_MOVED),
    "auditor/llm_client.py": (2, _NOT_MOVED),
    "auditor/merge_bot.py": (1, _NOT_MOVED),
    "auditor/outside_models.py": (3, _NOT_MOVED),
    "auditor/pack_loop.py": (1, _NOT_MOVED),
    "auditor/pr_intel.py": (1, _NOT_MOVED),
    "auditor/service_checks.py": (1, _NOT_MOVED),
    "auditor/topology_public.py": (1, _NOT_MOVED),
    "conductor/llm.py": (2, _NOT_MOVED),
    "scripts/check_pack_awareness.py": (1, _NOT_MOVED),
    "semantic/embedding_index.py": (1, _NOT_MOVED),
}


def _is_credential(node: ast.AST | None) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and node.value.lower() in http_credential.CREDENTIAL_HEADERS)


def findings(path: Path) -> list[int]:
    """The line of every credential header *path* writes by hand, one entry per header."""
    out: list[int] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Dict):
            out += [k.lineno for k in node.keys if _is_credential(k)]
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _is_credential(node.slice):
            out.append(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _SETTERS
              and node.args and _is_credential(node.args[0])):
            out.append(node.lineno)
    return sorted(out)


def repo_files() -> list[Path]:
    return sorted(p for p in tree.repo_files("*.py", root=REPO)
                  if not SKIP_DIRS.intersection(p.relative_to(REPO).parts[:-1])
                  and p.relative_to(REPO).as_posix() != HELPER)


def _expected(name: str) -> list[int]:
    """Lines of fixture *name*, once per ``header`` in their ``# expect:`` comment."""
    return [i for i, line in enumerate((FIXTURES / name).read_text(encoding="utf-8").splitlines(), 1)
            for word in line.partition("# expect:")[2].split() if word == "header"]


def test_fires_on_the_positive_fixture() -> None:
    got = findings(FIXTURES / "unguarded.py")
    assert got == _expected("unguarded.py") and len(got) == 9, got


def test_silent_on_the_negative_fixture() -> None:
    assert findings(FIXTURES / "guarded.py") == []


@functools.cache  # one scan for the tests that read it
def _repo_hits() -> dict[str, list[int]]:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    return {f.relative_to(REPO).as_posix(): got for f in files if (got := findings(f))}


def test_repo_gives_a_request_its_credential_only_through_the_helper() -> None:
    over = {path: hits for path, hits in _repo_hits().items() if len(hits) > ALLOWED.get(path, (0, ""))[0]}
    assert over == {}, ("build the header with auditor.http_credential (with_bearer, with_header, request): it "
                        "judges the URL first")


def test_every_allowed_header_is_still_there_and_says_why() -> None:
    hits = _repo_hits()
    for path, (count, why) in ALLOWED.items():
        assert len(hits.get(path, [])) == count, f"{path}: lower or drop its ALLOWED entry"
        assert len(why) >= 20, f"{path}: say why this header is written by hand"


def test_the_suite_rule_runs_in_ci_with_nothing_grandfathered() -> None:
    base = json.loads((REPO / ".suite-rules-baseline.json").read_text(encoding="utf-8"))
    assert SUITE_RULE in base["rules"], f"the suite-rules baseline doesn't record {SUITE_RULE}"
    kept = [f"{e['rule']} {e['path']}" for e in base["entries"] if e["rule"] == SUITE_RULE]
    assert kept == [], "compare the secret with hmac.compare_digest instead of baselining it"


# ── the helper ───────────────────────────────────────────────────────────────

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

