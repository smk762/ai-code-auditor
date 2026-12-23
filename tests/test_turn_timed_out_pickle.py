import pickle
from conductor.llm import TurnTimedOut


def test_turn_timed_out_pickling() -> None:
    exc = TurnTimedOut("timeout message", 0.05)
    dumped = pickle.dumps(exc)
    loaded = pickle.loads(dumped)
    assert isinstance(loaded, TurnTimedOut)
    assert str(loaded) == "timeout message"
    assert loaded.usd == 0.05
