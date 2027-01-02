"""Which validation starts now (auditor/validate_slots.py), and the route that asks."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from auditor import api_app, audit_api, validate_slots
from auditor.validate_slots import Slots


@pytest.fixture
def two_and_one(set_limits) -> None:
    set_limits({"validate.max_concurrent": 2, "validate.repo_floor_slots": 1})


def test_a_burst_leaves_a_slot_for_a_repo_with_none_running(two_and_one) -> None:
    s = Slots()
    assert s.take("busy") and s.take("busy")  # one repo may run several at once
    assert not s.take("busy")                 # the floor is not more room for the burst
    assert s.take("idle") and s.running() == 3


def test_the_floor_is_a_hard_ceiling(two_and_one) -> None:
    s = Slots()
    assert all(s.take(r) for r in ("busy", "busy", "a"))
    assert not s.take("b")


def test_a_floor_run_counts_towards_the_limit_once_the_burst_ends(two_and_one) -> None:
    s = Slots()
    assert all(s.take(r) for r in ("busy", "busy", "a"))
    s.give("busy")
    assert not s.take("busy")  # a and busy run: two, the limit
    s.give("a")
    assert s.take("busy") and s.running() == 2


def test_a_repo_has_its_floor_back_when_its_run_ends(two_and_one) -> None:
    s = Slots()
    assert all(s.take(r) for r in ("busy", "busy", "a"))
    s.give("a")
    assert s.take("a")


def test_a_body_that_names_no_repo_gets_no_floor(two_and_one) -> None:
    s = Slots()
    assert s.take("busy") and s.take("busy") and not s.take("")


def test_the_floor_is_off_by_default(set_limits) -> None:
    set_limits({"validate.max_concurrent": 1})
    s = Slots()
    assert s.take("busy") and not s.take("idle")


def test_starts_at_the_same_moment_never_pass_the_ceiling(set_limits) -> None:
    set_limits({"validate.max_concurrent": 3, "validate.repo_floor_slots": 2})
    s, gate = Slots(), threading.Barrier(16)

    def go(i: int) -> bool:
        gate.wait(10)
        return s.take(f"r{i % 8}")

    with ThreadPoolExecutor(16) as pool:
        assert sum(pool.map(go, range(16))) == s.running() == 5


@pytest.mark.parametrize("path", ["/audit/validate_patch", "/audit/validate"])
def test_the_route_starts_an_idle_repo_and_refuses_the_busy_one(path: str, monkeypatch, set_limits) -> None:
    set_limits({"validate.max_concurrent": 1, "validate.repo_floor_slots": 1})
    monkeypatch.setattr(validate_slots, "SLOTS", Slots())
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    started, release = threading.Event(), threading.Event()

    def body(request):
        if request.repo == "busy":
            started.set()
            release.wait(10)
        return audit_api.JSONResponse({"ok": True})

    route = next(r for r in api_app.app.routes if getattr(r, "path", "") == path)
    monkeypatch.setattr(route.dependant, "call", body)
    client = TestClient(api_app.app)

    def post(repo: str) -> int:
        return client.post(path, json={"repo": repo, "patch": "p"}).status_code

    first = threading.Thread(target=post, args=("busy",))
    first.start()
    try:
        assert started.wait(5)
        assert (post("busy"), post("idle")) == (429, 200)
        assert client.post(path, content=b"{", headers={"content-type": "application/json"}).status_code == 422
    finally:
        release.set()
        first.join(10)
    assert validate_slots.SLOTS.running() == 0  # every slot came back, the bad body's too
