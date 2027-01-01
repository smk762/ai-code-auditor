"""A commit's complete base run is kept for the next patch on it, and never turns a failure into a pass
(auditor/validate_base_cache.py, epic #545 task 3)."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, merge_trust, validate_base_cache, validator
from auditor.contracts import ValidationResult
from auditor.validate_base_cache import BaseRuns
from tests.test_evidence import FIX, NEW_TEST, pr_diff

SHA = "a" * 40
PLAN = SimpleNamespace(isolate=True, fs=True, note="")
ENV_FAIL = "FAILED tests/test_env.py::test_env - needs a profile\n"
REAL_ENV_IDENTITY = validate_base_cache.env_identity  # before the autouse stand-in below


@pytest.fixture(autouse=True)
def _env(monkeypatch) -> None:
    monkeypatch.setattr(validate_base_cache, "env_identity", lambda python: f"env:{python}")


def _result(out: str, *, passed: bool = False, errors: list[str] | None = None, timed_out: bool = False) -> ValidationResult:
    return ValidationResult(passed=passed, tool="pytest", duration_ms=5, errors=errors if errors is not None else
                            ([] if passed else ["x"]), raw_output=out, timed_out=timed_out)


def _runs(tmp_path: Path, sha: str = SHA) -> BaseRuns:
    return BaseRuns(tmp_path / "kept", "mono", sha)


class _Runner:
    """Stands in for pytest: answers per tree (base or patched) and records every call's selection."""

    def __init__(self, base: Path, base_out: str, patched_out: str) -> None:
        self.base, self.base_out, self.patched_out = base, base_out, patched_out
        self.calls: list[tuple[str, list[str] | None]] = []

    def __call__(self, root, python, timeout_s, only=None):
        on_base = Path(root).resolve().is_relative_to(self.base.resolve())
        self.calls.append(("base" if on_base else "patched", only))
        out = self.base_out if on_base else self.patched_out
        if only:  # a selection reports only the selected tests' lines
            # a test id matches only as a whole: `test_a` must not select `test_a_extended`, and only FAILED lines count
            wanted = [re.compile(re.escape(t) + r"(?![\w\[])") for t in only]
            lines = [ln for ln in out.splitlines() if any(w.search(ln) for w in wanted)]
            failed = [ln for ln in lines if ln.startswith("FAILED")]
            n = len(failed)
            out = "".join(f"{ln}\n" for ln in lines) + (f"{n} failed in 0.1s\n" if n else "1 passed in 0.1s\n")
        failed = validator._failed_ids(out)
        return "ran", _result(out, passed=not failed)


def _judge(tmp_path: Path, runner: _Runner, patched_out: str, kept: BaseRuns | None):
    notes: list[str] = []
    res = validator._against_base(tmp_path / "patched", tmp_path / "patched", lambda: runner.base, Path("py"), 30,
                                  _result(patched_out), ".", notes, kept=kept)
    return res, notes


def _trees(tmp_path: Path) -> Path:
    (tmp_path / "patched").mkdir()
    (tmp_path / "base").mkdir()
    return tmp_path / "base"


def test_a_second_patch_on_the_same_commit_reruns_only_its_own_suspects_on_the_base(tmp_path, monkeypatch) -> None:
    base = _trees(tmp_path)
    base_out = ENV_FAIL + "1 failed, 40 passed in 300.0s\n"
    patched_out = ENV_FAIL + "1 failed, 41 passed in 300.0s\n"
    runner = _Runner(base, base_out, patched_out)
    monkeypatch.setattr(validator, "_run_project_tests", runner)

    first, _ = _judge(tmp_path, runner, patched_out, _runs(tmp_path))
    assert first.passed and runner.calls == [("base", None)]  # the whole suite on the base, as before
    assert first.base_failures == {".": {"failed": ["tests/test_env.py::test_env"]}}

    runner.calls.clear()
    kept = _runs(tmp_path)
    second, notes = _judge(tmp_path, runner, patched_out, kept)
    assert second.passed and second.base_failures == first.base_failures
    assert runner.calls == [("base", ["tests/test_env.py::test_env"])]  # the suspect alone, not the suite
    assert kept.hits == 1 and "kept complete run" in " ".join(notes)


