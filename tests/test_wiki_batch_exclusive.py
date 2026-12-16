"""wiki/batch.py: two runs over the same requests never both pay (#625), and a failed request frees its money."""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor.spend_ledger import SpendLedger, get_ledger
from tests.test_wiki import FakeClient, _req
from wiki.batch import Runner, RunInProgress


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SpendLedger:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    return get_ledger()


def test_a_second_run_over_the_same_requests_is_refused_not_paid_for(tmp_path: Path, ledger: SpendLedger, set_limits) -> None:
    """The classifiers' nightly run and a manual one: both built the same requests before either had recorded its
    batch, so the second took over the first's reservation and the lane, capped for one, paid for two."""
    set_limits({"spend.lanes.classes_usd": 0.015})
    fake = FakeClient(reply=lambda p: "answer")
    submitting, go_on = threading.Event(), threading.Event()
    create = fake.messages.batches.create

    def slow_create(requests):
        submitting.set()
        assert go_on.wait(10)
        return create(requests)

    fake.messages.batches.create = slow_create
    runners = [Runner(tmp_path, client=fake, poll_s=0, lane="classes", subdir="_classes", exclusive=True) for _ in range(2)]
    first = threading.Thread(target=runners[0].run, args=("t", [_req(1)]))
    first.start()
    assert submitting.wait(10)
    try:
        with pytest.raises(RunInProgress):
            runners[1].run("t", [_req(1)])
    finally:
        go_on.set()
        first.join(10)
    assert len(fake.batches_created) == 1
    # once the first is done, the second finds its answer and sends nothing
    results, stats = runners[1].run("t", [_req(1)])
    assert results[_req(1).custom_id].ok and stats.submitted == 0 and len(fake.batches_created) == 1


def test_the_classifiers_and_the_recurrence_judge_run_one_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import finding_class_council, finding_class_llm, recurrence_judge

    made: list[bool] = []

    class _Stop(Exception):
        pass

    class _Runner:
        def __init__(self, *_: object, exclusive: bool = False, **__: object) -> None:
            made.append(exclusive)
            raise _Stop

    monkeypatch.setattr("wiki.batch.Runner", _Runner)
    rows = [{"id": "r1", "title": "t", "text": "x", "label": "ssrf", "repo": "r", "file_path": "a.py", "set": "test"}]
    with pytest.raises(_Stop):
        finding_class_llm.classify_rows(rows, "claude-haiku-5-5", tmp_path, system="s")
    with pytest.raises(_Stop):
        finding_class_council.run(rows, tmp_path, tmp_path, record=False)
    (tmp_path / "recurrence_pairs.json").write_text('{"items": []}', encoding="utf-8")
    with pytest.raises(_Stop):
        recurrence_judge.judge(tmp_path, labels={})
    assert made == [True, True, True]


def test_a_failed_request_harvested_later_frees_its_reservation(tmp_path: Path, ledger: SpendLedger) -> None:
    """It is never charged. Only the run that sent it released it, so one harvested by a later run held its money
    until the reservation lapsed, 26 hours on."""
    fake = FakeClient(reply=lambda p: "answer", fail_ids={_req(1).custom_id})
    batches = fake.messages.batches
    ended, batches.retrieve = batches.retrieve, lambda bid: SimpleNamespace(
        processing_status="in_progress", request_counts=SimpleNamespace(processing=1))
    Runner(tmp_path, client=fake, poll_s=0, max_wait_s=0).run("t", [_req(1)])  # gives up while the batch still runs
    batches.retrieve = ended
    assert ledger.reserved("wiki") > 0
    assert Runner(tmp_path, client=fake, poll_s=0).harvest_pending() == 1
    assert ledger.reserved("wiki") == 0
