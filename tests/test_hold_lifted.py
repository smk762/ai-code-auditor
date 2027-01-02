"""A person lifts an agent PR's hold, and the server marks the draft ready, once (auditor/pr_labeller.py, ``ready_lifted``)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from auditor import landing_entries, landing_queue, merge_trust, opened_prs, pr_card, pr_labels, pr_lease, pr_state, unblock
from tests.test_landing_queue import CFG
from tests.test_pr_labels import HEAD, REPO, _diff, _pack, _validated
from tests.test_pr_state import Forge

ROOT = Path(__file__).resolve().parents[1]
OWNER = {"__typename": "User", "login": "smk762"}
OPUS = "claude-code:claude-opus-5.5"
T0 = datetime(2027, 1, 2, 0, 0, tzinfo=UTC)
# The `Draft:` lines of #2761, #2779, #2792, #2809 and #2810, whose holds the owner lifted on 2027-01-02.
REAL_LINES = [
    "Draft: sensitive. The server labelled this PR touches-data-deletion and needs-human: it changes a test that deletes "
    "rows from the deal-nights store. A person should review it before merge.",
    "Draft: sensitive. The server labelled this PR touches-secrets and needs-human: it strengthens a test of the secret "
    "screen on PEM keys. A person should review it before merge.",
    "Draft: sensitive.", "Draft: sensitive.", "Draft: sensitive.",
]


class Lifting(Forge):
    """:class:`Forge` with each PR's timeline."""

    def __init__(self) -> None:
        super().__init__()
        self.minute = 0
        self.readied: list[int] = []
        self.comments: list[str] = []
        self.timeline_down = False
        self.since_read: dict[str, Any] = {}  # what changed between the pass's read of the PR and the last one

    def event(self, n: int, kind: str, label: str = "", actor: dict[str, str] | None = OWNER) -> None:
        self.minute += 1
        at = (T0 + timedelta(minutes=self.minute)).isoformat().replace("+00:00", "Z")
        self.prs[n].setdefault("events", []).append(
            {"__typename": kind, "createdAt": at, "actor": actor, **({"label": {"name": label}} if label else {})})

    def put(self, n: int, label: str, actor: dict[str, str] | None = OWNER) -> None:
        self.prs[n]["labels"].append(label)
        self.event(n, "LabeledEvent", label, actor)

    def take(self, n: int, label: str) -> None:
        self.prs[n]["labels"].remove(label)
        self.event(n, "UnlabeledEvent", label)

    def draft(self, n: int, on: bool = True) -> None:
        self.prs[n]["draft"] = on
        self.event(n, "ConvertToDraftEvent" if on else "ReadyForReviewEvent")

    def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if self.timeline_down:
            raise OSError("graphql down")
        pr = {**self.prs[variables["number"]], **self.since_read}
        return {"repository": {"pullRequest": {
            "id": pr["node_id"], "url": pr["url"], "state": "OPEN", "isDraft": pr["draft"], "body": pr["body"],
            "baseRefName": pr.get("base", "dev"), "isCrossRepository": pr.get("fork", False),
            "labels": {"nodes": [{"name": x} for x in pr["labels"]]},
            "timelineItems": {"nodes": list(pr.get("events") or [])}}}}

    def mark_ready(self, node_id: str) -> None:
        n = int(node_id.removeprefix("PR_"))
        self.readied.append(n)
        self.draft(n, on=False)

    def comment(self, slug: str, number: int, body: str) -> None:
        self.comments.append(body)


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Lifting:
    f = Lifting()
    monkeypatch.setenv(pr_card.ENV, "no-card-here")
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: f"acme/{repo}")
    monkeypatch.setattr(merge_trust, "fetch_pr", f.fetch)
    _pack(tmp_path)
    return f