def test_any_change_in_commit_project_selection_env_isolation_or_validator_is_another_key(tmp_path, monkeypatch) -> None:
    runs = _runs(tmp_path)
    key = runs.key(project=".", only=None, python=Path("py"), plan=PLAN)
    assert key and key == _runs(tmp_path).key(project=".", only=None, python=Path("py"), plan=PLAN)
    assert key == runs.key(project=".", only=None, python=Path("py"), plan=PLAN, split=[])  # as before splits had a key
    others = {
        "commit": _runs(tmp_path, "b" * 40).key(project=".", only=None, python=Path("py"), plan=PLAN),
        "repo": BaseRuns(tmp_path, "other", SHA).key(project=".", only=None, python=Path("py"), plan=PLAN),
        "prefix": BaseRuns(tmp_path, "mono", SHA, "sub").key(project=".", only=None, python=Path("py"), plan=PLAN),
        "project": runs.key(project="svc", only=None, python=Path("py"), plan=PLAN),
        "selection": runs.key(project=".", only=["tests/test_a.py"], python=Path("py"), plan=PLAN),
        "env": runs.key(project=".", only=None, python=Path("other-py"), plan=PLAN),
        "network": runs.key(project=".", only=None, python=Path("py"), plan=SimpleNamespace(isolate=False, fs=True,
                                                                                             note="allowed")),
        "filesystem": runs.key(project=".", only=None, python=Path("py"), plan=SimpleNamespace(isolate=True, fs=False,
                                                                                                note="")),
        "split": runs.key(project=".", only=None, python=Path("py"), plan=PLAN, split=["-n", "6"]),
        "worker count": runs.key(project=".", only=None, python=Path("py"), plan=PLAN, split=["-n", "4"]),
    }
    monkeypatch.setattr(validate_base_cache, "validator_version", lambda: "changed")
    others["validator"] = runs.key(project=".", only=None, python=Path("py"), plan=PLAN)
    assert all(k and k != key for k in others.values()), others
    assert len(set(others.values())) == len(others)


def test_an_env_with_no_identity_or_a_base_that_is_not_a_commit_keeps_nothing(tmp_path, monkeypatch) -> None:
    for sha in ("", "origin/dev", "a" * 12, "z" * 40):
        assert _runs(tmp_path, sha).key(project=".", only=None, python=Path("py"), plan=PLAN) == ""
    monkeypatch.setattr(validate_base_cache, "env_identity", lambda python: "")
    assert _runs(tmp_path).key(project=".", only=None, python=Path("py"), plan=PLAN) == ""


def test_the_env_identity_follows_what_is_installed(tmp_path) -> None:
    venv = tmp_path / "venv"
    site = venv / "lib" / "python3.12" / "site-packages"
    (site / "pytest-8.0.0.dist-info").mkdir(parents=True)
    (venv / "bin").mkdir()
    (venv / "pyvenv.cfg").write_text("version = 3.12.1\n")
    python = venv / "bin" / "python"
    one = REAL_ENV_IDENTITY(python)
    (site / "pytest-8.0.0.dist-info").rename(site / "pytest-8.1.0.dist-info")
    assert one and REAL_ENV_IDENTITY(python) not in ("", one)  # a newer dependency is another env
    assert REAL_ENV_IDENTITY(tmp_path / "nowhere" / "bin" / "python") == ""  # not a venv: no identity


def test_a_kept_failure_that_passes_on_the_base_now_still_counts_against_the_patch(tmp_path, monkeypatch) -> None:
    # The kept run says test_env failed on the base (a flake, or since fixed in the env). Now it passes there,
    # so the patch's failure of it is the patch's, and the result is a failure, never a pass.
    base = _trees(tmp_path)
    kept = _runs(tmp_path)
    key = kept.key(project=".", only=None, python=Path("py"), plan=validator.netns.plan_for(base))
    kept.put(key, failed={"tests/test_env.py::test_env"}, errored=set(), duration_ms=1)
    patched_out = ENV_FAIL + "1 failed, 41 passed in 300.0s\n"
    runner = _Runner(base, "41 passed in 300.0s\n", patched_out)
    monkeypatch.setattr(validator, "_run_project_tests", runner)
    res, _ = _judge(tmp_path, runner, patched_out, _runs(tmp_path))
    assert not res.passed and "new failures from this patch: tests/test_env.py::test_env" in res.raw_output
    assert runner.calls == [("base", ["tests/test_env.py::test_env"]), ("patched", ["tests/test_env.py::test_env"])]


