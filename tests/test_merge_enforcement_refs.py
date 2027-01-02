"""Ruleset ``ref_name`` patterns: GitHub's ``**`` crosses ``/``; a single ``*`` does not.

A protection ruleset written ``refs/heads/**`` (or ``refs/tags/**``) must apply to nested refs. Treating each
``*`` as ``[^/]*`` skips those rulesets, and the tag gate then treats the ref as unprotected.
"""
from __future__ import annotations

import json
import socketserver
from threading import Thread

import pytest

from auditor import merge_enforcement


def _hub(include: tuple[str, ...]):
    ruleset = {"id": 1, "name": "tags", "target": "tag", "enforcement": "active",
               "conditions": {"ref_name": {"include": list(include), "exclude": []}},
               "rules": [{"type": t} for t in ("creation", "update", "deletion")],
               "bypass_actors": [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}]}

    class Hub:
        def get(self, path: str):
            if path.startswith("/repos/owner/demo/rulesets?"):
                return 200, [{k: ruleset[k] for k in ("id", "name", "target", "enforcement")}]
            if path.startswith("/repos/owner/demo/rulesets/1"):
                return 200, ruleset
            return 404, {}

    return Hub()


def test_double_star_ruleset_covers_nested_refs(monkeypatch) -> None:
    """``refs/heads/**`` matches a nested branch; a tag ruleset ``refs/tags/**`` covers a nested tag. ``*`` does not."""
    monkeypatch.setattr(merge_enforcement, "TAG_SAMPLES", {
        "nightly-*": ("nightly-2026-01-01",),
        "v*": ("v1.2.3", "v1.2.3/nested"),
    })
    # the gate: ** must cross / or the nested tag is skipped and the ruleset does not restrict
    covered = merge_enforcement.check_tags("demo", "owner/demo", _hub(("refs/tags/**",)))
    assert covered["status"] == "restricted", covered
    # a lone * still stops at /: the same nested tag is not covered
    skipped = merge_enforcement.check_tags("demo", "owner/demo", _hub(("refs/tags/*",)))
    assert skipped["status"] == "open" and any(m["pattern"] == "v*" for m in skipped["missing"]), skipped
    # GitHub's ruleset contract for branches, the pattern the finding names
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/feature/x")
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/feature/login/extra")
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/main")
    assert merge_enforcement.ref_matches("refs/heads/**", "refs/heads/")
    assert not merge_enforcement.ref_matches("refs/heads/**", "refs/heads")
    assert not merge_enforcement.ref_matches("refs/heads/**", "refs/tags/feature/x")
    assert merge_enforcement.ref_matches("refs/heads/*", "refs/heads/main")
    assert not merge_enforcement.ref_matches("refs/heads/*", "refs/heads/feature/x")
    assert merge_enforcement.ref_matches("refs/heads/feature/*", "refs/heads/feature/x")
    assert not merge_enforcement.ref_matches("refs/heads/feature/*", "refs/heads/feature/x/y")
    # ** is consumed before a following single *, which still stops at /
    assert merge_enforcement.ref_matches("refs/heads/**/release-*", "refs/heads/team/foo/release-1")
    assert not merge_enforcement.ref_matches("refs/heads/**/release-*", "refs/heads/team/foo/release-1/extra")
    # **/ matches zero directories too, so an exclude written that way still excludes a top-level tag
    assert merge_enforcement.ref_matches("refs/heads/**/release-*", "refs/heads/release-1")
    assert merge_enforcement.ref_matches("refs/tags/**/v*", "refs/tags/v1.2.3")
    # **/ only means zero or more directories at a segment boundary (start or after /); in the middle of a segment
    # the / stays required
    assert not merge_enforcement.ref_matches("refs/heads/qa**/**/*", "refs/heads/qa-foo")
    assert not merge_enforcement.ref_matches("refs/heads/qa**/**/*", "refs/heads/qafoo")
    assert merge_enforcement.ref_matches("refs/heads/qa**/**/*", "refs/heads/qa-foo/bar")
    assert merge_enforcement.ref_matches("refs/heads/qa**/**/*", "refs/heads/qa/bar")
    assert not merge_enforcement.ref_matches("refs/heads/release**/x", "refs/heads/releasex")
    assert merge_enforcement.ref_matches("refs/heads/release**/x", "refs/heads/release-1/x")
    # [...] is a character class, never crossing /
    assert merge_enforcement.ref_matches("refs/tags/v[0-9]*", "refs/tags/v1.2.3")
    assert not merge_enforcement.ref_matches("refs/tags/v[0-9]*", "refs/tags/vx")
    assert merge_enforcement.ref_matches("refs/tags/v[!0-9]*", "refs/tags/vx")
    assert not merge_enforcement.ref_matches("refs/tags/v[!0-9]", "refs/tags/v/")
    assert merge_enforcement.ref_matches("refs/tags/v?", "refs/tags/v1")
    assert not merge_enforcement.ref_matches("refs/tags/v?", "refs/tags/v1/2")
    assert merge_enforcement.ref_matches("~ALL", "refs/heads/feature/x")


