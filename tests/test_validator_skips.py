"""validate_patch on a repo whose project lives in a subdirectory (#405), and the vitest repro's report under the
Landlock sandbox (#398)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import evidence, validator
from auditor.api_app import app
from auditor.contracts import ValidationResult
from tests.api_config import patch_api_config

# argus-handbook's shape: the only project is web/, the root holds docs and workflows
WEB_REPO = {
    "web/package.json": json.dumps({"name": "web", "scripts": {"test": "vitest run"}}),
    "web/src/lib.ts": "export const x = 1\n",
    "CLAUDE.md": "# rules\n",
    "CHANGELOG.md": "## 1.0\n- first\n",
    ".github/workflows/ci.yml": "on: push\njobs: {}\n",
}


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


class _Repo:
    name = "web-repo"


@pytest.mark.parametrize("changed", [["CLAUDE.md"], [".github/workflows/ci.yml"], ["CHANGELOG.md", "CLAUDE.md"]])
def test_a_docs_or_config_patch_with_no_root_project_passes_with_nothing_run(tmp_path, changed):
    _write(tmp_path, WEB_REPO)
    r = validator.validate_patch_tree(_Repo(), tmp_path, changed)
    assert (r.passed, r.tool, r.skipped_reason) == (True, validator.NOTHING_TO_RUN, ""), r


@pytest.mark.parametrize("changed", [["deploy.sh"], ["CLAUDE.md", "deploy.sh"], ["test_root.sh", "CLAUDE.md"], []])
def test_code_at_the_root_or_an_empty_patch_still_skips(tmp_path, changed):
    _write(tmp_path, {**WEB_REPO, "deploy.sh": "echo hi\n", "test_root.sh": "true\n"})
    r = validator.validate_patch_tree(_Repo(), tmp_path, changed)
    assert not r.passed and r.skipped_reason == validator.NO_PROJECT


def test_a_root_project_still_runs_its_checks_on_a_docs_patch(tmp_path, monkeypatch):
    _write(tmp_path, {**WEB_REPO, "pyproject.toml": "[project]\nname = 'x'\n"})
    ran = []
    monkeypatch.setattr(validator, "_run_python",
                        lambda path, timeout: ran.append(path) or ValidationResult(True, "pytest", 1, [], ""))
    r = validator.validate_patch_tree(_Repo(), tmp_path, ["CLAUDE.md"])
    assert ran == [tmp_path] and r.tool == "pytest"


# argus-cull's shape (#399): no project marker, Python found only by its .py files, no pytest, and old lint
# findings under scripts/ that no docs/config patch touches
CULL_REPO = {"scripts/rec.py": "import os  # noqa: E402\n", "Dockerfile": "FROM python:3.12\n",
             "README.md": "# cull\n", ".github/workflows/ci.yml": "on: push\njobs: {}\n"}
OLD_FINDINGS = ValidationResult(False, "lint_only", 18, ["scripts/rec.py:1:13: RUF100 Unused `noqa` directive"],
                                "scripts/rec.py:1:13: RUF100 Unused `noqa` directive\nFound 1 error.")


@pytest.mark.parametrize("changed", [["Dockerfile", "README.md"], [".github/workflows/ci.yml", ".github/dependabot.yml"]])
def test_a_docs_or_config_patch_is_not_failed_by_a_whole_repo_lint(tmp_path, monkeypatch, changed):
    _write(tmp_path, CULL_REPO)
    monkeypatch.setattr(validator, "_find_python_runner", lambda path: None)
    monkeypatch.setattr(validator, "_run_lint_only_python", lambda path, timeout: OLD_FINDINGS)
    r = validator.validate_patch_tree(_Repo(), tmp_path, changed)
    assert (r.passed, r.tool, r.skipped_reason) == (True, validator.NOTHING_TO_RUN, ""), r
    assert evidence.classify_changes(changed)["non_code"] == changed  # the evidence bar's docs/config rule takes it


# #484: a docs patch that also changed a caption in auditor/static/pack.html (code, to classify_changes) failed
# on 640 ruff findings in untouched .py files
@pytest.mark.parametrize("changed", [["deploy.sh", "README.md"], ["auditor/static/pack.html", "docs/x.md"]])
def test_a_non_python_code_patch_is_not_failed_by_a_whole_repo_lint(tmp_path, monkeypatch, changed):
    _write(tmp_path, {**CULL_REPO, "deploy.sh": "echo hi\n", "auditor/static/pack.html": "<p>x</p>\n"})
    monkeypatch.setattr(validator, "_find_python_runner", lambda path: None)
    monkeypatch.setattr(validator, "_run_lint_only_python", lambda path, timeout: OLD_FINDINGS)
    r = validator.validate_patch_tree(_Repo(), tmp_path, changed)
    assert (r.passed, r.tool, r.skipped_reason) == (True, validator.NOTHING_TO_RUN, ""), r
    # nothing ran on its code, so the evidence bar still wants a test or a waiver
    d = evidence.decide({"kind": "diff_audit"}, tool=r.tool, changed=changed, repro=None)
    assert d.status == "unverified", d
    waived = evidence.decide({"kind": "diff_audit"}, tool=r.tool, changed=changed, repro=None,
                             waiver="UI caption wording only; no behaviour to test")
    assert (waived.status, waived.kind) == ("resolved", "waiver")


@pytest.mark.parametrize("changed", [["stubs/rec.pyi"], ["notebooks/a.ipynb", "README.md"]])
def test_a_patch_to_a_file_the_linter_reads_still_gets_the_whole_repo_lint(tmp_path, monkeypatch, changed):
    _write(tmp_path, {**CULL_REPO, "stubs/rec.pyi": "x: int\n", "notebooks/a.ipynb": "{}\n"})
    monkeypatch.setattr(validator, "_find_python_runner", lambda path: None)
    monkeypatch.setattr(validator, "_run_lint_only_python", lambda path, timeout: OLD_FINDINGS)
    assert validator.validate_patch_tree(_Repo(), tmp_path, changed) is OLD_FINDINGS



def test_a_python_patch_still_gets_its_lint(tmp_path, monkeypatch):
    _write(tmp_path, {**CULL_REPO, "scripts/new.py": "import os\n"})
    monkeypatch.setattr(validator, "_find_python_runner", lambda path: None)
    lint = ValidationResult(False, "lint_only", 5, ["scripts/new.py:1:8: F401 `os` imported but unused"], "F401")
    monkeypatch.setattr(validator, "_lint_files", lambda tree, files, timeout: lint)
    assert validator.validate_patch_tree(_Repo(), tmp_path, ["scripts/new.py"]) is lint

# ── the endpoint ─────────────────────────────────────────────────────────────

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(repo)})


@pytest.fixture
def web(tmp_path: Path, monkeypatch):
    """A repo shaped like argus-handbook, with a docs pack on CLAUDE.md."""
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    repo = tmp_path / "web-repo"
    _write(repo, WEB_REPO)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")

    class _RepoCfg:
        name = "web-repo"
        path = str(repo)

    class _Cfg:
        output_dir = str(tmp_path / "reports")
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos = [_RepoCfg()]

    patch_api_config(monkeypatch, lambda: _Cfg())
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(_Cfg.output_dir))
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_EVIDENCE_BAR", raising=False)
    f = Finding(id="llm:docs:1", type="bug", severity="LOW", repo="web-repo", file_path=str(repo / "CLAUDE.md"),
                line=1, title="stale rule", description="d", evidence="e", recommendation="r", source="llm")
    [pack] = emit_packs_from_findings([f], output_dir=_Cfg.output_dir, kind="nightly", run_id="run-1")
    return {"out": _Cfg.output_dir, "pack": pack.work_item_id}


DOCS = "--- a/CLAUDE.md\n+++ b/CLAUDE.md\n@@ -1 +1 @@\n-# rules\n+# the rules\n"


def _post(**body):
    resp = TestClient(app).post("/audit/validate_patch", json={"repo": "web-repo", **body})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_a_root_docs_patch_in_a_subproject_repo_runs_nothing(web):
    """No project file changed, so the suite is not run. The pack cites a doc and is a bug: that edit does not resolve it."""
    from auditor.agent_pack import load_pack

    body = _post(patch=DOCS, pack_id=web["pack"])
    assert body["passed"] and not body["skipped"] and body["tool"] == validator.NOTHING_TO_RUN, body
    assert body["pack"]["status"] == "unverified" and body["pack"]["evidence"] == "none", body["pack"]
    assert load_pack(web["out"], web["pack"])["status"] == "unverified"


def test_a_skip_is_reported_as_not_run_never_as_a_failed_check(web, monkeypatch):
    why = "npm not installed"
    monkeypatch.setattr("auditor.validator.validate_patch_tree",
                        lambda *a, **k: ValidationResult(False, "skipped", 0, [], "", skipped_reason=why))
    body = _post(patch=DOCS, pack_id=web["pack"])
    assert body["skipped"] and body["pack"] == {"id": web["pack"], "updated": False, "reason": f"not validated: {why}"}


# ── the vitest repro report (#398) ───────────────────────────────────────────

def test_the_vitest_report_is_written_where_the_sandbox_lets_the_run_write(tmp_path, monkeypatch):
    """Under validate_patch the run may write only inside the tree (netns Landlock, #356): a report path outside it
    is never written, and the repro reads no results."""
    from auditor import validate_node

    root = tmp_path / "web"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.test.ts").write_text("it('adds', () => {})\n")
    result = {"testResults": [{"name": str(root / "src" / "a.test.ts"),
                               "assertionResults": [{"fullName": "adds", "status": "passed"}]}]}

    def sandboxed(cmd, cwd, timeout_s, tool="", **kw):
        out = Path(next(a for a in cmd if a.startswith("--outputFile=")).split("=", 1)[1])
        if out.resolve().is_relative_to(Path(cwd).resolve()):  # Landlock: the tree under test only
            out.write_text(json.dumps(result))
        return ValidationResult(True, tool, 1, [], "")

    monkeypatch.setattr(validate_node, "_run", sandboxed)
    outcomes, _, _ = evidence._vitest(root, ["src/a.test.ts"], 30)
    assert outcomes == {"src/a.test.ts::adds": "passed"}
    assert not list(root.glob(".ai_audit_vitest.*"))  # the report doesn't outlive the run


def test_a_vitest_file_that_loads_nothing_on_dev_is_noted(tmp_path, monkeypatch):
    """The vitest repro says which test file gave no results on dev, as the pytest repro does for an uncollected one."""
    import shutil

    from auditor import validate_node

    tree, base = tmp_path / "patched", tmp_path / "base"
    for t in (tree, base):
        (t / "web" / "src").mkdir(parents=True)
        (t / "web" / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}))
    for name in ("new.test.ts", "old.test.ts"):
        (tree / "web" / "src" / name).write_text("it('t', () => {})\n")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(validate_node, "ensure_node_modules", lambda root, cache: (root, ""))
    monkeypatch.setattr(validate_node, "_link_modules", lambda root, modules: None)

    def vitest(root, files, timeout_s):
        if Path(root).resolve().is_relative_to(tree.resolve()):
            return {"src/new.test.ts::t": "passed", "src/old.test.ts::t": "passed"}, "", {}
        return {"src/old.test.ts::t": "failed"}, "", {}  # new.test.ts imports a module dev doesn't have

    monkeypatch.setattr(evidence, "_vitest", vitest)
    res = evidence.node_repro(tree, lambda: base, ["web/src/new.test.ts", "web/src/old.test.ts"], cache_dir=tmp_path)
    assert res.repro == ["web/src/old.test.ts::t"]
    assert any("src/new.test.ts gave no results on dev" in n for n in res.notes), res.notes
    assert not any("old.test.ts gave no results" in n for n in res.notes)


def test_a_config_patch_in_a_node_repo_is_checked_with_its_dependencies_installed(tmp_path, monkeypatch):
    """35 argus-sightline validations in one day failed on "vitest: not found": nothing had been installed."""
    from auditor import validate_node, validator

    (tmp_path / "package.json").write_text('{"name": "x", "scripts": {"test": "vitest run"}}')
    seen: list[list[str]] = []

    def checked(tree, files, **kw):
        seen.append(files)
        return validate_node.NodeOutcome(ran=[], notes=[], unvalidated=["package.json: install failed"])

    monkeypatch.setattr(validate_node, "validate_node_projects", checked)
    monkeypatch.setattr(validator, "validate_repo", lambda *a, **k: pytest.fail("npm test with nothing installed"))
    res = validator.validate_patch_tree(None, tmp_path, [".github/workflows/ci.yml"], cache_dir=tmp_path / "c")
    assert seen == [["package.json"]] and res.skipped_reason  # an install that failed is a skip, never a pass