def test_a_failure_the_kept_run_never_listed_counts_against_the_patch(tmp_path, monkeypatch) -> None:
    base = _trees(tmp_path)
    kept = _runs(tmp_path)
    key = kept.key(project=".", only=None, python=Path("py"), plan=validator.netns.plan_for(base))
    kept.put(key, failed={"tests/test_env.py::test_env"}, errored=set(), duration_ms=1)
    broke = "FAILED tests/test_calc.py::test_add - assert 1 == 5\n"
    patched_out = ENV_FAIL + broke + "2 failed, 40 passed in 300.0s\n"
    runner = _Runner(base, ENV_FAIL + "1 failed, 41 passed in 300.0s\n", patched_out)
    monkeypatch.setattr(validator, "_run_project_tests", runner)
    res, _ = _judge(tmp_path, runner, patched_out, _runs(tmp_path))
    assert not res.passed and "new failures from this patch: tests/test_calc.py::test_add" in res.raw_output


def test_a_confirmation_that_cannot_run_leaves_the_failure_standing(tmp_path, monkeypatch) -> None:
    base = _trees(tmp_path)
    kept = _runs(tmp_path)
    key = kept.key(project=".", only=None, python=Path("py"), plan=validator.netns.plan_for(base))
    kept.put(key, failed={"tests/test_env.py::test_env"}, errored=set(), duration_ms=1)
    monkeypatch.setattr(validator, "_run_project_tests", lambda *a, **k: ("env_gap", _result("")))
    patched_out = ENV_FAIL + "1 failed in 1.0s\n"
    res, _ = _judge(tmp_path, _Runner(base, "", ""), patched_out, _runs(tmp_path))
    assert not res.passed


@pytest.mark.parametrize("out,errors,timed_out,excused", [
    ("", ["x"], True, False),                                               # a timeout
    (ENV_FAIL + "3 failed, 40 passed in 9.0s\n", ["x"], False, None),       # a tail missing two failures
    (ENV_FAIL, ["x"], False, None),                                         # no summary line: a crash
    (ENV_FAIL + "1 failed, 40 passed in 9.0s\n", ["x"], True, None),
    # finished, with a failure that says "timed out": it excuses this request's failure, but one kept could excuse
    # a failure in a later request that its own run would not
    (ENV_FAIL + "1 failed, 40 passed in 9.0s\n", ["E  timed out"], False, True),
])
def test_an_incomplete_base_run_is_never_kept(tmp_path, monkeypatch, out, errors, timed_out, excused) -> None:
    base = _trees(tmp_path)
    monkeypatch.setattr(validator, "_run_project_tests",
                        lambda *a, **k: ("ran", _result(out, errors=errors, timed_out=timed_out)))
    kept = _runs(tmp_path)
    res = validator._against_base(tmp_path / "patched", tmp_path / "patched", lambda: base, Path("py"), 30,
                                  _result(ENV_FAIL + "1 failed in 1.0s\n"), ".", [], kept=kept)
    assert kept.stored == 0 and not list((tmp_path / "kept").glob("*.json"))
    assert excused is None or res.passed is excused


def test_a_tripped_wire_keeps_nothing(tmp_path, monkeypatch) -> None:
    base = _trees(tmp_path)
    out = ENV_FAIL + "1 failed, 40 passed in 9.0s\n"
    monkeypatch.setattr(validator, "_run_project_tests", lambda *a, **k: ("ran", _result(out)))
    monkeypatch.setattr(validator.tripwire, "tripped", lambda: True)
    kept = _runs(tmp_path)
    validator._against_base(tmp_path / "patched", tmp_path / "patched", lambda: base, Path("py"), 30,
                            _result(out), ".", [], kept=kept)
    assert kept.stored == 0


