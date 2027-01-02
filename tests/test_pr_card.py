"""The server's status card on every PR (auditor/pr_card.py): its rows are facts, the text under it the author's."""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import github_schema, merge_trust, pr_card, pr_labels, profile
from tests.test_pr_labels import HEAD, PACK, REPO, Hub, _diff, _pack

PROSE = ("rag-chat can already lease an Ollama model on another node.\n\n## Summary\n\n- two settings\n\n"
         "```\n<!-- pr-schema:v1 -->\n| Field | Value |\n```\n\n🤖 Generated with Claude Code")
READY = pr_card.Facts(title="feat(models): remote models", author="smk762", head_ref="feat/remote-models")


def _fetch(body: str = PROSE, *, draft: bool = False, title: str = "feat(x): a thing", author: str = "smk762",
           labels: list[str] | None = None, messages: tuple[str, ...] = ("Add it\n",), diff: str | None = None):
    return lambda repo, number: {
        "title": title, "draft": draft, "state": "open", "head": HEAD, "body": body, "node_id": "PR_7",
        "author": author, "head_ref": "feat/a-thing", "labels": labels or [], "messages": list(messages),
        "diff": diff or _diff(), "files": []}


@pytest.fixture(autouse=True)
def _on(monkeypatch) -> None:
    monkeypatch.setenv(pr_card.ENV, REPO)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: f"acme/{repo}")


def _fields(body: str) -> dict[str, str]:
    return {k: v.replace("`", "") for k, v in github_schema.parse_pr_body(body).fields.items()}


def test_unknown_waiting_labels_are_case_insensitively_deduplicated() -> None:
    body = github_schema.render_pr_body(github_schema.PrDocument(summary="x", waiting_on=("Foo", "foo")))
    got = _fields(pr_card.new_body(body, pr_card.Facts()))
    assert got["Waiting on"] == "foo"


# ── the body ─────────────────────────────────────────────────────────────────

def test_a_body_with_no_card_gets_one_and_keeps_its_text_byte_for_byte() -> None:
    new = pr_card.new_body(PROSE, READY)  # the marker in its code fence is the author's text, not a card
    assert new.startswith(github_schema.PR_SCHEMA_MARKER) and new.endswith(PROSE + "\n")
    assert github_schema.validate_pr_body(new, is_draft=False).ok
    assert _fields(new) == {"Status": "ready", "Kind": "feature", "Waiting on": "none", "Sensitive": "no",
                            "Evidence": "none stated", "Dependencies": "none", "ADR": "n/a", "Origin": "unknown"}


@pytest.mark.parametrize("body", ["", PROSE, "Draft: sensitive\n\nIt changes the workflow.\n",
                                  ("Intro.\n\n<!-- pr-schema:v1 -->\n\n| Field | Value |\n|---|---|\n"
                                   "| **Status** | `ready` |\n| **Kind** | `docs` |\n\n## Summary\n\nx\r\n")])
@pytest.mark.parametrize("draft", [False, True])
def test_a_second_sync_changes_nothing(body: str, draft: bool) -> None:
    facts = pr_card.Facts(draft=draft, labels=(pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH))
    once = pr_card.new_body(body, facts)
    assert pr_card.new_body(once, facts) == once
    assert once.count(pr_card.NOTE) == 1 and once.count("| **Status** |") == 1


def test_the_rows_are_the_facts_whatever_the_author_wrote() -> None:
    theirs = github_schema.render_pr_body(github_schema.PrDocument(
        summary="It adds a guard.", kind="docs", waiting_on=("needs-evidence", "#1147", "human-review"),
        evidence="tests", dependencies=("#1146",), adr="ADR-0007", origin="human"))
    facts = pr_card.Facts(draft=True, labels=(pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, "bug"),
                          registered_agent="claude-code:claude-fable-5.2")
    new = pr_card.new_body(theirs, facts)
    got = _fields(new)
    assert got["Status"] == "draft" and got["Sensitive"] == "yes (touches-auth)"
    assert got["Waiting on"] == "touches-auth, #1147, human-review"  # no label says needs-evidence
    assert got["Origin"] == "claude-code:claude-fable-5.2 (registered)"
    assert (got["Kind"], got["Evidence"], got["Dependencies"], got["ADR"]) == ("docs", "tests", "#1146", "ADR-0007")
    assert "## Summary\n\nIt adds a guard." in new


