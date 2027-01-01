"""Regression tests for auditor/locks.py (atomic release, TTL renewal, release errors)."""
from __future__ import annotations

import contextlib
import threading
import time
from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from auditor import locks


class FakeRedis:
    """Just enough Redis for pipeline_lock: SET NX, GET, DEL and the two compare-and-act scripts."""

    def __init__(self):
        self.store: dict[str, bytes] = {}
        self.ttls: list[float | None] = []  # what each SET asked for, in seconds
        self.renewals_ms: list[int] = []
        self.fail_release = False
        self.on_get = None
        self.deleted_values: list[bytes | None] = []

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.ttls.append(ex)
        self.store[key] = value.encode() if isinstance(value, str) else value
        return True

    def get(self, key):
        value = self.store.get(key)
        if self.on_get is not None:
            self.on_get(key)
        return value

    def delete(self, key):
        if self.fail_release:
            raise RedisConnectionError("redis gone")
        self.deleted_values.append(self.store.get(key))
        return 1 if self.store.pop(key, None) is not None else 0

    def eval(self, script, numkeys, key, token, *args):
        if self.fail_release:
            raise RedisConnectionError("redis gone")
        held = self.store.get(key) == str(token).encode()
        if "pexpire" in script:
            if held:
                self.renewals_ms.append(args[0])
            return 1 if held else 0
        if "del" in script:
            if held:
                self.deleted_values.append(self.store.pop(key))
                return 1
            return 0
        raise AssertionError(f"unexpected script {script!r}")


