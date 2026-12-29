"""The weekly bughunt pass (conductor/weekly_hunt.py): picks the repos that changed most, runs the loop on
its own model, budget and lane, and counts each finding new or already known."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor.agent_pack import index_path
from conductor import hunter_loop, rotation, weekly_hunt
from conductor.missions import WorkerResult


def _repos(tmp_path: Path, *names: str) -> list[SimpleNamespace]:
    out = []
    for n in names:
        (tmp_path / "m" / n).mkdir(parents=True, exist_ok=True)
        out.append(SimpleNamespace(name=n, path=str(tmp_path / "m" / n), allow_outside_models=n != "closed"))
    return out


def test_the_most_changed_repos_go_first_then_the_longest_unreached(tmp_path: Path):
    repos = _repos(tmp_path, "a", "b", "c", "d")
    changes = {"a": 0, "b": 9, "c": 0, "d": 3}
    state = {"a": {"hunted_at": "2026-11-30"}, "c": {"hunted_at": "2026-11-01"}}
    assert [r.name for r in weekly_hunt.pick(repos, changes, state, 3)] == ["b", "d", "c"]


def test_a_finding_near_an_open_pack_on_the_same_file_is_known():
    index = [
        {"repo": "a", "file_path": "src/x.py", "line": 40, "status": "open"},
        {"repo": "a", "file_path": "src/y.py", "line": 5, "status": "resolved"},
        {"repo": "b", "file_path": "src/z.py", "line": 5, "status": "open"},
    ]
    assert weekly_hunt.known_or_new({"file": "src/x.py", "line": 47}, "a", index) == "known"
    assert weekly_hunt.known_or_new({"file": "./src/x.py", "line": 70}, "a", index) == "new"
    assert weekly_hunt.known_or_new({"file": "src/y.py", "line": 5}, "a", index) == "new"  # that pack is closed
    assert weekly_hunt.known_or_new({"file": "src/z.py", "line": 5}, "a", index) == "new"  # another repo's


def test_a_finding_is_known_by_an_open_pack_that_carries_the_mirrors_absolute_path():
    index = [{"repo": "a", "file_path": "/home/x/mirrors/a/src/x.py", "line": 40, "status": "open"},
             {"repo": "a", "file_path": "/home/x/mirrors/a/.github/ci.yml", "line": 3, "status": "open"}]
    assert weekly_hunt.known_or_new({"file": "src/x.py", "line": 47}, "a", index) == "known"
    assert weekly_hunt.known_or_new({"file": "/home/y/mirrors/a/src/x.py", "line": 47}, "a", index) == "known"
    assert weekly_hunt.known_or_new({"file": ".github/ci.yml", "line": 3}, "a", index) == "known"
    assert weekly_hunt.known_or_new({"file": "src/x.py", "line": 70}, "a", index) == "new"
    assert weekly_hunt.known_or_new({"file": "x.py", "line": 40}, "a", index) == "new"  # another file of that name


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repos: list[SimpleNamespace]) -> Path:
    import auditor.config as ac
    import conductor.publish as pub

    out = tmp_path / "out"
    index_path(out).parent.mkdir(parents=True)
    index_path(out).write_text(json.dumps({"packs": [
        {"repo": "b", "file_path": "b.py", "line": 10, "status": "open"}]}), encoding="utf-8")
    monkeypatch.setattr(ac, "load_ecosystem_config", lambda *a, **k: SimpleNamespace(output_dir=str(out), repos=repos))
    monkeypatch.setattr(pub, "public_base_url", lambda: "")
    monkeypatch.setattr(weekly_hunt, "commits_since", lambda p, d: {"a": 1, "b": 5, "c": 0}[Path(p).name])
    monkeypatch.setattr(rotation, "head_sha", lambda p: "sha-" + Path(p).name)
    monkeypatch.delenv("AI_AUDIT_WEEKLY_HUNT_MODEL", raising=False)
    monkeypatch.delenv("AI_AUDIT_WEEKLY_HUNT_EFFORT", raising=False)
    return out


def test_a_run_uses_its_own_model_budget_and_lane_and_logs_new_vs_known(monkeypatch: pytest.MonkeyPatch,
                                                                        tmp_path: Path, caplog):
    repos = _repos(tmp_path, "a", "b", "c")
    out = _env(monkeypatch, tmp_path, repos)
    monkeypatch.setenv("AI_AUDIT_WEEKLY_HUNT_MODEL", "claude-opus-5-6")
    seen: list[dict[str, Any]] = []

    def fake_loop(task, **kw):
        seen.append({"repo": task.repo, "mission": task.mission, **kw})
        findings = [{"file": "b.py", "line": 12, "title": "t"}, {"file": "b.py", "line": 90, "title": "u"}] \
            if task.repo == "b" else []
        r = WorkerResult(task_id=task.id, status="COMPLETED", summary="s", findings=findings)
        r.trace = {"cost_usd": 0.5}
        return r

    monkeypatch.setattr(hunter_loop, "run_tool_loop", fake_loop)
    emitted: list[Any] = []
    s = weekly_hunt.run_weekly(repos=2, emit=lambda **kw: emitted.append(kw))

    assert s["repos"] == ["b", "a"]
    assert [x["repo"] for x in seen] == ["b", "a"] and {x["mission"] for x in seen} == {"bughunt"}
    assert {x["model"] for x in seen} == {"claude-opus-5-6"}
    assert {x["lane"] for x in seen} == {"hunter_weekly"}
    assert {x["budget"].max_turns for x in seen} == {weekly_hunt.MAX_TURNS} and weekly_hunt.MAX_TURNS > 12
    assert (s["findings"], s["known"], s["new"], s["cost_usd"], s["new_per_usd"]) == (2, 1, 1, 1.0, 1.0)
    assert len(emitted) == 1 and [t.repo for t in emitted[0]["tasks"]] == ["b", "a"]
    logged = [json.loads(x) for x in (out / "conductor" / "weekly_hunt.jsonl").read_text().splitlines()]
    assert logged[-1]["run_id"] == s["run_id"]
    # the run's own record says what pinned it to one model, and so does the unit's log
    assert logged[-1]["pinned_by"] == "AI_AUDIT_WEEKLY_HUNT_MODEL" and logged[-1]["mix"] == ""
    assert "the finders mix is off" in logged[-1]["source"]
    assert any("AI_AUDIT_WEEKLY_HUNT_MODEL (the finders mix is off)" in r.getMessage() for r in caplog.records)
    assert set(rotation.load(out, weekly_hunt.ROTATION)) == {"a", "b"}
    assert rotation.load(out) == {}  # the nightly rotation is its own


def test_a_dry_run_calls_nothing_and_a_failed_repo_keeps_its_place(monkeypatch: pytest.MonkeyPatch,
                                                                   tmp_path: Path):
    repos = _repos(tmp_path, "a", "b", "c")
    out = _env(monkeypatch, tmp_path, repos)
    monkeypatch.setattr(hunter_loop, "run_tool_loop", lambda *a, **k: (_ for _ in ()).throw(AssertionError("call")))
    s = weekly_hunt.run_weekly(dry_run=True, repos=2)
    assert s["repos"] == ["b", "a"] and "cost_usd" not in s

    def boom(task, **kw):
        raise RuntimeError("budget spent")

    monkeypatch.setattr(hunter_loop, "run_tool_loop", boom)
    s = weekly_hunt.run_weekly(repos=1, emit=lambda **kw: None)
    assert s["statuses"] == {"b-bughunt-001": "FAILED"}
    assert rotation.load(out, weekly_hunt.ROTATION) == {}


def test_a_non_list_index_payload_is_an_empty_index_not_a_crash(monkeypatch: pytest.MonkeyPatch,
                                                               tmp_path: Path):
    """INDEX.json from the pack index (a number, bool, or {"packs": <non-list>}) must not crash the weekly pass."""
    repos = _repos(tmp_path, "a", "b", "c")
    out = _env(monkeypatch, tmp_path, repos)

    def fake_loop(task, **kw):
        # b.py:12 would be known if the open pack at b.py:10 were loaded; a bad index must count it new.
        findings = [{"file": "b.py", "line": 12, "title": "t"}] if task.repo == "b" else []
        r = WorkerResult(task_id=task.id, status="COMPLETED", summary="s", findings=findings)
        r.trace = {"cost_usd": 0.5}
        return r

    monkeypatch.setattr(hunter_loop, "run_tool_loop", fake_loop)
    for payload in (b"5", b"true", b'{"packs": 5}', b'{"packs": true}', b'{"packs": [', b"\xff"):
        index_path(out).write_bytes(payload)
        s = weekly_hunt.run_weekly(repos=1, emit=lambda **kw: None)
        assert s["repos"] == ["b"]
        assert (s["findings"], s["known"], s["new"]) == (1, 0, 1)


def test_a_suspended_repo_is_not_hunted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from auditor import suspension

    repos = _repos(tmp_path, "a", "b", "c")
    _env(monkeypatch, tmp_path, repos)
    monkeypatch.setattr(suspension, "covering",
                        lambda repo, path, agent, output_dir=None: {"id": "s1", "reason": "r"} if repo == "b" else None)
    assert weekly_hunt.run_weekly(dry_run=True, repos=2)["repos"] == ["a", "c"]


# ── on a mix (#1636) ─────────────────────────────────────────────────────────

REAL_LOOP = hunter_loop.run_tool_loop
MIX = ("claude-opus-5-5", "claude-opus-5-6", "grok-4.7", "gemini-4-neon", "gemini-helium", "claude-sonnet-5-5",
       "claude-sonnet-5-6")


def _weeks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, names: list[str], n: int,
           fails: tuple[str, ...] = (), out: dict[str, str] | None = None,
           asked: list[tuple[str, str]] | None = None) -> list[dict[str, Any]]:
    out, asked = out or {}, [] if asked is None else asked
    _env(monkeypatch, tmp_path, _repos(tmp_path, *names))
    monkeypatch.setattr(weekly_hunt, "commits_since", lambda p, d: 1)

    def loop(task: Any, *, model: str, effort: str, **kw: Any) -> WorkerResult:
        r = WorkerResult(task_id=task.id, status="FAILED" if model in fails else "COMPLETED", summary="s",
                         findings=[{"file": "b.py", "line": 5, "title": f"t {model}", "severity": "LOW"}])
        r.trace = {"cost_usd": 0.5, "model": model, "effort": effort}
        asked.append((task.id, model))
        if model in out:
            r.status, r.findings, r.trace["cost_usd"], r.trace["out"] = "FAILED", [], 0.0, out[model]
        return r

    monkeypatch.setattr(hunter_loop, "run_tool_loop", loop)
    return [weekly_hunt.run_weekly(repos=6, emit=lambda **kw: None) for _ in range(n)]


def test_every_model_hunts_once_before_any_hunts_twice(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    weeks = _weeks(monkeypatch, tmp_path, list("abcdef"), 7)
    order = [d["model"] for w in weeks for d in w["deals"]]
    assert len(order) == 42
    for i in range(0, 42, 7):
        assert sorted(order[i:i + 7]) == sorted(MIX), i
    assert {w["pinned_by"] for w in weeks} == {""}
    assert {w["mix"] for w in weeks} == {"finders"} and {w["effort"] for w in weeks} == {"medium"}


def test_a_closed_repo_is_hunted_by_claude_and_a_task_that_failed_stays_failed(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    weeks = _weeks(monkeypatch, tmp_path, [*"abcde", "closed"], 4, fails=("grok-4.7",))
    deals = [d for w in weeks for d in w["deals"]]
    closed = [d for d in deals if d["repo"] == "closed"]
    assert len(closed) == 4 and all(d["model"].startswith("claude") and not d["opted_in"] for d in closed)
    assert all(d["opted_in"] for d in deals if d["repo"] != "closed")
    # Grok fails every time: its turns count, so it never piles up a week's tasks, and each stays failed.
    turns = {m: sum(d["model"] == m for d in deals) for m in MIX}
    assert min(turns.values()) <= turns["grok-4.7"] <= min(turns.values()) + 1, turns
    for w in weeks:
        failed = [d["task"] for d in w["deals"] if d["model"] == "grok-4.7"]
        assert [t for t, s in w["statuses"].items() if s == "FAILED"] == failed
        assert all(d["model"] == d["first"] and d["reason"] == "" for d in w["deals"])


def test_a_model_that_is_out_passes_its_task_on_and_the_record_says_so(monkeypatch: pytest.MonkeyPatch,
                                                                       tmp_path: Path):
    out = {"grok-4.7": "exhausted", "claude-opus-5-5": "offline", "gemini-helium": "offline"}
    asked: list[tuple[str, str]] = []
    weeks = _weeks(monkeypatch, tmp_path, [*"abcde", "closed"], 7, out=out, asked=asked)
    deals = [d for w in weeks for d in w["deals"]]
    moved = [d for d in deals if d["first"] in out]
    assert {d["first"] for d in moved} == set(out)
    for d in deals:
        assert d["reason"] == out.get(d["first"], "") and (d["model"] != d["first"]) == bool(d["reason"])
        assert d["model"] not in out and d["cost_usd"] == 0.5
    assert all(d["model"].startswith("claude") for d in deals if d["repo"] == "closed")
    assert {s for w in weeks for s in w["statuses"].values()} == {"COMPLETED"}
    # one that is out is asked once a week, and its turns still count as its own
    for m in out:
        assert sum(x == m for _, x in asked) <= 7
    turns = [sum(d["first"] == m for d in deals) for m in MIX]
    assert max(turns) - min(turns) <= 1, turns


def test_a_task_our_own_budget_stopped_waits_for_its_own_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The real loop's word for it, then the pass: nobody takes the task, and its repo gets the same model next time."""
    from auditor.spend_ledger import BudgetExceeded

    first, = _weeks(monkeypatch, tmp_path, [*"abcdef"], 1)
    short, = set(MIX) - {d["first"] for d in first["deals"]}  # the one model still to have a turn: it is dealt one next
    normal = hunter_loop.run_tool_loop

    def refused(*a: Any, **kw: Any) -> Any:
        raise BudgetExceeded("monthly budget reached")

    monkeypatch.setattr(hunter_loop, "RepoReader", lambda path: SimpleNamespace(sha="s"))
    monkeypatch.setattr(hunter_loop.model_scope, "check", lambda *a: None)
    monkeypatch.setattr(hunter_loop, "ChatMessages", lambda model: object())
    monkeypatch.setattr(hunter_loop, "anthropic_client", lambda: object())
    monkeypatch.setattr(hunter_loop, "tool_turn", refused)
    monkeypatch.setattr(hunter_loop, "run_tool_loop",
                        lambda task, *, model, **kw: (REAL_LOOP if model == short else normal)(task, model=model, **kw))
    week = weekly_hunt.run_weekly(repos=6, emit=lambda **kw: None)
    held = [d for d in week["deals"] if d["first"] == short]
    assert held and all((d["model"], d["reason"], d["deferred"]) == (short, "", "monthly budget reached") for d in held)
    assert all(week["statuses"][d["task"]] == ("FAILED" if d in held else "COMPLETED") for d in week["deals"])
    monkeypatch.setattr(hunter_loop, "run_tool_loop", normal)
    after = weekly_hunt.run_weekly(repos=6, emit=lambda **kw: None)
    for d in held:
        now, = [x for x in after["deals"] if x["repo"] == d["repo"]]
        assert (now["model"], now["again"]) == (short, True) and "deferred" not in now
    last = weekly_hunt.run_weekly(repos=6, emit=lambda **kw: None)
    assert not any("again" in d for d in last["deals"])  # it waits no more
    turns = [sum(d["first"] == m for w in (first, week, after, last) for d in w["deals"] if "again" not in d) for m in MIX]
    assert sum(turns) == 24 - len(held) and max(turns) - min(turns) <= 1, turns  # a turn that waited counts once


