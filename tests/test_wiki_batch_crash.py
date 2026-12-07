"""wiki/batch.py: a crash between submitting a batch and recording its id never pays for the same requests twice.
Fake client and ledger only: no paid API calls."""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_wiki import FakeClient, _req
from tests.test_wiki_batch_batch5 import _Ledger
from wiki import batch as batch_mod
from wiki.batch import Runner, StageStats


class _Killed(BaseException):
    """SIGKILL stand-in: nothing after it runs, no except/finally cleanup that a real kill would skip either."""


def _listable(fake: FakeClient, created_at: float) -> None:
    """Give the fake a newest-first batches.list, like the real API."""
    def list_(limit=20):
        return [SimpleNamespace(id=bid, created_at=created_at, processing_status="ended",
                                request_counts=SimpleNamespace(processing=0, succeeded=len(reqs), errored=0,
                                                               canceled=0, expired=0))
                for bid, reqs in reversed(fake.pending.items())]
    fake.messages.batches.list = list_


def test_a_kill_after_submitting_is_harvested_not_paid_for_again(tmp_path: Path, monkeypatch) -> None:
    ledger = _Ledger()
    monkeypatch.setattr("wiki.batch.get_ledger", lambda: ledger)
    fake = FakeClient(reply=lambda p: "answer")
    runner = Runner(tmp_path, client=fake, poll_s=0)
    real_update = runner._update_state
    calls: list[int] = []

    def killed_after_submit(change):
        calls.append(1)
        if fake.batches_created:  # submitted; the process dies before recording the batch id
            raise _Killed()
        return real_update(change)

    monkeypatch.setattr(runner, "_update_state", killed_after_submit)
    with pytest.raises(_Killed):
        runner._run_batch("t", [_req(1)], StageStats())
    assert len(fake.batches_created) == 1

    # the next run, after the grace period: the request is still in flight, then harvested from the API's list
    later = time.time() + batch_mod.INTENT_GRACE_S + 1
    _listable(fake, created_at=time.time())
    monkeypatch.setattr(batch_mod.time, "time", lambda: later)
    rerun = Runner(tmp_path, client=fake, poll_s=0)
    assert _req(1).custom_id in rerun.in_flight()  # was set(): released, and resubmitted by the next run
    results, st = rerun.run("t", [_req(1)])
    assert len(fake.batches_created) == 1  # never submitted (and paid for) a second time
    assert st.submitted == 0 and results[_req(1).custom_id].text == "answer"
    assert len(ledger.charges) == 1
    assert rerun.in_flight() == set()


def test_an_intent_with_no_batch_is_dropped_after_the_grace_period(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("wiki.batch.get_ledger", lambda: _Ledger())
    fake = FakeClient(reply=lambda p: "answer")
    runner = Runner(tmp_path, client=fake, poll_s=0)
    entry = {"stage": "t", "submitted_at": time.time(), "notes": {_req(1).custom_id: "wiki:test"}}
    runner._update_state(lambda b: b.__setitem__("intent-x", entry))
    _listable(fake, created_at=time.time())
    runner.harvest_pending()
    assert runner.in_flight() == {_req(1).custom_id}  # young: its runner may still be submitting
    monkeypatch.setattr(batch_mod.time, "time", lambda: entry["submitted_at"] + batch_mod.INTENT_GRACE_S + 1)
    runner.harvest_pending()
    assert runner.in_flight() == set()  # never submitted: free to send