def _held(out: Path, forge: Lifting, *, line: str = "Draft: sensitive.", proven: bool = True, **kw: Any) -> dict[str, Any]:
    """PR 1 as the server holds it: a sensitive diff, so a draft with ``needs-human`` and ``touches-auth``."""
    pr = forge.add(1, draft=True, body=f"{line}\n\nFixes it.\n", diff=_diff("src/auth/session.py"), **kw)
    if proven:
        _validated(out, pr["diff"])
    forge.put(1, pr_labels.NEEDS_HUMAN)
    forge.put(1, pr_labels.TOUCHES_AUTH)
    return pr


def _lift(forge: Lifting, actor: dict[str, str] | None = OWNER) -> None:
    """As #2761's was: the label first, then the hold's labels off."""
    forge.put(1, pr_labels.HOLD_LIFTED, actor)
    forge.take(1, pr_labels.NEEDS_HUMAN)
    forge.take(1, pr_labels.TOUCHES_AUTH)


def _pass(out: Path, forge: Lifting, **kw: Any) -> dict[str, Any]:
    return pr_state.run(out, hub=forge, owner="acme", repos={REPO}, **kw)


def _passes(out: Path, forge: Lifting) -> None:
    for _ in range(4):
        _pass(out, forge)


@pytest.mark.parametrize("line", [*dict.fromkeys(REAL_LINES), "Draft: evidence, sensitive"])
def test_a_lifted_draft_is_marked_ready_once_with_one_comment(tmp_path: Path, forge: Lifting, line: str) -> None:
    pr = _held(tmp_path, forge, line=line)
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.comments == []  # held
    _lift(forge)
    assert _pass(tmp_path, forge, dry_run=True)["prs"][0]["ready"] and pr["draft"] and forge.comments == []
    _passes(tmp_path, forge)
    assert not pr["draft"] and forge.readied == [1]
    [said] = forge.comments
    assert "hold-lifted" in said and "smk762" in said and "@" not in said
    assert pr["labels"] == [pr_labels.HOLD_LIFTED]  # a person's label stays


@pytest.mark.parametrize("actor", [
    {"__typename": "Bot", "login": "smk762"}, {"__typename": "User", "login": "somebody-else"}, None])
def test_a_bot_an_unlisted_login_or_an_unknown_one_lifts_nothing(tmp_path: Path, forge: Lifting, actor) -> None:
    pr = _held(tmp_path, forge)
    _lift(forge, actor)
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == [] and forge.comments == []


def test_the_newest_lifting_decides_who_lifted(tmp_path: Path, forge: Lifting) -> None:
    pr = _held(tmp_path, forge)
    _lift(forge)
    forge.take(1, pr_labels.HOLD_LIFTED)
    forge.put(1, pr_labels.HOLD_LIFTED, {"__typename": "Bot", "login": "argusauditagent"})
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == []


def test_a_lifting_github_does_not_show_leaves_a_draft_and_a_failed_read_is_tried_again(tmp_path: Path, forge: Lifting) -> None:
    pr = _held(tmp_path, forge)
    _lift(forge)
    forge.timeline_down = True
    assert _pass(tmp_path, forge)["errors"] == 1 and pr["draft"]
    forge.timeline_down = False
    events, pr["events"] = pr["events"], []
    _pass(tmp_path, forge)
    assert pr["draft"] and forge.readied == []
    pr["events"], pr["title"] = events, "the next change"
    _pass(tmp_path, forge)
    assert not pr["draft"]


@pytest.mark.parametrize("label", sorted({pr_labels.NEEDS_HUMAN, *pr_labels.HUMAN_REASONS, *pr_labels.UNDER_WAY,
                                          pr_labels.WAITING_FOR_PR, pr_labels.BLOCKED_BY_DEV, pr_labels.SWEEP_FAILED}))
def test_any_hold_wait_or_session_left_on_keeps_it_a_draft(tmp_path: Path, forge: Lifting, label: str) -> None:
    """Seen by the last read before the write, too: here it went on after the pass read the PR."""
    pr = _held(tmp_path, forge)
    _lift(forge)
    forge.since_read = {"labels": [pr_labels.HOLD_LIFTED, label]}
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == []


