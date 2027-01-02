"""The call sites moved to ``auditor.http_credential`` (#1148): each keeps its token from a host it would reach over
plain http, and says so before anything is sent. ``CredentialRefused`` is a ``ValueError``; the guard that keeps other
call sites from writing the header by hand is ``test_secret_exposure_guard``."""
from __future__ import annotations

import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from auditor import http_open


@pytest.fixture(autouse=True)
def _no_listed_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)


LAN = "http://192.0.2.10:8765"


@pytest.fixture
def nothing_sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every way out of the process the moved call sites have, each recording that it was used."""
    import requests

    sent: list[str] = []

    def record(*args: object, **kwargs: object) -> None:
        sent.append(str(args[0] if args else kwargs.get("url")))
        raise AssertionError("a request was sent")

    monkeypatch.setattr(http_open, "urlopen", record)
    monkeypatch.setattr(urllib.request, "urlopen", record)
    monkeypatch.setattr(requests, "post", record)
    return sent


def test_the_github_clients_keep_their_token_from_a_plain_http_api_base(nothing_sent: list[str]) -> None:
    from auditor import merge_app, merge_enforcement, server_merge

    with pytest.raises(ValueError):
        merge_app.GitHubAppHub(api=LAN).request("GET", "/app", bearer="t0ken")
    with pytest.raises(ValueError):
        server_merge.GitHubRest(server_merge.StaticToken("t0ken"), api=LAN)._send("t0ken", "GET", "/x", None, "a/b")
    with pytest.raises(ValueError):
        merge_enforcement.GitHubReadHub(token="t0ken", api=LAN).get("/repos/o/r")
    assert nothing_sent == []


def test_the_audit_api_clients_keep_their_token_from_a_plain_http_base(nothing_sent: list[str],
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    import cli
    from auditor import fix_loop, merge_bot, pack_loop, validate_client

    monkeypatch.setattr("auditor.agent_tokens.session_token", lambda _agent: "t0ken")
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "t0ken")
    monkeypatch.setenv("AI_AUDIT_JOB_TOKEN", "t0ken")
    with pytest.raises(ValueError):
        fix_loop.AgentApi(LAN, "t0ken", "s1")._open("GET", "/audit/packs/p1", None)
    with pytest.raises(ValueError):
        cli._post_merge_refresh(LAN, {"repo": "r"})
    with pytest.raises(ValueError):
        pack_loop.Api(LAN, "t0ken").handoff("r", "p1")
    with pytest.raises(ValueError):
        merge_bot.api(LAN)("POST", "/audit/autonomy/merge", {}, "claude-code:claude-opus-5.6")
    with pytest.raises(ValueError):
        validate_client.api_poster(LAN, timeout_s=5, busy_wait_s=0)({"repo": "r", "patch": ""})
    assert nothing_sent == []


@pytest.mark.parametrize("base", [LAN, "192.0.2.10:8765"])  # no scheme: curl sends it as plain http
@pytest.mark.parametrize("argv", [["pack-loop", "--limit", "1", "--budget-usd", "1"], ["pr-scanner"], ["merge-bot"]])
def test_a_command_whose_agents_send_a_token_refuses_to_start_at_a_plain_http_base(
        argv: list[str], base: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import cli
    from auditor import merge_bot, pack_loop, pr_scanner

    def started(*_a: object, **_k: object) -> None:
        raise AssertionError("the command went on")

    for module, name in ((pack_loop, "run"), (pack_loop, "preflight"), (merge_bot, "run"), (pr_scanner, "scan")):
        monkeypatch.setattr(module, name, started)
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", base)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["ai-audit", *argv])
    # the merge bot's own client takes no base without a scheme, so that is what it says
    why = "must be http" if argv == ["merge-bot"] and base != LAN else "not sent over plain http to 192.0.2.10:8765"
    with pytest.raises(SystemExit, match=why):
        cli.main()


@pytest.mark.parametrize("base", [LAN, "192.0.2.10:8765"])
def test_a_comparison_run_refuses_to_start_at_a_plain_http_base_with_no_job_token(
        base: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """With no token of its own to keep back, the run still starts sessions that send theirs."""
    from types import SimpleNamespace

    import cli
    from auditor import comparison_sample, pack_loop

    def started(*_a: object, **_k: object) -> None:
        raise AssertionError("the command went on")

    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", base)
    monkeypatch.setattr("auditor.agent_tokens.job_token", lambda: "")
    monkeypatch.setattr("auditor.comparisons.by_name", lambda _name: SimpleNamespace(name="c"))
    monkeypatch.setattr(comparison_sample, "plan", lambda *_a, **_k: {"complete": False})
    for module, name in ((pack_loop, "preflight"), (comparison_sample, "run")):
        monkeypatch.setattr(module, name, started)
    args = cli._build_parser().parse_args(["compare", "run", "c", "--budget-usd", "1"])
    with pytest.raises(SystemExit, match="compare run: .*not sent over plain http to 192.0.2.10:8765"):
        cli._run_compare_sample(args, str(tmp_path))


def test_rag_chat_and_the_webhooks_keep_their_token_from_a_plain_http_host(nothing_sent: list[str],
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import rag_client
    from conductor import webhook

    monkeypatch.setenv("RAG_CHAT_API_KEY", "t0ken")
    with pytest.raises(RuntimeError, match="not sent over plain http to 192.0.2.10:9150"):
        rag_client.search("anything", url="http://192.0.2.10:9150/search")
    monkeypatch.setenv(webhook.MITHRANDIR_TOKEN_ENV, "t0ken")
    out = webhook.notify_mithrandir(webhook_url=f"{LAN}/events", status={})
    assert (out["sent"], out["skipped"], out["reason"]) == (False, True, "plain_http_token") and "t0ken" not in str(out)
    monkeypatch.setenv("SCOUT_TOKEN", "t0ken")
    (out,) = webhook.notify_extra_targets(status={}, targets=[
        webhook.WebhookTarget(name="scout", url=f"{LAN}/api/events", token_env="SCOUT_TOKEN")])
    assert (out["name"], out["sent"], out["reason"]) == ("scout", False, "plain_http_token")
    assert nothing_sent == []


def test_a_url_that_cant_be_read_is_a_refusal_where_the_call_site_never_raises(nothing_sent: list[str],
                                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """``notify_extra_targets`` never raises and ``notify_mithrandir`` is non-fatal; ``search`` raises RuntimeError
    for anything but an empty query. An unclosed ``[`` in the URL is still one target's result, its token kept back."""
    from auditor import rag_client
    from conductor import webhook

    bad = "http://[::1/hook"
    monkeypatch.setenv(webhook.MITHRANDIR_TOKEN_ENV, "t0ken")
    out = webhook.notify_mithrandir(webhook_url=bad, status={})
    assert (out["sent"], out["skipped"], out["reason"]) == (False, True, "unreadable_url") and "t0ken" not in str(out)
    monkeypatch.setenv("SCOUT_TOKEN", "t0ken")
    (out,) = webhook.notify_extra_targets(status={}, targets=[
        webhook.WebhookTarget(name="scout", url=bad, token_env="SCOUT_TOKEN")])
    assert (out["name"], out["sent"]) == ("scout", False) and "t0ken" not in str(out)
    monkeypatch.setenv("RAG_CHAT_API_KEY", "t0ken")
    with pytest.raises(RuntimeError, match="rag-chat not asked"):
        rag_client.search("anything", url=bad)
    assert nothing_sent == []


def test_the_scan_learns_at_its_health_check_that_its_key_is_not_sent(nothing_sent: list[str],
                                                                     monkeypatch: pytest.MonkeyPatch,
                                                                     outside_models_allowed: None) -> None:
    """``generate`` never raises, so a refused key would be one swallowed error per unit under a health check that
    passed ("key present"); and a key that isn't sent says nothing about the backend, so the breaker stays shut."""
    from auditor import llm_client
    from auditor.config import ModelProviderConfig

    monkeypatch.setenv("LAN_LLM_KEY", "t0ken")
    monkeypatch.setenv("AI_AUDIT_LLM_BREAKER_FAILURES", "1")
    client = llm_client.LLMClient(provider_config=ModelProviderConfig(
        provider="openai-compatible", model="m", endpoint="http://192.0.2.10:8000/v1/chat/completions",
        api_key_env="LAN_LLM_KEY"))
    ok, why = client.health_check()
    assert not ok and "192.0.2.10:8000" in why and "t0ken" not in why
    assert client.generate("hi") == "" and client._failures == 1
    assert not client.breaker.is_open
    assert nothing_sent == []


def test_the_anthropic_sdk_is_not_given_the_key_for_a_plain_http_host(monkeypatch: pytest.MonkeyPatch,
                                                                      tmp_path: Path) -> None:
    """The SDK writes the key's header itself, so the header guard never sees it: the client isn't built for a
    configured endpoint, or an ``ANTHROPIC_BASE_URL``, that is plain http to another host."""
    from auditor import http_credential, llm_client
    from auditor.config import ModelProviderConfig
    from conductor import llm as conductor_llm
    from wiki.batch import Runner

    sent: list[str] = []

    def post(self: Any, *_args: object, **_kw: object) -> None:
        sent.append(self.base_url.host)
        raise RuntimeError("no network here")

    monkeypatch.setattr("anthropic.Anthropic.post", post)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "t0ken")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    def scan(endpoint: str) -> llm_client.LLMClient:
        return llm_client.LLMClient(provider_config=ModelProviderConfig(
            provider="anthropic", model="claude-haiku-5-5", endpoint=endpoint, api_key_env="ANTHROPIC_API_KEY"))

    ok, why = scan(f"{LAN}/v1/messages").health_check()
    assert sent == [], "the key went out in the clear"
    assert not ok and "not sent over plain http to 192.0.2.10:8765" in why and "t0ken" not in why
    with pytest.raises(http_credential.CredentialRefused):
        scan(f"{LAN}/v1/messages").anthropic_client()

    monkeypatch.setenv("ANTHROPIC_BASE_URL", LAN)  # what the SDK reads when it is given no base URL
    with pytest.raises(http_credential.CredentialRefused):
        conductor_llm.anthropic_client()
    with pytest.raises(http_credential.CredentialRefused):
        _ = Runner(tmp_path).client
    assert sent == []

    # a listed host, this machine and an https endpoint (which wins over the variable) are still asked
    assert not scan("https://llm.example/v1/messages").health_check()[0]
    assert not scan("http://127.0.0.1:9/v1/messages").health_check()[0]
    monkeypatch.setenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", "192.0.2.10:8765")
    assert not scan(f"{LAN}/v1/messages").health_check()[0]
    assert sent == ["llm.example", "127.0.0.1", "192.0.2.10"]


