"""Unit tests for GitHub slug parsing + poll state / change detection."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from auditor.merge_poll import parse_github_slug, poll_dev_tips


def test_parse_github_slug_variants():
    assert parse_github_slug("https://github.com/smk762/argus-cortex.git") == "smk762/argus-cortex"
    assert parse_github_slug("git@github.com:smk762/agent-composer.git") == "smk762/agent-composer"
    assert parse_github_slug("https://github.com/smk762/voluptas") == "smk762/voluptas"
    assert parse_github_slug("https://gitlab.com/x/y.git") is None


def test_poll_baselines_then_queues_on_change(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "1")
    monkeypatch.setenv("AI_AUDIT_MERGE_HOOK_ENABLED", "1")
    state = tmp_path / "state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text(
        "mirrors:\n"
        "  - name: argus-cortex\n"
        "    url: https://github.com/smk762/argus-cortex.git\n"
        "    path: /tmp/unused\n"
        "  - name: argus-lens\n"
        "    url: https://github.com/smk762/argus-lens.git\n"
        "    path: /tmp/unused2\n",
        encoding="utf-8",
    )

    tips = {"smk762/argus-cortex": "aaa", "smk762/argus-lens": "lll"}

    def fake_tip(slug: str, branch: str, **kwargs) -> str:
        return tips[slug]

    with patch("auditor.merge_poll.fetch_branch_tip", side_effect=fake_tip):
        first = poll_dev_tips(
            mirrors_path=mirrors,
            state_path=state,
            enqueue=True,
            force_queue=True,
        )
    assert sorted(first.baselined) == ["argus-cortex", "argus-lens"]
    assert first.changed == []
    assert first.queued == []

    tips["smk762/argus-cortex"] = "bbb"
    enqueued: list = []

    class FakeSched:
        def enqueue(self, event):
            enqueued.append(event)
            return {"accepted": True, "repo": event.repo, "before": event.before, "after": event.after}

    with (
        patch("auditor.merge_poll.fetch_branch_tip", side_effect=fake_tip),
        patch("auditor.merge_hook.get_scheduler", return_value=FakeSched()),
    ):
        second = poll_dev_tips(
            mirrors_path=mirrors,
            state_path=state,
            enqueue=True,
            force_queue=True,
        )

    assert second.changed == ["argus-cortex"]
    assert "argus-lens" in second.unchanged
    assert second.changes == [{"repo": "argus-cortex", "before": "aaa", "after": "bbb"}]
    assert len(enqueued) == 1
    assert enqueued[0].before == "aaa"
    assert enqueued[0].after == "bbb"
    assert second.queued[0]["accepted"] is True


@pytest.mark.parametrize("url", [
    "https://notgithub.com/x/y.git",
    "https://github.com.evil.example/x/y",
    "https://user:github.com@other.host/x/y",
    "https://mygithub.company.internal/x/y",
    "git@github.com.evil.example:x/y.git",
    "https://github.com/x/..",
    "https://github.com/x",
])
def test_parse_github_slug_refuses_hosts_that_only_contain_github(url: str):
    assert parse_github_slug(url) is None


def test_parse_github_slug_accepts_other_github_url_shapes():
    assert parse_github_slug("ssh://git@github.com/smk762/argus-ci.git") == "smk762/argus-ci"
    assert parse_github_slug("https://www.github.com/smk762/argus-ci/") == "smk762/argus-ci"
    assert parse_github_slug("https://GitHub.com/smk762/argus-ci/tree/dev") == "smk762/argus-ci"


def test_parse_github_slug_dotted_repo_name():
    assert parse_github_slug("git@github.com:owner/foo.js.git") == "owner/foo.js"
    assert parse_github_slug("https://github.com/owner/foo.js") == "owner/foo.js"


def test_poll_keeps_previous_sha_when_dispatch_fails(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "1")
    state = tmp_path / "state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text(
        "mirrors:\n"
        "  - name: argus-cortex\n"
        "    url: https://github.com/smk762/argus-cortex.git\n"
        "    path: /tmp/unused\n",
        encoding="utf-8",
    )
    tips = {"smk762/argus-cortex": "aaa"}

    def fake_tip(slug: str, branch: str, **kwargs) -> str:
        return tips[slug]

    def failing_dispatch(event):
        raise OSError("connection refused")

    with patch("auditor.merge_poll.fetch_branch_tip", side_effect=fake_tip):
        poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=failing_dispatch)
        tips["smk762/argus-cortex"] = "bbb"
        failed = poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=failing_dispatch)
        assert failed.changed == ["argus-cortex"]
        assert failed.errors and failed.queued == []

        sent: list = []
        retried = poll_dev_tips(
            mirrors_path=mirrors,
            state_path=state,
            dispatch=lambda ev: sent.append(ev) or {"accepted": True},
        )
    assert retried.changed == ["argus-cortex"]
    assert sent[0].before == "aaa" and sent[0].after == "bbb"


def test_branch_change_baselines_instead_of_queueing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "1")
    monkeypatch.setenv("AI_AUDIT_MERGE_HOOK_ENABLED", "1")
    monkeypatch.setattr("auditor.merge_poll.time.sleep", lambda _s: None)
    state = tmp_path / "state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text(
        "mirrors:\n  - name: argus-cortex\n    url: https://github.com/smk762/argus-cortex.git\n"
        "    path: /tmp/unused\n",
        encoding="utf-8",
    )
    tips = {"dev": "d" * 40, "main": "e" * 40}
    sent: list = []
    with patch("auditor.merge_poll.fetch_branch_tip", side_effect=lambda slug, br, **kw: tips[br]):
        poll_dev_tips(branch="dev", mirrors_path=mirrors, state_path=state, dispatch=sent.append)
        res = poll_dev_tips(branch="main", mirrors_path=mirrors, state_path=state,
                            dispatch=lambda ev: sent.append(ev) or {"accepted": True})
    assert res.baselined == ["argus-cortex"]
    assert res.changed == [] and sent == []


def test_non_utf8_state_file_falls_back_to_empty(tmp_path: Path):
    from auditor.merge_poll import load_state

    state = tmp_path / "state.json"
    state.write_bytes(b'{"repos": {"\xff\xfe": 1}}')
    assert load_state(state) == {"repos": {}, "pending": {}, "audited": {}, "updated_at": ""}


def test_the_poller_never_saves_over_a_state_it_could_not_read(tmp_path: Path, monkeypatch):
    """pack-ai-code-auditor-02f4deb33a: an unreadable state was read as empty and then saved over."""
    import pytest

    from auditor.merge_poll import StateUnreadable, load_state, poll_dev_tips

    state = tmp_path / "state.json"
    state.write_text('{"repos": {"argus-cortex": {"sha": "abc"}}')  # truncated JSON
    assert load_state(state) == {"repos": {}, "pending": {}, "audited": {}, "updated_at": ""}       # pages still render
    with pytest.raises(StateUnreadable):
        load_state(state, strict=True)
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "0")
    res = poll_dev_tips(state_path=state, dispatch=lambda ev: {"accepted": True})
    [kept] = list(tmp_path.glob("state.json.corrupt-*"))
    assert kept.read_text().startswith('{"repos": {"argus-cortex"')  # the old state survives for a human
    assert any("state unreadable" in e["error"] and "re-baselined" in e["error"] for e in res.errors)
    state.write_text("[1, 2]")
    with pytest.raises(StateUnreadable, match="not an object"):
        load_state(state, strict=True)


def test_an_accepted_change_without_a_repo_key_does_not_redispatch_the_pending_merge(tmp_path: Path,
                                                                                   monkeypatch) -> None:
    # pack-ai-code-auditor-9c22994da6: an accepting dispatch result with no "repo" key wasn't seen as this repo's
    # change, so the pending merge was dispatched again in the same poll and its attempts spent for nothing.
    from auditor import merge_state

    state = tmp_path / "state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors:\n  - name: r\n    url: https://github.com/o/r.git\n", encoding="utf-8")
    tips = iter(["a" * 40, "c" * 40])
    monkeypatch.setattr("auditor.merge_poll.fetch_branch_tip", lambda *a, **k: next(tips))
    poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=lambda ev: {"accepted": True})  # baseline
    merge_state.record_outcome(state, "r", audited=False, before="0" * 39 + "1", after="a" * 40, covered=None,
                               error="x")
    sent: list = []
    poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=lambda ev: sent.append(ev) or {"accepted": True})
    assert [ev.source for ev in sent] == ["poll"]


@pytest.mark.parametrize("branch, path", [("feat#1", "heads/feat%231"), ("a?b", "heads/a%3Fb"),
                                          ("x%2Fy", "heads/x%252Fy"), ("fix/topic", "heads/fix/topic")])
def test_fetch_branch_tip_encodes_branch_in_url(branch: str, path: str):
    """A ``#`` in a branch name must not cut the URL to another branch's ref (``heads/feat`` for ``feat#1``)."""
    import io
    import json as _json

    from auditor import merge_poll

    seen: list[str] = []

    def fake_open(req, timeout=None):
        seen.append(req.full_url)
        return io.BytesIO(_json.dumps({"object": {"sha": "c" * 40}}).encode())

    with patch.object(merge_poll.http_open, "urlopen", side_effect=fake_open):
        assert merge_poll.fetch_branch_tip("o/r", branch) == "c" * 40
    assert seen == [f"https://api.github.com/repos/o/r/git/ref/{path}"]