def test_what_the_author_calls_sensitive_or_held_stays_until_a_person_lifts_it() -> None:
    """The labels are the least the rows say: #1815 called itself ``guard, auth`` with no ``touches-*`` label on."""
    theirs = github_schema.render_pr_body(github_schema.PrDocument(
        summary="x", waiting_on=("needs-human", "touches-harness", "blocked-by-dev"), sensitive=("guard", "auth")))
    got = _fields(pr_card.new_body(theirs, pr_card.Facts()))
    assert got["Sensitive"] == "yes (guard, auth)" and got["Waiting on"] == "needs-human, touches-harness"
    labelled = pr_card.Facts(labels=(pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH))
    got = _fields(pr_card.new_body(theirs, labelled))
    assert got["Sensitive"] == "yes (touches-auth, guard, auth)" and got["Waiting on"] == "touches-auth, touches-harness"
    lifted = pr_card.Facts(labels=(*labelled.labels, pr_labels.HOLD_LIFTED))
    got = _fields(pr_card.new_body(theirs, lifted))
    assert got["Sensitive"] == "yes (touches-auth, guard, auth)" and got["Waiting on"] == "none"
    assert pr_card.new_body(pr_card.new_body(theirs, labelled), labelled) == pr_card.new_body(theirs, labelled)


def test_sensitive_entries_are_deduplicated_case_insensitively_in_order() -> None:
    theirs = github_schema.render_pr_body(github_schema.PrDocument(
        summary="x", sensitive=("Foo", "foo", "guard", "Guard")))
    got = _fields(pr_card.new_body(theirs, pr_card.Facts()))
    assert got["Sensitive"] == "yes (Foo, guard)"
    labelled = pr_card.Facts(labels=(pr_labels.TOUCHES_AUTH,))
    theirs = github_schema.render_pr_body(github_schema.PrDocument(
        summary="x", sensitive=("Touches-Auth", "touches-auth", "guard")))
    got = _fields(pr_card.new_body(theirs, labelled))
    assert got["Sensitive"] == "yes (touches-auth, guard)"


def test_a_lifted_hold_is_still_sensitive_and_waits_on_nothing() -> None:
    labels = (pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH, pr_labels.HOLD_LIFTED)
    got = _fields(pr_card.new_body("x", pr_card.Facts(labels=labels)))
    assert got["Sensitive"] == "yes (touches-auth)" and got["Waiting on"] == "none"


@pytest.mark.parametrize("line", ["Draft: evidence", "**Draft:** sensitive, blocked", "Draft: waits for the deploy"])
def test_the_authors_draft_line_is_kept_as_written(line: str) -> None:
    body = f"{line}\n\nWhy it waits.\n"
    new = pr_card.new_body(body, pr_card.Facts(draft=True))
    assert new.split("\n")[0] == line
    assert pr_labels.draft_reasons(new) == pr_labels.draft_reasons(body)
    assert pr_card.new_body(new, pr_card.Facts(draft=True)) == new
    ready = pr_card.new_body(new, pr_card.Facts(draft=False))  # marked ready since: the line and callout go
    assert pr_labels.draft_reasons(ready) is None and "> [!IMPORTANT]" not in ready and "Why it waits." in ready


def test_a_draft_that_gives_no_reason_gets_no_draft_line() -> None:
    """Code may mark a draft ready when its line says ``evidence`` alone, so a line the server made up could
    release a draft that waits on something else."""
    labels = (pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING)
    new = pr_card.new_body(PROSE, pr_card.Facts(draft=True, labels=labels, evidence_known=True, has_packs=True))
    assert pr_labels.draft_reasons(new) is None
    assert "**Draft — waiting on:** test-missing" in new and _fields(new)["Evidence"] == "missing: test-missing"
    assert not github_schema.validate_pr_body(new, is_draft=True).ok  # the check still asks its author for one


