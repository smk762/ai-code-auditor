"""A PR a session is working is a labelled draft, and no failure leaves it one for good."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from auditor import (
    agent_box,
    merge_app,
    opened_prs,
    pack_loop,
    pr_fixes,
    pr_labels,
    pr_lease,
    pr_progress,
    pr_read,
    pr_scanner,
    unblock,
)

pytestmark = pytest.mark.usefixtures("crew_since_2026_12_19")

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)  # inside the standing agent's term
SLUG = "o/demo"
RED = {"state": "OPEN", "headRefName": "fix/x",
       "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}]}

OPUS = "claude-code:claude-opus-5.6"
READY = {"state": "OPEN", "isDraft": False, "labels": []}


def _url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")
    (tmp_path / "pack_loop").mkdir()
    return tmp_path


def _scan(out: Path, views: dict[int, dict], *, now: datetime = NOW, dry_run: bool = False) -> pr_scanner.Pass:
    who = pr_scanner.Bot("red_ci_bot", "red")
    return pr_scanner.scan(out, who, binary="claude", day_usd=10, per_session_usd=3, dry_run=dry_run, now=now,
                           view=lambda u: views[int(u.rsplit("/", 1)[1])], spent=lambda _n: 0.0, month=lambda: 100.0,
                           preflight=lambda _b: "ok")


@pytest.fixture
def gh(monkeypatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(pr_progress.subprocess, "run", lambda cmd, **_kw: calls.append(tuple(cmd[1:])))
    return calls


def _marked(*extra: str, **view) -> dict:
    return {**READY, "isDraft": True, "labels": [{"name": n} for n in ("conflict-in-progress", *extra)], **view}


def _readied(calls) -> bool:
    return ("pr", "ready", _url(1)) in calls


def _unlabelled(calls) -> bool:
    return any("DELETE" in c and c[-1].endswith("/conflict-in-progress") for c in calls)


def test_a_session_drafts_and_labels_then_undoes_both(gh) -> None:
    with pr_progress.working(_url(1), Path("."), "conflict", READY, lambda _u: _marked()):
        assert gh[-1] == ("pr", "ready", "--undo", _url(1))
        assert any("labels[]=conflict-in-progress" in c for c in gh)
    assert _readied(gh) and _unlabelled(gh)


def test_a_session_that_fails_still_unmarks(gh) -> None:
    with pytest.raises(RuntimeError), pr_progress.working(_url(1), Path("."), "conflict", READY, lambda _u: _marked()):
        raise RuntimeError("session died")
    assert _readied(gh) and _unlabelled(gh)


def test_a_sensitive_pr_stays_a_draft(gh) -> None:
    pr_progress.finish(_url(1), Path("."), lambda _u: _marked(pr_labels.TOUCHES_AUTH))
    assert not _readied(gh) and _unlabelled(gh)


def test_a_pr_a_person_took_mid_session_stays_a_draft(gh) -> None:
    pr_progress.finish(_url(1), Path("."), lambda _u: _marked(pr_labels.HUMAN_ONLY))
    assert not _readied(gh) and _unlabelled(gh)


def test_a_draft_from_before_the_session_is_left_alone(gh) -> None:
    with pr_progress.working(_url(1), Path("."), "conflict", {**READY, "isDraft": True}, lambda _u: _marked()):
        pass
    assert gh == []


def test_a_pr_drafted_since_the_pass_read_it_is_left_alone(gh) -> None:
    with pr_progress.working(_url(1), Path("."), "conflict", READY, lambda _u: {**READY, "isDraft": True}):
        pass
    assert gh == []


def test_an_unmarked_draft_is_never_made_ready(gh) -> None:
    pr_progress.finish(_url(1), Path("."), lambda _u: {**READY, "isDraft": True})
    assert gh == []


def test_the_crew_timers_run_as_often_as_their_jobs_say_and_apart() -> None:
    root = Path(__file__).resolve().parents[1]
    jobs = yaml.safe_load((root / "config" / "agents.yaml").read_text(encoding="utf-8"))["agents"]
    at = {"conflict-resolution": "2/15", "red-ci": "7/15", "review": "12/15", "merge": "10,30,50"}
    starts: list[int] = []
    for name, minutes in at.items():
        timer = (root / "contrib" / "systemd" / "user" / f"ai-audit-{name}-bot.timer").read_text(encoding="utf-8")
        assert f"OnCalendar=*-*-* *:{minutes}:00" in timer and "OnUnitActiveSec" not in timer, name
        first, _, step = minutes.partition("/")
        mine = list(range(int(first), 60, int(step))) if step else [int(m) for m in minutes.split(",")]
        assert round(1 / len(mine), 4) == jobs[f"{name}-bot"]["cadence"]["every_hours"], name
        starts += mine
    assert len(starts) == len(set(starts))


def test_the_ci_pass_reads_a_pr_the_host_token_cant_with_the_app(monkeypatch) -> None:
    answers = ["UNKNOWN", "CONFLICTING"]

    def run(cmd, **kw):
        if (kw.get("env") or {}).get("GH_TOKEN") != "app":
            raise subprocess.CalledProcessError(1, cmd, stderr="Resource not accessible by personal access token")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"state": "OPEN", "mergeable": answers.pop(0)}))

    monkeypatch.setattr(pack_loop.subprocess, "run", run)
    monkeypatch.setattr(pr_read, "app_read_token", lambda _u: "app")
    monkeypatch.setattr(pr_read.time, "sleep", lambda _s: None)
    assert pack_loop.gh_view(_url(1))["mergeable"] == "CONFLICTING"


def test_a_marked_draft_is_still_the_blocked_pr_it_was() -> None:
    assert unblock.state_of(_marked(mergeable="CONFLICTING")) == "conflict"
    assert unblock.state_of({**READY, "isDraft": True, "mergeable": "CONFLICTING"}) == "draft"


def test_unmarked_draft_with_conflicting_mergeable_is_draft() -> None:
    assert unblock.state_of({**READY, "isDraft": True, "mergeable": "CONFLICTING"}) == "draft"


def test_a_pass_unmarks_a_pr_no_lease_holds_and_no_other(out: Path, gh) -> None:
    entry = {"pack_id": "p", "repo": "demo", "checkout": "/x/demo", "branch": "b", "model": "claude-haiku-5-5",
             "fixes": 0, "state": "", "needs_human": False}
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(1): entry, _url(2): entry}))
    green = _marked(statusCheckRollup=[{"name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}])
    pr_lease.claim(out, _url(2), "claude-code:claude-haiku-5.5")
    _scan(out, {1: green, 2: green})
    assert _readied(gh) and ("pr", "ready", _url(2)) not in gh


@pytest.mark.parametrize("author, model", [(OPUS, "claude-opus-5-6"),
                                           ("antigravity:gemini-4-neon", "gemini/gemini-4-neon")])
def test_an_interactive_agents_pr_is_taken_on_by_its_own_model(author: str, model: str) -> None:
    assert pr_lease.unattended_model({"author": author, "model": ""})[0] == model


def test_a_claude_code_pr_blocked_long_enough_gets_a_session(out: Path) -> None:
    opened_prs.register(out, agent=OPUS, repo="demo", pr=5, head="ab" * 20, pack_backed=False)
    views = {5: {**RED, "commits": [{"messageHeadline": "x", "messageBody": f"Agent: {OPUS}"}]}}
    assert "takes it on at" in _scan(out, views).left[_url(5)]
    assert _scan(out, views, dry_run=True, now=NOW + pr_scanner.REGISTERED_AFTER).todo == [_url(5)]


def _forge(monkeypatch, answer) -> None:
    """GitHub's GraphQL for ``unblock.gh_view``: *answer(token)* is the pull request node it gives."""
    monkeypatch.setattr("auditor.github_auth.github_token", lambda: "pat")
    monkeypatch.setattr("auditor.pr_intel.github_graphql",
                        lambda token: lambda _q, _v: {"repository": {"pullRequest": answer(token)}})


