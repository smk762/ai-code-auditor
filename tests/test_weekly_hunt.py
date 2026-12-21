"""The weekly Opus bughunt pass (conductor/weekly_hunt.py): picks the repos that changed most, runs the loop on
its own model, budget and lane, and counts each finding new or already known."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conductor import hunter_loop, rotation, weekly_hunt
from conductor.missions import WorkerResult


def _repos(tmp_path: Path, *names: str) -> list[SimpleNamespace]:
    out = []
    for n in names:
        (tmp_path / "m" / n).mkdir(parents=True, exist_ok=True)
        out.append(SimpleNamespace(name=n, path=str(tmp_path / "m" / n)))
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


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repos: list[SimpleNamespace]) -> Path:
    import auditor.config as ac
    import conductor.publish as pub

    out = tmp_path / "out"
    out.mkdir()
    (out / "INDEX.json").write_text(json.dumps({"packs": [
        {"repo": "b", "file_path": "b.py", "line": 10, "status": "open"}]}), encoding="utf-8")
    monkeypatch.setattr(ac, "load_ecosystem_config", lambda: SimpleNamespace(output_dir=str(out), repos=repos))
    monkeypatch.setattr(pub, "public_base_url", lambda: "")
    monkeypatch.setattr(weekly_hunt, "commits_since", lambda p, d: {"a": 1, "b": 5, "c": 0}[Path(p).name])
    monkeypatch.setattr(rotation, "head_sha", lambda p: "sha-" + Path(p).name)
    return out


def test_a_run_uses_its_own_model_budget_and_lane_and_logs_new_vs_known(monkeypatch: pytest.MonkeyPatch,
                                                                        tmp_path: Path):
    repos = _repos(tmp_path, "a", "b", "c")
    out = _env(monkeypatch, tmp_path, repos)
    monkeypatch.delenv("AI_AUDIT_WEEKLY_HUNT_MODEL", raising=False)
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
    assert {x["model"] for x in seen} == {"anthropic/claude-opus-5-5"}
    assert {x["lane"] for x in seen} == {"hunter_weekly"}
    assert {x["budget"].max_turns for x in seen} == {weekly_hunt.MAX_TURNS} and weekly_hunt.MAX_TURNS > 12
    assert (s["findings"], s["known"], s["new"], s["cost_usd"], s["new_per_usd"]) == (2, 1, 1, 1.0, 1.0)
    assert len(emitted) == 1 and [t.repo for t in emitted[0]["tasks"]] == ["b", "a"]
    logged = [json.loads(x) for x in (out / "conductor" / "weekly_hunt.jsonl").read_text().splitlines()]
    assert logged[-1]["run_id"] == s["run_id"]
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
    for payload in (5, True, {"packs": 5}, {"packs": True}):
        (out / "INDEX.json").write_text(json.dumps(payload), encoding="utf-8")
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