@pytest.fixture
def fake(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(locks.redis, "from_url", lambda *a, **k: client)
    return client


def test_release_never_deletes_a_lock_another_run_took_over(fake):
    with locks.pipeline_lock("nightly"):
        # If the release reads the token and deletes in two steps, the TTL expires right after
        # the read and another run acquires the lock before the delete lands.
        def take_over(k):
            fake.store[k] = b"other-run-token"
            fake.on_get = None
        fake.on_get = take_over
    assert b"other-run-token" not in fake.deleted_values


def test_release_frees_our_own_lock(fake):
    with locks.pipeline_lock("nightly"):
        assert "ai_audit_lock:nightly" in fake.store
    assert "ai_audit_lock:nightly" not in fake.store


def test_redis_error_on_release_does_not_mask_the_body_exception(fake):
    with pytest.raises(ValueError, match="real failure"):
        with locks.pipeline_lock("nightly"):
            fake.fail_release = True
            raise ValueError("real failure")


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("held_by", ["nobody", "another"])
def test_a_set_whose_reply_is_lost_leaves_no_lock_behind(fake, monkeypatch, required, held_by):
    """Redis took the key, but the run never learned it: every other run was refused until the TTL ended."""
    if held_by == "another":
        fake.store["ai_audit_lock:nightly"] = b"other"
    take = fake.set

    def lost(*a, **kw):
        take(*a, **kw)
        raise RedisTimeoutError("Timeout reading from socket")

    monkeypatch.setattr(fake, "set", lost)
    monkeypatch.setattr(locks, "get_settings", lambda: SimpleNamespace(redis_url="redis://x", redis_lock_required=required))
    left = {"ai_audit_lock:nightly": b"other"} if held_by == "another" else {}
    with pytest.raises(RedisTimeoutError) if required else contextlib.nullcontext():
        with locks.pipeline_lock("nightly"):
            assert fake.store == left  # and not only once the body is done
    assert fake.store == left


def test_redis_error_on_release_does_not_fail_a_successful_run(fake):
    with locks.pipeline_lock("nightly"):
        fake.fail_release = True


def test_lock_ttl_is_renewed_while_the_body_runs(fake):
    with locks.pipeline_lock("nightly", ttl_s=0.15):
        time.sleep(0.4)
    assert fake.renewals_ms and set(fake.renewals_ms) == {150}  # PEXPIRE counts in milliseconds


def test_the_lock_is_taken_with_its_ttl(fake):
    """pack-ai-code-auditor-a3c2a3956b: a key set without one outlives a killed run and refuses every later run."""
    with locks.pipeline_lock("nightly", ttl_s=900):
        pass
    with locks.pipeline_lock("nightly"):
        pass
    assert fake.ttls == [900, 3600]


def test_a_killed_runs_lock_is_freed_by_its_token_and_no_other_is(fake):
    held = locks.pipeline_lock("nightly", token="run-1")
    held.__enter__()  # never exited: what a killed run leaves
    locks.release_lock("nightly", "run-2")
    assert fake.store["ai_audit_lock:nightly"] == b"run-1"
    locks.release_lock("nightly", "run-1")
    assert "ai_audit_lock:nightly" not in fake.store
    fake.fail_release = True
    locks.release_lock("nightly", "run-1")  # Redis down: logged, never raised


def test_slow_renewal_finishes_before_release_and_loss_check(fake, monkeypatch):
    """A stalled renewal lasting past the old 5s join timeout must finish before release/ensure_held."""
    extend_started = threading.Event()
    extend_done = threading.Event()
    events: list[str] = []
    lost_when_releasing: list[bool] = []
    lock_ref: list[locks.PipelineLock] = []
    orig_eval = fake.eval

    def slow_eval(script, numkeys, key, token, *args):
        if "pexpire" in script:
            fake.store[key] = b"other-run-token"
            extend_started.set()
            time.sleep(5.2)
            events.append("extend_done")
            extend_done.set()
            return 0
        if "del" in script:
            events.append("release")
            lost_when_releasing.append(lock_ref[0].lost.is_set())
        return orig_eval(script, numkeys, key, token, *args)

    monkeypatch.setattr(fake, "eval", slow_eval)
    try:
        with pytest.raises(locks.LockLostError):
            with locks.pipeline_lock("nightly", ttl_s=0.15) as lock:
                lock_ref.append(lock)
                assert extend_started.wait(2.0), "renewer never entered extend"
        assert events == ["extend_done", "release"]
        assert lost_when_releasing == [True]
        assert fake.store["ai_audit_lock:nightly"] == b"other-run-token"
    finally:
        extend_done.wait(2.0)


def test_unstoppable_heartbeat_marks_lock_lost_and_skips_release(fake, monkeypatch):
    """If the renewer cannot be joined, mark the lock lost, fail the run, and skip release."""
    monkeypatch.setattr(locks, "HEARTBEAT_JOIN_TIMEOUT_S", 0.1, raising=False)
    extend_started = threading.Event()
    unblock_extend = threading.Event()
    events: list[str] = []
    orig_eval = fake.eval

    def hung_eval(script, numkeys, key, token, *args):
        if "pexpire" in script:
            extend_started.set()
            unblock_extend.wait(10.0)
            return 1
        if "del" in script:
            events.append("release")
        return orig_eval(script, numkeys, key, token, *args)

    monkeypatch.setattr(fake, "eval", hung_eval)
    holder: list[locks.PipelineLock] = []
    try:
        with pytest.raises(locks.LockLostError):
            with locks.pipeline_lock("nightly", ttl_s=0.15) as lock:
                holder.append(lock)
                assert extend_started.wait(2.0), "renewer never entered extend"
        assert events == []
        assert holder[0].lost.is_set()
    finally:
        unblock_extend.set()


def test_lock_lost_before_release_fails_clean_body(fake):
    """Even if the lock is stolen before the next renewal tick, release returning 0 fails the run."""
    with pytest.raises(locks.LockLostError):
        with locks.pipeline_lock("nightly", ttl_s=3600):
            fake.store["ai_audit_lock:nightly"] = b"other-run-token"
    assert fake.store["ai_audit_lock:nightly"] == b"other-run-token"


def test_release_never_raises_whatever_redis_fails_with(monkeypatch):
    """``release_lock`` promises never to raise: a caller frees a killed run's lock in its ``finally`` and must
    still reach the DB finalization after it, so a failure the RedisError catch doesn't name stays inside."""
    class Broken:
        def eval(self, *a, **k):
            raise TimeoutError("socket read timed out")  # not a redis.RedisError

    monkeypatch.setattr(locks.redis, "from_url", lambda *a, **k: Broken())
    assert locks.release_lock("ecosystem-audit", "run-1") is None
