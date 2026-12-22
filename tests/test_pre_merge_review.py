"""auditor/pre_merge_review.py: which PRs need a pre-merge review, and what counts as one (no network)."""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import pre_merge_review as pmr

HEAD = "a" * 40
ROOT = Path(__file__).resolve().parents[1]


def _pr(*, additions=50, body="Adds a thing", base="dev", bot=False, title="Add a thing", head=HEAD,
        login="dependabot[bot]"):
    return {"head": {"sha": head}, "base": {"ref": base}, "body": body, "additions": additions, "title": title,
            "user": {"type": "Bot", "login": login} if bot else {"type": "User", "login": "someone"}}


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


@pytest.mark.parametrize("login", ["argusauditagent[bot]", "some-other-app[bot]"])
def test_a_bot_other_than_dependabot_still_needs_the_review(login):
    """Only Dependabot is exempt by authorship. The agent box's App (auditor/agent_box.py) authors its sessions'
    PRs, so an exemption for every bot would wave its sensitive and big PRs through unreviewed."""
    for paths, additions in ((["auditor/x.py"], 5000), ([".github/workflows/tests.yml"], 5)):
        r = pmr.check(_pr(additions=additions, bot=True, login=login), paths, [], min_lines=400)
        assert not r.ok, (login, paths)
    assert pmr.check(_pr(additions=5000, bot=True, login=login), ["auditor/x.py"], [_marker()], min_lines=400).ok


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
    rules = " ".join((ROOT / "auditor/house_rules.md").read_text().split())  # a reflow is not a lost rule
    assert "/code-review high --fix" in rules and "pre-merge-review head=" in rules
    # a fix PR based on the PR's branch makes a GitHub stack, which the ordinary merge calls refuse (#1013)
    assert "git push origin HEAD:<branch>" in rules and "Never open a second PR for them" in rules
    # on a new local branch, auditor.stranded finds no PR and its stop hook asks for one; a detached worktree is clean
    assert "git worktree add --detach" in rules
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


def test_untrusted_marker_text_cannot_spoof_a_completed_review(monkeypatch):
    monkeypatch.setenv("AI_AUDIT_MERGE_IDENTITY", "audit[bot]")
    """An unanchored marker matched outsider text inside a trusted comment, and a contributor's own comment.

    The marker counts only as that comment's own first line, and only after that comment's own author is a
    trusted association or the bot account. A quote, a code span or a later line is someone else's text."""
    pr = _pr(additions=900)
    planted = pmr.MARKER.format(sha=HEAD, level="max")
    quoted = {"author_association": "OWNER", "user": {"login": "owner", "type": "User"},
              "body": f"quoting the author:\n\n> {planted}\n\nnot a review"}
    buried = {"author_association": "MEMBER", "user": {"login": "member", "type": "User"},
              "body": f"see `{planted}` — we have not reviewed this head"}
    later_line = {"author_association": "COLLABORATOR", "user": {"login": "collab", "type": "User"},
                  "body": f"notes from the author\n{planted}\n"}
    contributor = {"author_association": "CONTRIBUTOR", "user": {"login": "contributor", "type": "User"},
                   "body": planted + "\nPre-merge review: 0"}
    outsider = {"author_association": "NONE", "user": {"login": "outsider", "type": "User"},
                "body": planted + "\n"}
    bot = {"author_association": "NONE", "user": {"login": "audit[bot]", "type": "Bot"},
           "body": pmr.MARKER.format(sha=HEAD, level="xhigh") + "\nPre-merge review: 1"}
    bot_quoted = {"author_association": "NONE", "user": {"login": "audit[bot]", "type": "Bot"},
                  "body": f"> {planted}\n"}
    assert pmr.review_marker(HEAD, [quoted]) == ""
    assert not pmr.check(pr, ["a.py"], [quoted], min_lines=400).ok
    assert pmr.review_marker(HEAD, [buried]) == ""
    assert pmr.review_marker(HEAD, [later_line]) == ""
    assert pmr.review_marker(HEAD, [contributor]) == ""
    assert pmr.review_marker(HEAD, [outsider]) == ""
    assert pmr.review_marker(HEAD, [bot_quoted]) == ""
    # the bot account may record the review even when GitHub reports no association
    assert pmr.review_marker(HEAD, [bot]) == "xhigh"
    assert pmr.check(pr, ["a.py"], [bot], min_lines=400).ok
    # a trusted author's own first line still counts, and is not overridden by an outsider after it
    assert pmr.review_marker(HEAD, [_marker(level="high"), contributor]) == "high"


