"""conductor.webhook: a webhook URL can carry its credential, so it never reaches a log or a result."""

from __future__ import annotations

import json
import socket

import pytest
import requests

SECRET_URL = "https://hooks.example.com/services/T000/B000/s3cretTok?token=q5ecret"


def test_a_failing_webhook_never_logs_or_returns_its_credential(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from conductor import webhook

    def boom(url, **kw):
        raise requests.ConnectionError(
            "HTTPSConnectionPool(host='hooks.example.com', port=443): Max retries exceeded with url: "
            f"/services/T000/B000/s3cretTok?token=q5ecret ({url})"
        )

    monkeypatch.setattr(webhook.requests, "post", boom)
    with caplog.at_level("WARNING"):
        out = webhook.notify_mithrandir(webhook_url=SECRET_URL, status={"type": "x"})
    assert out["sent"] is False and out["url"] == "https://hooks.example.com/…"
    leaked = json.dumps(out) + caplog.text
    assert "s3cretTok" not in leaked and "q5ecret" not in leaked and "hooks.example.com" in leaked


@pytest.mark.parametrize("path", [
    "/hook/s3cret Tok%2fend", "/hook/s3cr\u00e9t", "/hook/a%7es3cret", "/hook/../s3cret/x", "/hook/x?token=s3cret Tok",
    "/hook/x?token=a%2fs3cret", "/hook/s3cret|x?k=\u00fc"])
def test_a_url_the_http_library_respells_is_masked_too(caplog: pytest.LogCaptureFixture, path: str) -> None:
    """requests and urllib3 percent-encode a URL and resolve its dots before they quote it in the error."""
    from conductor import webhook

    with socket.socket() as sock:  # bound and never listening: the connection is refused by the real library
        sock.bind(("127.0.0.1", 0))
        target = webhook.WebhookTarget(name="t", url=f"http://127.0.0.1:{sock.getsockname()[1]}{path}", token_env="")
        with caplog.at_level("WARNING"):
            out = webhook.notify_extra_targets(status={"type": "x"}, targets=[target])
    said = json.dumps(out, ensure_ascii=False) + caplog.text
    assert out[0]["sent"] is False and "with url: /\u2026 (" in said
    assert "s3cr" not in said and "hook" not in said.replace("webhook", "")


def test_an_http_error_logs_only_the_host(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from conductor import webhook

    class Resp:
        status_code = 403
        text = "forbidden"

    monkeypatch.setattr(webhook.requests, "post", lambda url, **kw: Resp())
    with caplog.at_level("WARNING"):
        out = webhook.notify_mithrandir(webhook_url=SECRET_URL, status={"type": "x"})
    assert out["status_code"] == 403 and "s3cretTok" not in json.dumps(out) + caplog.text


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("http://m:8400/api/companion/events", "http://m:8400/…"),
        ("https://u:pw@h.example/x?k=v", "https://h.example/…"),
        ("http://h", "http://h"),
        ("nope", "<webhook url>"),
        # pack-ai-code-auditor-e0041cd71f: a bad port raised ValueError out of the function meant to make
        # any URL safe to log, so the delivery it guards crashed instead of reporting
        ("https://hooks.example.com:${PORT}/services/T0/B0/s3cret", "<webhook url>"),
        ("https://h.example:99999/x", "<webhook url>"),
        ("https://[::1/x", "<webhook url>"),
    ],
    ids=["path", "userinfo", "bare", "garbage", "template-port", "port-out-of-range", "bad-ipv6"],
)
def test_redact_url(url: str, shown: str) -> None:
    from conductor.webhook import redact_url

    assert redact_url(url) == shown
