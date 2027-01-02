"""A caller's own passing suite run of a patch is reused when it resends that patch on the same commit, env and
validator, and nothing else is (auditor/validate_result_cache.py, epic #545 task 3)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, merge_trust, validate_result_cache, validator
from auditor.contracts import ValidationResult
from tests.test_evidence import FIX, NEW_TEST, pr_diff
from tests.test_validate_base_cache import _second_pack

SHA = "b" * 40
ENVS: dict[str, str] = {}  # python path → its identity: what the stand-in env_identity answers


@pytest.fixture(autouse=True)
def _identity(monkeypatch) -> None:
    ENVS.clear()
    monkeypatch.setattr(validate_result_cache, "env_identity", lambda python: ENVS.get(str(python), ""))


def _env(name: str = "venv-a", identity: str = "id-1") -> Path:
    ENVS[f"/cache/{name}/bin/python"] = identity
    return Path(f"/cache/{name}/bin/python")


def _passed(**over) -> ValidationResult:
    kw = {"passed": True, "tool": "pytest", "duration_ms": 90_000, "errors": [], "raw_output": "tests passed: .",
          "tests": {"passed": 41, "failed": 0, "skipped": 0}, "base_failures": {}}
    kw.update(over)
    return ValidationResult(**kw)


BASE_ARGS = {"repo": "mono", "base": SimpleNamespace(sha=SHA, prefix=""), "pinned": False, "patch": FIX,
             "timeout_s": 600, "repo_cfg": {"name": "mono", "path": "/m"}, "caller": "agent:cursor|cursor|abc"}


def _kept(tmp_path: Path, **over) -> validate_result_cache.KeptResults:
    return validate_result_cache.for_request(tmp_path / "out", **{**BASE_ARGS, **over})


def test_a_kept_pass_is_reused_for_the_same_key_with_when_and_where_it_ran(tmp_path) -> None:
    env = _env()
    assert _kept(tmp_path).put(_passed(), [env], request_id="req-1", ran_at="2026-12-17T09:00:00+00:00")
    again = _kept(tmp_path)
    got = again.get()
    assert got is not None and got.passed and got.tests["passed"] == 41 and got.duration_ms == 90_000
    assert again.hit == {"at": "2026-12-17T09:00:00+00:00", "request": "req-1"}


@pytest.mark.parametrize("change", [
    {"repo": "other"}, {"base": SimpleNamespace(sha="c" * 40, prefix="")}, {"pinned": True},
    {"base": SimpleNamespace(sha=SHA, prefix="svc")}, {"patch": FIX + NEW_TEST}, {"timeout_s": 300},
    {"repo_cfg": {"name": "mono", "path": "/elsewhere"}}, {"caller": "agent:codex|codex|def"},
    {"caller": "job:host:jobs||"}, {"python": "3.12"},
], ids=["repo", "commit", "pinned", "prefix", "patch", "timeout", "repo_cfg", "another-agent", "the-job",
        "requested-python"])
def test_any_change_in_the_key_is_a_miss(tmp_path, change) -> None:
    assert _kept(tmp_path).put(_passed(), [_env()])
    assert _kept(tmp_path, **change).get() is None


def test_no_requested_python_keeps_the_key_every_kept_run_has(tmp_path) -> None:
    """#1484: the python part joins the key only when a request chose one, so no kept run went stale."""
    assert _kept(tmp_path).put(_passed(), [_env()])
    assert _kept(tmp_path, python="").get() is not None


def test_a_lone_surrogate_in_the_repr_fallback_still_digests(tmp_path) -> None:
    """json.dumps rejects a non-string key, so the cache key falls back to repr. A lone surrogate
    outside the surrogateescape range must not abort the request."""

    class Lone:
        def __repr__(self) -> str:
            return "\ud800"

    got = _kept(tmp_path, repo_cfg={Lone(): "mono"})
    assert len(got.key) == 64 and got.key != _kept(tmp_path).key


