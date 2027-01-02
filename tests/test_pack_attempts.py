"""Earlier validate_patch attempts kept on a pack and shown in its brief (#225), with who made them (#231).

History for the next agent, never evidence: recording one changes no status, no status history and no
evidence, and nothing that resolves or closes packs reads them.
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_pack, merge_trust, validator
from auditor.agent_pack import (
    BRIEF_ATTEMPTS, MAX_ATTEMPTS, AgentCodingPack, load_pack, record_validation_attempt, update_pack_status,
    write_pack,
)
from auditor.api_app import app
from tests.test_agent_pack import _mk_pack
from tests.toy_env import toy_python
from tests.api_config import patch_api_config


def _attempt(i: int, outcome: str = "failed", **kw) -> dict:
    return {"at": f"2026-11-{i % 28 + 1:02d}T00:00:00+00:00", "outcome": outcome, "tool": "pytest",
            "base_sha": f"{i:012x}", **kw}


def _pack(out: Path, pid: str = "pack-a") -> AgentCodingPack:
    return AgentCodingPack.from_dict(load_pack(out, pid), fallback_id=pid)


def test_recording_keeps_the_last_attempts_and_moves_nothing(tmp_path: Path) -> None:
    write_pack(_mk_pack("pack-a"), tmp_path)
    update_pack_status(tmp_path, "pack-a", "unverified", "lint only",
                       verification_updates={"evidence": {"kind": "lint_only", "reason": "no tests ran"}})
    before = load_pack(tmp_path, "pack-a")
    for i in range(MAX_ATTEMPTS + 5):
        assert record_validation_attempt(tmp_path, "pack-a", _attempt(i, failures=[f"test_{i} failed"]))
    after = load_pack(tmp_path, "pack-a")
    kept = after["verification"]["attempts"]
    assert len(kept) == MAX_ATTEMPTS and kept[-1]["base_sha"] == f"{MAX_ATTEMPTS + 4:012x}"  # newest kept
    for key in ("status", "status_note", "status_updated_at", "status_history"):
        assert after[key] == before[key], key
    assert after["verification"]["evidence"] == before["verification"]["evidence"]
    assert not record_validation_attempt(tmp_path, "pack-missing", _attempt(0))


def test_long_reasons_and_failure_lists_are_cut(tmp_path: Path) -> None:
    write_pack(_mk_pack("pack-a"), tmp_path)
    record_validation_attempt(tmp_path, "pack-a", _attempt(1, reason="x\n" * 500,
                                                           failures=[f"f{i} " + "y" * 900 for i in range(9)]))
    a = _pack(tmp_path).attempts()[0]
    assert "\n" not in a["reason"] and len(a["reason"]) <= 300
    assert len(a["failures"]) == 5 and all(len(f) <= 300 for f in a["failures"])


def test_brief_shows_the_newest_few_and_costs_the_same_however_many(tmp_path: Path) -> None:
    write_pack(_mk_pack("pack-a"), tmp_path)
    write_pack(_mk_pack("pack-b"), tmp_path)
    for i in range(BRIEF_ATTEMPTS):
        record_validation_attempt(tmp_path, "pack-a", _attempt(i, failures=[f"tests/test_x.py::test_{i}"]))
    for i in range(MAX_ATTEMPTS * 3):
        record_validation_attempt(tmp_path, "pack-b", _attempt(i, failures=[f"tests/test_x.py::test_{i}"]))
    few, many = _pack(tmp_path, "pack-a").to_brief_md(), _pack(tmp_path, "pack-b").to_brief_md()
    section = many.split("## Earlier attempts", 1)[1]
    shown = [ln for ln in section.splitlines() if ln.startswith("- ")][:BRIEF_ATTEMPTS + 1]
    newest = MAX_ATTEMPTS * 3 - 1
    assert f"test_{newest}" in shown[0] and f"test_{newest - BRIEF_ATTEMPTS}" not in section
    assert len(few.splitlines()) == len(many.splitlines())  # constant cost, not one line per attempt
    compact = _pack(tmp_path, "pack-b").to_compact_md()
    assert f"Tried {MAX_ATTEMPTS}x before; last: " in compact and "test_" not in compact.split("Tried", 1)[1]


def test_a_pack_never_tried_shows_no_attempts(tmp_path: Path) -> None:
    write_pack(_mk_pack("pack-a"), tmp_path)
    p = _pack(tmp_path)
    assert "Earlier attempts" not in p.to_brief_md() and "Tried" not in p.to_compact_md()


def test_a_rescan_keeps_the_attempts(tmp_path: Path) -> None:
    write_pack(_mk_pack("pack-a"), tmp_path)
    record_validation_attempt(tmp_path, "pack-a", _attempt(1))
    write_pack(_mk_pack("pack-a"), tmp_path)  # a scan re-emits the finding with a fresh `verification`
    assert [a["base_sha"] for a in _pack(tmp_path).attempts()] == [f"{1:012x}"]


def _attempt_reads(src: str) -> list[int]:
    """The lines of *src* that name a pack's attempts: an ``"attempts"`` key, an ``.attempts`` attribute, or the
    recorder. Whatever the pack or its verification is called there, and however many lines the read takes."""
    out = []
    for node in ast.walk(ast.parse(src)):
        if ((isinstance(node, ast.Constant) and node.value == "attempts")
                or (isinstance(node, ast.Attribute) and node.attr in ("attempts", "record_validation_attempt"))
                or (isinstance(node, ast.Name) and node.id == "record_validation_attempt")
                or (isinstance(node, ast.alias) and node.name == "record_validation_attempt")):
            out.append(node.lineno)
    return sorted(out)


# revalidate's own report has an "attempts" map (when it last sent each pack): read in _attempts, written in its run.
_OWN_ATTEMPTS = {"revalidate": 2}


def test_nothing_that_resolves_or_closes_packs_reads_attempts() -> None:
    root = Path(agent_pack.__file__).resolve().parent
    for mod in ("evidence", "validator", "class_packs", "pack_gc", "revalidate", "trust_metrics",
                "autonomy", "extraction", "structure_packs", "outcome_causes"):
        lines = _attempt_reads((root / f"{mod}.py").read_text(encoding="utf-8"))
        assert len(lines) == _OWN_ATTEMPTS.get(mod, 0), (
            f"{mod}.py, line(s) {lines}: validate_patch attempts are history, never evidence")


@pytest.mark.parametrize("src", [
    "n = len(pack.attempts())",
    "read = pack.attempts",
    "ver = pack.verification\nrows = ver.get('attempts')",
    "rows = (data.get('verification') or {}\n        )['attempts']",
    "from auditor.agent_pack import record_validation_attempt as rec",
    "agent_pack.record_validation_attempt(out, 'pack-a', {})",
])
def test_every_way_of_reading_attempts_is_seen(src: str) -> None:
    assert _attempt_reads(src)


def test_other_attempts_are_not_a_packs() -> None:
    assert not _attempt_reads("attempts = 0\nfor attempt in range(3):\n    attempts += 1  # 'attempts'\n")


# ── the endpoint records every outcome ───────────────────────────────────────

@pytest.fixture
def host_python(monkeypatch):
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache_dir, extra=None: (toy_python(), ""))


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                   capture_output=True)


def _endpoint(tmp_path: Path, monkeypatch) -> tuple[TestClient, Path]:
    repo = tmp_path / "mono"
    files = {"svc/requirements.txt": "", "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
             "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n"}
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    out = tmp_path / "reports"

    class _RepoCfg:
        name = "mono"
        path = str(repo)

    class _Cfg:
        output_dir = str(out)
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos = [_RepoCfg()]

    patch_api_config(monkeypatch, lambda: _Cfg())
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    write_pack(_mk_pack("pack-a", repo="mono"), out)
    write_pack(_mk_pack("pack-other", repo="elsewhere"), out)
    update_pack_status(out, "pack-a", "claimed", "agent A")
    return TestClient(app), out


BREAKS = ("--- a/svc/app/calc.py\n+++ b/svc/app/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n"
          "-    return a + b\n+    return a - b\n")


def test_a_failed_run_is_kept_with_what_failed_and_the_claim_stands(tmp_path: Path, monkeypatch, host_python) -> None:
    client, out = _endpoint(tmp_path, monkeypatch)
    body = client.post("/audit/validate_patch", json={"repo": "mono", "patch": BREAKS,
                                                      "pack_ids": ["pack-a", "pack-other"]}).json()
    assert body["passed"] is False, body
    pack = load_pack(out, "pack-a")
    assert pack["status"] == "claimed"
    [a] = pack["verification"]["attempts"]
    assert a["outcome"] == "failed" and a["tool"] == "pytest" and a["base_sha"] == body["base_sha"][:12]
    assert any("test_add" in f for f in a["failures"]), a
    assert a["change"] == merge_trust.fingerprint(BREAKS)  # the change it ran on, as a PR's diff is matched
    assert "attempts" not in load_pack(out, "pack-other")["verification"]  # another repo's pack: untouched
    assert a["agent"] == "unknown"  # nobody said who


def test_an_attempt_says_who_made_it_and_the_brief_shows_it(tmp_path: Path, monkeypatch, host_python) -> None:
    client, out = _endpoint(tmp_path, monkeypatch)
    client.post("/audit/validate_patch", json={"repo": "mono", "patch": BREAKS, "pack_id": "pack-a", "agent": "Cursor"})
    client.post("/audit/validate_patch", json={"repo": "mono", "patch": BREAKS, "pack_id": "pack-a",
                                               "agent": "Claude-Code:claude-opus-5.5"})
    first, second = load_pack(out, "pack-a")["verification"]["attempts"]
    assert (first["agent"], second["agent"]) == ("cursor", "claude-code:claude-opus-5.5")  # canonical, as trailers
    brief = _pack(out).to_brief_md()
    assert "by claude-code:claude-opus-5.5" in brief and "by cursor" in brief


@pytest.mark.parametrize("agent", ["evil/../x", "claude-code:anthropic/opus", ":model", "!!!", "x" * 60, "tool:" + "m" * 60])
def test_an_agent_that_is_not_an_agent_id_is_refused(tmp_path: Path, monkeypatch, agent: str) -> None:
    client, out = _endpoint(tmp_path, monkeypatch)
    r = client.post("/audit/validate_patch", json={"repo": "mono", "patch": BREAKS, "pack_id": "pack-a", "agent": agent})
    assert r.status_code == 422, r.text
    assert "attempts" not in load_pack(out, "pack-a")["verification"]


def test_a_requests_agent_never_reaches_what_autonomy_reads(tmp_path: Path, monkeypatch, host_python) -> None:
    """Autonomy scores agents from commit trailers; trust metrics read status-history notes. A self-reported
    ``agent`` lands on the attempt only (#231), and the attempts never reach those modules (the test above)."""
    client, out = _endpoint(tmp_path, monkeypatch)
    r = client.post("/audit/validate_patch", json={"repo": "mono", "patch": "", "pack_id": "pack-a",
                                                   "agent": "spoofed-agent:model-x"})
    assert r.status_code == 200, r.text
    body = r.json()
    pack = load_pack(out, "pack-a")
    # positive control: the request was recorded, so the negatives below mean confinement, not a no-op
    attempts = pack["verification"].get("attempts") or []
    assert attempts, pack["verification"]
    assert attempts[-1]["agent"] == "spoofed-agent:model-x", attempts[-1]
    assert "spoofed-agent" not in str(pack.get("status_history")) and "spoofed-agent" not in str(body)
    assert "spoofed-agent" not in str({k: v for k, v in pack["verification"].items() if k != "attempts"})


def test_a_patch_that_does_not_apply_is_kept_and_a_revalidation_is_not(tmp_path: Path, monkeypatch) -> None:
    client, out = _endpoint(tmp_path, monkeypatch)
    junk = "--- a/svc/app/nope.py\n+++ b/svc/app/nope.py\n@@ -1 +1 @@\n-x\n+y\n"
    first = client.post("/audit/validate_patch", json={"repo": "mono", "patch": junk, "pack_id": "pack-a"})
    again = client.post("/audit/validate_patch", json={"repo": "mono", "patch": junk, "pack_id": "pack-a",
                                                       "revalidate": True})
    for r in (first, again):
        assert r.status_code == 200, r.text
        assert r.json()["patch_applied"] is False, r.text
    # the revalidation got the same answer as the first run: the apply error is there, not a bare default
    assert first.json()["patch_error"] and again.json()["patch_error"] == first.json()["patch_error"]
    [a] = load_pack(out, "pack-a")["verification"]["attempts"]
    assert a["outcome"] == "not_applied" and a["reason"]
    assert load_pack(out, "pack-a")["status"] == "claimed"
    # control: a plain request after the revalidation is recorded as a second attempt. So the single attempt above
    # is the revalidation going unrecorded by design, not a request the server dropped or deduped.
    third = client.post("/audit/validate_patch", json={"repo": "mono", "patch": junk, "pack_id": "pack-a"})
    assert third.status_code == 200 and third.json()["patch_applied"] is False, third.text
    attempts = load_pack(out, "pack-a")["verification"]["attempts"]
    assert [x["outcome"] for x in attempts] == ["not_applied", "not_applied"], attempts