def test_a_body_whose_draft_line_would_read_differently_is_refused() -> None:
    two = "Draft: evidence\n\nIntro text.\n\nDraft: blocked\n<!-- pr-schema:v1 -->\n\nx"
    assert pr_labels.draft_reasons(two) == {"evidence"}
    with pytest.raises(ValueError, match="Draft: line"):
        pr_card.new_body(two, pr_card.Facts(draft=True))


def test_a_callout_the_server_wrote_follows_the_labels_and_the_authors_is_kept() -> None:
    waiting = pr_card.Facts(draft=True, labels=(pr_labels.NEEDS_EVIDENCE, pr_labels.TEST_MISSING))
    first = pr_card.new_body("x", waiting)
    later = pr_card.new_body(first, pr_card.Facts(draft=True, labels=(pr_labels.BLOCKED_BY_DEV,)))
    assert "waiting on:** blocked-by-dev" in later and "test-missing" not in later
    own = ("Draft: sensitive\n\n<!-- pr-schema:v1 -->\n> [!IMPORTANT]\n> **Draft — waiting on:** a person to read it"
           "\n\nx")
    assert "> **Draft — waiting on:** a person to read it" in pr_card.new_body(pr_card.new_body(own, waiting), waiting)
    note = ("<!-- pr-schema:v1 -->\n> [!NOTE]\n> Read the ADR first.\n\n| Field | Value |\n|---|---|\n"
            "| **Kind** | `docs` |\n\nx")
    assert "> Read the ADR first." in pr_card.new_body(note, READY)


def test_kind_and_origin_come_from_what_the_server_can_see() -> None:
    bot = pr_card.Facts(title="Bump smk762/argus-lens from 0.19.1 to 0.20.0", author="dependabot[bot]")
    got = _fields(pr_card.new_body("Bumps argus-lens.", bot))
    assert (got["Kind"], got["Origin"]) == ("chore", "dependabot[bot]")
    packs = pr_card.Facts(has_packs=True, evidence_known=True, credited_agent="cursor:grok-4.7")
    got = _fields(pr_card.new_body("x", packs))
    assert got["Kind"] == "pack-fix" and got["Origin"] == "cursor:grok-4.7 (validated its diff)"
    assert got["Evidence"] == "validate_patch proved its packs on this diff"
    claim = pr_card.Facts(title="fix: it", claimed_agents=("claude-code:claude-opus-5.6 | **Status** | `draft`",))
    new = pr_card.new_body("x", claim)
    got = _fields(new)
    assert got["Kind"] == "bugfix" and "from its commits' trailers" in got["Origin"]
    assert len(got) == 8 and got["Status"] == "ready"  # a trailer's text can't add or replace a row
    assert _fields(pr_card.new_body("x", pr_card.Facts(head_ref="docs/readme")))["Kind"] == "docs"


def test_a_marker_in_the_authors_prose_is_not_taken_for_the_card() -> None:
    body = "## Summary\n\nSee <!-- pr-schema:v1 --> for the card.\n\nmore\n"
    new = pr_card.new_body(body, READY)
    assert "See <!-- pr-schema:v1 --> for the card." in new and "more" in new
    assert pr_card.new_body(new, READY) == new


def test_an_authors_comment_or_quote_beside_the_card_is_kept() -> None:
    body = ("<!-- keep: rollout notes -->\n<!-- pr-schema:v1 -->\n\n| Field | Value |\n|---|---|\n"
            "| **Kind** | `docs` |\n\n> quoted wisdom\n\n## Summary\n\nx\n")
    new = pr_card.new_body(body, READY)
    assert "<!-- keep: rollout notes -->" in new and "> quoted wisdom" in new
    quoted = "> quoted wisdom\n\n<!-- pr-schema:v1 -->\n\n| Field | Value |\n|---|---|\n| **Kind** | `docs` |\n\nbody\n"
    assert "> quoted wisdom" in pr_card.new_body(quoted, READY)


