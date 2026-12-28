from __future__ import annotations

from contextlib import contextmanager
import logging
import threading
import time
import uuid

import redis
from redis.exceptions import RedisError

from auditor.settings import get_settings

logger = logging.getLogger(__name__)

# Compare-and-act runs inside Redis so the token check and the write are one atomic step: a
# lock that expired and was re-acquired by another run between a GET and a DEL/PEXPIRE is never
# touched. It also keeps the token comparison out of Python.
_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_EXTEND_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end"
)


class LockLostError(RuntimeError):
    """The pipeline lock expired or was taken by another run while this run held it."""


class PipelineLock:
    """What ``pipeline_lock`` yields: the body can see whether it still holds the lock.

    ``lost`` is set by the renewal thread once the lock is gone. Bodies must call ``ensure_held()``
    between stages and before a step that must not run concurrently (e.g. writing findings); it
    raises ``LockLostError``. Nothing interrupts a body that never calls it.
    A body that finishes after losing the lock also raises ``LockLostError`` on exit, so the run
    is never reported as an exclusive success.
    """

    def __init__(self, name: str):
        self.name = name
        self.lost = threading.Event()

    def ensure_held(self) -> None:
        if self.lost.is_set():
            raise LockLostError(
                f"Pipeline lock {self.name!r} was lost (expired or taken by another run); "
                "this run no longer holds exclusivity.")


def _renew_until_stopped(
    client, key: str, token: str, ttl_s: int, stop: threading.Event, lock_name: str,
    lost: threading.Event | None = None,
) -> None:
    """Keep extending the lock's TTL while the body runs, and set *lost* once it is gone.

    Gone means the extend script found another token (expired and re-acquired, or deleted), or
    Redis errors lasted a whole TTL since the last successful extend, so the key has expired.
    """
    interval = max(ttl_s / 3, 0.05)
    last_ok = time.monotonic()
    while not stop.wait(interval):
        try:
            extended = client.eval(_EXTEND_SCRIPT, 1, key, token, int(ttl_s * 1000))
        except RedisError as exc:
            if time.monotonic() - last_ok < ttl_s:
                logger.warning("Pipeline lock %r: could not extend TTL (%s); retrying.", lock_name, exc)
                continue
            extended = 0
        if not extended:
            logger.error(
                "Pipeline lock %r was lost (expired or taken by another run); "
                "this run no longer holds exclusivity.",
                lock_name,
            )
            if lost is not None:
                lost.set()
            return
        last_ok = time.monotonic()


def lock_key(lock_name: str) -> str:
    """The Redis key: one per lock name, per audit profile (the default profile's keys are unchanged), so a
    profile's run never blocks or releases the suite's (``auditor/profile.py``)."""
    from auditor.profile import name

    prof = name()
    return f"ai_audit_lock:profile:{prof}:{lock_name}" if prof else f"ai_audit_lock:{lock_name}"


_SOCKET_CONNECT_TIMEOUT_S = 10
_SOCKET_TIMEOUT_S = 30
# Outlast a single stalled Redis renewal (connect + read timeout) plus margin so an in-flight
# refresh finishes and reports lock loss before release/ensure_held run.
HEARTBEAT_JOIN_TIMEOUT_S = _SOCKET_CONNECT_TIMEOUT_S + _SOCKET_TIMEOUT_S + 5


def _client():
    # Avoid multi-minute TCP hangs when Redis host is down or unroutable.
    return redis.from_url(
        get_settings().redis_url,
        socket_connect_timeout=_SOCKET_CONNECT_TIMEOUT_S,
        socket_timeout=_SOCKET_TIMEOUT_S,
    )


def release_lock(lock_name: str, token: str) -> None:
    """Free the lock taken with *token* by a run that can't do it itself: it was killed, or never learned that it got
    the lock. Left alone, the key refuses every run until its TTL ends. A lock held with another token is not touched.
    Never raises."""
    try:
        if _client().eval(_RELEASE_SCRIPT, 1, lock_key(lock_name), token):
            logger.info("Pipeline lock %r released for a run that no longer holds it.", lock_name)
    except Exception as exc:  # noqa: BLE001 — a caller in a finally must still reach its own finalization
        logger.exception("Pipeline lock %r: release failed (%s); TTL will clear it.", lock_name, exc)


@contextmanager
def pipeline_lock(lock_name: str, ttl_s: int = 3600, token: str = ""):
    """Hold the lock for the body. *token* marks it as this run's (default: a new random one); a caller that may
    have to kill the run passes one it knows, so it can :func:`release_lock` afterwards."""
    settings = get_settings()
    token = token or str(uuid.uuid4())
    try:
        client = _client()
        key = lock_key(lock_name)
        acquired = client.set(key, token, nx=True, ex=ttl_s)
        if not acquired:
            raise RuntimeError(f"Another pipeline run holds lock: {lock_name}")
        logger.info("Pipeline lock %r acquired in Redis.", lock_name)
    except RedisError as exc:
        # Redis may have taken the key and only its reply been lost: nobody would release it before its TTL ends.
        release_lock(lock_name, token)
        if settings.redis_lock_required:
            raise
        logger.warning(
            "Pipeline lock: Redis error (%s) — continuing without distributed lock. "
            "To require Redis, set REDIS_LOCK_REQUIRED=1.",
            exc,
        )
        # Graceful fallback in local/test environments without Redis.
        yield PipelineLock(lock_name)
        return
    handle = PipelineLock(lock_name)
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_renew_until_stopped,
        args=(client, key, token, ttl_s, stop, lock_name, handle.lost),
        name=f"pipeline-lock-{lock_name}",
        daemon=True,
    )
    heartbeat.start()
    body_ok = False
    try:
        yield handle
        body_ok = True
    finally:
        stop.set()
        heartbeat.join(timeout=HEARTBEAT_JOIN_TIMEOUT_S)
        if heartbeat.is_alive():
            # The renewer is still blocked (e.g. a hung Redis call): we cannot confirm exclusivity,
            # and running the release script now would race an in-flight refresh.
            logger.error(
                "Pipeline lock %r: renewal thread did not exit within %ss; "
                "treating lock as lost and skipping release (TTL will clear it).",
                lock_name,
                HEARTBEAT_JOIN_TIMEOUT_S,
            )
            handle.lost.set()
        else:
            try:
                released = client.eval(_RELEASE_SCRIPT, 1, key, token)
            except RedisError as exc:
                # Never let a release blip replace the body's own outcome; the TTL clears the key.
                logger.warning("Pipeline lock %r: release failed (%s); TTL will clear it.", lock_name, exc)
            else:
                if not released and not handle.lost.is_set():
                    logger.error(
                        "Pipeline lock %r was lost before release (expired or taken by another run); "
                        "this run no longer holds exclusivity.",
                        lock_name,
                    )
                    handle.lost.set()
    if body_ok:
        # A body that ran on without exclusivity is not a clean run; a body exception wins.
        handle.ensure_held()
