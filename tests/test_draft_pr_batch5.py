"""conductor.draft_pr: the public PR body leaks no host detail and keeps its JSON block whole; branch
cleanup stays best effort (#128)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = "/home/someone/mirrors/argus-x"
BASE = "http://10.9.8.7:8765"


def _body(finding: dict, summary: str = "fixed it") -> str:
    from conductor.draft_pr import finding_to_pr_body

    return finding_to_pr_body(finding, summary, pack_id="pack-x-1", repo_path=ROOT)


def _finding_json(body: str) -> dict:
    m = re.search(r"### Finding\n(`{3,})json\n(.*?)\n\1\n", body, re.S)
    assert m, body
    return json.loads(m.group(2))


def test_worker_summary_gets_the_same_redaction_as_the_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", BASE)
    summary = f"Patched {ROOT}/app/up.py; see {BASE}/audit/packs/pack-x-1 and /home/someone/notes/plan.md"
    body = _body({"title": "t"}, summary)
    head = body.split("### Finding")[0]
    assert "app/up.py" in head and "plan.md" in head
    assert "/home/someone" not in body and "10.9.8.7" not in body


def test_no_mention_in_the_worker_summary_notifies_anyone() -> None:
    summary = "Reported by @someone, see @some-org/some-team"
    body = _body({"title": "t"}, summary)
    assert not re.search(r"@\w", body.split("### Finding")[0])
    assert summary in body.replace("\u200b", "")  # still readable


def test_host_paths_in_free_text_and_nested_fields_are_made_relative() -> None:
    finding = {
        "title": f"Traversal in {ROOT}/app/up.py",
        "description": f"see {ROOT}/app/up.py:12 and /home/someone/mirrors/other/lib.py",
        "related": [{"file": f"{ROOT}/app/b.py", "note": f"called from {ROOT}/app/c.py"}],
        "snippets": [f"# {ROOT}/app/d.py"],
        "line": 12,
    }
    body = _body(finding)
    assert "/home/someone" not in body
    out = _finding_json(body)
    assert out["description"] == "see app/up.py:12 and lib.py"
    assert out["related"] == [{"file": "app/b.py", "note": "called from app/c.py"}]
    assert out["snippets"] == ["# app/d.py"] and out["line"] == 12


def test_backticks_in_a_field_cannot_close_the_json_fence() -> None:
    finding = {"title": "t", "evidence": "```\n[click](http://evil.example) @someone\n```", "tail": "after"}
    body = _body(finding)
    assert _finding_json(body) == finding
    fence = re.search(r"### Finding\n(`+)json", body).group(1)
    assert len(fence) > 3


def test_long_fields_are_cut_before_serialising_so_the_json_stays_valid() -> None:
    finding = {f"f{i}": 'x\\"y' * 2000 for i in range(8)}
    body = _body(finding)
    out = _finding_json(body)  # parses: never sliced mid-string or mid-escape
    assert set(out) == set(finding) and all(v.endswith("…") for v in out.values())
    assert len(body) < 4000


def test_branch_cleanup_that_times_out_is_logged_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from conductor import draft_pr

    monkeypatch.setattr(draft_pr, "_git_out", lambda args, cwd: "abc123")

    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 1)

    monkeypatch.setattr(draft_pr.subprocess, "run", hang)
    with caplog.at_level("WARNING"):
        draft_pr._delete_pushed_branch(tmp_path, "origin", "repair/x")
    assert "could not delete orphan branch repair/x" in caplog.text


# ── argus-cull#154: what decides a finding survives the body, and nothing is hidden ──

_GUARD = "If the trigger is restricted to push on main, or if no PR-controlled code executes, downgrade to LOW."


def test_missing_evidence_keeps_its_last_sentence_and_the_summary_gives_way() -> None:
    finding = {"title": "workflow_run job may check out untrusted code", "severity": "HIGH",
               "missing_evidence": "Severity is provisional. " + "Need to confirm a thing. " * 40 + _GUARD,
               "call_path": ["step " * 50] * 4}
    summary = f"I had no file contents for {ROOT} in this context. " + "More triage notes. " * 400
    body = _body(finding, summary)
    assert _finding_json(body)["missing_evidence"].endswith(_GUARD)
    assert len(body) <= 4000 and "pack-x-1" in body and body.rstrip().endswith("do not auto-merge.")
    assert "no file contents for the repo in this context" in body  # not "for ."


def test_the_workers_other_findings_are_listed() -> None:
    from conductor.draft_pr import finding_to_pr_body

    others = [{"title": "Actions pinned to mutable tags @everyone", "file": f"{ROOT}/.github/workflows/ci.yml",
               "line": 18, "severity": "LOW"}] + [{"title": f"n{i}", "severity": "LOW"} for i in range(6)]
    body = finding_to_pr_body({"title": "t"}, "s", repo_path=ROOT, others=others)
    section = body.split("### Other findings in this pass (no PR)\n")[1]
    assert "- [LOW] `.github/workflows/ci.yml:18` `Actions pinned to mutable tags @" in section
    assert "@everyone" not in section and "and 2 more" in section and ROOT not in body


@pytest.mark.parametrize("said, shown", [
    ("high", "HIGH"), (" Medium ", "MEDIUM"), ("INFO", "INFO"), (None, "?"), (3, "?"), ("a](//x.io)", "?"), ("`LOW", "?")])
def test_another_findings_severity_is_a_known_one_or_a_question_mark(said: object, shown: str) -> None:
    # pack-ai-code-auditor-8bc94dd0dd: it stands in the list as plain text, so only our own words may
    from conductor.draft_pr import finding_to_pr_body

    body = finding_to_pr_body({"title": "t"}, "s", repo_path=ROOT, others=[{"title": "n", "severity": said}])
    assert body.split("### Other findings in this pass (no PR)\n")[1].startswith(f"- [{shown}] `n`\n")


def test_titles_are_cut_at_a_word() -> None:
    from conductor.draft_pr import shorten

    title = "workflow_run job may check out and build untrusted pull-request code in a privileged context"
    assert shorten(title, 70) == "workflow_run job may check out and build untrusted pull-request code…"
    assert shorten("short", 70) == "short" and len(shorten("x" * 300, 100)) == 100
