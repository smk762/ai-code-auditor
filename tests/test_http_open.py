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


def test_cli_merge_refresh_refuses_a_file_base(opened: list[str]) -> None:
    import cli

    with pytest.raises(ValueError, match="only http"):
        cli._post_merge_refresh("file:///etc", {"repo": "x"})
    assert opened == []
    assert cli._post_merge_refresh("http://127.0.0.1:8765", {"repo": "x"}) == {}
    assert opened == ["http://127.0.0.1:8765/audit/merge"]
