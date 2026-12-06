"""auditor.merge_poll.poll_dev_tips: a scheduler that fails to start is a failed dispatch for that repo (old sha
kept, retried next poll), not an exception that aborts the poll before the state of every repo is saved."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from auditor.merge_poll import poll_dev_tips


def test_a_scheduler_that_fails_to_start_keeps_every_repos_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "1")
    monkeypatch.setenv("AI_AUDIT_MERGE_HOOK_ENABLED", "1")
    monkeypatch.setattr("auditor.merge_poll.time.sleep", lambda _s: None)
    import auditor.merge_hook as mh

    monkeypatch.setattr(mh, "merge_hook_enabled", lambda: True)
    state = tmp_path / "state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors:\n"
                       "  - {name: argus-a, url: 'https://github.com/o/argus-a.git', path: /tmp/unused}\n"
                       "  - {name: argus-b, url: 'https://github.com/o/argus-b.git', path: /tmp/unused}\n",
                       encoding="utf-8")
    tips = {"o/argus-a": "a1", "o/argus-b": "b1"}
    with patch("auditor.merge_poll.fetch_branch_tip", side_effect=lambda slug, br, **k: tips[slug]):
        poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=lambda ev: {"accepted": True})  # baseline
        tips.update({"o/argus-a": "a2", "o/argus-b": "b2"})

        def no_scheduler():
            raise RuntimeError("scheduler failed to start")

        monkeypatch.setattr(mh, "get_scheduler", no_scheduler)
        res = poll_dev_tips(mirrors_path=mirrors, state_path=state)  # default dispatch: the scheduler
    assert sorted(res.changed) == ["argus-a", "argus-b"]
    assert {e["repo"] for e in res.errors} == {"argus-a", "argus-b"}
    saved = json.loads(state.read_text())["repos"]
    # the old shas are kept, so both changes are retried on the next poll
    assert saved["argus-a"]["sha"] == "a1" and saved["argus-b"]["sha"] == "b1"
