"""auditor/pre_merge_review.py: which PRs need a pre-merge review, and what counts as one (no network)."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from auditor import pre_merge_review as pmr

HEAD = "a" * 40
ROOT = Path(__file__).resolve().parents[1]
PR_URL = "https://github.com/o/demo/pull/3"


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
    (["config/models.yaml"], 10, "merge policy"),  # who may work packs (#1599)
    (["auditor/model_registry.py"], 10, "merge policy"),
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


def _paged(gh, pages):
    """A ``_gh`` fake that answers ``_pages``' ``--paginate --slurp`` calls from *pages* (path -> items)."""
    def call(*args):
        if args[:2] == ("--paginate", "--slurp"):
            return [pages(args[2])]
        return gh(*args)
    return call


def test_generated_lines_and_a_stack_parents_lines_dont_make_a_pr_big(monkeypatch):
    """The size floor counts the PR's own hand-written lines (auditor/diff_size.py): a regenerated lockfile or API
    contract doesn't need a review, and a PR cut from another open PR is sized over that PR's head."""
    from auditor import diff_size

    big_but_generated = diff_size.Size(added=12, raw_added=40_000, spurious_added=39_988)
    assert pmr.check(_pr(additions=40_000), ["web/openapi.json"], [], min_lines=400, size=big_but_generated).ok
    small_over_parent = diff_size.Size(added=90, raw_added=9_000, spurious_added=0, parent=976, method="compare")
    assert pmr.check(_pr(additions=9_000), ["web/x.tsx"], [], min_lines=400, size=small_over_parent).ok
    own_big = diff_size.Size(added=600, raw_added=9_000, spurious_added=0, parent=976, method="compare")
    r = pmr.check(_pr(additions=9_000), ["web/x.tsx"], [], min_lines=400, size=own_big)
    assert not r.ok and "600 added lines over #976" in r.description


def test_a_stack_that_cant_be_read_counts_the_whole_hand_written_diff(monkeypatch):
    """A read failure never waives a review: the count falls back to every hand-written line of the diff."""
    import subprocess

    def boom(*a):
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(pmr, "_gh", boom)
    files = [{"filename": "auditor/x.py", "additions": 450}, {"filename": "uv.lock", "additions": 900}]
    size = pmr.own_size("o/r", 9, _pr(additions=1350), files)
    assert (size.added, size.parent) == (450, None)
    assert not pmr.check(_pr(additions=1350), ["auditor/x.py"], [], min_lines=400, size=size).ok


def test_main_sizes_the_pr_from_its_files_and_open_prs(monkeypatch):
    calls = []
    routes = {"repos/o/r/pulls/9": {**_pr(additions=5000), "state": "open", "number": 9},
              "repos/o/r/pulls/9/files?per_page=100": [{"filename": "web/package-lock.json", "additions": 4990},
                                                       {"filename": "auditor/x.py", "additions": 10}],
              "repos/o/r/issues/9/comments?per_page=100": []}

    def gh(*args):
        path = args[-1] if not args[0].startswith("repos/") else args[0]
        calls.append(args)
        if args[0].startswith("repos/") and "statuses" in args[0]:
            return {}
        if path.startswith("/repos/o/r/pulls?state=open"):
            return [] if "page=1" not in path else [{"number": 9, "head": {"sha": HEAD}}]
        if path.startswith("/repos/o/r/pulls/9/commits"):
            return [{"sha": HEAD}] if "page=1" in path else []
        return routes[path]

    monkeypatch.setattr(pmr, "_gh", _paged(gh, lambda path: routes[path]))
    monkeypatch.setattr(pmr, "min_added_lines", lambda: 400)
    assert pmr.main(["--repo", "o/r", "--pr", "9"]) == 0
    status = next(c for c in calls if "statuses" in c[0])
    assert "state=success" in status


@pytest.mark.parametrize("parent_base,parent_comments,want", [
    ("dev", [_marker(sha="b" * 40)], (3, 976)),  # a reviewed parent into dev: only the child's own lines
    ("dev", [], (1203, None)),  # an unreviewed parent's lines merge with the child: they count
    ("dev", [_marker(sha="c" * 40)], (1203, None)),  # a marker on an older parent head reviews nothing here
    ("feat/x", [_marker(sha="b" * 40)], (1203, None)),  # a PR into another base is no stack parent
])
def test_a_stack_parent_is_left_out_only_when_its_head_is_reviewed(monkeypatch, parent_base, parent_comments, want):
    """A one-line child of a big unreviewed parent would otherwise turn green and merge the parent's lines with it."""
    phead = "b" * 40

    def gh(*args):
        path = args[-1]
        if path.startswith("/repos/o/r/pulls?state=open"):
            return [{"number": 976, "head": {"sha": phead}, "base": {"ref": parent_base}}] \
                if path.endswith("page=1") else []
        if path.startswith("/repos/o/r/pulls/9/commits"):
            return [{"sha": phead}, {"sha": HEAD}] if path.endswith("page=1") else []
        if path == f"/repos/o/r/compare/{phead}...{HEAD}":
            return {"files": [{"filename": "auditor/x.py", "additions": 3}]}
        raise AssertionError(path)

    comments = {"repos/o/r/issues/976/comments?per_page=100": parent_comments}
    monkeypatch.setattr(pmr, "_gh", _paged(gh, lambda path: comments[path]))
    files = [{"filename": "auditor/x.py", "additions": 1203}]
    size = pmr.own_size("o/r", 9, _pr(additions=1203), files)
    assert (size.added, size.parent) == want