def test_a_taker_over_our_budget_passes_the_task_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _env(monkeypatch, tmp_path, _repos(tmp_path, *"ab"))
    monkeypatch.setattr(weekly_hunt, "commits_since", lambda p, d: 1)
    asked: list[str] = []

    def loop(task: Any, *, model: str, effort: str, **kw: Any) -> WorkerResult:
        asked.append(model)
        state = {1: {"out": "exhausted"}, 2: {"over_limit": "monthly budget reached"}}.get(len(asked), {})
        return WorkerResult(task_id=task.id, status="FAILED" if state else "COMPLETED", summary="s",
                            trace={"cost_usd": 0.0, "model": model, **state})

    monkeypatch.setattr(hunter_loop, "run_tool_loop", loop)
    w = weekly_hunt.run_weekly(repos=1, emit=lambda **kw: None)
    d, = w["deals"]
    assert (d["first"], d["model"], d["reason"]) == (asked[0], asked[2], "exhausted") and "deferred" not in d
    assert len(set(asked)) == 3 and set(w["statuses"].values()) == {"COMPLETED"}


def test_what_a_model_spent_before_it_went_out_is_in_the_pass_cost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The run another model's run replaced was paid for: the pass's cost and its finds per dollar count it."""
    _env(monkeypatch, tmp_path, _repos(tmp_path, *"abcdef"))
    monkeypatch.setattr(weekly_hunt, "commits_since", lambda p, d: 1)
    asked: list[str] = []

    def loop(task: Any, *, model: str, effort: str, **kw: Any) -> WorkerResult:
        asked.append(model)
        went_out = len(asked) == 1  # whichever model the first task was dealt to
        r = WorkerResult(task_id=task.id, status="FAILED" if went_out else "COMPLETED", summary="s", findings=[] if went_out
                         else [{"file": "b.py", "line": 5, "title": f"t {model}", "severity": "LOW"}])
        r.trace = {"cost_usd": 0.25, "model": model, "effort": effort, **({"out": "exhausted"} if went_out else {})}
        return r

    monkeypatch.setattr(hunter_loop, "run_tool_loop", loop)
    w = weekly_hunt.run_weekly(repos=6, emit=lambda **kw: None)
    assert asked.count(asked[0]) == 1 and set(w["statuses"].values()) == {"COMPLETED"}
    assert w["cost_usd"] == pytest.approx(0.25 * len(asked)) and len(asked) == 7
    assert w["new_per_usd"] == pytest.approx(round(w["new"] / (0.25 * 7), 2))
    assert all(d["cost_usd"] == 0.25 for d in w["deals"]), "a deal's cost stays its own model's"


def test_with_no_model_left_a_hunt_fails_and_keeps_its_place(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    asked: list[tuple[str, str]] = []
    w, = _weeks(monkeypatch, tmp_path, list("ab"), 1, out=dict.fromkeys(MIX, "exhausted"), asked=asked)
    assert set(w["statuses"].values()) == {"FAILED"} and sorted(m for _, m in asked) == sorted(MIX)
    assert all((d["model"], d["reason"]) == (d["first"], "") for d in w["deals"])


@pytest.mark.parametrize("fallback_status", ["COMPLETED", "PARTIAL"])
def test_an_out_fallback_result_is_failed_and_not_marked_hunted(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fallback_status: str):
    out = _env(monkeypatch, tmp_path, _repos(tmp_path, "closed"))
    monkeypatch.setattr(weekly_hunt, "commits_since", lambda p, d: 1)

    def loop(task: Any, *, model: str, effort: str, **kw: Any) -> WorkerResult:
        r = WorkerResult(task_id=task.id, status=fallback_status, summary="partial output",
                         findings=[{"file": "b.py", "line": 5, "title": f"t {model}", "severity": "LOW"}])
        r.trace = {"cost_usd": 0.5, "model": model, "effort": effort, "out": "exhausted"}
        return r

    monkeypatch.setattr(hunter_loop, "run_tool_loop", loop)
    emitted: list[Any] = []
    s = weekly_hunt.run_weekly(repos=1, emit=lambda **kw: emitted.append(kw))
    assert set(s["statuses"].values()) == {"FAILED"}
    assert s["findings"] == 0
    assert rotation.load(out, weekly_hunt.ROTATION) == {}
    assert all((d["model"], d["reason"]) == (d["first"], "") for d in s["deals"])
    assert len(emitted) == 1 and emitted[0]["results_by_id"][s["deals"][0]["task"]].status == "FAILED"


def test_a_hunts_pack_names_the_model_that_found_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from auditor.agent_pack import emit_packs_from_worker_results

    _weeks(monkeypatch, tmp_path, list("ab"), 0)
    packs: list[Any] = []
    s = weekly_hunt.run_weekly(repos=2, output_dir=tmp_path / "packs",
                               emit=lambda **kw: packs.extend(emit_packs_from_worker_results(**kw)))
    model = {d["repo"]: d["model"] for d in s["deals"]}
    assert len(packs) == 2
    for p in packs:
        assert p.provenance["found_by"] == {"model": model[p.repo["name"]], "effort": "medium", "mix": "finders",
                                            "first": model[p.repo["name"]], "reason": "", "opted_in": True}
