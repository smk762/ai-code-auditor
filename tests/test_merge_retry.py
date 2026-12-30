"""Merge refresh retries (#288): a merge the refresh couldn't audit stays pending and is retried; a later refresh
covers it before clearing it; a refresh with no SHAs starts at the later of the last audited merge and the
mirror's tip; the state file is shared by the host poll and the API worker, so it is written under a lock.

Each test is one review finding on the first attempt (round 2 of #287), named in its docstring."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor import merge_state
from auditor.merge_hook import MergeEvent, MergeHookScheduler, refresh_and_record
from tests.test_merge_hook_batch5 import _commit, _git


def _state(path: Path | None = None) -> dict[str, Any]:
    return merge_state.load_state(path or merge_state.merge_poll_state_path(), strict=True)


def _pending(repo: str = "r") -> dict[str, Any] | None:
    return merge_state.get_entry(_state(), "pending", repo)


def _fail_once_blind(world) -> None:
    world.rec["blind"] = {"f.py"}  # the model reviews none of the change: not audited


# Covering a pending range ------------------------------------------------------------------------------------

@pytest.mark.parametrize("source", ["github", "poll"])
def test_a_later_refresh_covers_the_pending_range_before_clearing_it(world, source: str) -> None:
    """With A..B pending, a successful B..C (webhook or poll) audits A..C, and only then clears the entry."""
    a = world.base
    b = _commit(world.upstream, "x = 1\n")
    _fail_once_blind(world)
    out = refresh_and_record(MergeEvent(repo="r", before=a, after=b, source=source), sync_mirror=True)
    assert out["audited"] is False
    assert _pending() is not None and _pending()["before"] == a and _pending()["after"] == b

    world.rec["blind"] = set()
    c = _commit(world.upstream, "x = 2\n")
    out = refresh_and_record(MergeEvent(repo="r", before=b, after=c, source=source), sync_mirror=True)
    assert out["audited"] is True and out["pending_covered"] is True, out
    assert world.rec["ranges"][-1] == (a, c)  # A..B audited, not only B..C
    assert _pending() is None
    assert merge_state.last_audited(merge_state.merge_poll_state_path(), "r") == c


def test_a_failed_later_refresh_keeps_the_pending_start(world) -> None:
    """A failed B..C must not overwrite the pending before (A) with B; the new merge restarts the count."""
    a = world.base
    b = _commit(world.upstream, "x = 1\n")
    _fail_once_blind(world)
    refresh_and_record(MergeEvent(repo="r", before=a, after=b), sync_mirror=True)
    c = _commit(world.upstream, "x = 2\n")
    out = refresh_and_record(MergeEvent(repo="r", before=b, after=c), sync_mirror=True)
    assert out["audited"] is False
    p = _pending()
    assert p is not None and (p["before"], p["after"], p["attempts"]) == (a, c, 1)


def test_a_pending_range_that_does_not_lead_to_the_merge_stays_pending(world) -> None:
    """A success that couldn't cover the pending range (it isn't an ancestor: a rewrite) leaves it pending."""
    a = world.base
    _git(world.upstream, "checkout", "-q", "-b", "side")
    side = _commit(world.upstream, "x = 9  # side\n")
    _git(world.upstream, "checkout", "-q", "dev")
    _git(world.upstream, "push", "-q", ".", "side:refs/heads/dev-side")  # keep the side commit fetchable
    merge_state.record_outcome(merge_state.merge_poll_state_path(), "r", audited=False, before=a, after=side,
                               covered=None, error="x")
    c = _commit(world.upstream, "x = 2\n")
    out = refresh_and_record(MergeEvent(repo="r", before=a, after=c), sync_mirror=True)
    assert out["audited"] is True and out["pending_covered"] is False
    assert out["fetch"].get("pending_not_covered") == {"before": a, "after": side}
    assert world.rec["ranges"][-1] == (a, c)  # its own range is still audited whole
    assert _pending()["after"] == side


def test_a_pending_entry_recorded_meanwhile_is_not_cleared(tmp_path: Path) -> None:
    """The API worker clears only the entry it covered: one the host recorded since is a different range."""
    path = tmp_path / "s.json"
    first = {"before": "a" * 40, "after": "b" * 40}
    merge_state.record_outcome(path, "r", audited=False, covered=None, error="x", **first)
    merge_state.record_outcome(path, "r", audited=False, before="b" * 40, after="c" * 40, covered=None, error="y")
    merge_state.record_outcome(path, "r", audited=True, before="a" * 40, after="b" * 40, covered=first)
    assert merge_state.get_entry(_state(path), "pending", "r")["after"] == "c" * 40


# What to store -----------------------------------------------------------------------------------------------

def test_a_failed_shaless_refresh_records_the_start_it_computed(world) -> None:
    """A failed SHA-less refresh asked for "": the entry holds the start it computed (the mirror's tip), and
    a later merge's refresh starts there, not at the end of the failed merge."""
    b = _commit(world.upstream, "x = 1\n")
    _fail_once_blind(world)
    out = refresh_and_record(MergeEvent(repo="r", before="", after=b), sync_mirror=True)
    assert out["audited"] is False and out["range_start"] == world.base
    assert _pending()["before"] == world.base

    world.rec["blind"] = set()
    c = _commit(world.upstream, "x = 2\n")
    out = refresh_and_record(MergeEvent(repo="r", before=b, after=c), sync_mirror=True)
    assert out["audited"] is True and world.rec["ranges"][-1] == (world.base, c)
    assert _pending() is None


# Exceptions --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("exc", [OSError("disk full"), RuntimeError("graph database is locked")])
def test_a_refresh_that_raises_leaves_its_merge_pending(world, monkeypatch: pytest.MonkeyPatch,
                                                        exc: Exception) -> None:
    """An emit_world_model_packs OSError or a locked graph DB raises out of the refresh: the merge, learned
    from the fetch (the event named no SHAs), stays pending, and the scheduler marks the job an error."""
    import auditor.agent_pack as ap

    b = _commit(world.upstream, "x = 1\n")

    def boom(**_kw: Any):
        raise exc

    monkeypatch.setattr(ap, "emit_world_model_packs", boom)
    with pytest.raises(type(exc)):
        refresh_and_record(MergeEvent(repo="r"), sync_mirror=True)
    p = _pending()
    assert p is not None and (p["before"], p["after"], p["attempts"]) == (world.base, b, 1)
    assert type(exc).__name__ in p["error"]

    sched = MergeHookScheduler()  # the worker records it too, and keeps running
    monkeypatch.setenv("AI_AUDIT_MERGE_GLOBAL_GAP_S", "0")
    sched.enqueue(MergeEvent(repo="r", before=world.base, after=b, force=True))
    assert sched.wait_idle(timeout=60)
    assert sched.status()["recent"][0]["ok"] is False
    assert _pending()["attempts"] == 2
    assert sched.status()["unaudited"]["r"]["after"] == b


# CLI merge-poll --local --------------------------------------------------------------------------------------

def test_merge_poll_local_waits_for_retries_alone(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """With no tip moved but an unaudited merge retried, the CLI still waits for its worker (a daemon thread)."""
    import cli
    from auditor import merge_hook, merge_poll

    waited: list[bool] = []
    monkeypatch.setattr(sys, "argv", ["ai-audit", "merge-poll", "--local", "--no-pr-intel"])
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", repos=[], output_dir="/x"))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_enforce_cli_role", lambda *a, **k: None)
    monkeypatch.setattr(merge_poll, "poll_dev_tips", lambda **_k: merge_poll.PollResult(
        polled_at="t", branch="dev", retried=[{"repo": "r", "accepted": True}]))
    monkeypatch.setattr(merge_hook, "get_scheduler",
                        lambda: SimpleNamespace(wait_idle=lambda *a, **k: waited.append(True) or True))
    cli.main()
    assert waited == [True]
    assert json.loads(capsys.readouterr().out)["retried"] == [{"repo": "r", "accepted": True}]


@pytest.mark.parametrize(("flags", "closes"), [([], True), (["--local"], True), (["--schedule"], False)])
def test_merge_poll_closes_obsolete_packs_when_it_audits_here(monkeypatch: pytest.MonkeyPatch, capsys, flags: list[str],
                                                             closes: bool) -> None:
    """The worker of this process has pack GC before a merge reaches it. With --schedule the API's worker does it."""
    import cli
    from auditor import merge_hook, merge_poll, pack_gc

    worker, at_poll = SimpleNamespace(after_audit=None, wait_idle=lambda *a, **k: True), []
    monkeypatch.setattr(sys, "argv", ["ai-audit", "merge-poll", "--no-pr-intel", *flags])
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", repos=[], output_dir="/x"))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(merge_hook, "get_scheduler", lambda: worker)

    def poll(**_k: Any) -> merge_poll.PollResult:
        at_poll.append(worker.after_audit)
        return merge_poll.PollResult(polled_at="t", branch="dev")

    monkeypatch.setattr(merge_poll, "poll_dev_tips", poll)
    cli.main()
    assert at_poll == [pack_gc.after_merge if closes else None]


# Range start -------------------------------------------------------------------------------------------------

def test_a_shaless_start_is_the_last_audited_merge_when_it_is_later(world) -> None:
    """Three SHA-less refreshes in a day: each starts at the merge the last one audited, not the nightly tip."""
    b = _commit(world.upstream, "x = 1\n")
    refresh_and_record(MergeEvent(repo="r"), sync_mirror=True)
    c = _commit(world.upstream, "x = 2\n")
    out = refresh_and_record(MergeEvent(repo="r"), sync_mirror=True)
    assert out["audited"] is True
    assert world.rec["ranges"] == [(world.base, b), (b, c)]


def test_a_shaless_start_is_the_mirror_tip_when_the_nightly_sync_passed_the_last_audited_merge(world) -> None:
    old = world.base
    b = _commit(world.upstream, "x = 1\n")
    _git(world.mirror, "pull", "-q", "--ff-only")  # the nightly sync, past the last audited merge
    merge_state.record_outcome(merge_state.merge_poll_state_path(), "r", audited=True, before="", after=old,
                               covered=None)
    c = _commit(world.upstream, "x = 2\n")
    refresh_and_record(MergeEvent(repo="r"), sync_mirror=True)
    assert world.rec["ranges"] == [(b, c)]


def test_a_last_audited_merge_git_cannot_place_falls_back_to_the_mirror_tip(world) -> None:
    merge_state.record_outcome(merge_state.merge_poll_state_path(), "r", audited=True, before="", after="cd" * 20,
                               covered=None)
    c = _commit(world.upstream, "x = 2\n")
    out = refresh_and_record(MergeEvent(repo="r"), sync_mirror=True)
    assert out["audited"] is True and world.rec["ranges"] == [(world.base, c)]


# Retry count -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("limit", [1, 3])
def test_a_pending_merge_gets_max_minus_one_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    limit: int, set_limits) -> None:
    """``attempts < MAX`` after the first failure: MAX - 1 retries, as documented, however many polls run."""
    from auditor.merge_poll import poll_dev_tips

    set_limits({"nightly.merge_retry_max": limit})
    state = tmp_path / "state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors:\n  - name: r\n    url: https://github.com/o/r.git\n", encoding="utf-8")
    tip = "b" * 40
    monkeypatch.setattr("auditor.merge_poll.fetch_branch_tip", lambda *a, **k: tip)
    poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=lambda ev: {"accepted": True})  # baseline
    merge_state.record_outcome(state, "r", audited=False, before="a" * 40, after=tip, covered=None, error="x")

    retries: list[MergeEvent] = []

    def failing_refresh(ev: MergeEvent) -> dict[str, Any]:
        retries.append(ev)
        merge_state.record_outcome(state, ev.repo, audited=False, before=ev.before, after=ev.after,
                                   covered=None, error="still failing")
        return {"accepted": True, "repo": ev.repo}

    for _ in range(limit + 3):
        poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=failing_refresh)
    assert len(retries) == limit - 1
    assert all((ev.before, ev.after, ev.source) == ("a" * 40, tip, "poll-retry") for ev in retries)
    assert merge_state.get_entry(_state(state), "pending", "r")["attempts"] == limit
    assert "minus one" in merge_state.merge_retry_max.__doc__