def test_a_draft_with_no_marker_keeps_one_callout() -> None:
    body = "Draft: sensitive\n\n> [!IMPORTANT]\n> **Draft — waiting on:** a person to read it\n\n## Summary\n\nx\n"
    new = pr_card.new_body(body, pr_card.Facts(draft=True))
    assert new.count("[!IMPORTANT]") == 1
    assert "> **Draft — waiting on:** a person to read it" in new
    assert new.split("\n")[0] == "Draft: sensitive"
    assert pr_card.new_body(new, pr_card.Facts(draft=True)) == new
    note = ("Draft: sensitive\n\n<!-- pr-schema:v1 -->\n> [!NOTE]\n> Draft notes for later.\n\n"
            "| Field | Value |\n|---|---|\n| **Kind** | `docs` |\n\nx\n")
    carded = pr_card.new_body(note, pr_card.Facts(draft=True))
    assert "[!IMPORTANT]" in carded and "> Draft notes for later." in carded


def test_a_table_right_after_the_card_is_the_authors() -> None:
    body = ("<!-- pr-schema:v1 -->\n\n| Field | Value |\n|---|---|\n| **Kind** | `docs` |\n\n"
            "| extra | kept |\n|---|---|\n| a | b |\n")
    new = pr_card.new_body(body, READY)
    assert "| extra | kept |" in new and "| a | b |" in new


# ── one PR ───────────────────────────────────────────────────────────────────

def test_sync_writes_the_body_once(tmp_path: Path) -> None:
    hub = Hub()
    got = pr_card.sync_pr(REPO, 7, tmp_path, hub=hub, fetch=_fetch(diff=_diff("src/auth.py")))
    assert got == {"changed": True, "problem": ""}
    (method, path, sent), = hub.calls
    assert (method, path) == ("PATCH", f"/repos/acme/{REPO}/pulls/7") and sent["body"].endswith(PROSE + "\n")
    assert _fields(sent["body"])["Sensitive"] == "yes (touches-auth)"  # the label its diff earns, not yet on
    again = Hub()
    assert pr_card.sync_pr(REPO, 7, tmp_path, hub=again, fetch=_fetch(sent["body"], diff=_diff("src/auth.py"))) == {
        "changed": False, "problem": ""}
    assert again.calls == []
    dry = pr_card.sync_pr(REPO, 7, tmp_path, hub=again, fetch=_fetch(), dry_run=True)
    assert dry["changed"] and dry["body"].startswith(github_schema.PR_SCHEMA_MARKER) and again.calls == []
    reads = {"n": 0}

    def racing(repo, number):
        reads["n"] += 1
        body = PROSE if reads["n"] == 1 else PROSE + "\nedited\n"
        return _fetch(body, diff=_diff("src/auth.py"))(repo, number)

    raced = Hub()
    assert "changed while" in pr_card.sync_pr(REPO, 7, tmp_path, hub=raced, fetch=racing)["problem"]
    assert raced.calls == []


def test_a_pack_prs_evidence_row_is_validate_patchs(tmp_path: Path) -> None:
    _pack(tmp_path, status="unverified", kind="none", attempts=[{"outcome": "unverified", "reason": "no repro"}])
    msgs = (f"Fix it\n\nPack: {PACK}\nAgent: claude-code:claude-opus-5.5\n",)
    theirs = "<!-- pr-schema:v1 -->\n\n| Field | Value |\n|---|---|\n| **Evidence** | `tests` |\n"
    got = pr_card.sync_pr(REPO, 7, tmp_path, hub=Hub(), fetch=_fetch(theirs, messages=msgs), dry_run=True)
    fields = _fields(got["body"])
    assert fields["Evidence"] == "missing: test-missing" and fields["Kind"] == "pack-fix"
    assert fields["Waiting on"] == "test-missing" and "from its commits' trailers" in fields["Origin"]


def test_nothing_is_written_where_it_is_off_or_the_pr_cant_be_read(tmp_path: Path, monkeypatch) -> None:
    hub = Hub()

    def down(repo, number):
        raise merge_trust.PrUnavailable("GitHub: 502")

    assert "502" in pr_card.sync_pr(REPO, 7, tmp_path, hub=hub, fetch=down)["problem"]
    opened = _fetch()
    assert pr_card.sync_pr(REPO, 7, tmp_path, hub=hub,
                           fetch=lambda r, n: {**opened(r, n), "state": "closed"})["problem"] == "the PR is not open"
    assert pr_card.ENV in pr_card.sync_pr("elsewhere", 7, tmp_path, hub=hub, fetch=_fetch())["problem"]
    assert "over GitHub's" in pr_card.sync_pr(REPO, 7, tmp_path, hub=hub,
                                              fetch=_fetch("x" * pr_card.MAX_BODY))["problem"]
    monkeypatch.setenv(pr_card.ENV, "off")
    assert pr_card.sync_pr(REPO, 7, tmp_path, hub=hub, fetch=_fetch())["changed"] is False
    assert pr_card.sweep(tmp_path, hub=hub)["skipped"]
    assert hub.calls == []


