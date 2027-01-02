"""An API reply names what failed and what to do, never where on the host (``auditor/public_errors.py``)."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest
from fastapi.testclient import TestClient

from auditor import (api_app, audit_api, class_gold, diff_auditor, git_ops, harm_labels, netns, rag_client, repo_resolver,
                     validator)
from tests.api_config import patch_api_config

HOST = "/srv/somewhere/private"
STDERR = f"fatal: unable to access '{HOST}/r1.git': odd failure"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    from auditor import api_evidence

    cfg = SimpleNamespace(repos=[SimpleNamespace(name="r1", enabled=True, branch="dev", path=str(tmp_path / "r1"))],
                          auth_mode=False, output_dir=str(tmp_path / "out"))
    patch_api_config(monkeypatch, lambda *a, **k: cfg)
    monkeypatch.setattr(api_evidence, "load_ecosystem_config", lambda *a, **k: cfg)
    monkeypatch.setattr(repo_resolver, "resolve_repo_path", lambda repo: tmp_path / "r1")
    monkeypatch.setattr(validator, "resolve_repo_path", lambda repo: tmp_path / "r1")
    monkeypatch.setattr(git_ops, "scan_source_paths", lambda: set())
    return TestClient(api_app.app, raise_server_exceptions=False)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                   capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "r1"
    path.mkdir()
    _git(path, "init", "-q", "-b", "dev")
    (path / "a.txt").write_text("one\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "x")
    return path


def _clean(text: str, tmp_path: Path) -> None:
    for where in (str(tmp_path), HOST, "odd failure"):
        assert where not in text, text


def _raises(exc: BaseException):
    def call(*a, **k):
        raise exc

    return call


# ── git routes ───────────────────────────────────────────────────────────────

def test_a_refused_branch_says_why_and_names_the_repo_only(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "r1").mkdir()
    r = client.post("/audit/git/branch", json={"repo": "r1", "slug": "fix"})
    assert r.status_code == 409 and r.json()["detail"] == "Not a git repository: r1"


@pytest.mark.parametrize("route, body", [("branch", {"slug": "fix"}), ("commit", {"message": "m"}), ("push", {})])
def test_a_scan_source_refusal_keeps_its_advice(client: TestClient, repo: Path, monkeypatch, tmp_path, route, body) -> None:
    monkeypatch.setattr(git_ops, "scan_source_paths", lambda: {repo.resolve()})
    r = client.post(f"/audit/git/{route}", json={"repo": "r1", **body})
    assert r.status_code == 409 and "r1 is a scan source" in r.text and "throwaway clone" in r.text
    _clean(r.text, tmp_path)


def test_a_failed_commit_says_which_step_failed_and_logs_the_output(client: TestClient, repo: Path, tmp_path, caplog) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho '{STDERR}' >&2\nexit 1\n")
    hook.chmod(0o755)
    (repo / "a.txt").write_text("two\n")
    r = client.post("/audit/git/commit", json={"repo": "r1", "message": "m"})
    assert r.status_code == 409 and "commit failed: git commit failed (exit 1)" in r.json()["detail"]
    _clean(r.text, tmp_path)
    assert "odd failure" in caplog.text


def test_an_unexpected_commit_error_is_not_quoted(client: TestClient, repo: Path, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(git_ops, "commit_repair", _raises(OSError(13, "Permission denied", f"{HOST}/index")))
    r = client.post("/audit/git/commit", json={"repo": "r1", "message": "m"})
    assert r.status_code == 500 and "committing" in r.json()["detail"]
    _clean(r.text, tmp_path)


@pytest.mark.parametrize("stderr, said", [
    (STDERR, "see the log"),
    (f"To {HOST}/r1.git\n ! [rejected] dev -> dev (non-fast-forward)", "merge them first"),
    (f"fatal: unable to access '{HOST}/': Could not resolve host: forge", "could not be reached"),
    (f"fatal: Authentication failed for '{HOST}/'", "refused the credentials"),
])
def test_a_failed_push_says_the_cause(client: TestClient, repo: Path, monkeypatch, tmp_path, stderr, said) -> None:
    _git(repo, "remote", "add", "origin", "https://example.invalid/o/r1.git")
    real = subprocess.run

    def run(cmd, *a, **k):
        return subprocess.CompletedProcess(cmd, 1, "", stderr) if cmd[:2] == ["git", "push"] else real(cmd, *a, **k)

    monkeypatch.setattr(git_ops.subprocess, "run", run)
    body = client.post("/audit/git/push", json={"repo": "r1"}).json()
    assert body["pushed"] is False and body["skipped_reason"].startswith("git push failed (exit 1): ")
    assert said in body["skipped_reason"]
    _clean(json.dumps(body), tmp_path)


def test_a_local_remote_is_skipped_without_its_path(client: TestClient, repo: Path, tmp_path) -> None:
    _git(repo, "remote", "add", "origin", f"{HOST}/r1.git")
    body = client.post("/audit/git/push", json={"repo": "r1"}).json()
    assert body["pushed"] is False and "local filesystem path" in body["skipped_reason"] and body["remote_url"] == ""


# ── status and diffs ─────────────────────────────────────────────────────────

def test_status_says_a_checkout_is_missing(client: TestClient, tmp_path) -> None:
    r = client.get("/audit/repos/status")
    assert r.status_code == 200 and "checkout is missing" in r.json()[0]["diff_error"]
    _clean(r.text, tmp_path)


@pytest.mark.parametrize("error", [RuntimeError(f"git clone failed: {STDERR}"), KeyError(f"{HOST}/x")])
def test_an_unresolved_checkout_is_named_as_that_everywhere(client: TestClient, monkeypatch, tmp_path, caplog, error) -> None:
    from auditor import api_evidence

    monkeypatch.setattr(repo_resolver, "resolve_repo_path", _raises(error))
    if hasattr(api_evidence, "resolve_repo_path"):
        monkeypatch.setattr(api_evidence, "resolve_repo_path", _raises(error))
    row = client.get("/audit/repos/status").json()[0]
    assert row["path_missing"] and "Cannot resolve" in row["diff_error"]
    _clean(row["diff_error"], tmp_path)
    assert HOST in caplog.text
    for path, body in (("git/diff", {"compare_branch": "dev"}), ("validate_patch", {"patch": "x"})):
        r = client.post(f"/audit/{path}", json={"repo": "r1", **body})
        assert r.status_code == 400 and "Cannot resolve" in r.text, r.text
        _clean(r.text, tmp_path)


def test_status_does_not_quote_an_unexpected_error(client: TestClient, repo: Path, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(git_ops, "get_current_branch", _raises(KeyError(f"{HOST}/x")))
    r = client.get("/audit/repos/status")
    assert r.status_code == 200 and "could not be read" in r.json()[0]["diff_error"]
    _clean(r.text, tmp_path)


@pytest.mark.parametrize("stderr, said", [(STDERR, "see the log"), ("fatal: not a git repository", "not a git repository")])
def test_a_failed_diff_says_the_cause(client: TestClient, repo: Path, monkeypatch, tmp_path, stderr, said) -> None:
    def run(cmd, *a, **k):
        return subprocess.CompletedProcess(cmd, 128, "", stderr)

    monkeypatch.setattr(audit_api.subprocess, "run", run)
    monkeypatch.setattr(diff_auditor.subprocess, "run", run)
    for path, status in (("git/diff", 502), ("diff", 400)):
        r = client.post(f"/audit/{path}", json={"repo": "r1", "compare_branch": "dev"})
        assert r.status_code == status and said in r.text, r.text
        _clean(r.text, tmp_path)


def test_a_diff_audit_of_an_unresolved_checkout_answers_400(client: TestClient, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(repo_resolver, "resolve_repo_path", _raises(RuntimeError(STDERR)))
    r = client.post("/audit/diff", json={"repo": "r1", "compare_branch": "dev"})
    assert r.status_code == 400 and "Cannot resolve" in r.json()["detail"]
    _clean(r.text, tmp_path)


# ── validation ───────────────────────────────────────────────────────────────

def test_validate_says_the_path_is_missing_without_naming_it(client: TestClient, tmp_path) -> None:
    r = client.post("/audit/validate", json={"repo": "r1"})
    assert r.json()["skipped"] and "config/ecosystem.yaml" in r.json()["skipped_reason"]
    _clean(r.text, tmp_path)


def test_a_test_runner_that_cannot_start_is_named_by_its_tool(client: TestClient, repo: Path, monkeypatch, tmp_path) -> None:
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n")
    monkeypatch.setenv(netns.MODE_ENV, netns.ALLOW)
    monkeypatch.setattr(validator, "proc_run", _raises(FileNotFoundError(2, "No such file or directory", f"{HOST}/python")))
    r = client.post("/audit/validate", json={"repo": "r1"})
    assert r.json()["errors"] and r.json()["errors"][0].endswith("could not be run: No such file or directory"), r.text
    _clean(r.text, tmp_path)


def test_validate_patch_does_not_quote_an_unexpected_error(client: TestClient, repo: Path, monkeypatch, tmp_path) -> None:
    from auditor import validate_base

    monkeypatch.setattr(validate_base, "resolve_base", _raises(RuntimeError(f"git archive failed: {STDERR}")))
    r = client.post("/audit/validate_patch", json={"repo": "r1", "patch": "x"})
    assert r.status_code == 500 and "no verdict (RuntimeError)" in r.json()["detail"]
    _clean(r.text, tmp_path)


# ── stores, config, search, runs ─────────────────────────────────────────────

def test_a_store_that_cannot_be_written_says_why_not_where(client: TestClient, monkeypatch, tmp_path) -> None:
    denied = _raises(PermissionError(13, "Permission denied", f"{HOST}/labels.jsonl"))
    monkeypatch.setattr(class_gold, "save_label", denied)
    monkeypatch.setattr(harm_labels, "candidates", denied)
    for path, body in (("class-gold", {"id": "abc", "label": "ssrf"}),
                       ("trust/harm-labels", {"id": "r1#1", "label": "harm"})):
        r = client.post(f"/audit/{path}", json=body)
        assert r.status_code == 503 and r.json()["detail"].endswith(": Permission denied"), r.text


def test_an_invalid_config_names_the_file_and_the_key(client: TestClient, monkeypatch, tmp_path) -> None:
    from auditor import limits

    shared = tmp_path / "limits.yaml"
    shared.write_text("scan:\n  api_run_max_hours: never\n")
    monkeypatch.setattr(limits, "SHARED", shared)
    r = client.post("/audit/run")
    assert r.status_code == 500 and "limits.yaml" in r.text and "api_run_max_hours" in r.text
    _clean(r.text, tmp_path)


def test_a_search_outage_does_not_name_the_service_address(client: TestClient, monkeypatch) -> None:
    down = _raises(RuntimeError("rag-chat unreachable at http://rag.internal:8000/search: refused"))
    monkeypatch.setattr(rag_client, "search", down)
    r = client.get("/audit/search", params={"q": "x"})
    assert r.status_code == 502 and "rag-chat unreachable" in r.text and "rag.internal" not in r.text


def test_what_a_reply_leaves_out_is_logged_without_credentials(caplog) -> None:
    from auditor.public_errors import public_error

    caplog.set_level(logging.WARNING)
    exc = RuntimeError(f"no clone in {HOST}/r1 from https://u:s3cret@forge.internal/r1")
    assert public_error(exc) == "no clone in r1 from <url>"
    assert f"{HOST}/r1" in caplog.text and "s3cret" not in caplog.text


@pytest.mark.parametrize("exc, said", [
    (PermissionError(13, "Permission denied", f"{HOST}/x"), "Permission denied"),
    (TimeoutError("the forge took too long"), "the forge took too long"),
    (URLError(OSError(111, "Connection refused")), "Connection refused"),
])
def test_an_os_error_keeps_its_reason(exc, said) -> None:
    from auditor.public_errors import public_error

    assert said in public_error(exc) and HOST not in public_error(exc)


def test_ingest_output_is_logged_without_credentials(client: TestClient, monkeypatch, caplog) -> None:
    monkeypatch.setattr(audit_api.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(
        cmd, 2, "", "POST https://u:s3cret@rag.internal/ingest failed"))
    r = client.post("/audit/ingest")
    assert r.status_code == 500 and "exit 2" in r.text
    assert "ingest failed" in caplog.text and "s3cret" not in caplog.text