def _queued(sched: MergeHookScheduler) -> tuple[str, str]:
    entry = sched.status()["pending"]["r"]
    return entry["before"], entry["after"]


A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


@pytest.mark.parametrize(("sent", "queued"), [
    ([(B, C), (A, B)], (B, C)),            # the retry of A..B comes while B..C waits: C must still be audited
    ([(A, B), (B, C), (A, B)], (A, C)),    # the retry was queued first, a push joined it, and it is sent again
    ([(A, B), (B, C)], (A, C)),            # a push after a queued retry is the newer one, as before
    ([(B, C), (C, D)], (B, D)),            # two pushes, as before
    ([(B, C), (A, B), (C, D)], (B, D)),    # a push after an absorbed retry
    ([(B, C), (C, B)], (B, B)),            # a push back to B (a rewrite) is no retry: its range isn't the pending one
])
def test_a_retry_never_takes_the_place_of_a_queued_newer_merge(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: list[tuple[str, str]], queued: tuple[str, str]) -> None:
    """The poll sends the pending A..B again through the API, where only its range tells it from a push. The queued
    merge covers the pending one when it runs, so it keeps its own ``after``."""
    monkeypatch.setenv("AI_AUDIT_MERGE_HOOK_ENABLED", "1")
    monkeypatch.setenv("AI_AUDIT_MERGE_DEBOUNCE_S", "600")  # nothing runs: only the queue is read
    sched = MergeHookScheduler()
    sched.state_path = tmp_path / "state.json"
    merge_state.record_outcome(sched.state_path, "r", audited=False, before=A, after=B, covered=None, error="x")
    for before, after in sent:
        assert sched.enqueue(MergeEvent(repo="r", before=before, after=after))["accepted"] is True
    assert _queued(sched) == queued