def test_a_change_in_the_validator_its_isolation_or_ci_python_is_a_miss(tmp_path, monkeypatch) -> None:
    assert _kept(tmp_path).put(_passed(), [_env()])
    real = validate_result_cache.validator_version
    monkeypatch.setattr(validate_result_cache, "validator_version", lambda: "changed")
    assert _kept(tmp_path).get() is None
    monkeypatch.setattr(validate_result_cache, "validator_version", real)
    assert _kept(tmp_path).get() is not None
    net, fs = os.environ.get("AI_AUDIT_VALIDATE_NETWORK", ""), os.environ.get("AI_AUDIT_VALIDATE_FS", "")
    monkeypatch.setenv("AI_AUDIT_VALIDATE_NETWORK", "isolate" if net != "isolate" else "allow")
    assert _kept(tmp_path).get() is None
    monkeypatch.setenv("AI_AUDIT_VALIDATE_NETWORK", net)
    monkeypatch.setenv("AI_AUDIT_VALIDATE_FS", "isolate" if fs != "isolate" else "allow")
    assert _kept(tmp_path).get() is None
    monkeypatch.setenv("AI_AUDIT_VALIDATE_FS", fs)
    assert _kept(tmp_path).get() is not None
    monkeypatch.setattr(validate_result_cache, "ci_python_flag", lambda: True)
    assert _kept(tmp_path).get() is None


def test_a_change_in_whether_pinned_torch_gets_its_cpu_build_is_a_miss(tmp_path, set_limits) -> None:
    """``validate.torch_cpu`` picks which env a project that pins torch is tested in (#1295). The env the kept run
    used is still in the cache after the setting changes, so only the key can tell the two apart."""
    assert _kept(tmp_path).put(_passed(), [_env()])
    assert _kept(tmp_path).get() is not None
    set_limits({"validate.torch_cpu": True})
    assert _kept(tmp_path).get() is None
    set_limits({"validate.torch_cpu": False})
    assert _kept(tmp_path).get() is not None


def test_a_change_in_how_a_listed_repos_suite_is_split_is_a_miss(tmp_path, set_limits) -> None:
    """A suite split across another number of workers, or not split, is another run (validator.parallel_args). An
    unlisted repo's isn't split, so its key is the one it had before there was a list, whatever the count."""
    def key(workers: int, *repos: str) -> str:
        set_limits({"validate.test_workers": workers, "validate.split_repos": list(repos)})
        return _kept(tmp_path).key

    unlisted = key(1)
    assert unlisted == key(6) == key(6, "another") == key(1, "mono")
    assert len({unlisted, key(6, "mono"), key(4, "mono")}) == 3


@pytest.mark.parametrize("module", ["netns.py", "merge_trust.py"])
def test_the_validator_version_follows_the_validators_code(monkeypatch, module: str) -> None:
    before = validate_result_cache.hash_validator_sources()
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: real(self) + (b"#" if self.name == module else b""))
    assert validate_result_cache.hash_validator_sources() != before