def test_the_jobs_that_ask_the_audit_api_and_github_keep_their_token_from_a_plain_http_base(
        nothing_sent: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import awaiting_evidence, merge_bot, pack_loop

    refused = "not sent over plain http to 192.0.2.10:8765"
    monkeypatch.setattr("auditor.agent_tokens.session_token", lambda agent: "t0ken")
    with pytest.raises(ValueError, match=refused):
        pack_loop.Api(LAN, "t0ken").handoff("r", "p1")
    with pytest.raises(ValueError, match=refused):
        merge_bot.api(LAN)("POST", "/audit/autonomy/merge", {"pr": 1}, "claude-code:m")
    with pytest.raises(ValueError, match=refused):
        awaiting_evidence.GitHubHub(token="t0ken", api=LAN).comment("o/r", 3, "hi")
    assert nothing_sent == []


def test_the_merge_bot_stops_before_its_pass_at_a_plain_http_base(
        nothing_sent: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import cli
    from auditor import merge_bot

    passes: list[object] = []
    monkeypatch.setattr("conductor.publish.public_base_url", lambda: LAN)
    monkeypatch.setattr(merge_bot, "run", lambda *args, **kwargs: passes.append(args))
    with pytest.raises(SystemExit, match="merge-bot: .*the agent's audit API token is not sent over plain http to 192.0.2.10:8765"):
        cli._run_merge_bot(cli._build_parser().parse_args(["merge-bot"]), str(tmp_path))
    assert passes == [] and nothing_sent == []


def test_the_embedder_keeps_its_key_from_a_plain_http_endpoint_and_its_health_check_says_so(
        nothing_sent: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outside_models_allowed: None) -> None:
    from auditor.config import EmbedderProviderConfig
    from auditor.contracts import CodeUnit
    from semantic.embedding_index import EmbeddingIndex

    monkeypatch.setenv("LAN_EMBED_KEY", "t0ken")
    index = EmbeddingIndex(path=str(tmp_path / "idx.faiss"), provider_config=EmbedderProviderConfig(
        provider="openai-compatible", model="m", dim=4, endpoint="http://192.0.2.10:8000/v1/embeddings",
        api_key_env="LAN_EMBED_KEY"))
    ok, why = index.health_check()
    assert not ok and "192.0.2.10:8000" in why and "t0ken" not in why
    with pytest.raises(ValueError, match="not sent over plain http to 192.0.2.10:8000"):
        index.rebuild([CodeUnit("u1", "svc", "svc/m.py", "f", "function", "python", 1, 3,
                                raw_text="body", raw_text_hash="h")])
    assert nothing_sent == []


def test_a_box_session_gets_no_config_that_sends_its_token_over_plain_http(tmp_path: Path) -> None:
    from auditor import agent_box, http_credential

    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    box.cfg.mkdir()
    with pytest.raises(http_credential.CredentialRefused, match="not sent over plain http to 192.0.2.10:8765"):
        agent_box.write_session_files(box, agent_token="t0ken", base_url=LAN, blank=())
    assert list(box.cfg.iterdir()) == []


@pytest.fixture
def redirecting() -> Iterator[tuple[str, list[tuple[str, bool]]]]:
    """Two servers on this machine, so two origins. The first sends a path under ``/same`` to its own ``/second``
    and every other path to the second server's ``/second``. Its base URL, and for each request either got, the
    path and whether a credential header came with it."""
    seen: list[tuple[str, bool]] = []
    servers: list[HTTPServer] = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, any(self.headers.get(h) for h in ("Authorization", "X-API-Token"))))
            if self.path != "/second":
                other = "" if self.path.startswith("/same") else f"http://127.0.0.1:{servers[1].server_port}"
                self.send_response(302)
                self.send_header("Location", f"{other}/second")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST = _answer

        def log_message(self, *args: object) -> None:
            pass

    for _ in range(2):
        servers.append(HTTPServer(("127.0.0.1", 0), Handler))
        Thread(target=servers[-1].serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{servers[0].server_port}", seen
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def test_a_redirect_gets_no_token_from_the_clients(redirecting: tuple[str, list[tuple[str, bool]]],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    import cli
    from auditor import awaiting_evidence, fix_loop, merge_app, merge_bot, merge_enforcement, pack_loop

    base, seen = redirecting
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "t0ken")
    monkeypatch.setattr("auditor.agent_tokens.session_token", lambda agent: "t0ken")
    merge_app.GitHubAppHub(api=base).request("GET", "/app", bearer="t0ken")
    merge_enforcement.GitHubReadHub(token="t0ken", api=base).get("/repos/o/r")
    fix_loop.AgentApi(base, "t0ken", "s1")._open("GET", "/audit/packs/p1", None)
    cli._post_merge_refresh(base, {"repo": "r"})
    pack_loop.Api(base, "t0ken").release("p1", "claimed", "n")
    merge_bot.api(base)("GET", "/decide", None, "claude-code:m")
    awaiting_evidence.GitHubHub(token="t0ken", api=base).comment("o/r", 3, "hi")
    assert seen == [("/app", True), ("/second", False), ("/repos/o/r", True), ("/second", False),
                    ("/audit/packs/p1", True), ("/second", False), ("/audit/merge", True), ("/second", False),
                    ("/audit/packs/p1/status", True), ("/second", False), ("/decide", True), ("/second", False),
                    ("/repos/o/r/issues/3/comments", True), ("/second", False)]


def test_a_redirect_on_the_same_origin_keeps_the_token(redirecting: tuple[str, list[tuple[str, bool]]]) -> None:
    """GitHub answers a renamed or transferred repo's old path with a redirect on its own host: followed without
    the token, a private repo would read as missing."""
    from auditor import merge_app, merge_enforcement

    base, seen = redirecting
    merge_app.GitHubAppHub(api=base).request("GET", "/same/app", bearer="t0ken")
    assert merge_enforcement.GitHubReadHub(token="t0ken", api=base).get("/same/repos/old/name")[0] == 200
    assert seen == [("/same/app", True), ("/second", True), ("/same/repos/old/name", True), ("/second", True)]


def test_linchpin_sends_its_token_where_a_redirect_does_not_copy_it(monkeypatch: pytest.MonkeyPatch,
                                                                    tmp_path: Path) -> None:
    from auditor import http_open, linchpin

    sent: list[urllib.request.Request] = []

    class Answer:
        def __enter__(self) -> "Answer":
            return self

        def __exit__(self, *exc: object) -> None:
            pass

    monkeypatch.setattr(http_open, "urlopen", lambda req, **kw: sent.append(req) or Answer())
    report = {"linchpins": [{"ref": "argus-a#1", "slug": "o/argus-a", "number": 1, "labels": [], "external": False}]}
    linchpin.apply_labels(report, token="t0ken", output_dir=tmp_path)
    assert sent
    req = sent[0]
    # urllib copies `headers` onto the request it makes for a redirect, and leaves `unredirected_hdrs` behind
    assert "Authorization" not in req.headers
    assert req.unredirected_hdrs["Authorization"] == "Bearer t0ken"