def test_a_newer_retry_replaces_a_queued_older_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A..B waits as a retry when another refresh leaves A..C pending: its retry is the later merge, and is kept."""
    monkeypatch.setenv("AI_AUDIT_MERGE_HOOK_ENABLED", "1")
    monkeypatch.setenv("AI_AUDIT_MERGE_DEBOUNCE_S", "600")
    sched = MergeHookScheduler()
    sched.state_path = tmp_path / "state.json"
    for after in (B, C):
        merge_state.record_outcome(sched.state_path, "r", audited=False, before=A, after=after, covered=None, error="x")
        sched.enqueue(MergeEvent(repo="r", before=A, after=after))
    assert _queued(sched) == (A, C)


# Unknown merge commit ----------------------------------------------------------------------------------------

def test_a_failure_that_never_learned_its_merge_commit_records_nothing(world) -> None:
    """A SHA-less refresh whose fetch failed never learned the merge: no pending entry the poll can't match."""
    _git(world.mirror, "remote", "set-url", "origin", str(world.upstream.parent / "gone"))
    out = refresh_and_record(MergeEvent(repo="r"), sync_mirror=True)
    assert out["audited"] is False and "could not fetch" in out["error"]
    assert out["retry_state"].startswith("not audited; merge commit unknown")
    assert _pending() is None


