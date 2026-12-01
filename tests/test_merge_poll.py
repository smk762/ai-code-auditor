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
    assert load_state(state) == {"repos": {}, "updated_at": ""}


def test_the_poller_never_saves_over_a_state_it_could_not_read(tmp_path: Path, monkeypatch):
    """pack-ai-code-auditor-02f4deb33a: an unreadable state was read as empty and then saved over."""
    import pytest

    from auditor.merge_poll import StateUnreadable, load_state, poll_dev_tips

    state = tmp_path / "state.json"
    state.write_text('{"repos": {"argus-cortex": {"sha": "abc"}}')  # truncated JSON
    assert load_state(state) == {"repos": {}, "updated_at": ""}       # pages still render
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


def test_a_merge_its_refresh_did_not_audit_is_retried_and_covered(tmp_path: Path, monkeypatch):
    """#285 review: the poll advanced its baseline on enqueue, so a refresh that audited nothing was never
    retried before the nightly run. The refresh leaves it pending; the poll re-queues it, at most
    MAX_RETRIES times, and a newer merge's range starts where the pending one did."""
    import json

    from auditor.merge_hook import MAX_RETRIES

    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "1")
    monkeypatch.setenv("AI_AUDIT_MERGE_HOOK_ENABLED", "1")
    state = tmp_path / "state.json"
    refresh = tmp_path / "merge_refresh_state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors:\n  - name: r\n    url: https://github.com/o/r.git\n    path: /tmp/unused\n",
                       encoding="utf-8")
    state.write_text(json.dumps({"repos": {"r": {"sha": "b" * 40, "branch": "dev"}}}), encoding="utf-8")
    tip = {"sha": "b" * 40}
    sent: list = []

    def poll():
        with (
            patch("auditor.merge_poll.fetch_branch_tip", side_effect=lambda *a, **k: tip["sha"]),
        ):
            return poll_dev_tips(mirrors_path=mirrors, state_path=state, enqueue=True, force_queue=True,
                                 dispatch=lambda ev: sent.append(ev) or {"accepted": True, "repo": ev.repo})

    def pending(attempts: int) -> None:
        refresh.write_text(json.dumps({"r": {"pending": {"before": "a" * 40, "after": "b" * 40,
                                                         "attempts": attempts}}}), encoding="utf-8")

    assert poll().retried == [] and sent == []  # nothing pending

    pending(1)
    out = poll()
    assert out.retried == ["r"] and out.unchanged == ["r"]
    assert (sent[-1].before, sent[-1].after, sent[-1].source) == ("a" * 40, "b" * 40, "poll-retry")

    pending(MAX_RETRIES)
    sent.clear()
    assert poll().retried == [] and sent == []  # gives up; the nightly run covers it

    pending(1)
    tip["sha"] = "c" * 40
    poll()
    assert (sent[-1].before, sent[-1].after) == ("a" * 40, "c" * 40)  # the new range covers the pending merge
