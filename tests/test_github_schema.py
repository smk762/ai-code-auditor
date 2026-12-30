"""Tests for auditor/github_schema.py, producers, consumers, API/CLI helpers, and scripts/check_pr_schema.py (#1458)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from auditor import github_schema as gs
from auditor import pr_intel, pr_model, suspension_issues


def test_render_and_parse_ready_pr_round_trip() -> None:
    doc = gs.PrDocument(
        summary="- Tightens parser bounds.",
        kind="bugfix",
        draft=False,
        sensitive=(),
        evidence="repro (`tests/test_x.py::test_bounds`)",
        dependencies=("depends on #12", "blocks argus-cortex#34"),
        adr="no-adr: internal refactor",
        origin="agent (antigravity:gemini-4-neon)",
        verification="pytest tests/test_x.py (18 passed)",
        audit_packs_markdown="### Audit packs\n\n| Pack | Class | Evidence | Status |\n|---|---|---|---|\n| `pack-ai-code-auditor-0123456789` `t` | bug | repro | resolved |",
        risks="None expected.",
    )
    body = gs.render_pr_body(doc)
    assert body.startswith(gs.PR_SCHEMA_MARKER)
    assert "**Draft:**" not in body
    assert "> [!IMPORTANT]" not in body
    # Duplicate Audit packs heading stripped cleanly
    assert body.count("Audit packs") == 1

    parsed = gs.parse_pr_body(body)
    assert parsed.version == 1
    assert not parsed.has_draft_line
    assert parsed.fields["Kind"] == "`bugfix`"
    assert parsed.dependencies == ("depends on #12", "blocks argus-cortex#34")
    assert "Summary" in parsed.sections
    assert "Verification" in parsed.sections
    assert "Audit packs" in parsed.sections
    assert "Risks & Follow-ups" in parsed.sections

    # Dependencies row feeds pr_model dependency/dependant parsers cleanly
    deps = pr_model.parse_dependencies(body, owner="smk762", repo="ai-code-auditor")
    dependants = pr_model.parse_dependants(body, owner="smk762", repo="ai-code-auditor")
    assert any(d["number"] == 12 for d in deps)
    assert any(d["slug"] == "smk762/argus-cortex" and d["number"] == 34 for d in dependants)

    val = gs.validate_pr_body(body, is_draft=False, commit_messages=["fix\n\nPack: pack-ai-code-auditor-0123456789"])
    assert val.ok and not val.errors and not val.warnings


def test_draft_pr_top_banner_and_1459_draft_line_compatibility() -> None:
    doc = gs.PrDocument(
        summary="Hardens credential redaction.",
        kind="pack-fix",
        draft=True,
        draft_reasons=("evidence", "sensitive"),
        waiting_on=("test-timeout", "touches-secrets"),
        waiting_detail="validate_patch timed out; touches credential screen",
        sensitive=("touches-secrets",),
        evidence="none yet",
        origin="fix-loop (xai/grok-4.7)",
    )
    body = gs.render_pr_body(doc)
    assert body.startswith("Draft: evidence, sensitive\n")
    assert "> [!IMPORTANT]\n> **Draft — waiting on:** validate_patch timed out; touches credential screen" in body

    # Exact compatibility with #1459 pr_labels._DRAFT_LINE regex
    draft_line_re = re.compile(r"^[ \t]*\**Draft:\**[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
    m = draft_line_re.search(body)
    assert m is not None
    reasons = frozenset(w for w in re.split(r"[\s,;]+", m.group(1).strip().strip("*`").lower()) if w)
    assert reasons == frozenset({"evidence", "sensitive"})

    parsed = gs.parse_pr_body(body)
    assert parsed.draft_reasons == frozenset({"evidence", "sensitive"})
    assert parsed.waiting_on == ("test-timeout", "touches-secrets")
    assert parsed.sensitive == ("touches-secrets",)
    assert gs.draft_detail(body) == "evidence, sensitive: test-timeout, touches-secrets"

    labels = gs.derive_labels(doc)
    assert labels == ("needs-human", "touches-secrets", "needs-evidence", "test-timeout")

    val = gs.validate_pr_body(body, is_draft=True, labels=labels)
    assert val.ok and not val.errors


def test_validate_pr_body_catches_state_label_and_heading_mismatches() -> None:
    # Legacy PR without marker fails validation
    legacy = gs.validate_pr_body("## What\n\nSome prose.", is_draft=True)
    assert not legacy.ok and legacy.version is None and legacy.warnings

    # Ready PR carrying a Draft: line fails
    draft_body = gs.render_pr_body(
        gs.PrDocument(summary="wip", draft=True, draft_reasons=("evidence",), waiting_on=("test-timeout",))
    )
    mismatch = gs.validate_pr_body(draft_body, is_draft=False)
    assert not mismatch.ok
    assert any("ready" in e.lower() for e in mismatch.errors)

    # Sensitive PR carrying awaiting-evidence fails
    sens_body = gs.render_pr_body(
        gs.PrDocument(
            summary="auth fix",
            draft=True,
            draft_reasons=("sensitive",),
            waiting_on=("touches-auth",),
            sensitive=("touches-auth",),
        )
    )
    sens_err = gs.validate_pr_body(sens_body, is_draft=True, labels=["awaiting-evidence"])
    assert not sens_err.ok
    assert any("awaiting-evidence" in e for e in sens_err.errors)

    # Pack trailer without Audit packs section fails; duplicate headings fail
    ready_no_packs = gs.render_pr_body(gs.PrDocument(summary="fix", kind="pack-fix"))
    missing_packs = gs.validate_pr_body(
        ready_no_packs,
        is_draft=False,
        commit_messages=["fix(bug): a.py [1234567890]\n\nPack: pack-ai-code-auditor-1234567890"],
    )
    assert not missing_packs.ok and any("Audit packs" in e for e in missing_packs.errors)

    dup = ready_no_packs + "\n\n## Audit packs\n\n### Audit packs\n\n| Pack | Class | Evidence | Status |\n"
    dup_res = gs.validate_pr_body(dup, is_draft=False)
    assert not dup_res.ok and any("duplicate" in e for e in dup_res.errors)


def test_render_and_validate_issue_body_round_trip() -> None:
    doc = gs.IssueDocument(
        problem="PR draft reasons appear inconsistently across producers.",
        type="enhancement",
        priority="P1",
        areas=("packs", "autonomy"),
        status="open",
        blocked_by=("#1459",),
        linked=("pack-class-fail-open",),
        acceptance_criteria=("Schema v1 module with tests", "Advisory CI check enabled"),
        references=("#1456",),
    )
    body = gs.render_issue_body(doc)
    assert body.startswith(gs.ISSUE_SCHEMA_MARKER)
    assert "> [!WARNING]\n> **Blocked / Parked:** #1459" in body
    assert "- [ ] Schema v1 module with tests" in body

    parsed = gs.parse_issue_body(body)
    assert parsed.version == 1
    assert parsed.fields["Type"] == "`enhancement`"
    assert parsed.fields["Priority"] == "`P1`"
    assert "Problem" in parsed.sections and "Acceptance criteria" in parsed.sections

    val = gs.validate_issue_body(body)
    assert val.ok and not val.errors and not val.warnings

    bad = gs.validate_issue_body("Just a paragraph with no schema.")
    assert not bad.ok and bad.version is None


def test_programmatic_producers_emit_valid_v1_schema() -> None:
    from conductor.draft_pr import finding_to_pr_body
    from scripts import repo_readiness as rr_script

    # conductor.draft_pr
    pr_body = finding_to_pr_body({"title": "Sample finding", "severity": "HIGH"}, "Fixed it.", pack_id="pack-r-1")
    assert gs.validate_pr_body(pr_body, is_draft=True).ok

    # suspension_issues
    sus = {"id": "sus-abc123", "at": "2026-12-20T00:00:00+00:00", "repo": "*", "finding_class": "*", "agent": "*",
           "gates": ["evidence.seeded_recall"]}
    sus_body = suspension_issues.body(sus, {"gates": []})
    assert gs.validate_issue_body(sus_body).ok

    # scripts/repo_readiness.py
    pre = {
        "opsec": [],
        "undocumented_env": {},
        "undocumented_routes": {},
        "undocumented_subcommands": {},
        "undocumented_entry_points": [],
        "package_init_without_all": [],
        "module_docstring_pct": 80,
        "oversize_in_tree": [],
        "docs": ["README.md"],
    }
    readiness_body = rr_script.issue_body("demo", "abcdef1234567890", {"readme": "README.md"}, pre, None, False)
    assert gs.validate_issue_body(readiness_body).ok


def test_pr_intel_surfaces_structured_draft_reason() -> None:
    body = gs.render_pr_body(
        gs.PrDocument(
            summary="Work in progress",
            draft=True,
            draft_reasons=("evidence", "sensitive"),
            waiting_on=("test-timeout", "touches-auth"),
            sensitive=("touches-auth",),
        )
    )

    def gql(_q: str, _v: dict) -> dict:
        return {
            "repository": {
                "defaultBranchRef": {"name": "dev"},
                "pullRequests": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {
                            "number": 42,
                            "title": "fix(fail_open): auth.py [0123456789]",
                            "url": "https://github.com/o/r/pull/42",
                            "isDraft": True,
                            "createdAt": "2026-12-20T00:00:00Z",
                            "updatedAt": "2026-12-20T01:00:00Z",
                            "baseRefName": "dev",
                            "headRefName": "fix/auth",
                            "isCrossRepository": False,
                            "body": body,
                            "mergeable": "MERGEABLE",
                            "mergeStateStatus": "CLEAN",
                            "reviewDecision": "",
                            "author": {"login": "bot"},
                            "labels": {"nodes": []},
                            "closingIssuesReferences": {"nodes": []},
                            "commits": {"nodes": []},
                        }
                    ],
                },
                "issues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            }
        }

    prs, _ = pr_intel.fetch_repo(gql, "r", "o/r", retries=0)
    pr_intel.classify(prs, now=datetime(2026, 12, 21, tzinfo=UTC))
    assert len(prs) == 1
    draft_blocker = next(b for b in prs[0].blockers if b.kind == "draft")
    assert "evidence, sensitive" in draft_blocker.detail
    assert "touches-auth" in draft_blocker.detail
    assert "Draft — waiting on:" in prs[0].next_action
    # Internal draft_detail stays excluded from API JSON shape
    assert "draft_detail" not in prs[0].to_dict(datetime(2026, 12, 21, tzinfo=UTC))


def test_api_pr_body_and_issue_body_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(audit_api.app)

    r_pr = client.post(
        "/audit/pr-body",
        json={
            "summary": "Adds schema validation.",
            "kind": "feature",
            "draft": True,
            "draft_reasons": ["sensitive"],
            "waiting_on": ["touches-workflows"],
            "sensitive": ["touches-workflows"],
            "evidence": "tests",
        },
    )
    assert r_pr.status_code == 200
    data = r_pr.json()
    assert data["validation"]["ok"] is True
    assert "needs-human" in data["labels"] and "touches-workflows" in data["labels"]
    assert gs.PR_SCHEMA_MARKER in data["markdown"]

    r_iss = client.post(
        "/audit/issue-body",
        json={
            "problem": "Missing schema checks.",
            "type": "enhancement",
            "priority": "P2",
            "areas": ["packs"],
            "acceptance_criteria": ["Add check"],
        },
    )
    assert r_iss.status_code == 200
    assert r_iss.json()["validation"]["ok"] is True
    assert gs.ISSUE_SCHEMA_MARKER in r_iss.json()["markdown"]


def test_cli_pr_body_and_issue_body_subcommands() -> None:
    root = Path(__file__).resolve().parents[1]
    proc_pr = subprocess.run(
        [
            sys.executable,
            "cli.py",
            "pr-body",
            "--summary",
            "Fix bug",
            "--kind",
            "bugfix",
            "--draft",
            "--draft-reason",
            "evidence",
            "--waiting-on",
            "test-timeout",
            "--json",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    payload = json.loads(proc_pr.stdout)
    assert payload["validation"]["ok"] is True
    assert payload["labels"] == ["needs-evidence", "test-timeout"]
    assert payload["markdown"].startswith("Draft: evidence\n")

    proc_iss = subprocess.run(
        [
            sys.executable,
            "cli.py",
            "issue-body",
            "--problem",
            "Drift in issue headers",
            "--type",
            "enhancement",
            "--priority",
            "P1",
            "--criterion",
            "Ship v1 schema",
            "--json",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    iss_payload = json.loads(proc_iss.stdout)
    assert iss_payload["validation"]["ok"] is True
    assert "- [ ] Ship v1 schema" in iss_payload["markdown"]


def test_check_pr_schema_script_advisory_and_strict(tmp_path: Path) -> None:
    from scripts import check_pr_schema

    good = tmp_path / "good.md"
    good.write_text(gs.render_pr_body(gs.PrDocument(summary="Clean change.", kind="feature", evidence="tests")), encoding="utf-8")
    assert check_pr_schema.main(["--body-file", str(good), "--strict"]) == 0

    bad = tmp_path / "bad.md"
    bad.write_text("Unstructured prose.", encoding="utf-8")
    assert check_pr_schema.main(["--body-file", str(bad)]) == 0  # advisory
    assert check_pr_schema.main(["--body-file", str(bad), "--strict"]) == 1

    ev = tmp_path / "event.json"
    ev.write_text(json.dumps({"pull_request": {"body": good.read_text(encoding="utf-8"), "draft": False, "labels": []}}),
                  encoding="utf-8")
    assert check_pr_schema.main(["--event", str(ev), "--strict"]) == 0


def test_pr_template_validates_cleanly_as_ready_and_does_not_trigger_pr_labels() -> None:
    from auditor import pr_labels

    template = (Path(__file__).resolve().parents[1] / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    assert pr_labels.draft_reasons(template) is None
    res = gs.validate_pr_body(template, is_draft=False)
    assert res.ok and not res.errors

    # HTML comments and fenced code blocks containing fake Draft: lines are ignored by parser
    fenced = template + "\n\n```markdown\n**Draft:** evidence\n## Audit packs\n```\n<!--\n**Draft:** blocked\n-->\n"
    parsed = gs.parse_pr_body(fenced)
    assert not parsed.has_draft_line
    assert gs.validate_pr_body(fenced, is_draft=False).ok


def test_secrets_are_redacted_before_cell_and_body_truncation() -> None:
    # Build a realistic decoy Anthropic token split across truncation cut points (never a real credential).
    tok = "sk-ant-" + "api03-" + ("A" * 80)
    detail = ("x" * 285) + " " + tok + " tail"
    doc = gs.PrDocument(
        summary=("y" * 200) + " " + tok + " end",
        kind="bugfix",
        draft=True,
        draft_reasons=("sensitive",),
        waiting_on=("touches-secrets",),
        waiting_detail=detail,
        sensitive=("touches-secrets",),
        evidence=("z" * 225) + " " + tok,
    )
    header = gs.render_pr_header(doc)
    assert "sk-ant-" not in header and "AAAAAA" not in header

    body = gs.render_pr_body(doc, max_chars=len(header) + 230)
    assert "sk-ant-" not in body and "AAAAAA" not in body


def test_max_chars_enforced_when_tail_sections_exceed_budget() -> None:
    # Large audit packs and finding leave no room for the summary; the body must still fit max_chars.
    doc = gs.PrDocument(
        summary="short summary",
        kind="bugfix",
        finding="f" * 4000,
        audit_packs_markdown="- pack line\n" * 2000,
    )
    body = gs.render_pr_body(doc, max_chars=5000)
    assert len(body) <= 5000


def test_invalid_pack_ids_rejected_by_api_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(audit_api.app)
    r = client.post("/audit/pr-body", json={"summary": "x", "packs": ["foo` | `bar\n## Injected"]})
    assert r.status_code == 422

    r_empty = client.post("/audit/pr-body", json={"summary": "x", "packs": ["   "]})
    assert r_empty.status_code == 422

    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "cli.py", "pr-body", "--summary", "x", "--pack", "not-a-pack-id"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "not pack ids" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_draft_detail_filters_legacy_prose_and_caps_length() -> None:
    legacy = "**Draft: waiting for evidence.** Still testing the authentication middleware refactor.\n"
    assert gs.draft_detail(legacy) == ""

    canonical = "**Draft:** sensitive, evidence\n"
    assert gs.draft_detail(canonical) == "evidence, sensitive"

    long_doc = gs.PrDocument(
        summary="x",
        draft=True,
        draft_reasons=("blocked",),
        waiting_on=("a" * 80, "b" * 80, "c" * 80),
    )
    assert len(gs.draft_detail(gs.render_pr_body(long_doc))) <= 140


def test_derive_labels_handles_human_review_and_mixed_norm_tokens() -> None:
    doc = gs.PrDocument(summary="x", draft=True, draft_reasons=("blocked",), waiting_on=("human-review",))
    assert gs.derive_labels(doc) == ("needs-human",)

    body = gs.render_pr_body(gs.PrDocument(summary="x")).replace("`none`", "`test-timeout`, touches-auth", 1)
    parsed = gs.parse_pr_body(body)
    assert parsed.waiting_on == ("test-timeout", "touches-auth")


def test_crlf_pr_and_issue_bodies_parse_and_validate() -> None:
    doc = gs.PrDocument(
        summary="Fixes CRLF handling.",
        kind="pack-fix",
        draft=True,
        draft_reasons=("evidence",),
        waiting_on=("test-timeout",),
        audit_packs_markdown="### Audit packs\r\n\r\n| Pack | Class | Evidence | Status |\r\n|---|---|---|---|\r\n| `pack-ai-code-auditor-0123456789` `t` | bug | none | open |",
    )
    lf_body = gs.render_pr_body(doc)
    assert lf_body.count("Audit packs") == 1
    crlf_body = lf_body.replace("\n", "\r\n")
    res = gs.validate_pr_body(
        crlf_body,
        is_draft=True,
        labels=["needs-evidence", "test-timeout"],
        commit_messages=["fix\n\nPack: pack-ai-code-auditor-0123456789"],
    )
    assert res.ok and not res.errors and not res.warnings

    dup_crlf = crlf_body + "\r\n\r\n## Audit packs\r\n\r\nduplicate\r\n"
    dup_res = gs.validate_pr_body(dup_crlf, is_draft=True, labels=["needs-evidence", "test-timeout"])
    assert not dup_res.ok and any("duplicate" in e for e in dup_res.errors)

    iss_crlf = gs.render_issue_body(gs.IssueDocument(problem="Issue with CRLF")).replace("\n", "\r\n")
    assert gs.validate_issue_body(iss_crlf).ok


def test_empty_fenced_code_block_does_not_swallow_following_sections() -> None:
    body = gs.render_pr_body(
        gs.PrDocument(
            summary="Before empty fence:\n\n```\n```\n\nAfter empty fence.",
            verification="```bash\npytest -q\n```",
            audit_packs_markdown="### Audit packs\n\n| Pack | Class | Evidence | Status |\n|---|---|---|---|\n| `pack-ai-code-auditor-0123456789` `t` | bug | repro | resolved |",
        )
    )
    parsed = gs.parse_pr_body(body)
    assert "Summary" in parsed.sections
    assert "Verification" in parsed.sections
    assert "Audit packs" in parsed.sections
    assert gs.validate_pr_body(
        body, is_draft=False, commit_messages=["fix\n\nPack: pack-ai-code-auditor-0123456789"]
    ).ok


def test_post_pr_body_and_issue_body_require_auth_when_token_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "secret-test-token")
    client = TestClient(audit_api.app)

    assert client.post("/audit/pr-body", json={"summary": "x"}).status_code == 401
    assert client.post("/audit/issue-body", json={"problem": "x"}).status_code == 401

    headers = {"X-API-Token": "secret-test-token"}
    assert client.post("/audit/pr-body", json={"summary": "x"}, headers=headers).status_code == 200
    assert client.post("/audit/issue-body", json={"problem": "x"}, headers=headers).status_code == 200


def _evidence_cell(evidence: str) -> str:
    body = gs.render_pr_body(gs.PrDocument(summary="- s.", kind="bugfix", evidence=evidence))
    row = next(line for line in body.splitlines() if line.startswith("| **Evidence** |"))
    return row[len("| **Evidence** | "):-len(" |")]


def test_clean_cell_escapes_backslashes_before_pipes_and_stays_bounded() -> None:
    # A backslash before a pipe must not leave that pipe with an even run of backslashes (pack-ai-code-auditor-54a30676ce).
    for raw in ("a\\|b", "ends with \\", "C:\\dir\\|x", "\\\\|"):
        cell = _evidence_cell(raw)
        for m in re.finditer(r"(\\*)\|", cell):
            assert len(m.group(1)) % 2 == 1, (raw, cell)
        assert not re.search(r"(?<!\\)(\\\\)*\\$", cell), (raw, cell)  # no dangling escape at the end
        body = gs.render_pr_body(gs.PrDocument(summary="- s.", kind="bugfix", evidence=raw))
        assert gs.parse_pr_body(body).fields["Evidence"] == raw
    # The limit (240 for evidence) bounds the escaped output, and truncation never splits an escape pair.
    for raw in ("|" * 300, "\\" * 300, "a|" * 200):
        cell = _evidence_cell(raw)
        assert len(cell) <= 240, (raw[:4], len(cell))
        assert not re.search(r"(?<!\\)(\\\\)*\\…$", cell), cell


def test_tab_indented_fake_closing_fence_cannot_end_a_block() -> None:
    """A tab expands to column 4 (#pack-ai-code-auditor-da1e7d1558), so a tab-indented fence line is body text."""
    body = gs.render_pr_body(
        gs.PrDocument(
            summary=(
                "Before the block:\n\n```\nfirst\n\t```\n**Draft:** evidence\n"
                "## Risks & Follow-ups\nleaked\n```\n\nAfter the block."
            ),
            verification="```bash\npytest -q\n```",
            evidence="repro (`tests/test_github_schema.py::test_tab_indented_fake_closing_fence_cannot_end_a_block`)",
        )
    )
    assert "\t```" in body  # the tab survives rendering
    parsed = gs.parse_pr_body(body)
    assert not parsed.has_draft_line  # a fake Draft: line inside the block stays hidden
    assert "Risks & Follow-ups" not in parsed.sections  # and so does a fake heading inside it
    assert "Verification" in parsed.sections  # the trailing real section is not swallowed by the early close
    assert any("After the block." in section for section in parsed.sections["Summary"])


def test_parse_sections_accumulates_duplicate_headings() -> None:
    text = (
        "## Summary\n\nFirst part of summary.\n\n"
        "## Details\n\nSome details.\n\n"
        "## Summary\n\nSecond part of summary.\n"
    )
    parsed = gs.parse_pr_body(text)
    assert parsed.sections["Summary"] == ["First part of summary.", "Second part of summary."]
    assert parsed.sections["Details"] == ["Some details."]


def test_tab_indented_fence_does_not_close_block():
    # CommonMark: a leading tab is column 4, so "\t```" is not a closing fence
    # and the block stays open; the heading inside it must not become a section.
    body = "## Summary\n```\n\t```\n## Injected\n```\n"
    parsed = gs.parse_pr_body(body)
    assert "Injected" not in parsed.sections


@pytest.mark.parametrize("fence", ["```", "~~~", "```markdown"])
def test_a_fence_line_inside_a_comment_does_not_hide_the_text_after_it(fence: str) -> None:
    body = f"before\n<!--\nexample:\n{fence}\n- [ ] hidden\n-->\n- [ ] #12 shown"
    assert gs.strip_comments_and_fences(body).split() == "before - [ ] #12 shown".split()


@pytest.mark.parametrize(("body", "shown"), [
    ("```\n<!--\n```\nshown\n<!-- gone -->", "shown"),  # a comment opened inside a fence is code
    ("<!-- never closed\n```\ncode\n```\nshown", "<!-- never closed shown"),
    ("<!-- one line -->\n```\ncode\n```\nshown", "shown"),
])
def test_comments_and_fences_are_read_in_one_pass(body: str, shown: str) -> None:
    assert gs.strip_comments_and_fences(body).split() == shown.split()