# State file --------------------------------------------------------------------------------------------------

def test_a_poll_never_undoes_what_the_worker_recorded_meanwhile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The poll saves its own keys into the file as it is now, under the lock, not the copy it read first."""
    from auditor.merge_poll import poll_dev_tips

    state = tmp_path / "state.json"
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors:\n  - name: r\n    url: https://github.com/o/r.git\n", encoding="utf-8")

    def tip_while_the_worker_writes(*_a: Any, **_k: Any) -> str:
        merge_state.record_outcome(state, "q", audited=False, before="a" * 40, after="b" * 40, covered=None,
                                   error="x")
        return "c" * 40

    monkeypatch.setattr("auditor.merge_poll.fetch_branch_tip", tip_while_the_worker_writes)
    poll_dev_tips(mirrors_path=mirrors, state_path=state, enqueue=False)
    disk = _state(state)
    assert disk["repos"]["r"]["sha"] == "c" * 40
    assert disk["pending"]["q"]["after"] == "b" * 40


def test_concurrent_writers_lose_no_entry_and_leave_no_temp_file(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    errors: list[BaseException] = []

    def write(i: int) -> None:
        try:
            for j in range(10):
                merge_state.record_outcome(path, f"r{i}", audited=False, before="a" * 40, after=f"{j:x}" * 40,
                                           covered=None, error="x")
        except BaseException as exc:  # noqa: BLE001 — collected and asserted empty below
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(_state(path)["pending"]) == [f"r{i}" for i in range(8)]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json", "state.json.lock"]


def test_a_state_that_cannot_be_read_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(merge_state.StateUnreadable):
        merge_state.record_outcome(path, "r", audited=False, before="a" * 40, after="b" * 40, covered=None)
    assert path.read_text(encoding="utf-8") == "{not json"


def test_load_state_normalizes_null_and_missing_sections(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"pending": null, "repos": {"r": "x"}}', encoding="utf-8")
    state = merge_state.load_state(path)
    assert state["pending"] == {} and state["audited"] == {} and state["repos"] == {"r": "x"}


def test_a_null_pending_section_still_takes_a_failed_merge(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"pending": null, "audited": null, "repos": {}}', encoding="utf-8")
    merge_state.record_outcome(path, "r", audited=False, before="a" * 40, after="b" * 40, covered=None)
    assert merge_state.pending_for(path, "r")["after"] == "b" * 40  # was a TypeError in the writer
