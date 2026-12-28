"""#545 task 8: validate_patch refuses a patch that adds the auditor's own output files to a repo. The write-time
hook once wrote its history and the suite-rules catalogue export into the repo an agent was editing, the fix
committed them (#543), and the scan read the copies as that repo's code."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, guard_hook, own_outputs, suite_rules, validator
from tests.test_evidence import FIX, NEW_TEST, _git


def _added(path: str, text: str = "{}") -> str:
    return f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+{text}\n"


def _removed(path: str, text: str = "{}") -> str:
    return f"--- a/{path}\n+++ /dev/null\n@@ -1 +0,0 @@\n-{text}\n"


def _touch(tree: Path, *paths: str) -> Path:
    for rel in paths:
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text("{}\n")
    return tree


@pytest.mark.parametrize("path", [
    "reports/guard_hook_history.jsonl",
    "engines/qwen/reports/guard_hook_history.jsonl",       # where the stray copies sat: under a sub-project
    "guard_hook_history.jsonl",
    "reports/_suite_rules/abc123/suite-rules/check.py",
    "engines/qwen/reports/_suite_rules/abc123/suite-rules/catalogue.toml",
    "out/_suite_rules/x",                                  # the output dir has any name
])
def test_a_file_at_an_own_output_path_is_named(tmp_path: Path, path: str) -> None:
    assert own_outputs.own_output_paths(_touch(tmp_path, path), [path]) == [path]
    assert path in own_outputs.own_output_refusal(tmp_path, [path])


@pytest.mark.parametrize("path", [
    "suite-rules/check.py",                 # argus-ci's own catalogue, the source of the export
    "tests/test_suite_rules.py",
    "auditor/suite_rules.py",
    "reports/_suite_rules",                 # a file of that name is no export directory
    "docs/guard_hook_history.jsonl.md",
    "reports/summary.json",
])
def test_a_repos_own_files_are_not(tmp_path: Path, path: str) -> None:
    assert own_outputs.own_output_paths(_touch(tmp_path, path), [path]) == []
    assert own_outputs.own_output_refusal(tmp_path, [path]) == ""


def test_a_patch_that_deletes_a_stray_copy_is_not_refused(tmp_path: Path) -> None:
    """*changed* names a deleted path too; the patched tree no longer holds it."""
    gone = "engines/qwen/reports/guard_hook_history.jsonl"
    assert own_outputs.own_output_paths(tmp_path, [gone, "reports/_suite_rules/abc/check.py"]) == []


def test_the_refusal_names_a_few_paths_and_counts_the_rest(tmp_path: Path) -> None:
    paths = [f"reports/_suite_rules/abc/f{i}.py" for i in range(6)]
    why = own_outputs.own_output_refusal(_touch(tmp_path, *paths), paths)
    assert paths[0] in why and paths[2] in why and paths[3] not in why and "(and 3 more)" in why, why


def test_the_names_are_the_ones_the_auditor_writes(tmp_path: Path, monkeypatch) -> None:
    """The hook's history file and the directory the catalogue is exported under, as their writers name them."""
    assert guard_hook.HISTORY_NAME in own_outputs.OWN_OUTPUT_FILE_NAMES
    assert guard_hook.LOCK_DIR in own_outputs.OWN_OUTPUT_DIR_NAMES
    seen: list[Path] = []
    monkeypatch.delenv("AI_AUDIT_SUITE_RULES_DIR", raising=False)
    (tmp_path / "argus-ci" / ".git").mkdir(parents=True)
    monkeypatch.setattr(suite_rules, "mirror_paths", lambda *_: {"argus-ci": tmp_path / "argus-ci"})
    monkeypatch.setattr(suite_rules, "export_catalogue", lambda mirror, cache: seen.append(cache))
    suite_rules.catalogue_dir(cache_root=tmp_path / "out")
    assert [c.name for c in seen] == ["_suite_rules"] and seen[0].name in own_outputs.OWN_OUTPUT_DIR_NAMES


# ── the route ───────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def envs(mono, monkeypatch) -> list[Path]:
    """Every test env a request asked for: none means none of the patch's code ran."""
    got: list[Path] = []

    def fake(root, cache_dir, extra=None):
        got.append(root)
        return Path(sys.executable), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake)
    return got


def _post(pack: str, patch: str):
    from auditor.audit_api import app

    return TestClient(app).post(
        "/audit/validate_patch", headers={"X-API-Token": agent_tokens.add("cursor", "work")},
        json={"repo": "mono", "patch": patch, "pack_id": pack})


def _pack_status(out: str, pack: str) -> str:
    from auditor.agent_pack import load_pack

    return str((load_pack(out, pack) or {}).get("status"))


@pytest.mark.parametrize("path", ["svc/reports/guard_hook_history.jsonl",
                                  "svc/reports/_suite_rules/abc123/suite-rules/check.py"])
def test_the_route_refuses_a_fix_that_carries_the_auditors_output(mono, envs, path: str) -> None:
    """An otherwise resolving fix (the bug fixed, with its test): refused before a test runs, the pack untouched."""
    before = _pack_status(mono["out"], mono["pack"])
    r = _post(mono["pack"], FIX + NEW_TEST + _added(path))
    assert r.status_code == 400 and path in r.text and "auditor's own output" in r.text, r.text
    assert envs == [] and _pack_status(mono["out"], mono["pack"]) == before


def test_the_route_still_validates_a_patch_that_removes_a_stray_copy(mono, envs) -> None:
    stray = "svc/reports/guard_hook_history.jsonl"
    repo = _touch(Path(mono["out"]).parent / "mono", stray)
    (repo / stray).write_text("{}\n")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-qm", "a stray copy")
    r = _post(mono["pack"], FIX + NEW_TEST + _removed(stray))
    assert r.status_code == 200 and r.json()["passed"], r.text
    assert envs