def test_negated_class_starting_with_dash_is_not_a_range() -> None:
    """``[!-x]`` excludes only ``-`` and ``x``. The ``/`` no class matches must not join the body's leading ``-`` into
    the range ``/`` to ``x``: the class then matched almost no letter or digit, a ruleset whose include uses it
    was read as not covering the tags, and the tag gate called them unprotected."""
    covered = merge_enforcement.check_tags("demo", "owner/demo", _hub(("refs/tags/[!-x]*",)))
    assert covered["status"] == "restricted", covered
    assert merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/a")
    assert merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/0")
    assert not merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/z")
    assert not merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags/-")
    assert not merge_enforcement.ref_matches("refs/tags/[!-z]", "refs/tags//")
    # a trailing ``-`` is literal as well, and a range inside a negated class is still a range
    assert merge_enforcement.ref_matches("refs/tags/[!z-]", "refs/tags/a")
    assert not merge_enforcement.ref_matches("refs/tags/[!z-]", "refs/tags/-")
    assert not merge_enforcement.ref_matches("refs/tags/v[!0-9]", "refs/tags/v5")
    assert not merge_enforcement.ref_matches("refs/tags/v[!0-9]", "refs/tags/v/")


def test_negated_class_may_start_with_a_closing_bracket() -> None:
    """``[!]a]`` excludes ``]`` and ``a``: a class's first member may be ``]``, negated or not. Closed at that ``]``,
    the negated class had an empty body, which re doesn't compile: the tag check raised on the ruleset."""
    assert merge_enforcement.ref_matches("refs/tags/[!]a]", "refs/tags/b")
    assert not merge_enforcement.ref_matches("refs/tags/[!]a]", "refs/tags/a")
    assert not merge_enforcement.ref_matches("refs/tags/[!]a]", "refs/tags/]")
    assert not merge_enforcement.ref_matches("refs/tags/[!]a]", "refs/tags//")
    assert merge_enforcement.ref_matches("refs/tags/[^]a]*", "refs/tags/v1.2.3")
    assert merge_enforcement.ref_matches("refs/tags/[]a]", "refs/tags/]")
    # with no later ``]`` it is no class: its characters are literal, and nothing raises
    assert not merge_enforcement.ref_matches("refs/tags/[!]", "refs/tags/a")
    assert merge_enforcement.ref_matches("refs/tags/[!]", "refs/tags/[!]")
    assert not merge_enforcement.ref_matches("refs/tags/[^]**", "refs/tags/v1.2.3")
    covered = merge_enforcement.check_tags("demo", "owner/demo", _hub(("refs/tags/[!]a]*",)))
    assert covered["status"] == "restricted", covered


def test_github_read_hub_refuses_oversized_response(monkeypatch) -> None:
    import io

    from auditor import http_open

    class _OversizedResp(io.BytesIO):
        status = 200
        headers = {"content-length": str(10 * 1024 * 1024)}

    monkeypatch.setattr(
        http_open,
        "urlopen",
        lambda *a, **k: _OversizedResp(b"[]"),
    )
    hub = merge_enforcement.GitHubReadHub(token="t")
    assert hub.get("/repos/o/d/rulesets") == (0, {})


@pytest.mark.parametrize("answer", [
    b"not http\r\n\r\n",  # no status line
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n{",  # cut off in the body
    b"HTTP/1.1 502 Bad Gateway\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n{",  # cut off in an error's body
])
def test_a_broken_answer_for_one_repo_leaves_the_others_checked(tmp_path, answer: bytes) -> None:
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            path = self.rfile.readline().split()[1].decode()
            while self.rfile.readline().strip():
                pass
            if path.startswith("/repos/o/bad/"):
                self.wfile.write(answer)
                return
            body = b"[]" if "/rules/" in path else b'{"protected": false}'
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            hub = merge_enforcement.GitHubReadHub(token="t", api=f"http://127.0.0.1:{server.server_address[1]}")
            merge_enforcement.check(hub=hub, output_dir=tmp_path, targets=[("bad", "o/bad"), ("good", "o/good")])
        finally:
            server.shutdown()
    rows = json.loads((tmp_path / merge_enforcement.CHECK_NAME).read_text(encoding="utf-8"))["repos"]
    assert {r["repo"]: r["status"] for r in rows} == {"bad": "unknown", "good": "open"}


@pytest.mark.parametrize(("rules", "expected"), [((500, {}), None), ((200, []), True)])
def test_an_app_classic_protection_lists_is_unknown_while_the_rules_are_unread(rules, expected) -> None:
    answers = {"/repos/o/r/branches/dev": (200, {"protected": True}),
               "/repos/o/r/rules/branches/dev": rules,
               "/repos/o/r/branches/dev/protection": (200, {"restrictions": {"apps": [{"slug": "audit-merge"}]}})}

    class Hub:
        def get(self, path: str):
            return answers[path]

    row = merge_enforcement.check_repo("r", "o/r", Hub())
    assert merge_enforcement.app_bypass(row, 777, "audit-merge") is expected