def test_only_the_auditor_app_may_record_a_review(monkeypatch):
    """Any installed bot used to count: a workflow can echo a marker as github-actions[bot]."""
    monkeypatch.setenv("AI_AUDIT_MERGE_IDENTITY", "audit[bot]")
    body = pmr.MARKER.format(sha=HEAD, level="high") + "\n"
    actions = {"author_association": "NONE", "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": body}
    suffix = {"author_association": "NONE", "user": {"login": "dependabot[bot]", "type": "User"}, "body": body}
    assert pmr.review_marker(HEAD, [actions]) == ""
    assert pmr.review_marker(HEAD, [suffix]) == ""
    own = {"author_association": "NONE", "user": {"login": "audit[bot]", "type": "Bot"}, "body": body}
    assert pmr.review_marker(HEAD, [own]) == "high"


def test_ci_trusts_the_app_logins_its_repo_variable_lists(monkeypatch):
    """#1049: CI has no merge credential, so the merge identity is empty there and an App's marker never counted.
    The PRE_MERGE_REVIEW_BOTS repo variable names the Apps whose markers count."""
    monkeypatch.delenv("AI_AUDIT_MERGE_IDENTITY", raising=False)
    monkeypatch.setattr("auditor.github_auth.merge_identity", lambda: "")
    body = pmr.MARKER.format(sha=HEAD, level="high") + "\n"

    def by(login: str, kind: str = "Bot") -> dict:
        return {"author_association": "NONE", "user": {"login": login, "type": kind}, "body": body}

    # unset or empty: no App counts
    monkeypatch.delenv(pmr.MARKER_BOTS_ENV, raising=False)
    assert pmr.review_marker(HEAD, [by("argusauditagent[bot]")]) == ""
    monkeypatch.setenv(pmr.MARKER_BOTS_ENV, " , ")
    assert pmr.marker_bots() == frozenset()
    assert pmr.review_marker(HEAD, [by("argusauditagent[bot]")]) == ""
    # each listed login counts, whatever its case and the list's spacing
    monkeypatch.setenv(pmr.MARKER_BOTS_ENV, " ArgusAuditAgent[bot] ,audit-merge[bot],")
    assert pmr.review_marker(HEAD, [by("argusauditagent[bot]")]) == "high"
    assert pmr.review_marker(HEAD, [by("Audit-Merge[bot]")]) == "high"
    # any other bot doesn't, nor a user account whose login matches a listed one
    assert pmr.review_marker(HEAD, [by("github-actions[bot]")]) == ""
    assert pmr.review_marker(HEAD, [by("coderabbitai[bot]")]) == ""
    assert pmr.review_marker(HEAD, [by("argusauditagent[bot]", "User")]) == ""
    assert pmr.review_marker(HEAD, [by("argusauditagent")]) == ""


def test_the_merge_identity_still_counts_beside_the_list(monkeypatch):
    monkeypatch.setenv("AI_AUDIT_MERGE_IDENTITY", "audit[bot]")
    monkeypatch.setenv(pmr.MARKER_BOTS_ENV, "argusauditagent[bot]")
    body = pmr.MARKER.format(sha=HEAD, level="xhigh") + "\n"
    own = {"author_association": "NONE", "user": {"login": "audit[bot]", "type": "Bot"}, "body": body}
    assert pmr.review_marker(HEAD, [own]) == "xhigh"


def test_the_workflow_passes_the_marker_bots_variable():
    wf = (ROOT / ".github/workflows/pre-merge-review.yml").read_text()
    assert f"{pmr.MARKER_BOTS_ENV}: ${{{{ vars.{pmr.MARKER_BOTS_ENV} }}}}" in wf


def test_the_marker_bots_list_takes_one_login_per_line(monkeypatch):
    monkeypatch.setenv(pmr.MARKER_BOTS_ENV, "argusauditagent[bot]\naudit-merge[bot]\n")
    assert pmr.marker_bots() == {"argusauditagent[bot]", "audit-merge[bot]"}


def test_an_ignored_app_marker_is_named(monkeypatch):
    """A red status whose head carries an App's marker says the App isn't listed, not only "needs a review"."""
    monkeypatch.setattr("auditor.github_auth.merge_identity", lambda: "")
    monkeypatch.delenv(pmr.MARKER_BOTS_ENV, raising=False)
    body = pmr.MARKER.format(sha=HEAD, level="high") + "\n"
    app = {"author_association": "NONE", "user": {"login": "argusauditagent[bot]", "type": "Bot"}, "body": body}
    other = {"author_association": "NONE", "user": {"login": "argusauditagent[bot]", "type": "Bot"},
             "body": pmr.MARKER.format(sha="b" * 40, level="high") + "\n"}
    assert pmr.ignored_markers(HEAD, [app, other, _marker(level="high")]) == ["argusauditagent[bot]"]
    monkeypatch.setenv(pmr.MARKER_BOTS_ENV, "argusauditagent[bot]")
    assert pmr.ignored_markers(HEAD, [app]) == []


# ── what the review's cap dropped (#1451) ────────────────────────────────────