def test_validator_version_is_the_code_loaded_not_what_is_on_disk_later(tmp_path) -> None:
    # pack-ai-code-auditor-9d1a5609f4: the process loaded the validator at import; an edit before the first
    # call must not label this process's runs with the edited code's hash.
    import hashlib
    import importlib.util
    src_dir = Path(validate_result_cache.__file__).parent
    names = ("validator.py", "netns.py", "validate_node.py", "validate_base_cache.py", "contracts.py", "tripwire.py",
             "validate_result_cache.py", "validate_base.py", "validate_cache.py", "proc.py", "safe_paths.py",
             "merge_trust.py")
    for name in names:
        (tmp_path / name).write_bytes((src_dir / name).read_bytes())
    loaded = hashlib.sha256()
    for name in names:
        loaded.update(name.encode() + b"\0" + (tmp_path / name).read_bytes())
    expected = loaded.hexdigest()[:16]

    mod_name = "validate_result_cache_loaded_copy"
    spec = importlib.util.spec_from_file_location(mod_name, tmp_path / "validate_result_cache.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
        (tmp_path / "validator.py").write_bytes(b"# edited after this process loaded it\n")
        assert mod.validator_version() == expected
        edited = hashlib.sha256()
        for name in names:
            edited.update(name.encode() + b"\0" + (tmp_path / name).read_bytes())
        assert edited.hexdigest()[:16] != expected
    finally:
        sys.modules.pop(mod_name, None)


def test_an_env_rebuilt_with_other_versions_or_evicted_is_a_miss(tmp_path) -> None:
    env = _env(identity="id-1")
    assert _kept(tmp_path).put(_passed(), [env])
    ENVS[str(env)] = "id-2"  # rebuilt: other installed versions
    assert _kept(tmp_path).get() is None
    del ENVS[str(env)]  # evicted
    assert _kept(tmp_path).get() is None


@pytest.mark.parametrize("result,envs", [
    (_passed(passed=False, errors=["FAILED t::x"]), None),
    (_passed(skipped_reason="Python tests not run: needs network"), None),
    (_passed(tool="pytest+lint_only"), None),
    (_passed(tool="lint_only"), None),
    (_passed(tool="pytest+npm_checks"), None),
    (_passed(errors=["something"]), None),
    (_passed(timed_out=True), None),
    (_passed(tests={"passed": 0, "failed": 0}), None),
    (_passed(tests={}), None),
    (_passed(tests={"passed": 4, "failed": 1}), None),
    (_passed(tests={"passed": 4, "failed": 0, "partial": True}), None),
    (_passed(tests={"passed": 4, "failed": 2}, base_failures={"svc": {"failed": ["t::env"]}}), None),
    (_passed(base_failures={".": {"failed": [], "errored": [], "flaky": ["t::flaky"]}}), None),
    (_passed(), []),
    (_passed(), ["no-identity"]),
], ids=["failed", "skipped", "lint-only-part", "lint-only", "npm-part", "errors", "timed-out", "no-tests", "no-count",
        "a-failure", "a-partial-count", "more-failures-than-the-base-confirmed", "a-flake-set-aside", "no-envs", "env-without-identity"])
def test_a_run_that_is_not_a_clean_complete_pass_is_never_kept(tmp_path, result, envs) -> None:
    used = [_env()] if envs is None else [Path("/cache/nobody/bin/python")] if envs == ["no-identity"] else []
    assert not _kept(tmp_path).put(result, used)
    assert not list((tmp_path / "out").glob(f"{validate_result_cache.DIR_NAME}/*.json"))


def test_an_entry_that_does_not_say_whether_its_run_timed_out_is_a_miss(tmp_path) -> None:
    assert _kept(tmp_path).put(_passed(), [_env()])
    [entry] = (tmp_path / "out" / validate_result_cache.DIR_NAME).glob("*.json")
    data = json.loads(entry.read_text(encoding="utf-8"))
    del data["result"]["timed_out"]
    entry.write_text(json.dumps(data), encoding="utf-8")
    assert _kept(tmp_path).get() is None


def test_a_failure_confirmed_on_the_base_is_kept_with_the_pass(tmp_path) -> None:
    # the patched run's own count still holds the failure its base rerun confirmed (validator._against_base)
    run = _passed(tests={"passed": 40, "failed": 1, "skipped": 0}, base_failures={"svc": {"failed": ["t::env"]}})
    assert _kept(tmp_path).put(run, [_env()])
    assert _kept(tmp_path).get().base_failures == {"svc": {"failed": ["t::env"]}}


def test_an_env_that_changed_after_the_run_ended_is_not_kept(tmp_path) -> None:
    env = _env(identity="id-1")
    ids = validate_result_cache.snapshot([env])
    ENVS[str(env)] = "id-2"  # rebuilt with other versions while the evidence bar ran
    assert not _kept(tmp_path).put(_passed(), [env], identities=ids)
    assert _kept(tmp_path).put(_passed(), [env], identities=validate_result_cache.snapshot([env]))


def test_a_change_in_the_network_allow_list_is_a_miss(tmp_path, monkeypatch) -> None:
    assert _kept(tmp_path).put(_passed(), [_env()])
    monkeypatch.setattr(validate_result_cache, "network_allowances", lambda: "changed")
    assert _kept(tmp_path).get() is None


def test_no_caller_or_no_full_commit_or_switched_off_keeps_and_reuses_nothing(tmp_path, monkeypatch) -> None:
    for over in ({"caller": ""}, {"base": SimpleNamespace(sha="main", prefix="")},
                 {"base": SimpleNamespace(sha="b" * 12, prefix="")}):
        kept = _kept(tmp_path, **over)
        assert kept.key == "" and not kept.put(_passed(), [_env()]) and kept.get() is None
    monkeypatch.setenv("AI_AUDIT_VALIDATE_REUSE_RESULTS", "0")
    assert _kept(tmp_path).key == ""
    assert validate_result_cache.caller_identity({"caller": "none"}) == ""
    assert validate_result_cache.caller_identity(None) == ""
    assert validate_result_cache.caller_identity({"caller": "token"}) == "token||"
    for nobody in ("open", "jwt", "auth_code"):  # a person's login or an open API names no one
        assert validate_result_cache.caller_identity({"caller": nobody}) == ""


def test_a_corrupt_foreign_or_old_entry_is_a_miss_and_old_ones_are_pruned(tmp_path) -> None:
    env = _env()
    kept = _kept(tmp_path)
    assert kept.put(_passed(), [env])
    [entry] = (tmp_path / "out" / validate_result_cache.DIR_NAME).glob("*.json")
    text = entry.read_text()
    entry.write_text("{not json")
    assert _kept(tmp_path).get() is None
    entry.write_text(text.replace(kept.key, "f" * 64))
    assert _kept(tmp_path).get() is None
    for field_, bad in (("at", "yesterday"), ("result", {**json.loads(text)["result"], "tests": "x"})):
        entry.write_text(json.dumps({**json.loads(text), field_: bad}))
        assert _kept(tmp_path).get() is None
    data = json.loads(text)
    data["at"] = data["at"] - validate_result_cache.MAX_AGE_S - 10
    entry.write_text(json.dumps(data))
    assert _kept(tmp_path).get() is None
    old = entry.stat().st_mtime - validate_result_cache.MAX_AGE_S - 10
    os.utime(entry, (old, old))
    _kept(tmp_path, patch=FIX + NEW_TEST).put(_passed(), [env])  # a put prunes
    assert not entry.exists()


def test_envs_are_recorded_only_inside_a_recording_block() -> None:
    validate_result_cache.note_env(Path("/outside"))
    with validate_result_cache.recording() as got:
        validate_result_cache.note_env(Path("/inside"))
    validate_result_cache.note_env(Path("/after"))
    assert got == [Path("/inside")]


# ── the route ───────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def recorded_envs(monkeypatch):
    """host_python, but handing out the env the way ensure_test_venv does, so the route records it."""
    def fake(root, cache_dir, extra=None):
        validate_result_cache.note_env(Path(sys.executable))
        return Path(sys.executable), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake)
    ENVS[sys.executable] = "host-env"