@pytest.mark.parametrize("since", [{"labels": []}, {"draft": False}, {"fork": True}, {"base": "main"},
                                   {"body": "Draft: blocked\n"}])
def test_what_changed_since_the_pass_read_it_counts(tmp_path: Path, forge: Lifting, since: dict[str, Any]) -> None:
    _held(tmp_path, forge)
    _lift(forge)
    forge.since_read = since
    _passes(tmp_path, forge)
    assert forge.readied == []


@pytest.mark.parametrize("line", [
    "Draft: blocked", "Draft: sensitive, blocked", "Draft: sensitive. Waiting for #12 to merge first.",
    "Draft: sensitive. It needs the owner's decision on the name.", "Draft: still writing it", "", "Draft:"])
def test_a_line_that_waits_on_something_else_or_gives_no_reason_keeps_it_a_draft(tmp_path: Path, forge: Lifting,
                                                                                 line: str) -> None:
    pr = _held(tmp_path, forge, line=line)
    _lift(forge)
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == []


def test_missing_evidence_keeps_it_a_draft_until_it_is_proven(tmp_path: Path, forge: Lifting) -> None:
    pr = _held(tmp_path, forge, proven=False)
    _lift(forge)
    dry = _pass(tmp_path, forge, dry_run=True)["prs"][0]  # before its evidence labels are on
    assert pr_labels.NEEDS_EVIDENCE in dry["added"] and not dry["ready"]
    _passes(tmp_path, forge)
    assert pr["draft"] and pr_labels.NEEDS_EVIDENCE in pr["labels"]
    _validated(tmp_path, pr["diff"])
    _passes(tmp_path, forge)
    assert not pr["draft"]


def test_an_evidence_reason_no_pack_can_prove_keeps_it_a_draft(tmp_path: Path, forge: Lifting) -> None:
    by_agent = ["Fix it\n\nAgent: claude-code:claude-opus-5.5\n"]
    pr = _held(tmp_path, forge, line="Draft: evidence, sensitive", messages=by_agent)
    _lift(forge)
    _passes(tmp_path, forge)
    assert pr["draft"]
    pr["body"] = "Draft: sensitive\n"
    _passes(tmp_path, forge)
    assert not pr["draft"]


def test_a_persons_own_pr_is_never_marked_ready(tmp_path: Path, forge: Lifting) -> None:
    pr = _held(tmp_path, forge, messages=["mine\n"])
    _lift(forge)
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == []


