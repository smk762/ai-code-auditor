"""The pack loop (auditor/pack_loop.py): what it picks, in what order, and when it stops."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from auditor import pack_feedback, pack_loop

NOW = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)


def _index(out: Path, entries: list[dict]) -> None:
    (out / "agent_packs").mkdir(parents=True, exist_ok=True)
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))


def _e(pid: str, **kw) -> dict:
    return {"id": pid, "repo": "r", "kind": "nightly", "status": "open", "severity": "MEDIUM", "score": 0.5,
            "file_path": "/host/r/pkg/m.py", **kw}


def _checkout(tmp_path: Path) -> dict[str, Path]:
    co = tmp_path / "r"
    (co / "pkg").mkdir(parents=True, exist_ok=True)
    (co / "pyproject.toml").write_text("")
    return {"r": co}


def _select(out: Path, cos: dict[str, Path], fails: dict[str, int] | None = None, **kw):
    return pack_loop.select(out, now=NOW, checkout_map=cos, failed_attempts=lambda _o, pid: (fails or {}).get(pid, 0), **kw)


def test_most_severe_first_then_score(tmp_path):
    out = tmp_path / "out"
    _index(out, [_e("low", severity="LOW", score=0.9), _e("med-lo", score=0.2), _e("med-hi", score=0.8),
                 _e("crit", severity="CRITICAL", score=0.1)])
    picks, _ = _select(out, _checkout(tmp_path))
    assert [p.id for p in picks] == ["crit", "med-hi", "med-lo", "low"]


def test_claims_live_stale_and_with_pr(tmp_path):
    out = tmp_path / "out"
    old = (NOW - timedelta(days=8)).isoformat()
    fresh = (NOW - timedelta(days=1)).isoformat()
    _index(out, [_e("live", status="claimed", status_updated_at=fresh),
                 _e("stale", status="in_progress", status_updated_at=old),
                 _e("stale-pr", status="claimed", status_updated_at=old, draft_pr_url="https://x/pr/1"),
                 _e("done", status="resolved")])
    picks, _ = _select(out, _checkout(tmp_path))
    assert [(p.id, p.stale_claim) for p in picks] == [("stale", True)]


def test_skips_what_an_agent_cant_resolve(tmp_path):
    out = tmp_path / "out"
    _index(out, [_e("blocked"), _e("tried", status="unverified"), _e("harness", file_path="/host/r/config/autonomy.yaml"),
                 _e("guard", kind="class_guard"), _e("elsewhere", repo="nocheckout"), _e("world", kind="world_model"),
                 _e("ok")])
    pack_feedback.record(out, "blocked", category="blocked_by_env", message="needs a GPU runner here")
    cos = _checkout(tmp_path)
    picks, skipped = _select(out, cos, fails={"tried": 2})
    assert [p.id for p in picks] == ["ok"]
    why = {s["id"]: s["why"] for s in skipped}
    assert set(why) == {"blocked", "tried", "harness", "guard", "elsewhere"}
    assert "blocked_by_env" in why["blocked"] and "2 failed" in why["tried"]


def test_project_marker_in_a_subproject(tmp_path):
    out = tmp_path / "out"
    co = tmp_path / "mono"
    (co / "svc" / "src").mkdir(parents=True)
    (co / "docs").mkdir()
    (co / "svc" / "package.json").write_text("{}")
    _index(out, [_e("in-svc", repo="mono", file_path="/host/mono/svc/src/a.ts"),
                 _e("in-docs", repo="mono", file_path="/host/mono/docs/a.md")])
    picks, skipped = _select(out, {"mono": co})
    assert [p.id for p in picks] == ["in-svc"] and skipped[0]["id"] == "in-docs"


def _worker(costs: dict[str, float], hits: set[str]):
    def work(pick, **_kw):
        o = pack_loop.Outcome(pick=pick, started_at=NOW.isoformat(), cost_usd=costs.get(pick.id, 1.0))
        o.status_after = "resolved" if pick.id in hits else "open"
        return o
    return work


def _run(tmp_path, n: int, **kw):
    out = tmp_path / "out"
    _index(out, [_e(f"p{i}", score=1 - i / 100) for i in range(n)])
    kw.setdefault("limit", 10)
    kw.setdefault("budget_usd", 100)
    kw.setdefault("per_pack_usd", 5)
    import auditor.pack_loop as pl
    orig = pl.checkouts
    pl.checkouts = lambda: _checkout(tmp_path)
    try:
        return pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", **kw)
    finally:
        pl.checkouts = orig


def test_stops_before_a_session_that_could_pass_the_budget(tmp_path):
    rep = _run(tmp_path, 10, budget_usd=12, per_pack_usd=5, worker=_worker({}, {f"p{i}" for i in range(10)}))
    assert len(rep.outcomes) == 8 and rep.stopped.startswith("budget")  # $1 each: after 8, $8 + a $5 cap passes $12


def test_stops_after_consecutive_misses(tmp_path):
    rep = _run(tmp_path, 10, worker=_worker({}, {"p0"}))
    assert [o.pick.id for o in rep.outcomes] == ["p0", "p1", "p2", "p3"] and "in a row" in rep.stopped


def test_limit_and_report_lines(tmp_path):
    rep = _run(tmp_path, 5, limit=2, worker=_worker({}, {"p0", "p1", "p2"}))
    assert len(rep.outcomes) == 2 and rep.stopped == "limit of 2 packs"
    lines = (tmp_path / "out" / "pack_loop" / f"{NOW.date()}.jsonl").read_text().splitlines()
    assert [json.loads(x)["pick"]["id"] for x in lines] == ["p0", "p1"]
    assert json.loads((tmp_path / "out" / "pack_loop" / "LATEST.json").read_text())["spent"] == 2.0


def test_dry_run_spends_nothing(tmp_path):
    def boom(*_a, **_k):
        raise AssertionError("a dry run started a session")
    rep = _run(tmp_path, 3, dry_run=True, worker=boom)
    assert len(rep.picks) == 3 and not rep.outcomes


def test_a_give_up_is_a_decision_not_a_miss(tmp_path):
    def work(pick, **_kw):
        o = pack_loop.Outcome(pick=pick, started_at=NOW.isoformat(), cost_usd=0.4, status_after="wontfix")
        o.result_line = "RESULT: gave_up (the finding is wrong)"
        return o
    rep = _run(tmp_path, 6, worker=work)
    assert len(rep.outcomes) == 6 and rep.stopped == "no packs left to try"


def test_ids_pick_a_sample(tmp_path):
    out = tmp_path / "out"
    _index(out, [_e("a", severity="LOW"), _e("b"), _e("c", severity="HIGH")])
    picks, _ = _select(out, _checkout(tmp_path), ids=["a", "c"])
    assert [p.id for p in picks] == ["a", "c"]  # the sample's order, not severity


def test_recover_cleans_up_after_a_dead_run(tmp_path, monkeypatch):
    import subprocess

    def git(cwd, *a):
        subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)

    origin, co = tmp_path / "origin.git", tmp_path / "r"
    git(tmp_path, "init", "-q", "--bare", "-b", "dev", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(co))
    git(co, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    git(co, "push", "-q", "origin", "HEAD:dev")
    git(co, "fetch", "-q", "origin")
    for slug in ("r-dead", "r-busy"):
        git(co, "worktree", "add", "-q", str(tmp_path / f"r-pl-{slug}"), "-b", f"fix/pack-loop-{slug}", "origin/dev")
    (tmp_path / "r-pl-r-busy" / "wip.py").write_text("x = 1\n")  # work in it: left for a person

    released = []

    class FakeApi(pack_loop.Api):
        def release(self, pack_id, current, note):
            released.append((pack_id, current))

    monkeypatch.setattr(pack_loop, "pr_for", lambda *_a: "")
    monkeypatch.setattr("auditor.agent_pack.load_pack", lambda _o, pid: {"status": "claimed"})
    done = pack_loop.recover(tmp_path / "out", FakeApi("http://x", "t"), {"r": co})
    assert done == ["r: fix/pack-loop-r-dead"] and released == [("pack-r-dead", "claimed")]
    assert not (tmp_path / "r-pl-r-dead").exists() and (tmp_path / "r-pl-r-busy").exists()


def test_no_index_is_an_error_not_an_empty_queue(tmp_path):
    import pytest

    with pytest.raises(FileNotFoundError, match="no pack index"):
        pack_loop.run(tmp_path / "nowhere", api=pack_loop.Api("http://x", "t"), binary="claude", limit=1,
                      budget_usd=1, per_pack_usd=1, dry_run=True)
