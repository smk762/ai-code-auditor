"""wiki/batch.py: a crash before the ledger write is charged later; concurrent runners keep each
other's batches (batch-5 packs). Fake client and ledger only: no paid API calls."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from tests.test_wiki import FakeClient, _req
from wiki.batch import Runner, StageStats


class _Ledger:
    def __init__(self, die: bool = False):
        self.die, self.charges = die, []

    def remaining(self, lane):
        return 100.0

    def reserve(self, lane, amounts, **k):
        pass

    def release(self, keys):
        pass

    def record_usage(self, lane, model, usage, *, batch=False, note="", key=None):
        if self.die:
            raise SystemExit("killed between storing the reply and charging it")
        get = usage.get if isinstance(usage, dict) else (lambda k, d=0: getattr(usage, k, d))
        self.charges.append((lane, model, get("input_tokens", 0), get("output_tokens", 0), batch))
        return 0.25


def test_a_reply_stored_but_never_charged_is_charged_on_the_next_run(tmp_path: Path, monkeypatch) -> None:
    fake = FakeClient(reply=lambda p: "answer")
    monkeypatch.setattr("wiki.batch.get_ledger", lambda: _Ledger(die=True))
    with pytest.raises(SystemExit):
        Runner(tmp_path, mode="sync", client=fake).run("t", [_req(1)])
    assert fake.streamed == 1

    ledger = _Ledger()
    monkeypatch.setattr("wiki.batch.get_ledger", lambda: ledger)
    results, st = Runner(tmp_path, mode="sync", client=fake).run("t", [_req(1)])
    assert fake.streamed == 1 and st.reused == 1  # the reply is reused, never paid for twice
    assert len(ledger.charges) == 1  # was 0: the paid reply never reached the ledger
    assert ledger.charges[0][2:4] == (2000, 500)
    assert results[_req(1).custom_id].cost == st.cost_usd == 0.25

    Runner(tmp_path, mode="sync", client=fake).run("t", [_req(1)])
    assert len(ledger.charges) == 1  # charged once, not on every reuse


def test_a_runner_never_drops_a_batch_another_runner_just_added(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("wiki.batch.get_ledger", lambda: _Ledger())
    fake = FakeClient(reply=lambda p: "answer")
    a = Runner(tmp_path, client=fake, poll_s=0)
    b = Runner(tmp_path, client=fake, poll_s=0)
    for r in (a, b):
        r._harvest = lambda *args, **kw: False  # submitted, not ended yet
    other = threading.Thread(target=lambda: b._run_batch("t", [_req(2)], StageStats()))
    real_load = a._load_state
    fired = []

    def load_then_let_the_other_runner_write():
        state = real_load()
        if not fired:  # a has read the state; b submits and saves before a writes it back
            fired.append(1)
            other.start()
            other.join(timeout=0.5)
        return state

    monkeypatch.setattr(a, "_load_state", load_then_let_the_other_runner_write)
    a._run_batch("t", [_req(1)], StageStats())
    other.join(timeout=10)
    assert not other.is_alive()
    monkeypatch.setattr(a, "_load_state", real_load)
    # was {_req(1)}: b's batch was overwritten, dropped from in_flight, and would be paid for again
    assert a.in_flight() == {_req(1).custom_id, _req(2).custom_id}


def test_two_runners_harvesting_one_batch_charge_each_reply_once(tmp_path: Path, monkeypatch) -> None:
    """Both runners start with harvest_pending on the same _batches.json: the reply was stored and charged
    outside the lock, so both charged it (or one stored it unpaid and the other's _settle charged it too)."""
    ledger = _Ledger()
    real_record = ledger.record_usage
    both_in = threading.Barrier(2, timeout=0.5)

    def slow_record(*a, **k):
        try:
            both_in.wait()  # without the lock, the second runner gets here before the first one finishes
        except threading.BrokenBarrierError:
            pass
        return real_record(*a, **k)

    ledger.record_usage = slow_record
    monkeypatch.setattr("wiki.batch.get_ledger", lambda: ledger)
    fake = FakeClient(reply=lambda p: "answer")
    a = Runner(tmp_path, client=fake, poll_s=0)
    a._harvest = lambda *args, **kw: False  # submitted, harvested later
    a._run_batch("t", [_req(1)], StageStats())
    runners = [Runner(tmp_path, client=fake, poll_s=0) for _ in range(2)]
    errors: list[BaseException] = []  # an exception on a worker thread would otherwise vanish with it

    def harvest(runner: Runner) -> None:
        try:
            runner.harvest_pending()
        except BaseException as exc:  # SystemExit too: a crashed runner must fail the test
            errors.append(exc)
            raise

    threads = [threading.Thread(target=harvest, args=(r,)) for r in runners]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not any(t.is_alive() for t in threads), "a runner is still blocked after the 10s join"
    assert not errors, f"a runner raised on its worker thread: {errors!r}"
    assert len(ledger.charges) == 1  # was 2


def test_a_batch_that_could_not_be_recorded_is_cancelled_and_stays_reserved(tmp_path: Path, monkeypatch) -> None:
    """Submitted, then _batches.json couldn't be written: no rerun would harvest it, so every one would pay for
    the same requests again. It is cancelled, and its reservation isn't released as unsent."""
    released: list[str] = []
    ledger = _Ledger()
    ledger.release = lambda keys: released.extend(keys)
    monkeypatch.setattr("wiki.batch.get_ledger", lambda: ledger)
    fake = FakeClient(reply=lambda p: "answer")
    cancelled: list[str] = []
    fake.messages.batches.cancel = lambda bid: cancelled.append(bid)
    runner = Runner(tmp_path, client=fake, poll_s=0)

    real_update = runner._update_state
    writes: list[int] = []

    def disk_full(change):
        writes.append(1)
        if len(writes) == 1:
            return real_update(change)  # the intent entry; the write recording the batch id fails
        raise OSError("No space left on device")

    monkeypatch.setattr(runner, "_update_state", disk_full)
    with pytest.raises(OSError):
        runner.run("t", [_req(1)])
    assert len(fake.batches_created) == 1 and cancelled == ["msgbatch_0"]  # was []: billed on, never harvested
    assert _req(1).custom_id not in released  # was released, as if never sent