def test_a_lease_taken_since_the_pass_looked_is_respected(tmp_path: Path, forge: Lifting,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    pr = _held(tmp_path, forge)
    _lift(forge)
    monkeypatch.setattr(pr_state, "leases", lambda _out: {})
    pr_lease.claim(tmp_path, pr["url"], OPUS)
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == []


def test_a_person_who_makes_it_a_draft_again_is_left_alone_until_they_lift_again(tmp_path: Path, forge: Lifting) -> None:
    pr = _held(tmp_path, forge)
    _lift(forge)
    _passes(tmp_path, forge)
    forge.draft(1)
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == [1] and len(forge.comments) == 1
    forge.take(1, pr_labels.HOLD_LIFTED)
    _passes(tmp_path, forge)
    assert pr["draft"] and {pr_labels.NEEDS_HUMAN, pr_labels.TOUCHES_AUTH} <= set(pr["labels"])  # held again
    _lift(forge)
    _passes(tmp_path, forge)
    assert not pr["draft"] and forge.readied == [1, 1]


def _worked(forge: Lifting, mark: str, *, ends_ready: bool) -> None:
    """A session or a validation: its mark on, a draft, then (maybe) ready again, and the mark off last."""
    forge.put(1, mark)
    forge.draft(1)
    if ends_ready:
        forge.draft(1, on=False)
    forge.take(1, mark)


@pytest.mark.parametrize("mark", sorted(pr_labels.UNDER_WAY))
def test_a_draft_a_session_made_is_not_taken_for_a_persons(tmp_path: Path, forge: Lifting, mark: str) -> None:
    """Lifted while the PR was ready and ``touches-auth`` still on: the session's end leaves such a PR a draft."""
    pr = _held(tmp_path, forge)
    forge.draft(1, on=False)
    forge.put(1, pr_labels.HOLD_LIFTED)
    _worked(forge, mark, ends_ready=False)
    _passes(tmp_path, forge)
    assert pr["draft"]  # the hold's labels are on still
    forge.take(1, pr_labels.NEEDS_HUMAN)
    forge.take(1, pr_labels.TOUCHES_AUTH)
    _passes(tmp_path, forge)
    assert not pr["draft"] and forge.readied == [1]


@pytest.mark.parametrize("mark", sorted(pr_labels.UNDER_WAY))
def test_a_session_and_the_lifting_never_flip_a_pr_back_and_forth(tmp_path: Path, forge: Lifting, mark: str) -> None:
    pr = _held(tmp_path, forge)
    _lift(forge)
    _passes(tmp_path, forge)
    for _ in range(3):
        _worked(forge, mark, ends_ready=True)
        _passes(tmp_path, forge)
    _worked(forge, mark, ends_ready=False)  # left a draft on purpose: its author said so meanwhile
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == [1]


def test_marking_ready_leaves_an_approval_to_land_valid(tmp_path: Path, forge: Lifting) -> None:
    """The queue dates a push by the newest run of ``Tests``: that workflow must not start when a PR is marked ready."""
    pr = _held(tmp_path, forge)
    _lift(forge)
    forge.put(1, pr_labels.APPROVED_TO_LAND)
    _passes(tmp_path, forge)
    assert not pr["draft"] and pr_labels.APPROVED_TO_LAND in pr["labels"] and pr["head"] == HEAD
    flow = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8"))
    on = flow[True]["pull_request"]  # YAML reads the key `on` as true
    assert flow["name"] == landing_queue.PUSH_WORKFLOW
    assert "ready_for_review" not in ((on or {}).get("types") or ["opened", "synchronize", "reopened"])


def test_the_approver_check_is_the_landing_queues(tmp_path: Path, forge: Lifting, monkeypatch: pytest.MonkeyPatch) -> None:
    pr = _held(tmp_path, forge)
    _lift(forge)
    monkeypatch.setattr(landing_entries, "load_config", lambda: CFG)  # approves "owner", not smk762
    _passes(tmp_path, forge)
    assert pr["draft"] and forge.readied == []


def test_lifted_then_ready_then_offered_for_review(tmp_path: Path, forge: Lifting) -> None:
    """End to end: the label, the next five-minute pass, and the list the bots work from."""
    pr = _held(tmp_path, forge)
    (tmp_path / "pack_loop").mkdir(exist_ok=True)
    opened_prs.register(tmp_path, agent=OPUS, repo=REPO, pr=1, head=HEAD, pack_backed=True)

    def view(_url: str) -> dict[str, Any]:
        return {"state": "OPEN", "mergeable": "MERGEABLE", "headRefName": "fix/x", "headRefOid": HEAD, "body": pr["body"],
                "isDraft": pr["draft"], "labels": [{"name": n} for n in pr["labels"]],
                "commits": [{"messageHeadline": "Fix it", "messageBody": f"Agent: {OPUS}"}],
                "statusCheckRollup": [
                    {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"},
                    {"__typename": "StatusContext", "context": "pre-merge review", "state": "FAILURE"}]}

    _lift(forge)
    assert unblock.selection(tmp_path, view=view, now=T0) == []
    _pass(tmp_path, forge)
    later = T0 + timedelta(seconds=unblock.CACHE_S + 1)
    assert [(i["number"], i["state"]) for i in unblock.selection(tmp_path, view=view, now=later)] == [(1, "review")]