def test_an_unknown_mergeability_is_read_again(monkeypatch) -> None:
    answers = ["UNKNOWN", "CONFLICTING"]
    _forge(monkeypatch, lambda _t: {"state": "OPEN", "mergeable": answers.pop(0)})
    monkeypatch.setattr(pr_read.time, "sleep", lambda _s: None)
    assert unblock.gh_view(_url(1))["mergeable"] == "CONFLICTING"


def test_an_unknown_mergeability_never_ends_a_conflict(tmp_path: Path) -> None:
    (tmp_path / "pack_loop").mkdir()
    pr_fixes.note_states(tmp_path, {_url(1): {"state": "conflict"}}, NOW)
    pr_fixes.note_states(tmp_path, {_url(1): {"state": "green", "merge_unknown": True}}, NOW)
    log = (tmp_path / "pack_loop" / "pr_states.jsonl").read_text().splitlines()
    assert [json.loads(x)["state"] for x in log] == ["conflict"]


def test_a_token_that_reads_no_checks_falls_back_to_the_app(monkeypatch) -> None:
    def answer(token):
        if token == "pat":
            raise RuntimeError("Resource not accessible by personal access token")
        return {"state": "MERGED"}

    _forge(monkeypatch, answer)
    monkeypatch.setattr(agent_box, "app_settings", lambda: None)
    monkeypatch.setattr(merge_app, "tokens_for",
                        lambda _s: type("Tokens", (), {"token": lambda self, slug, perms: "app"})())
    assert unblock.gh_view(_url(1))["state"] == "MERGED"