def _capped(tail, sha=HEAD, assoc="OWNER"):
    return {"author_association": assoc, "body": pmr.MARKER.format(sha=sha, level="high")
            + f"\nPre-merge review: 20 findings; left for the nightly scan: 4 LOW; not real: 2{tail}"}


@pytest.mark.parametrize("tail,said", [
    ("; dropped by the review's cap: 7.", "its cap dropped 7 finding(s)"),
    ("; dropped by the review's cap: unknown.", "its cap dropped unknown finding(s)"),
    # a model's own spelling of the line is still its count: a sentence of its own, markdown, a typographic apostrophe
    (". Dropped by the review's cap: **7**.", "its cap dropped 7 finding(s)"),
    ("; dropped by the review\u2019s cap: `7`.", "its cap dropped 7 finding(s)"),
    ("; dropped by the review's cap: Unknown.", "its cap dropped unknown finding(s)"),
    ("; dropped by the review's cap: 0.", ""),
    ("; dropped by the review's cap: 000.", ""),
    ("; dropped by the review's cap: 007.", "its cap dropped 7 finding(s)"),
    # a number too long to be a count can't end the check without a status, or fill the description
    pytest.param("; dropped by the review's cap: " + "9" * 5000 + ".", "its cap dropped unknown finding(s)", id="5000-digits"),
    ("; dropped by the review's cap: 1234567.", "its cap dropped unknown finding(s)"),
    (".", ""),
])
def test_the_status_says_what_the_reviews_cap_dropped(tail, said):
    """A capped review isn't read as a clean one: the count is in the status. It never changes the state."""
    r = pmr.check(_pr(additions=900), ["a.py"], [_capped(tail)], min_lines=400)
    assert r.ok and ("cap dropped" in r.description) == bool(said) and said in r.description
    assert r.description.startswith(f"reviewed at high on {HEAD[:12]}")


def test_the_caps_count_survives_the_description_cut_and_comes_only_from_the_marking_comment():
    tail = "; dropped by the review's cap: 12."
    long = pmr.check(_pr(additions=10), ["x" * 300 + "/auth.py"], [_capped(tail)], min_lines=400)
    assert long.ok and len(long.description) <= 140 and "its cap dropped 12 finding(s)" in long.description
    pr = _pr(additions=900)
    # an earlier head's review, an outsider's comment and a line the reviewer quotes say nothing about this review
    others = [_capped(tail, sha="b" * 40), _capped(tail, assoc="NONE"),
              {"author_association": "OWNER", "body": "dropped by the review's cap: 9"}]
    quoted = {"author_association": "OWNER", "body": pmr.MARKER.format(sha=HEAD, level="high")
              + "\nPre-merge review: 1 findings.\n> dropped by the review's cap: 9"}
    assert "cap dropped" not in pmr.check(pr, ["a.py"], [*others, _capped(".")], min_lines=400).description
    assert "cap dropped" not in pmr.check(pr, ["a.py"], [quoted], min_lines=400).description
    # a separator that markdown doesn't end a line at leaves the words in the quote
    for sep in ("\u2028", "\x0c", "\x85"):
        split = {**quoted, "body": quoted["body"].replace("\n> ", f"\n> someone wrote{sep}")}
        assert "cap dropped" not in pmr.check(pr, ["a.py"], [split], min_lines=400).description
    # and it marks nothing: a count with no marker for this head leaves the PR red
    assert not pmr.check(pr, ["a.py"], others, min_lines=400).ok


def test_the_reviewers_instructions_ask_for_the_caps_count_in_the_form_the_status_reads():
    from auditor import pack_loop, unblock

    line = "; dropped by the review's cap: <n>."
    # the unblock hand-off words the marker comment itself, so it asks too
    item = {"repo": "demo", "number": 3, "url": "https://github.com/o/demo/pull/3", "branch": "fix/x", "state": "review"}
    sites = {"house rules": (ROOT / "auditor/house_rules.md").read_text(), "pack_loop.REVIEW": pack_loop.REVIEW,
             "unblock.steps": " ".join(unblock.steps("https://a", item))}
    for name, text in sites.items():
        text = " ".join(text.split())
        assert line in text, name
        # it fires on what the reviewer can see: a list as long as the cap, not only a report that owns up to a cut
        # (the skill may never say it left any out); exactly as long counts, and over-reporting is accepted
        for said in ("list of findings is as long as that cap, or the report says it left some out",
                     "is the number the report gives, else `unknown`",
                     "A list exactly as long as the cap counts as capped, even when nothing was left out",
                     "If you can't tell the cap and the review listed any finding, count it as capped",
                     "the `--max-findings` you passed, else the limit the skill or its report states"):
            assert said in text, (name, said)
    assert pmr.CAP_RE.search(line.replace("<n>", "3")).group(1) == "3"
