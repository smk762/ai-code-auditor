"""pack_loop.run with several sessions at once: they overlap, and every cap holds while they do."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from auditor import pack_loop

GROK, HELIUM, SONNET = "xai/grok-4.7", "gemini/gemini-helium", pack_loop.SONNET
MODELS = {"x": GROK, "g": HELIUM, "c": SONNET}  # by a pack id's first letter


class Sessions:
    """A worker that records what ran beside what. Each session lasts *hold_s*."""

    def __init__(self, usd: float = 0.1, hold_s: float = 0.05, boom: str = "", miss: str = ""):
        self.usd, self.hold_s, self.boom, self.miss = usd, hold_s, boom, miss
        self.lock, self.now, self.peak = threading.Lock(), {}, 0
        self.peak_by: Counter[str] = Counter()
        self.files: list[list[str]] = []
        self.caps: dict[str, float] = {}

    def __call__(self, pick, *, budget_usd, **_kw):
        model = MODELS[pick.id[0]]
        with self.lock:
            self.now[pick.id] = (model, pick.file_path)
            self.caps[pick.id] = budget_usd
            self.peak = max(self.peak, len(self.now))
            for m, n in Counter(m for m, _ in self.now.values()).items():
                self.peak_by[m] = max(self.peak_by[m], n)
            self.files.append([f for _, f in self.now.values()])
        time.sleep(self.hold_s)
        with self.lock:
            del self.now[pick.id]
        if pick.id == self.boom:
            raise RuntimeError("boom")
        o = pack_loop.Outcome(pick=pick, started_at=datetime.now(UTC).isoformat(), model=model, cost_usd=self.usd)
        o.status_after = "open" if model == self.miss else "resolved"
        o.is_error = model == self.miss
        return o


@pytest.fixture
def loop(tmp_path: Path, monkeypatch):
    def go(ids: list[str], worker, files: dict[str, str] | None = None, **kw):
        out = tmp_path / "out"
        (out / "agent_packs").mkdir(parents=True, exist_ok=True)
        (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": [{"id": i} for i in ids]}))
        picks = [pack_loop.Pick(i, "r", "MEDIUM", 1.0, "open", str(tmp_path), file_path=(files or {}).get(i, f"{i}.py"))
                 for i in ids]
        monkeypatch.setattr(pack_loop, "select", lambda *_a, **_k: (picks, []))
        monkeypatch.setattr(pack_loop, "route", lambda p, **_k: pack_loop.Route(MODELS[p.id[0]], "t", "", "cmp"))
        monkeypatch.setattr(pack_loop, "premint", lambda agents: None)
        monkeypatch.setattr(pack_loop, "reserving", lambda w: w)
        # parallel is not filled in: a caller that omits it exercises run's own default (one at a time).
        args = {"limit": None, "budget_usd": 100, "per_pack_usd": 3, "provider_budgets": {"xai": 50, "gemini": 50},
                "per_provider": 2, "month_left": lambda: 100.0, "holds": lambda *_a: "",
                "sync": lambda _r: "", "ci": lambda *_a, **_k: [], "recover_map": {}} | kw
        return pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", worker=worker, **args)
    return go


def _ids(rep) -> set[str]:
    return {o.pick.id for o in rep.outcomes}


def test_three_run_at_once_in_one_repo_and_no_provider_has_more_than_its_share(loop):
    w = Sessions()
    ids = [f"x{i}" for i in range(6)] + [f"g{i}" for i in range(6)]  # every Grok pack ranks above every Gemini one
    rep = loop(ids, w, parallel=3)
    assert _ids(rep) == set(ids) and len(rep.outcomes) == len(ids)
    assert w.peak == 3 and w.peak_by[GROK] == 2 and w.peak_by[HELIUM] <= 2
    assert rep.stopped == "no packs left to try"


def test_one_at_a_time_is_the_default_and_keeps_the_order(loop):
    # hold long enough that a parallel default above 1 would overlap and lift the peak
    w = Sessions(hold_s=0.1)
    rep = loop(["x1", "g1", "x2"], w)
    assert w.peak == 1 and [o.pick.id for o in rep.outcomes] == ["x1", "g1", "x2"]


def test_two_packs_on_one_file_never_run_together(loop):
    w = Sessions()
    rep = loop(["x1", "g1", "c1"], w, parallel=3, files={"x1": "same.py", "g1": "/host/r/same.py", "c1": "other.py"})
    assert len(rep.outcomes) == 3 and all(sum(x.endswith("same.py") for x in f) <= 1 for f in w.files) and w.peak == 2


def test_a_running_sessions_whole_cap_counts_as_spent(loop):
    # $4 of Grok: the first session may spend 3, so the second gets the 1 left, and a third waits for what comes back
    w = Sessions(usd=1.0)
    rep = loop(["x1", "x2", "x3", "x4", "x5", "x6"], w, parallel=3, provider_budgets={"xai": 4})
    assert w.caps["x1"] == 3 and w.caps["x2"] == 1
    assert rep.spent == 4 and len(rep.outcomes) == 4 and "xai: budget" in rep.stopped


def test_claudes_budget_holds_while_two_sessions_run(loop):
    w = Sessions(usd=3.0)
    rep = loop(["c1", "c2", "c3", "c4"], w, parallel=3, budget_usd=7)
    assert len(rep.outcomes) == 2 and rep.spent == 6 and rep.stopped.startswith("budget")


def test_a_month_hold_refused_beside_a_running_session_is_tried_again(loop):
    # the month's lane looked free, but the first session's hold took it: the second waits, Claude's night goes on
    w, refused = Sessions(hold_s=0.1), []

    def worker(pick, **kw):
        if pick.id == "c2" and not refused:
            refused.append(pick.id)
            raise pack_loop.NotStarted("month_budget", "held by c1")
        return w(pick, **kw)

    rep = loop(["c1", "c2", "c3"], worker, parallel=3)
    assert refused and _ids(rep) == {"c1", "c2", "c3"} and rep.stopped == "no packs left to try"


def test_a_fetch_that_lost_a_ref_to_another_sessions_push_is_tried_once_more(tmp_path, monkeypatch):
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True)

    git("init", "-q", "-b", "dev", "origin")
    git("-C", "origin", "commit", "-q", "--allow-empty", "-m", "base")
    git("clone", "-q", "origin", "r")
    real, fetches = subprocess.run, []

    def run(cmd, *args, **kw):
        if "fetch" in cmd:
            fetches.append(cmd)
            if len(fetches) == 1:
                raise subprocess.CalledProcessError(1, cmd, stderr="cannot lock ref")
        return real(cmd, *args, **kw)

    monkeypatch.setattr(pack_loop.subprocess, "run", run)
    path, branch = pack_loop.make_worktree(tmp_path / "r", "pack-r-1")
    assert path.is_dir() and branch == "fix/pack-loop-r-1" and len(fetches) == 2


def test_the_severity_cap_and_the_run_limit_count_running_sessions(loop):
    ids = [f"x{i}" for i in range(6)]
    assert len(loop(ids, Sessions(), parallel=3, per_severity={"xai": 3}).outcomes) == 3
    rep = loop(ids, Sessions(), parallel=3, limit=3)
    assert len(rep.outcomes) == 3 and rep.stopped == "limit of 3 packs"


def test_a_failing_provider_ends_its_night_and_the_other_goes_on(loop):
    rep = loop([f"x{i}" for i in range(9)] + [f"g{i}" for i in range(4)], Sessions(miss=GROK), parallel=3)
    by = Counter(o.model for o in rep.outcomes)
    assert 3 <= by[GROK] <= 4 and by[HELIUM] == 4  # one more may have been running when the third miss came in
    assert "in a row" in rep.stopped


def test_the_deadline_starts_nothing_new_and_books_what_was_running(loop, tmp_path):
    ids = [f"x{i}" for i in range(20)] + [f"g{i}" for i in range(20)]
    rep = loop(ids, Sessions(hold_s=0.2), parallel=3, deadline=datetime.now(UTC) + timedelta(seconds=0.3))
    assert rep.stopped == "deadline" and 3 <= len(rep.outcomes) < 12
    skips = [json.loads(ln) for f in (tmp_path / "out" / pack_loop.REPORT_DIR).glob("skips-*") for ln in f.open()]
    left = {p for row in skips for s in row["skips"] if s["reason"] == "not_reached" for p in s["packs"]}
    assert left == set(ids) - _ids(rep)  # a pick held back when the run stopped was never reached


def test_a_session_that_raises_lets_the_others_finish_and_be_booked(loop, tmp_path):
    w = Sessions(boom="x1", hold_s=0.1)
    with pytest.raises(RuntimeError, match="boom"):
        loop(["x1", "g1", "c1", "x2"], w, parallel=3)
    rows = [json.loads(ln) for f in (tmp_path / "out" / pack_loop.REPORT_DIR).glob("20*.jsonl") for ln in f.open()]
    assert {r["pick"]["id"] for r in rows} >= {"g1", "c1"} and not w.now


def test_the_checked_in_numbers_leave_validation_slots_free():
    raw = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "limits.yaml").read_text())
    total, each = raw["pack_loop"]["night_sessions"], raw["pack_loop"]["night_sessions_per_provider"]
    assert 1 <= each < total <= raw["validate"]["max_concurrent"] - 2  # room for revalidate and a person


def test_a_run_asked_to_stop_books_its_running_sessions_and_ends_as_any_other(loop, tmp_path):
    w, asked, ci = Sessions(hold_s=0.1), threading.Event(), []

    def worker(pick, **kw):
        o = w(pick, **kw)
        o.pr_url = "https://example.invalid/pr/1"
        asked.set()
        return o

    rep = loop(["x1", "g1", "x2", "g2", "x3", "g3"], worker, parallel=3, stopping=asked.is_set,
               ci=lambda *_a, **kw: ci.append(kw["stopping"]()) or [])
    assert {"x1", "g1"} <= _ids(rep) < {"x1", "g1", "x2", "g2", "x3", "g3"} and rep.stopped == pack_loop.STOPPED
    assert ci == [False]  # the pass before the sessions; the one after would wait for checks, and is left to the next run
    latest = json.loads((tmp_path / "out" / pack_loop.REPORT_DIR / "LATEST.json").read_text())
    assert latest["stopped"] == pack_loop.STOPPED and len(latest["outcomes"]) == len(rep.outcomes)


def test_a_stop_asked_during_the_pre_flight_starts_no_session(loop):
    asked = threading.Event()
    rep = loop(["x1", "g1"], Sessions(), parallel=3, stopping=asked.is_set, holds=lambda *_a: asked.set() or "")
    assert not rep.outcomes and rep.stopped == pack_loop.STOPPED


def test_one_interrupt_asks_the_nightly_loop_to_stop_and_a_second_stops_it():
    import os
    import signal

    import cli

    before = signal.getsignal(signal.SIGINT)
    with pytest.raises(KeyboardInterrupt), cli.stop_on_interrupt() as stopping:
        assert not stopping()
        os.kill(os.getpid(), signal.SIGINT)
        assert stopping()
        os.kill(os.getpid(), signal.SIGINT)
    assert signal.getsignal(signal.SIGINT) is before


def test_off_the_main_thread_no_handler_is_set_and_no_stop_is_asked():
    import signal

    import cli

    seen: dict[str, bool] = {}

    def run() -> None:
        with cli.stop_on_interrupt() as stopping:
            seen["stopping"] = stopping()

    before = signal.getsignal(signal.SIGINT)
    worker = threading.Thread(target=run)
    worker.start()
    worker.join()
    assert seen == {"stopping": False}
    assert signal.getsignal(signal.SIGINT) is before


def test_a_sigint_handler_python_did_not_install_is_restored_as_the_default(monkeypatch):
    import signal

    import cli

    real_signal = signal.signal
    original = signal.getsignal(signal.SIGINT)
    calls: list[object] = []

    def fake_signal(sig, handler):
        calls.append(handler)
        return None if len(calls) == 1 else real_signal(sig, handler)

    monkeypatch.setattr(signal, "signal", fake_signal)
    try:
        with cli.stop_on_interrupt() as stopping:
            assert stopping() is False
    finally:
        real_signal(signal.SIGINT, original)
    assert calls[-1] == signal.SIG_DFL
