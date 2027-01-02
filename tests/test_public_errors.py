"""An API reply names what failed and what to do, never where on the host (``auditor/public_errors.py``)."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from auditor import (api_app, audit_api, class_gold, diff_auditor, git_ops, harm_labels, netns, repo_resolver, validator)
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


@pytest.mark.parametrize("path", ["/audit/search", "/audit/wiki/search.json"])
def test_a_search_outage_does_not_name_the_service_address(client: TestClient, monkeypatch, caplog, path) -> None:
    monkeypatch.setenv("RAG_CHAT_URL", "http://127.0.0.1:9")  # nothing listens there: requests words the real error
    r = client.get(path, params={"q": "x"})
    assert r.status_code == 502 and r.json()["detail"] == "rag-chat is unreachable; see the audit-api log"
    assert "127.0.0.1" in caplog.text


def test_a_search_error_reply_is_not_passed_on(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("RAG_CHAT_URL", "http://127.0.0.1:9")
    answer = SimpleNamespace(status_code=500, text="", json=lambda: {"detail": "no route to qdrant.internal:6333"})
    monkeypatch.setattr(requests, "post", lambda *a, **k: answer)
    r = client.get("/audit/search", params={"q": "x"})
    assert r.status_code == 502 and "HTTP 500" in r.text and "qdrant" not in r.text


def test_what_a_reply_leaves_out_is_logged_without_credentials(caplog) -> None:
    from auditor.public_errors import public_error

    caplog.set_level(logging.WARNING)
    exc = RuntimeError(f"no clone in {HOST}/r1 from https://u:s3cret@forge.internal/r1")
    assert public_error(exc) == "no clone in r1 from <url>"
    assert f"{HOST}/r1" in caplog.text and "s3cret" not in caplog.text


@pytest.mark.parametrize("exc, said", [
    (PermissionError(13, "Permission denied", f"{HOST}/x"), "Permission denied"),
    (TimeoutError(f"{HOST} took too long"), "timed out"),
    (URLError(ConnectionRefusedError(111, "Connection refused")), "Connection refused"),
    (requests.ConnectionError("HTTPConnectionPool(host='db.internal', port=80)"), "unreachable"),
    (HTTPError(f"http://db.internal{HOST}", 503, "db.internal is down", None, None), "HTTP 503"),
    (requests.exceptions.InvalidURL("bad db.internal"), "unreachable"),
    (SQLAlchemyError("connection to server at db.internal (10.0.0.7) failed"), "unexpected SQLAlchemyError"),
    (git_ops.GitError(f"{HOST}/r1 is busy"), "r1 is busy"),
    (ValueError("limits.yaml: cap must be a number"), "cap must be a number"),
])
def test_only_this_projects_words_pass_through(exc, said) -> None:
    from auditor.public_errors import public_error

    text = public_error(exc)
    assert said in text and HOST not in text and "db.internal" not in text and "10.0.0.7" not in text


@pytest.mark.parametrize("exc", [RuntimeError("server at db.internal:5432 refused"), SQLAlchemyError("db.internal")])
def test_a_registration_step_that_breaks_is_named_by_its_type(client: TestClient, monkeypatch, exc) -> None:
    from auditor import agent_tokens, opened_prs, pr_audit, pr_card, pr_labeller

    monkeypatch.setattr(opened_prs, "lookup", lambda repo, number: opened_prs.ForgePr(head="a" * 40, pack_backed=False))
    monkeypatch.setattr(opened_prs, "check_repo", lambda repo: repo)
    for module, name in ((pr_labeller, "label_pr"), (pr_card, "sync_pr"), (pr_audit, "start")):
        monkeypatch.setattr(module, name, _raises(exc))
    token = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    r = client.post("/audit/prs/opened", json={"repo": "r1", "pr": 7}, headers={"X-API-Token": token})
    assert r.status_code == 200 and r.json()["recorded"] is True, r.text
    assert "db.internal" not in r.text and f"unexpected {type(exc).__name__}" in r.json()["card"]["problem"]


# ── git's causes ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("command, stderr, said", [
    ("commit", "hook: fatal: unable to access 'x': connection refused\nssh: connection refused", "see the log"),
    ("push", "fatal: unable to access 'x': Failed to connect\nerror: failed to push some refs to 'y'", "see the log"),
    ("push", " ! [remote rejected] dev -> dev (cannot lock ref 'refs/heads/dev')\nerror: failed to push some refs",
     "see the log"),
    ("push", " ! [remote rejected] dev -> dev (protected branch hook declined)\nerror: failed to push some refs",
     "rules refused"),
    ("push", "git@forge: Permission denied (publickey).\nfatal: Could not read from remote repository.", "credentials"),
    ("commit", "fatal: Unable to create '/x/.git/index.lock': File exists.", "lock file"),
    ("commit", "Author identity unknown\n\n*** Please tell me who you are.", "no author identity"),
])
def test_a_cause_is_named_only_where_git_itself_says_it(command, stderr, said) -> None:
    assert said in git_ops.failure_cause(stderr, command)


@pytest.mark.parametrize("route, body", [("branch", {"slug": "fix"}), ("commit", {"message": "m"}), ("push", {})])
def test_an_unresolved_checkout_says_so_on_every_git_route(client: TestClient, monkeypatch, tmp_path, route, body) -> None:
    monkeypatch.setattr(repo_resolver, "resolve_repo_path", _raises(RuntimeError(STDERR)))
    r = client.post(f"/audit/git/{route}", json={"repo": "r1", **body})
    assert r.status_code == 500 and "Cannot resolve" in r.json()["detail"]
    _clean(r.text, tmp_path)


# ── other replies ────────────────────────────────────────────────────────────

def test_a_node_check_that_cannot_start_names_no_path(monkeypatch, tmp_path) -> None:
    from auditor import validate_node

    (tmp_path / "a.js").write_text("1\n")
    monkeypatch.setattr(validate_node.shutil, "which", lambda name: f"{HOST}/{name}")
    monkeypatch.setattr(validate_node.subprocess, "Popen",
                        _raises(FileNotFoundError(2, "No such file or directory", f"{HOST}/node")))
    out = validate_node.validate_node_projects(tmp_path, ["a.js"], cache_dir=tmp_path / "cache")
    assert "No such file" in repr(out) and HOST not in repr(out)


@pytest.mark.parametrize("error, said", [
    (f"fatal: unable to access 'https://db.internal{HOST}/': Could not resolve host: db.internal", "could not be reached"),
    (f"cache dir {HOST} unusable: [Errno 13] Permission denied: '{HOST}'", "see the log"),
    ("git fetch timed out after 20s", "git fetch timed out after 20s"),
    ("dev not found on origin", "dev not found on origin"),
])
def test_a_failed_base_fetch_says_why_not_where(client: TestClient, repo: Path, monkeypatch, caplog, error, said) -> None:
    from auditor import validate_base

    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    base = validate_base.BaseRef(git_dir=repo / ".git", ref="HEAD", sha=sha, fetch_error=error)
    monkeypatch.setattr(validate_base, "resolve_base", lambda *a, **k: base)
    r = client.post("/audit/validate_patch", json={"repo": "r1", "patch": "not a patch"})
    assert said in r.json()["base_fetch_error"]
    assert HOST not in r.text and "db.internal" not in r.text
    assert said == error or error in caplog.text


def test_a_half_saved_answer_names_no_folder(client: TestClient, monkeypatch) -> None:
    from auditor import pack_decisions

    half = pack_decisions.HalfSaved(f"med was set to wontfix: [Errno 28] No space left on device: '{HOST}/med.yaml'")
    monkeypatch.setattr(pack_decisions, "answer", _raises(half))
    r = client.post("/audit/packs/med/decision", json={"answer": "leave", "note": "n", "version": "v"})
    assert r.status_code == 503 and "med was set to wontfix" in r.text and "No space left" in r.text
    assert HOST not in r.text


# ── redaction and long output ────────────────────────────────────────────────

@pytest.mark.parametrize("url", ["https://u:s3/cr3t@h.example/r", "https://u:s3@cr3t@h.example/r", "https://u:s3@x/cr3t@h.example/r",
                                 "https://ok.example/a,https://u:s3cr3t@h.example/r", "https://s3cr3t@h.example/r", "https://u:s3'cr3t@h.example/r"])
def test_a_url_password_is_redacted_whole(url) -> None:
    said = git_ops.redact_secrets(f"fatal: unable to access '{url}'")
    assert "s3" not in said and "cr3t" not in said and "***@h.example/r" in said


def test_urls_without_a_password_are_left_alone() -> None:
    plain = "https://h.example/@name/r https://h.example:8443/@name/r http://[::1]:80/@name"
    assert git_ops.redact_secrets(plain) == plain


@pytest.mark.parametrize("token", ["a-" * 80_000, "a://" * 40_000, "u:p@" * 40_000, "https://" + "u:p@/" * 32_000,
                                   "x" * 160_000])
def test_redacting_one_long_token_is_quick(token) -> None:
    import time

    t0 = time.process_time()
    git_ops.redact_secrets(token)
    assert time.process_time() - t0 < 5


def test_a_cut_through_a_path_or_url_leaves_none_of_it() -> None:
    from auditor.public_errors import public_tail

    line = f'  File "{HOST}/deep/step.py", line 3 from https://u:pw@db.internal{HOST}/x\n'
    for pad in range(len(line) + 1):
        said = public_tail(line * 200 + "z" * pad + "\nValueError: bad row", 300)
        assert "private" not in said and "internal" not in said and "somewhere" not in said, (pad, said)
        assert said.endswith("ValueError: bad row")


@pytest.mark.parametrize("code, status", [(0, 200), (2, 500)])
def test_ingest_output_is_logged_without_credentials(client: TestClient, monkeypatch, caplog, code, status) -> None:
    said = "POST https://u:s3cret" + "p" * 3990 + "@h/ done"  # both logged cuts fall inside the password
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(audit_api.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, code, said, said))
    r = client.post("/audit/ingest")
    assert r.status_code == status and "ppp" not in r.text
    assert "***@h/ done" in caplog.text and "s3cret" not in caplog.text and "ppp" not in caplog.text