@pytest.mark.parametrize("payload", [[{"ref": "refs/heads/feature", "object": {"sha": "c" * 40}}],
                                     {"ref": "refs/heads/feature", "object": {"sha": "c" * 40}}])
def test_a_prefix_match_is_a_missing_branch_not_another_branchs_tip(payload):
    """pack-ai-code-auditor-0a823cb3e8: a ref list or another branch's ref for ``feat`` is ``feat`` missing (the 404
    path and its hint), never a malformed answer and never feature's tip."""
    import io
    import json as _json

    from auditor import merge_poll

    def fake_open(req, timeout=None):
        return io.BytesIO(_json.dumps(payload).encode())

    with patch.object(merge_poll.http_open, "urlopen", side_effect=fake_open):
        with pytest.raises(RuntimeError) as exc:
            merge_poll.fetch_branch_tip("o/r", "feat")
    assert "404" in str(exc.value) and "No SHA" not in str(exc.value)


def test_fetch_branch_tip_refuses_oversized_response():
    import io

    from argus_cortex.limits import TooLarge

    from auditor import merge_poll

    oversized = b'{"ref":"refs/heads/dev","object":{"sha":"' + b"c" * 40 + b'"},"pad":"' + b"x" * (2 * 1024 * 1024) + b'"}'

    with patch.object(merge_poll.http_open, "urlopen", side_effect=lambda req, timeout=None: io.BytesIO(oversized)):
        with pytest.raises(TooLarge):
            merge_poll.fetch_branch_tip("o/r", "dev")


def test_a_404_body_is_closed_and_read_capped():
    """pack-ai-code-auditor-17539bca39: an HTTPError is an open response — the 404 path (a normal probe here) must
    close it and must not read an unbounded error body."""
    import io
    import urllib.error

    from auditor import merge_poll

    opened: list = []

    class _Error(urllib.error.HTTPError):
        # an HTTPError's read/close are its fp's, bound on the instance — wrap them, don't inherit them
        def read(self, n=-1):
            self.read_caps.append(n)
            return self.fp.read(n)

        def close(self):
            self.closed_here.append(True)
            return self.fp.close()

    def not_found(req, timeout=None):
        err = _Error(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"message":"Not Found"}'))
        err.read_caps, err.closed_here = [], []
        opened.append(err)
        raise err

    with patch.object(merge_poll.http_open, "urlopen", side_effect=not_found):
        with pytest.raises(RuntimeError) as exc:
            merge_poll.fetch_branch_tip("o/r", "dev", token="t")
    assert "404" in str(exc.value) and "o/r" in str(exc.value)
    assert len(opened) == 3  # dev, main, master
    assert all(err.closed_here for err in opened)
    assert all(err.read_caps == [merge_poll.MAX_GITHUB_REF_BYTES] for err in opened)