def _spy(monkeypatch) -> list[str]:
    """The trees pytest ran in, by name: "repo" is the patched suite run."""
    trees: list[str] = []
    real = validator._run_project_tests

    def spy(root, python, timeout_s, only=None):
        trees.append(Path(root).parent.name if Path(root).name == "svc" else Path(root).name)
        return real(root, python, timeout_s, only=only)

    monkeypatch.setattr(validator, "_run_project_tests", spy)
    return trees


def _post(client: TestClient, tok: str, pack: str, patch: str = FIX + NEW_TEST) -> dict:
    r = client.post("/audit/validate_patch", headers={"X-API-Token": tok},
                    json={"repo": "mono", "patch": patch, "pack_id": pack})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_same_caller_resending_a_passed_patch_reuses_its_suite_run_and_says_so(mono, recorded_envs,
                                                                                   monkeypatch) -> None:
    from auditor.agent_pack import load_pack
    from auditor.audit_api import app

    trees = _spy(monkeypatch)
    tok = agent_tokens.add("cursor", "work")
    client = TestClient(app)
    other = _second_pack(mono)

    one = _post(client, tok, mono["pack"])
    assert one["passed"] and "reused" not in one and "repo" in trees, (one, trees)
    trees.clear()

    two = _post(client, tok, other)  # the same patch, the same caller, another pack
    assert two["passed"] and two["reused"]["at"] and two["reused"]["request"], two
    assert "repo" not in trees, trees  # the patched suite didn't run again
    # the evidence bar still judged this request's own pack, and it is credited to this caller
    assert two["pack"]["status"] == "resolved" and two["evidence"]["kind"] == "repro", two
    assert two["attribution"] == {"agent": "cursor"} and two["duration_ms"] == one["duration_ms"]
    attempt = load_pack(mono["out"], other)["verification"]["attempts"][-1]
    assert attempt["reused"] == two["reused"] and attempt["agent"] == "cursor"
    pr = pr_diff(Path(mono["out"]).parent / "mono", FIX + NEW_TEST)
    runs = merge_trust.matching(mono["out"], "mono", merge_trust.fingerprint(pr), merge_trust.context_fingerprint(pr))
    assert [(r["agent"], [p["id"] for p in r["packs"]]) for r in runs] == [("cursor", [mono["pack"]]),
                                                                          ("cursor", [other])]


