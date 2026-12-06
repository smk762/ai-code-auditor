"""/audit/git/diff on a diff that isn't UTF-8 (pack-ai-code-auditor-e984aba4fb): a structured reply, never a 500."""
from __future__ import annotations

import subprocess

from fastapi.testclient import TestClient

from auditor import audit_api
from tests.test_audit_api_batch4 import _one_repo


def test_a_latin1_file_in_the_diff_is_returned_not_a_500(monkeypatch, tmp_path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "base")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
    git("checkout", "-q", "-b", "work")
    (tmp_path / "legacy.py").write_bytes("# caf\xe9 \xa9 1999\n".encode("latin-1"))  # not valid UTF-8
    git("add", "legacy.py")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "latin-1 file")
    _one_repo(monkeypatch, tmp_path)
    r = TestClient(audit_api.app, raise_server_exceptions=False).post(
        "/audit/git/diff", json={"repo": "r1", "compare_branch": "base"})
    assert r.status_code == 200
    body = r.json()
    assert body["is_empty"] is False and "legacy.py" in body["diff"] and "caf" in body["diff"]