def test_a_corrupt_or_foreign_entry_is_a_miss(tmp_path) -> None:
    kept = _runs(tmp_path)
    key = kept.key(project=".", only=None, python=Path("py"), plan=PLAN)
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / f"{key}.json").write_text("{not json")
    assert kept.get(key) is None
    (tmp_path / "kept" / f"{key}.json").write_text(json.dumps({"key": "another", "failed": [], "errored": []}))
    assert kept.get(key) is None and kept.misses == 2


def test_old_entries_are_pruned(tmp_path) -> None:
    kept = _runs(tmp_path)
    kept.put(kept.key(project=".", only=None, python=Path("py"), plan=PLAN), failed=set(), errored=set(),
             duration_ms=1)
    [entry] = (tmp_path / "kept").glob("*.json")
    old = entry.stat().st_mtime - validate_base_cache.MAX_AGE_S - 10
    os.utime(entry, (old, old))
    assert validate_base_cache.prune(tmp_path / "kept") == 1 and not entry.exists()


# ── the route: each request still runs its own patch, and is credited to its own caller ─────────────────────

ENV_TEST = "def test_env():\n    assert False, 'needs a profile the validation env lacks'\n"


def _commit_env_failure(repo: Path) -> None:
    (repo / "svc" / "tests" / "test_env.py").write_text(ENV_TEST)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for args in (["add", "-A"], ["commit", "-qm", "a test dev fails in the validation env"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def _second_pack(mono_: dict) -> str:
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    repo = Path(mono_["out"]).parent / "mono"
    f = Finding(id="llm:calc:2", type="bug", severity="HIGH", repo="mono", file_path=str(repo / "svc/app/calc.py"),
                line=1, title="add is wrong for negatives", description="d", evidence="e", recommendation="r",
                source="llm")
    [pack] = emit_packs_from_findings([f], output_dir=mono_["out"], kind="nightly", run_id="run-2")
    return pack.work_item_id


def test_a_second_agent_on_the_same_commit_reuses_the_base_run_and_is_credited_itself(mono, monkeypatch) -> None:
    from auditor.audit_api import app

    repo = Path(mono["out"]).parent / "mono"
    _commit_env_failure(repo)
    calls: list[tuple[str, list[str] | None]] = []
    real = validator._run_project_tests

    def spy(root, python, timeout_s, only=None):
        calls.append((Path(root).parent.name if Path(root).name == "svc" else Path(root).name, only))
        return real(root, python, timeout_s, only=only)

    monkeypatch.setattr(validator, "_run_project_tests", spy)
    first_tok, second_tok = agent_tokens.add("cursor", "work"), agent_tokens.add("codex", "work")
    client = TestClient(app)
    other = _second_pack(mono)

    def post(tok: str, pack: str, patch: str = FIX + NEW_TEST) -> dict:
        r = client.post("/audit/validate_patch", headers={"X-API-Token": tok},
                        json={"repo": "mono", "patch": patch, "pack_id": pack})
        assert r.status_code == 200, r.text
        return r.json()

    one = post(first_tok, mono["pack"])
    assert one["passed"] and one["pack"]["status"] == "resolved", one
    assert one["base_failures"] == {"svc": {"failed": ["tests/test_env.py::test_env"]}}
    assert ("base", None) in calls  # the first run on the commit runs the whole base suite
    calls.clear()

    two = post(second_tok, other)
    assert two["passed"] and two["pack"]["status"] == "resolved", two
    assert two["base_failures"] == one["base_failures"] and two["base_sha"] == one["base_sha"]
    base_calls = [only for tree, only in calls if tree == "base"]
    assert base_calls == [["tests/test_env.py::test_env"]], calls  # the suspect alone, never the suite
    assert any(tree == "repo" for tree, _ in calls)  # its own patched suite still ran
    assert two["attribution"] == {"agent": "codex"} and one["attribution"] == {"agent": "cursor"}
    pr = pr_diff(Path(mono["out"]).parent / "mono", FIX + NEW_TEST)
    runs = merge_trust.matching(mono["out"], "mono", merge_trust.fingerprint(pr), merge_trust.context_fingerprint(pr))
    assert [(r["agent"], [p["id"] for p in r["packs"]]) for r in runs] == [("cursor", [mono["pack"]]),
                                                                          ("codex", [other])]

    # A patch that breaks a test dev passes fails, whatever the kept run holds.
    calls.clear()
    broken = FIX.replace("+    return a + b\n", "+    return a * b\n") + NEW_TEST
    three = post(second_tok, other, broken)
    assert not three["passed"] and "test_add" in " ".join(three["failure_summary"]), three
    bpr = pr_diff(Path(mono["out"]).parent / "mono", broken)
    assert merge_trust.matching(mono["out"], "mono", merge_trust.fingerprint(bpr),
                                merge_trust.context_fingerprint(bpr)) == []


def test_the_route_keeps_nothing_when_switched_off(mono, monkeypatch) -> None:
    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_VALIDATE_KEEP_BASE_RUNS", "0")
    _commit_env_failure(Path(mono["out"]).parent / "mono")
    r = TestClient(app).post("/audit/validate_patch", json={"repo": "mono", "patch": FIX + NEW_TEST,
                                                             "pack_id": mono["pack"]})
    assert r.status_code == 200 and r.json()["passed"], r.text
    assert not (Path(mono["out"]) / validate_base_cache.DIR_NAME).exists()


def test_validator_version_is_the_code_loaded_not_what_is_on_disk_later(tmp_path) -> None:
    # pack-ai-code-auditor-39a3090395: the process loaded validator.py at import; an edit before the first call
    # must not label this process's runs with the edited code's hash.
    import hashlib
    import importlib.util
    import sys
    src_dir = Path(validate_base_cache.__file__).parent
    names = ("validator.py", "netns.py", "validate_base_cache.py")
    for name in names:
        (tmp_path / name).write_bytes((src_dir / name).read_bytes())
    loaded = hashlib.sha256()
    for name in names:
        loaded.update((tmp_path / name).read_bytes())
    expected = loaded.hexdigest()[:16]

    mod_name = "validate_base_cache_loaded_copy"
    spec = importlib.util.spec_from_file_location(mod_name, tmp_path / "validate_base_cache.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
        (tmp_path / "validator.py").write_bytes(b"# edited after this process loaded it\n")
        assert mod.validator_version() == expected
    finally:
        sys.modules.pop(mod_name, None)


def test_the_validator_version_changes_with_the_validator(monkeypatch) -> None:
    before = validate_base_cache.hash_validator_sources()
    assert len(before) == 16
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: real(self) + (b"#" if self.name == "validator.py" else b""))
    assert validate_base_cache.hash_validator_sources() != before


def test_validator_version_joins_module_files_with_safe_join() -> None:
    # pack-ai-code-auditor-4a8eea744b
    import inspect
    src = inspect.getsource(validate_base_cache.hash_validator_sources)
    assert "safe_join" in src
    assert len(validate_base_cache.validator_version()) == 16


def test_a_note_of_timed_out_runs_is_no_kept_run_and_only_two_with_as_much_time_count(tmp_path: Path) -> None:
    runs = validate_base_cache.BaseRuns(tmp_path, "demo", "a" * 40)
    runs.timed_out("", 100, took_s=100)
    assert not list(tmp_path.iterdir()) and not runs.will_time_out("", 1)
    runs.timed_out("k", 100, took_s=100)
    runs.timed_out("k", 100, took_s=60)  # beside the first, under the same load
    assert not runs.will_time_out("k", 100)
    runs.timed_out("k", 90, took_s=-1)  # begun after they ended
    assert runs.will_time_out("k", 90) and not runs.will_time_out("k", 100) and not runs.will_time_out("other", 1)
    assert runs.get("k") is None and runs.skipped == 1 and runs.stored == 0
    for damaged in ("{", "[]", '{"key": "k", "runs": [1]}', '{"key": "other", "runs": []}'):
        (tmp_path / "k.timeouts.json").write_text(damaged, encoding="utf-8")
        assert not runs.will_time_out("k", 1)