def test_another_caller_sending_the_same_patch_runs_its_own_suite(mono, recorded_envs, monkeypatch) -> None:
    from auditor.audit_api import app

    trees = _spy(monkeypatch)
    client = TestClient(app)
    other = _second_pack(mono)
    assert _post(client, agent_tokens.add("cursor", "work"), mono["pack"])["passed"]
    trees.clear()
    two = _post(client, agent_tokens.add("codex", "work"), other)
    assert two["passed"] and "reused" not in two and "repo" in trees, (two, trees)
    assert two["attribution"] == {"agent": "codex"}


def test_a_failed_patch_is_run_again_when_resent(mono, recorded_envs, monkeypatch) -> None:
    from auditor.audit_api import app

    trees = _spy(monkeypatch)
    client = TestClient(app)
    tok = agent_tokens.add("cursor", "work")
    broken = FIX.replace("+    return a + b\n", "+    return a * b\n") + NEW_TEST
    assert not _post(client, tok, mono["pack"], broken)["passed"]
    trees.clear()
    again = _post(client, tok, mono["pack"], broken)
    assert not again["passed"] and "reused" not in again and "repo" in trees


def test_the_route_keeps_nothing_when_switched_off(mono, recorded_envs, monkeypatch) -> None:
    from auditor.audit_api import app

    monkeypatch.setenv("AI_AUDIT_VALIDATE_REUSE_RESULTS", "0")
    tok = agent_tokens.add("cursor", "work")
    assert _post(TestClient(app), tok, mono["pack"])["passed"]
    assert not (Path(mono["out"]) / validate_result_cache.DIR_NAME).exists()


def test_keepable_rejects_multi_project_run_with_base_failures(tmp_path: Path, monkeypatch) -> None:
    from auditor.validator import ValidationResult

    env_a = tmp_path / "env_a"
    env_b = tmp_path / "env_b"
    monkeypatch.setattr(validate_result_cache, "env_identity", lambda p: f"id-{p.name}")
    res = ValidationResult(
        passed=True,
        tool="pytest",
        duration_ms=10,
        errors=[],
        raw_output="",
        tests={"passed": 5, "failed": 1, "errors": 0},
        base_failures={"proj_a": {"failed": ["tests/test_a.py::test_old"], "errored": []}},
    )
    assert validate_result_cache.keepable(res, [env_a]) is True
    assert validate_result_cache.keepable(res, [env_a, env_b]) is False
