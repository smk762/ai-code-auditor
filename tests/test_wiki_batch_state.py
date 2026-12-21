"""wiki/batch.py: a batch state file that can't be read is never treated as empty and written over, which would
drop the record of submitted-but-unharvested batches (they'd be submitted and paid for again)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from wiki import batch
from wiki.batch import Runner


def _refused() -> type[Exception]:
    # looked up at run time, so on a tree without it the test fails (AttributeError) rather than the file not
    # collecting; no broad fallback class, which an unrelated KeyError/IndexError could satisfy
    return batch.StateUnreadable


def test_refused_is_the_state_error_only() -> None:
    assert _refused() is batch.StateUnreadable
    assert not issubclass(KeyError, _refused()) and not issubclass(IndexError, _refused())


STATE = {"batches": {"msgbatch_1": {"notes": {"n-1": "wiki", "n-2": "wiki"}}}}


def test_a_missing_state_file_is_empty(tmp_path: Path) -> None:
    assert Runner(tmp_path, client=object()).in_flight() == set()


@pytest.mark.parametrize("text", ['{"batches": {"msgbatch_1": ', "[]", '{"batches": []}'],
                         ids=["truncated", "not_an_object", "batches_not_an_object"])
def test_a_corrupt_state_file_is_refused_and_left_alone(tmp_path: Path, text: str) -> None:
    runner = Runner(tmp_path, client=object())
    runner.root.mkdir(parents=True)
    runner.state_path.write_text(text)
    with pytest.raises(_refused()):
        runner.in_flight()
    with pytest.raises(_refused()):
        runner._update_state(lambda batches: batches.__setitem__("msgbatch_2", {"notes": {}}))
    assert runner.state_path.read_text() == text  # never overwritten


def test_an_unreadable_state_file_is_not_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = Runner(tmp_path, client=object())
    runner.root.mkdir(parents=True)
    runner.state_path.write_text(json.dumps(STATE))
    real = Path.read_text

    def eio(self, *a, **k):
        if self == runner.state_path:
            raise PermissionError("EACCES")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", eio)
    with pytest.raises(_refused()):
        runner._update_state(lambda batches: batches.pop("msgbatch_1", None))
    monkeypatch.setattr(Path, "read_text", real)
    assert json.loads(runner.state_path.read_text()) == STATE
    assert runner.in_flight() == {"n-1", "n-2"}