def test_a_profile_edits_no_pr_body(tmp_path: Path, monkeypatch) -> None:
    def refused(what: str) -> None:
        raise profile.ProfileRefused(what)

    monkeypatch.setattr(profile, "refuse", refused)
    hub = Hub()
    with pytest.raises(profile.ProfileRefused, match="PR status cards"):
        pr_card.sync_pr(REPO, 7, tmp_path, hub=hub, fetch=_fetch())
    with pytest.raises(profile.ProfileRefused, match="PR status cards"):
        pr_card.sweep(tmp_path, hub=hub)
    assert hub.calls == [] and "error" in pr_card.sweep_quietly(tmp_path)


# ── every open PR ────────────────────────────────────────────────────────────

class SweepHub(Hub):
    def __init__(self, prs: list[dict]) -> None:
        super().__init__()
        self.prs = prs

    def open_prs(self, owner, label, *, query="", repos=None, tolerate_errors=False) -> list[dict]:
        assert (label, query, repos, tolerate_errors) == ("", "base:dev", {REPO}, True)
        return self.prs


def test_the_sweep_cards_every_open_pr_and_one_failure_spares_the_rest(tmp_path: Path, monkeypatch) -> None:
    seen: list[tuple[int, list[str]]] = []

    def sync_pr(repo, number, out, *, hub, current, dry_run):
        seen.append((number, current))
        if number == 2:
            raise RuntimeError("GitHub 502")
        return {"changed": number == 1, "problem": "left alone" if number == 3 else ""}

    monkeypatch.setattr(pr_card, "sync_pr", sync_pr)
    url = f"https://github.com/acme/{REPO}/pull/"
    hub = SweepHub([{"url": url + "1", "number": 1, "repo": REPO, "labels": ["bug"]},  # a person's own PR too
                    {"url": url + "2", "number": 2, "repo": REPO}, {"url": url + "3", "number": 3, "repo": REPO},
                    {"url": url + "4", "number": 4, "repo": "elsewhere"}, {"url": "search", "error": "cut off"}])
    rep = pr_card.sweep(tmp_path, hub=hub, owner="acme")
    assert seen == [(1, ["bug"]), (2, None), (3, None)]
    assert (rep["changed"], rep["problems"], rep["errors"]) == (1, 1, 2)


# ── registration ─────────────────────────────────────────────────────────────

def test_a_card_failure_never_refuses_a_registration(client, monkeypatch) -> None:
    from auditor import agent_tokens, opened_prs, pr_labeller

    monkeypatch.setattr(opened_prs, "lookup", lambda repo, number: opened_prs.ForgePr(head=HEAD, pack_backed=False))
    monkeypatch.setattr(pr_labeller, "label_pr", lambda repo, pr, out: {"added": [], "removed": [], "problem": ""})
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    monkeypatch.setattr(pr_card, "sync_pr", lambda repo, pr, out: {"changed": True, "problem": ""})
    r = client.post("/audit/prs/opened", json={"repo": REPO, "pr": 7}, headers={"X-API-Token": tok})
    assert r.status_code == 200 and r.json()["card"] == {"changed": True, "problem": ""}

    def down(repo, pr, out):
        raise OSError("GitHub unreachable")

    monkeypatch.setattr(pr_card, "sync_pr", down)
    r = client.post("/audit/prs/opened", json={"repo": REPO, "pr": 8}, headers={"X-API-Token": tok})
    assert r.status_code == 200 and r.json()["recorded"] is True
    assert r.json()["card"] == {"changed": False, "problem": "OSError: unreachable or unreadable; see the audit-api log"}