def test_a_stack_whose_compare_cant_be_read_counts_the_whole_diff(monkeypatch):
    """The per-file estimate undercounts a child that rewrote its reviewed parent's lines: it never waives a
    review, so the floor counts the whole hand-written diff instead."""
    import subprocess

    phead = "b" * 40

    def gh(*args):
        path = args[-1]
        if path.startswith("/repos/o/r/pulls?state=open"):
            return [{"number": 976, "head": {"sha": phead}, "base": {"ref": "dev"}}] if path.endswith("page=1") else []
        if path.startswith("/repos/o/r/pulls/9/commits"):
            return [{"sha": phead}, {"sha": HEAD}] if path.endswith("page=1") else []
        if path.startswith("/repos/o/r/compare/"):
            raise subprocess.CalledProcessError(1, "gh")
        if path.startswith("/repos/o/r/pulls/976/files"):
            # the parent added 500 lines to x.py; the child rewrote them as 500 new ones
            return [{"filename": "auditor/x.py", "additions": 500}] if path.endswith("page=1") else []
        raise AssertionError(path)

    monkeypatch.setattr(pmr, "_gh", _paged(gh, lambda path: [_marker(sha=phead)]))
    size = pmr.own_size("o/r", 9, _pr(additions=500), [{"filename": "auditor/x.py", "additions": 500}])
    assert (size.added, size.parent) == (500, None)
    assert not pmr.check(_pr(additions=500), ["auditor/x.py"], [], min_lines=400, size=size).ok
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
    # a value the status can't read is a cut it can't count, never a clean review (#1597)
    ("; dropped by the review's cap: at least 5.", "its cap dropped unknown finding(s)"),
    ("; dropped by the review's cap: seven.", "its cap dropped unknown finding(s)"),
    ("; dropped by the review's cap: 5-10.", "its cap dropped unknown finding(s)"),
    ("; dropped by the review's cap: 0 or more.", "its cap dropped unknown finding(s)"),
    ("; dropped by the review's cap: .", "its cap dropped unknown finding(s)"),  # a shell ran the backticked value
    ("; dropped by the review's cap:\n7.", "its cap dropped unknown finding(s)"),
    ("; dropped by the review's cap: none.", ""),
    ("; dropped by the review's cap: 0 findings.", ""),
    ("; dropped by the review's cap: 7 findings.", "its cap dropped 7 finding(s)"),
    # a later line that gives a count wins over one that can't be read
    ("; dropped by the review's cap: <n>.\nDropped by the review's cap: 3.", "its cap dropped 3 finding(s)"),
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


def test_a_very_long_run_of_spaces_after_the_cap_phrase_is_read_quickly():
    started = time.monotonic()
    said = pmr.cap_dropped(HEAD, [_capped("; dropped by the review's cap:" + " " * 60_000 + "x")])
    assert said == "unknown" and time.monotonic() - started < 2


def _review_sites():
    from auditor import pack_loop, unblock

    item = {"repo": "demo", "number": 3, "url": PR_URL, "branch": "fix/x", "state": "review"}
    sites = {"house rules": (ROOT / "auditor/house_rules.md").read_text().replace("<pr url>", PR_URL),
             "pack_loop.REVIEW": pack_loop.REVIEW.replace("{pr_url}", PR_URL),
             "unblock.steps": " ".join(unblock.steps("https://a", item))}
    return {name: " ".join(text.split()) for name, text in sites.items()}


def test_every_site_gives_the_one_review_command_and_the_same_cap_and_nit_rules():
    """The house rules are a markdown file, so this check is what keeps them equal to the constant."""
    command = pmr.review_command(PR_URL)
    assert command == f"/code-review high --fix --max-findings 20 {PR_URL} --include-nits"
    for name, text in _review_sites().items():
        assert text.count(command) == 1 and "through the Skill tool" in text, name
        # no other cap and no other form of the command beside it (the release step names the level alone)
        assert re.findall(r"--max-findings (\S+)", text) == [str(pmr.REVIEW_CAP)], name
        assert "/code-review high --fix" not in text.replace(command, ""), name
        assert pmr.CAP_RULE in text and pmr.NIT_RULE in text, name


def test_the_cap_rule_asks_for_a_line_the_status_reads_and_no_backticks_a_shell_would_run():
    line = "; dropped by the review's cap: <n>."
    assert f"lists {pmr.REVIEW_CAP} findings" in pmr.CAP_RULE and line in pmr.CAP_RULE
    for said, read in (("3", "3"), ("unknown", "unknown")):
        assert pmr.cap_dropped(HEAD, [_capped(line.replace("<n>", said))]) == read
    for name, text in _review_sites().items():
        assert "`unknown`" not in text and "`<n>`" not in text, name


def test_an_interactive_reviewer_records_its_review_with_its_own_token_and_the_pack_loops_does_not():
    """The loop writes its own reviews' rows (``pack_loop.fix_pr``): a session's record would be a second one."""
    from auditor import agent_tokens

    sites = _review_sites()
    assert "/audit/prs/reviewed" not in sites["pack_loop.REVIEW"]
    assert ("POST", "/audit/prs/reviewed") in agent_tokens.WORK_ROUTES
    for name in ("house rules", "unblock.steps"):
        text = sites[name]
        call = text[text.index("curl -s -X POST", text.index("Last, marker or not")):]
        assert "/audit/prs/reviewed" in call[:120] and "X-API-Token: $AI_AUDIT_AGENT_TOKEN" in call[:200], name
        body = json.loads(re.search(r"-d '(\{.*?\})'", call).group(1).replace("<pr>", "3"))
        assert set(body) == {"repo", "pr", "head", "level"} and body["pr"] == 3, name
        assert "carry on: the marker decides. Never use the shared API token" in text, name
        assert text.index("pre-merge-review head=") < text.index("Last, marker or not"), name
