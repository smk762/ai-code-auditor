from __future__ import annotations

from types import SimpleNamespace

import pytest

import auditor.retry as retry_mod
from auditor.retry import CircuitBreaker, breaker_for, with_retries


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry_mod.time, "sleep", lambda s: None)


def test_retry_if_stops_on_an_error_it_rejects() -> None:
    calls = []

    def fail() -> None:
        calls.append(1)
        raise ValueError("permanent")

    with pytest.raises(ValueError):
        with_retries(fail, retries=3, retry_if=lambda e: False)
    assert len(calls) == 1
    calls.clear()
    with pytest.raises(ValueError):
        with_retries(fail, retries=3)  # no predicate: every error is retried, as before
    assert len(calls) == 3


def test_each_wait_is_the_backoff_plus_a_random_part(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(retry_mod.time, "sleep", waits.append)

    def fail() -> None:
        raise ConnectionError

    for _ in range(50):
        with pytest.raises(ConnectionError):
            with_retries(fail, retries=3, base_delay_s=10)
    first, second = waits[::2], waits[1::2]
    assert len(first) == len(second) == 50  # and no wait after the last attempt
    assert all(10 <= w <= 15 for w in first) and all(20 <= w <= 30 for w in second)
    assert len(set(first)) > 10


def test_each_retry_is_logged_with_its_status_and_not_its_message(caplog: pytest.LogCaptureFixture,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry_mod.random, "uniform", lambda low, _high: low)

    class Limited(Exception):
        response = SimpleNamespace(status_code=429)

    answers = [Limited("https://api.example/v1?key=sekret"), ConnectionError("sekret"), "ok"]

    def call() -> str:
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    with caplog.at_level("WARNING", logger="auditor.retry"):
        assert with_retries(call, retries=3, base_delay_s=10, what="xai/grok turn 4") == "ok"
    assert [r.getMessage() for r in caplog.records] == [
        "xai/grok turn 4 failed (Limited, HTTP 429), attempt 1 of 3: retrying in 10.0s",
        "xai/grok turn 4 failed (ConnectionError), attempt 2 of 3: retrying in 20.0s"]


def test_breaker_opens_at_threshold_and_lets_one_trial_through_after_cooldown() -> None:
    now = [0.0]
    b = CircuitBreaker(threshold=3, cooldown_s=60, clock=lambda: now[0])
    assert [b.failure() for _ in range(3)] == [False, False, True]
    assert not b.allow()
    now[0] = 61
    assert b.allow() and not b.allow()  # one trial, not a burst
    assert b.failure()  # the trial failed: open for another cooldown
    now[0] = 100
    assert not b.allow()
    now[0] = 122
    assert b.allow()
    b.success()
    assert not b.is_open and b.allow() and b.consecutive == 0


def test_a_success_resets_the_run_of_failures() -> None:
    b = CircuitBreaker(threshold=2)
    b.failure()
    b.success()
    assert not b.failure()


def test_breakers_are_shared_per_key() -> None:
    assert breaker_for("ollama:a") is breaker_for("ollama:a")
    assert breaker_for("ollama:a") is not breaker_for("ollama:b")


@pytest.mark.parametrize("retries", [0, -1])
def test_no_retries_still_makes_the_call_once(retries: int) -> None:
    """pack-ai-code-auditor-483896881c: retries <= 0 never called func and raised a RuntimeError."""
    calls = []
    assert with_retries(lambda: calls.append(1) or "ok", retries=retries) == "ok"
    assert calls == [1]
