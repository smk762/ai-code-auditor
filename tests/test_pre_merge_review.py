"""auditor/pre_merge_review.py: which PRs need a pre-merge review, and what counts as one (no network)."""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import pre_merge_review as pmr

HEAD = "a" * 40
ROOT = Path(__file__).resolve().parents[1]


def _pr(*, additions=50, body="Adds a thing", base="dev", bot=False, title="Add a thing", head=HEAD):
    return {"head": {"sha": head}, "base": {"ref": base}, "body": body, "additions": additions, "title": title,
            "user": {"type": "Bot" if bot else "User"}}


def _marker(sha=HEAD, level="high", assoc="OWNER"):
    return {"author_association": assoc, "body": pmr.MARKER.format(sha=sha, level=level) + "\nPre-merge review: 3"}


def test_a_small_ordinary_pr_needs_nothing():
    assert pmr.check(_pr(), ["auditor/x.py"], [], min_lines=400).ok


@pytest.mark.parametrize("paths,additions,why", [
    (["auditor/x.py"], 400, "added lines"),
    (["alembic/versions/0042_x.py"], 10, "sensitive"),
    (["auditor/agent_tokens.py"], 10, "merge policy"),
    ([".github/workflows/tests.yml"], 10, "CI workflow"),
])
def test_a_sensitive_or_big_feature_pr_is_red_until_reviewed(paths, additions, why):
    r = pmr.check(_pr(additions=additions), paths, [], min_lines=400)
    assert not r.ok and why in r.description and HEAD[:12] in r.description
    assert pmr.check(_pr(additions=additions), paths, [_marker()], min_lines=400).ok


@pytest.mark.parametrize("pr", [
    _pr(additions=5000, body="Fix\n\nPack: pack-ai-code-auditor-abc"),  # an agent pack PR carries evidence
    # the pr-summary table quotes the pack id; the heading alone does not (see the negative test below)
    _pr(additions=5000, body="## Audit packs\n\n| `pack-ai-code-auditor-abc` x | bug | repro | open |"),
    _pr(additions=5000, bot=True),  # dependabot
    _pr(additions=5000, base="main"),  # the release PR has its own review (§5)
])
def test_pack_bot_and_release_prs_are_exempt(pr):
    assert pmr.check(pr, ["auditor/x.py"], [], min_lines=400).ok


@pytest.mark.parametrize("body", [
    "## Audit packs\n- x",  # a heading and no pack id: author-controlled, not evidence
    "### Audit packs\n\n<!-- template -->",  # .github/pull_request_template.md
    "Fix\n\nPack:",
    "Fix\n\nPack: not-a-pack-id",
])
def test_a_body_without_a_pack_id_does_not_exempt_a_big_pr(body):
    """The size floor waives only for a structured pack id, not for the PR template's heading."""
    assert not pmr.is_pack_pr(body)
    assert not pmr.check(_pr(additions=5000, body=body), ["auditor/x.py"], [], min_lines=400).ok


@pytest.mark.parametrize("paths,why", [
    (["alembic/versions/0042_x.py"], "sensitive"),
    (["auditor/agent_tokens.py"], "merge policy"),
    ([".github/workflows/tests.yml"], "CI workflow"),
])
@pytest.mark.parametrize("body", [
    "Fix\n\nPack: pack-ai-code-auditor-abc",
    "## Audit packs\n\n| `pack-ai-code-auditor-abc` x | bug | repro | open |",
])
def test_a_pack_marker_in_the_body_doesnt_waive_the_sensitive_gates(paths, why, body):
    # The PR body is the author's free text: it may waive only the size floor, never these.
    r = pmr.check(_pr(additions=10, body=body), paths, [], min_lines=400)
    assert not r.ok and why in r.description


def test_a_marker_for_an_older_head_or_from_an_outsider_doesnt_count():
    pr = _pr(additions=900)
    assert not pmr.check(pr, ["a.py"], [_marker(sha="b" * 40)], min_lines=400).ok  # pushed since the review
    assert not pmr.check(pr, ["a.py"], [_marker(assoc="NONE")], min_lines=400).ok
    assert not pmr.check(pr, ["a.py"], [_marker(assoc="CONTRIBUTOR")], min_lines=400).ok
    assert not pmr.check(pr, ["a.py"], [{"author_association": "OWNER", "body": "reviewed, looks fine"}],
                         min_lines=400).ok


def test_the_threshold_comes_from_limits():
    assert pmr.min_added_lines() == 400


def test_the_status_description_fits_githubs_limit():
    r = pmr.check(_pr(additions=10**9), ["x" * 300 + "/auth.py"], [], min_lines=400)
    assert len(r.description) <= 140


def test_the_workflow_runs_devs_checker_and_the_house_rules_say_how_to_pass():
    wf = (ROOT / ".github/workflows/pre-merge-review.yml").read_text()
    assert "ref: dev" in wf and "python -m auditor.pre_merge_review" in wf and "statuses: write" in wf
    rules = (ROOT / "auditor/house_rules.md").read_text()
    assert "/code-review high --fix" in rules and "pre-merge-review head=" in rules
    assert pmr.MARKER_RE.search(pmr.MARKER.format(sha=HEAD, level="high"))


@pytest.mark.parametrize("body", ["Fix ordering in Audit packs export", "Reworks the Audit packs page.",
                                  "See ## Audit packs below", "Not a trailer: Pack: x"])
def test_a_pr_that_only_mentions_audit_packs_is_not_exempt(body):
    """pack-ai-code-auditor-442e4c6b45: "Audit packs" anywhere in the body exempted a big feature PR."""
    assert not pmr.check(_pr(additions=5000, body=body), ["auditor/x.py"], [], min_lines=400).ok
    assert not pmr.is_pack_pr("Fix\r\n\r\n### Audit packs\r\n\r\n| Pack |")
    assert pmr.is_pack_pr("Fix\r\n\r\nPack: pack-ai-code-auditor-abc\r")
    assert pmr.is_pack_pr("Fix\r\n\r\n### Audit packs\r\n\r\n| `pack-ai-code-auditor-abc` x |")


def test_a_pack_prs_finding_title_in_its_body_still_trips_the_deletion_gate():
    # #311 moved a pack's finding title out of the PR title (now facts) into the body as a code span: CI has no pack
    # store, so a deletion word there must still need the review, as it did when it was the PR's title.
    from auditor import trailers

    title = "fix(data_integrity): app/sessions.py [abc123]"
    row = f"| `pack-r-abc123` {trailers.code_span('Delete orphaned sessions on startup')} | data_integrity | | open |"
    body = f"## What\n\nx\n\n### Audit packs\n\n| Pack | Class | Evidence | Status |\n|---|---|---|---|\n{row}"
    r = pmr.check(_pr(additions=10, body=body, title=title), ["app/sessions.py"], [], min_lines=400)
    assert not r.ok and "sensitive" in r.description
    assert pmr.check(_pr(additions=10, body=body, title=title), ["app/sessions.py"], [_marker()], min_lines=400).ok
    calm = body.replace("Delete orphaned", "Count orphaned")
    assert pmr.check(_pr(additions=10, body=calm, title=title), ["app/sessions.py"], [], min_lines=400).ok
    # a feature PR's prose is not a finding's title: code spans there don't trip it
    assert pmr.check(_pr(additions=10, body="Renames `delete` to `remove`"), ["auditor/x.py"], [], min_lines=400).ok
