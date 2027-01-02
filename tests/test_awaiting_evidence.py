"""The nightly re-validation of PRs held as drafts for want of validate_patch evidence (auditor/awaiting_evidence.py)."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from auditor import awaiting_evidence as ae

BASE = "b" * 40
HEAD = "a" * 40
PACK = "pack-ai-code-auditor-0123456789"


class FakeHub:
    def __init__(self, prs):
        self.prs = prs
        self.comments: list[tuple[int, str]] = []
        self.label_calls: list[tuple[int, list[str], list[str]]] = []
        self.ready: list[str] = []
        self.compared: list[tuple[str, str, str]] = []
        self.write_calls: list[tuple[str, str]] = []
        self.dropped: list[str] = []
        self.on = {x for p in prs for x in p.get("labels", ())}  # what GitHub has now, whatever the list said

    def open_prs(self, owner, label, *, query=""):
        assert label in (ae.LABEL, ae.LEGACY)
        return [p for p in self.prs if label in p.get("labels", ())]

    def compare(self, slug, base, head):
        self.compared.append((slug, base, head))
        return BASE, "diff --git a/x.py b/x.py\n"

    def comment(self, slug, number, body):
        self.write_calls.append(("POST", f"/repos/{slug}/issues/{number}/comments"))
        self.comments.append((number, body))

    def labels(self, slug, number, *, add, remove):
        self.write_calls.extend(("POST", f"/repos/{slug}/issues/{number}/labels") for _ in (add,))
        self.write_calls.extend(("DELETE", f"/repos/{slug}/issues/{number}/labels/{label}") for label in remove)
        self.label_calls.append((number, add, remove))

    def drop_label(self, slug, number, name):
        self.dropped.append(name)
        return name in self.on

    def mark_ready(self, node_id):
        self.write_calls.append(("POST", "/graphql"))
        self.ready.append(node_id)


def _pr(number=7, head=HEAD, labels=(ae.LABEL,), repo="ai-code-auditor", draft=True, packs=(PACK,)):
    msgs = [f"Fix it\n\nPack: {p}\n" for p in packs]
    return {"url": f"https://github.com/o/{repo}/pull/{number}", "number": number, "node_id": f"PR_{number}",
            "draft": draft, "body": "Draft: evidence", "head": head, "base_branch": "dev", "repo": repo, "slug": f"o/{repo}",
            "labels": list(labels), "messages": msgs}


def _passed(*packs, evidence="repro"):
    return {"passed": True, "patch_applied": True,
            "packs": [{"id": p, "status": "resolved", "evidence": evidence, "updated": True} for p in packs]}


TIMED_OUT = {"passed": False, "patch_applied": True, "errors": ["tests timed out after 600s"], "failure_summary": ["== ."]}


def _handed(reason):
    """The one label call of a handoff: needs-human and the reason on, needs-evidence kept (#1456)."""
    return [(7, [ae.NEEDS_HUMAN, reason, ae.SWEEP_FAILED], [])]


def _run(tmp_path, hub, post, **kw):
    return ae.run(tmp_path, hub=hub, post=post, repos={"ai-code-auditor"}, **kw)


def test_a_proven_pr_is_commented_unlabelled_and_marked_ready_never_merged(tmp_path):
    hub, sent = FakeHub([_pr()]), []
    rep = _run(tmp_path, hub, lambda body: sent.append(body) or _passed(PACK))
    assert rep["counts"] == {"proven": 1}
    assert sent == [{"repo": "ai-code-auditor", "patch": "diff --git a/x.py b/x.py\n", "pack_ids": [PACK],
                     "base_ref": BASE, "timeout_s": 1200, "agent": "ai-audit:awaiting-evidence"}]
    assert hub.compared == [("o/ai-code-auditor", "dev", HEAD)]
    assert hub.label_calls == [(7, [], [ae.LABEL])]
    assert hub.ready == ["PR_7"]
    assert PACK in hub.comments[0][1] and "repro" in hub.comments[0][1]
    assert hub.write_calls == [
        ("POST", "/graphql"),
        ("POST", "/repos/o/ai-code-auditor/issues/7/labels"),
        ("DELETE", "/repos/o/ai-code-auditor/issues/7/labels/needs-evidence"),
        ("POST", "/repos/o/ai-code-auditor/issues/7/comments"),
    ]
    assert not any("/merge" in path or "auto" in path for _, path in hub.write_calls)


def test_a_ready_pr_is_not_marked_ready_again(tmp_path):
    hub = FakeHub([_pr(draft=False)])
    _run(tmp_path, hub, lambda body: _passed(PACK))
    assert hub.ready == [] and hub.label_calls == [(7, [], [ae.LABEL])]


def test_a_label_failure_posts_no_comment_so_the_next_night_does_not_repeat_it(tmp_path):
    """Comment used to run before labels. A failed label update left LABEL on the PR, and every later night
    posted the same verdict again. Ready runs first so that failure still leaves the label on."""
    order: list[str] = []
    label_fails = {"n": 1}

    class Hub(FakeHub):
        def comment(self, slug, number, body):
            order.append("comment")
            super().comment(slug, number, body)

        def labels(self, slug, number, *, add, remove):
            order.append("labels")
            if label_fails["n"]:
                label_fails["n"] -= 1
                raise RuntimeError("labels down")
            super().labels(slug, number, add=add, remove=remove)

        def mark_ready(self, node_id):
            order.append("ready")
            super().mark_ready(node_id)
            for pr in self.prs:
                if pr.get("node_id") == node_id:
                    pr["draft"] = False

    hub = Hub([_pr()])
    rep = _run(tmp_path, hub, lambda b: _passed(PACK))
    assert rep["counts"] == {"proven": 1}
    assert order == ["ready", "labels"] and hub.comments == [] and hub.label_calls == []
    assert hub.ready == ["PR_7"]
    assert "PR update failed" in rep["outcomes"][0]["detail"]

    rep = _run(tmp_path, hub, lambda b: _passed(PACK))
    assert rep["counts"] == {"proven": 1}
    assert len(hub.comments) == 1 and hub.label_calls == [(7, [], [ae.LABEL])]
    assert order == ["ready", "labels", "labels", "comment"]


def test_a_comment_failure_puts_the_label_back_so_the_verdict_is_not_lost(tmp_path):
    """Comment runs after the label change. A failed comment used to leave the PR unselected: the label already
    gone, and for a handoff needs-human on, so no later night posted the verdict."""
    comment_fails = {"n": 1}

    class Hub(FakeHub):
        def comment(self, slug, number, body):
            if comment_fails["n"]:
                comment_fails["n"] -= 1
                raise RuntimeError("comments down")
            super().comment(slug, number, body)

        def mark_ready(self, node_id):
            super().mark_ready(node_id)
            for pr in self.prs:
                if pr.get("node_id") == node_id:
                    pr["draft"] = False

    hub = Hub([_pr()])
    rep = _run(tmp_path, hub, lambda b: _passed(PACK))
    assert hub.comments == [] and hub.ready == ["PR_7"]
    assert hub.label_calls == [(7, [], [ae.LABEL]), (7, [ae.LABEL], [])]
    assert "PR update failed" in rep["outcomes"][0]["detail"]

    rep = _run(tmp_path, hub, lambda b: _passed(PACK))
    assert len(hub.comments) == 1 and hub.label_calls[-1] == (7, [], [ae.LABEL])
    assert rep["counts"] == {"proven": 1}


def test_a_failed_handoff_comment_takes_needs_human_back_off(tmp_path):
    """needs-human alone drops the PR from the nightly selection. A comment that fails after that add must not leave
    it on, or the reason is never posted."""
    comment_fails = {"n": 1}

    class Hub(FakeHub):
        def comment(self, slug, number, body):
            if comment_fails["n"]:
                comment_fails["n"] -= 1
                raise RuntimeError("comments down")
            super().comment(slug, number, body)

    hub = Hub([_pr()])
    failed = {"passed": False, "patch_applied": True, "errors": ["assert 1 == 2"],
              "failure_summary": ["assert 1 == 2"]}
    rep = _run(tmp_path, hub, lambda b: failed)
    assert hub.comments == []
    assert hub.label_calls == [(7, [ae.NEEDS_HUMAN, "test-failing", ae.SWEEP_FAILED], []),
                               (7, [], [ae.NEEDS_HUMAN, "test-failing", ae.SWEEP_FAILED])]
    assert "PR update failed" in rep["outcomes"][0]["detail"]

    rep = _run(tmp_path, hub, lambda b: failed)
    assert len(hub.comments) == 1 and hub.label_calls[-1] == (7, [ae.NEEDS_HUMAN, "test-failing", ae.SWEEP_FAILED], [])
    assert rep["counts"] == {"failed": 1}


def test_a_ready_failure_drops_no_label_and_posts_no_comment(tmp_path):
    """Dropping the label before mark_ready left a proven draft unselected: still a draft, no comment,
    and the next night never saw it."""
    ready_fails = {"n": 1}

    class Hub(FakeHub):
        def mark_ready(self, node_id):
            if ready_fails["n"]:
                ready_fails["n"] -= 1
                raise RuntimeError("graphql down")
            super().mark_ready(node_id)

    hub = Hub([_pr()])
    rep = _run(tmp_path, hub, lambda b: _passed(PACK))
    assert rep["counts"] == {"proven": 1}
    assert hub.ready == [] and hub.label_calls == [] and hub.comments == []
    assert "PR update failed" in rep["outcomes"][0]["detail"]

    rep = _run(tmp_path, hub, lambda b: _passed(PACK))
    assert hub.ready == ["PR_7"] and hub.label_calls == [(7, [], [ae.LABEL])] and len(hub.comments) == 1


def test_env_failures_retry_quietly_then_escalate_and_a_new_head_resets_the_count(tmp_path):
    hub = FakeHub([_pr()])
    for night in range(1, ae.MAX_ENV_FAILURES):
        rep = _run(tmp_path, hub, lambda body: TIMED_OUT)
        assert rep["counts"] == {"env": 1}
        assert rep["prs"][_pr()["url"]]["env_failures"] == night
        assert hub.comments == [] and hub.label_calls == []
    hub.prs = [_pr(head="c" * 40)]  # the agent pushed: the count starts again
    rep = _run(tmp_path, hub, lambda body: TIMED_OUT)
    assert rep["counts"] == {"env": 1} and rep["prs"][_pr()["url"]]["env_failures"] == 1
    for _ in range(ae.MAX_ENV_FAILURES - 1):
        rep = _run(tmp_path, hub, lambda body: TIMED_OUT)
    assert rep["counts"] == {"escalated": 1}
    assert hub.label_calls == _handed("test-timeout")
    assert "timed out" in hub.comments[0][1] and rep["prs"][_pr()["url"]]["result"] == "escalated"  # remembered by head


@pytest.mark.parametrize("fail", [
    TimeoutError("timed out"),                                   # the read: the server is still running it
    urllib.error.URLError(TimeoutError("timed out")),            # the connect
    urllib.error.HTTPError("u", 408, "Request Timeout", {}, None),  # a proxy or server gave up waiting
])
def test_no_answer_in_time_counts_toward_the_commit_so_it_cannot_retry_every_night(tmp_path, fail):
    """A client timeout used to be an uncounted error: retried every night, forever, on the same commit."""
    hub = FakeHub([_pr()])

    def post(body):
        raise fail

    for night in range(1, ae.MAX_ENV_FAILURES):
        rep = _run(tmp_path, hub, post)
        assert rep["counts"] == {"env": 1} and rep["prs"][_pr()["url"]]["env_failures"] == night
    rep = _run(tmp_path, hub, post)
    assert rep["counts"] == {"escalated": 1}
    assert hub.label_calls == _handed("test-timeout")


def test_a_gateway_timeout_counts_as_still_running_not_an_uncounted_retry(tmp_path):
    """504: a reverse proxy gave up waiting for the upstream, so the run may still be going.

    It must count like a client timeout. Treating it as a plain 5xx retried the same commit every night
    and could start a second validate_patch while the first was still running.
    """
    hub = FakeHub([_pr()])

    def post(body):
        raise urllib.error.HTTPError("u", 504, "Gateway Timeout", {}, None)

    for night in range(1, ae.MAX_ENV_FAILURES):
        rep = _run(tmp_path, hub, post)
        assert rep["counts"] == {"env": 1} and rep["prs"][_pr()["url"]]["env_failures"] == night
        assert hub.comments == [] and hub.label_calls == []
    rep = _run(tmp_path, hub, post)
    assert rep["counts"] == {"escalated": 1}
    assert hub.label_calls == _handed("test-timeout")


def test_a_refusal_by_the_open_timeout_circuit_counts_as_a_timeout(tmp_path):
    from auditor import validate_circuit

    refused = {"passed": False, "skipped": True, "patch_applied": True, "errors": [], "circuit": "open",
               "skipped_reason": "validate_patch refuses ai-code-auditor on base commit abc: its tests timed out "
                                 f"2 run(s) in a row. Way past: {validate_circuit.CLEAR_HINT}"}
    assert ae.classify(refused, [PACK])[0] == "env"


def test_the_default_per_run_timeout_is_the_validator_limit(tmp_path, set_limits):
    set_limits({"validate.test_timeout_s": 900})
    sent = []
    _run(tmp_path, FakeHub([_pr()]), lambda body: sent.append(body) or _passed(PACK))
    assert sent[0]["timeout_s"] == 900


@pytest.mark.parametrize(("body", "result", "reason"), [
    ({"passed": False, "patch_applied": True, "errors": [], "failure_summary": ["test_x failed"]}, "failed",
     "test-failing"),
    ({"passed": False, "patch_applied": False, "patch_error": "does not apply"}, "no_patch", "evidence-stale"),
])
def test_a_real_failure_goes_to_a_person_at_once(tmp_path, body, result, reason):
    hub = FakeHub([_pr()])
    rep = _run(tmp_path, hub, lambda b: body)
    assert rep["counts"] == {result: 1}
    assert hub.label_calls == _handed(reason) and hub.ready == []
    assert hub.comments[0][1].startswith(ae.NEEDS_HUMAN)


def test_one_unresolved_pack_of_two_is_weak_not_proven(tmp_path):
    other = "pack-ai-code-auditor-9999999999"
    hub = FakeHub([_pr(packs=(PACK, other))])
    rep = _run(tmp_path, hub, lambda b: _passed(PACK))
    assert rep["counts"] == {"weak": 1} and hub.ready == []


def test_a_pr_naming_no_pack_is_never_validated(tmp_path):
    hub, sent = FakeHub([_pr(packs=())]), []
    rep = _run(tmp_path, hub, lambda b: sent.append(b) or _passed())
    assert rep["counts"] == {"no_packs": 1} and sent == [] and hub.compared == []
    assert hub.label_calls == _handed("evidence-stale")


def test_needs_human_prs_and_other_repos_are_left_alone(tmp_path):
    hub, sent = FakeHub([_pr(1, labels=(ae.LABEL, ae.NEEDS_HUMAN)), _pr(2, repo="elsewhere")]), []
    rep = _run(tmp_path, hub, lambda b: sent.append(b) or _passed(PACK))
    assert rep["outcomes"] == [] and sent == [] and hub.comments == []


WEAK = {"passed": True, "patch_applied": True, "packs": [{"id": PACK, "status": "unverified", "reason": "no test"}]}


def test_a_pr_that_only_lacks_proof_stays_with_the_agents(tmp_path):
    """needs-human would stop the agents who could write the test it lacks."""
    hub = FakeHub([_pr()])
    assert _run(tmp_path, hub, lambda b: WEAK)["counts"] == {"weak": 1}
    [(number, added, _)] = hub.label_calls
    assert number == 7 and {"test-missing", ae.SWEEP_FAILED} <= set(added) and ae.NEEDS_HUMAN not in added
    assert hub.comments[0][1].startswith(ae.SWEEP_FAILED) and ae.NEEDS_HUMAN not in hub.comments[0][1]
    hub.prs = [_pr(labels=(ae.LABEL, "test-missing", ae.SWEEP_FAILED))]
    assert _run(tmp_path, hub, lambda b: WEAK)["outcomes"] == []  # still one try per commit


RELANDS = {**WEAK, "reland_hold": 're-lands abc1234 ("Revert x", 9 of its removed lines)'}


def test_a_pr_that_re_lands_a_revert_goes_to_a_person(tmp_path):
    """No test an agent writes clears a person's revert."""
    hub = FakeHub([_pr()])
    assert _run(tmp_path, hub, lambda b: RELANDS)["counts"] == {"weak": 1}
    assert hub.label_calls == _handed("test-missing")
    assert hub.comments[0][1].startswith(ae.NEEDS_HUMAN) and "reland_reviewed" in hub.comments[0][1]


@pytest.mark.parametrize("answer", [WEAK, RELANDS, {"passed": False, "patch_applied": True, "failure_summary": ["test_x failed"]},
                                    {"passed": False, "patch_applied": False, "patch_error": "does not apply"}])
def test_a_failed_sweep_never_puts_a_lifted_hold_back(tmp_path, answer):
    hub = FakeHub([_pr(labels=(ae.LABEL, "hold-lifted"))])
    _run(tmp_path, hub, lambda b: answer)
    [(_, added, removed)] = hub.label_calls
    assert ae.SWEEP_FAILED in added and ae.NEEDS_HUMAN not in added and "hold-lifted" not in removed
    assert ae.NEEDS_HUMAN not in hub.comments[0][1]


@pytest.mark.parametrize("before", [(), ("needs-human", "touches-auth"), ("needs-human", "test-failing"), ("hold-lifted",)])
@pytest.mark.parametrize("answer", [RELANDS, {"passed": False, "patch_applied": True, "failure_summary": ["test_x failed"]},
                                    {"passed": False, "patch_applied": False, "patch_error": "does not apply"}])
def test_a_failed_validation_ends_the_approval_to_land(tmp_path, monkeypatch, answer, before):
    """The approval came before this verdict. A hold that was on already gets no new date, so the label itself comes off."""
    monkeypatch.setattr(ae.pre_escalation, "evaluate_pre_escalation", lambda *a, **k: pytest.fail("no session, no close"))
    pr = _pr(labels=(ae.LABEL, "approved-to-land", *before))
    hub = FakeHub([pr])
    ae.process(pr, hub, lambda b: answer, {}, output_dir=tmp_path)
    [(_, added, _removed)] = hub.label_calls
    assert hub.dropped == ["approved-to-land"] and "approved-to-land" in hub.comments[0][1]
    assert (ae.NEEDS_HUMAN in added) == (not {"needs-human", "hold-lifted"} & set(before))


def test_a_pr_that_only_lacks_proof_keeps_its_approval(tmp_path):
    hub = FakeHub([_pr(labels=(ae.LABEL, "approved-to-land"))])
    _run(tmp_path, hub, lambda b: WEAK)
    [(_, added, removed)] = hub.label_calls
    assert ae.NEEDS_HUMAN not in added and "approved-to-land" not in removed and not hub.dropped


FAILED = {"passed": False, "patch_applied": True, "failure_summary": ["test_x failed"]}


def test_an_approval_given_after_the_sweep_read_its_list_ends_too(tmp_path, monkeypatch):
    monkeypatch.setattr(ae.pre_escalation, "evaluate_pre_escalation", lambda *a, **k: pytest.fail("no session, no close"))
    hub = FakeHub([])
    hub.on = {"approved-to-land"}
    ae.process(_pr(labels=(ae.LABEL, "needs-human", "touches-auth")), hub, lambda b: FAILED, {}, output_dir=tmp_path)
    assert hub.dropped == ["approved-to-land"] and "approved-to-land" in hub.comments[0][1]


def test_the_approval_ends_though_the_rest_of_the_label_update_is_refused(tmp_path):
    """The labels fail one night and the comment the next: the PR is unapproved from the first, and the comment that
    does post says so."""
    class Refusing(FakeHub):
        refuse = {"labels"}

        def labels(self, slug, number, *, add, remove):
            if "labels" in self.refuse:
                raise RuntimeError("GitHub 502")
            super().labels(slug, number, add=add, remove=remove)

        def comment(self, slug, number, body):
            if "comment" in self.refuse:
                raise RuntimeError("GitHub 502")
            super().comment(slug, number, body)

    hub = Refusing([_pr(labels=(ae.LABEL, "approved-to-land"))])
    _run(tmp_path, hub, lambda b: FAILED)
    assert hub.dropped == ["approved-to-land"] and not hub.comments
    hub.on, hub.prs, hub.refuse = set(), [_pr()], {"comment"}
    _run(tmp_path, hub, lambda b: FAILED)
    hub.refuse = set()
    _run(tmp_path, hub, lambda b: TIMED_OUT)  # says nothing, and forgets nothing
    assert not hub.comments
    rep = _run(tmp_path, hub, lambda b: FAILED)
    assert "`approved-to-land` was taken off" in hub.comments[0][1]
    assert rep["prs"][_pr()["url"]]["result"] == "failed" and "approval_ended" not in rep["prs"][_pr()["url"]]


@pytest.mark.parametrize("refusals", [1, 2])
def test_a_refused_end_of_the_approval_is_tried_again_once_the_hold_is_on(tmp_path, refusals):
    class Refusing(FakeHub):
        left = refusals

        def drop_label(self, slug, number, name):
            assert bool(self.label_calls) == (self.left < refusals)  # first before the labels, then after them
            if self.left:
                self.left -= 1
                raise RuntimeError("GitHub 502")
            return super().drop_label(slug, number, name)

    hub = Refusing([_pr(labels=(ae.LABEL, "approved-to-land"))])
    rep = _run(tmp_path, hub, lambda b: FAILED)
    assert ae.NEEDS_HUMAN in hub.label_calls[0][1]  # newer than the approval, so the queue waits
    assert len(hub.label_calls) == 1  # and stays on
    assert len(hub.comments) == (1 if refusals == 1 else 0)
    assert bool(rep["prs"][_pr()["url"]].get("result")) == (refusals == 1)  # else the next night takes it again


class Stubborn(FakeHub):
    """GitHub's labels as they stand, refusing the calls named in ``refuse``."""
    refuse: set[str] = set()

    def drop_label(self, slug, number, name):
        self.dropped.append(name)
        if "drop" in self.refuse:
            raise RuntimeError("GitHub 502")
        was, self.on = name in self.on, self.on - {name}
        return was

    def labels(self, slug, number, *, add, remove):
        if "labels" in self.refuse:
            raise RuntimeError("GitHub 502")
        super().labels(slug, number, add=add, remove=remove)
        self.on = (self.on | set(add)) - set(remove)
        self.prs[0]["labels"] = sorted(self.on)


@pytest.mark.parametrize("before", [("needs-human", "touches-auth"), ("hold-lifted",)])
@pytest.mark.parametrize("refuse", [{"drop"}, {"drop", "labels"}])
def test_an_approval_github_wont_take_off_is_tried_again_the_next_night(tmp_path, before, refuse):
    """On a commit an earlier night gave up on too: a person took sweeper-unblock-failed off for another try."""
    unrunnable = {"skipped": True, "skipped_reason": "no project to run"}
    pr = _pr(labels=(ae.LABEL, "approved-to-land", *before))
    (tmp_path / ae.REPORT_NAME).write_text(json.dumps({"prs": {pr["url"]: {"head": HEAD, "result": "unrunnable"}}}))
    hub = Stubborn([pr])
    hub.refuse = refuse
    _run(tmp_path, hub, lambda b: unrunnable)
    assert len(hub.dropped) == 2 and "approved-to-land" in hub.on and not hub.comments
    hub.refuse = set()
    _run(tmp_path, hub, lambda b: unrunnable)
    assert "approved-to-land" not in hub.on and "`approved-to-land` was taken off" in hub.comments[0][1]


def test_an_approval_taken_off_with_the_answer_lost_is_still_told(tmp_path):
    class Lost(Stubborn):
        def drop_label(self, slug, number, name):
            was = super().drop_label(slug, number, name)
            if len(self.dropped) == 1:
                raise TimeoutError("no answer")
            return was

    hub = Lost([_pr(labels=(ae.LABEL, "approved-to-land"))])
    _run(tmp_path, hub, lambda b: FAILED)
    assert "`approved-to-land` was taken off" in hub.comments[0][1]


@pytest.mark.parametrize("answer", [FAILED, _passed(PACK)])
def test_a_verdict_on_an_old_commit_leaves_the_pr_and_its_new_approval_alone(tmp_path, answer):
    hub = Stubborn([_pr(labels=(ae.LABEL, "approved-to-land"))])
    hub.pr_state, hub.pr_head = (lambda s, n: "open"), (lambda s, n: "f" * 40)
    rep = _run(tmp_path, hub, lambda b: answer)
    assert rep["counts"] == {"ended": 1} and rep["prs"] == {}
    assert not (hub.dropped or hub.label_calls or hub.comments or hub.ready)


def test_the_approval_ends_though_the_pr_cant_be_read(tmp_path):
    def unreadable(slug, number):
        raise RuntimeError("GitHub 502")

    hub = Stubborn([_pr(labels=(ae.LABEL, "approved-to-land"))])
    hub.pr_state = unreadable
    rep = _run(tmp_path, hub, lambda b: FAILED)
    assert rep["counts"] == {"error": 1} and "approved-to-land" not in hub.on
    assert rep["prs"][_pr()["url"]]["approval_ended"] is True


def test_an_approval_given_again_and_kept_isnt_called_off(tmp_path):
    pr = _pr(labels=(ae.LABEL, "approved-to-land"))
    hub = FakeHub([pr])
    ae.process(pr, hub, lambda b: WEAK, {"head": HEAD, "approval_ended": True})
    assert "approved-to-land" not in hub.comments[0][1] and not hub.dropped


def test_a_commit_proven_after_its_approval_ended_says_so(tmp_path):
    pr = _pr()
    hub = FakeHub([pr])
    o = ae.process(pr, hub, lambda b: _passed(PACK), {"head": HEAD, "approval_ended": True})
    assert o.result == "proven" and "`approved-to-land` was taken off" in hub.comments[0][1] and not hub.dropped
    pr = _pr(labels=(ae.LABEL, "approved-to-land"))  # a person has put it on again since
    hub = FakeHub([pr])
    ae.process(pr, hub, lambda b: _passed(PACK), {"head": HEAD, "approval_ended": True})
    assert "approved-to-land" not in hub.comments[0][1] and not hub.dropped


def test_the_sweeper_takes_a_held_or_test_missing_pr_once_per_commit(tmp_path):
    """A touches-* hold stops the merge, not the sweeper (argus-cull#225 was never tried); what it can't clear gets
    sweeper-unblock-failed and is left alone until a new commit."""
    held = (ae.LABEL, ae.NEEDS_HUMAN, "touches-workflows", "test-missing")
    hub = FakeHub([_pr(labels=held)])
    assert _run(tmp_path, hub, lambda b: WEAK)["counts"] == {"weak": 1}
    assert hub.label_calls == [(7, [ae.SWEEP_FAILED], [])] and ae.SWEEP_FAILED in hub.comments[0][1]
    hub.prs = [_pr(labels=(*held, ae.SWEEP_FAILED))]
    assert _run(tmp_path, hub, lambda b: WEAK)["outcomes"] == []  # this commit: given up on
    hub.prs = [_pr(labels=(*held, ae.SWEEP_FAILED), head="c" * 40)]
    assert _run(tmp_path, hub, lambda b: TIMED_OUT)["counts"] == {"env": 1}
    assert _run(tmp_path, hub, lambda b: _passed(PACK))["counts"] == {"proven": 1}  # a timeout gives nothing up
    assert hub.label_calls[-1] == (7, [], [ae.LABEL, "test-missing", ae.SWEEP_FAILED]) and hub.ready == []


def test_an_env_retry_on_a_new_commit_does_not_keep_the_old_handoff(tmp_path):
    """A handoff's result belongs to that head. An env retry after a new commit must not carry it forward,
    or the record pairs the new head with a verdict it never earned and a later night can skip it."""
    url = _pr()["url"]
    hub = FakeHub([_pr()])
    rep = _run(tmp_path, hub, lambda b: WEAK)
    assert rep["counts"] == {"weak": 1} and rep["prs"][url]["result"] == "weak"

    # the blocker labels are gone, so the same commit is tried again and times out: that handoff stays
    hub.prs = [_pr(labels=(ae.LABEL,))]
    rep = _run(tmp_path, hub, lambda b: TIMED_OUT)
    assert rep["counts"] == {"env": 1}
    assert rep["prs"][url]["head"] == HEAD and rep["prs"][url]["result"] == "weak"
    assert rep["prs"][url]["env_failures"] == 1

    new = "c" * 40
    hub.prs = [_pr(head=new, labels=(ae.LABEL, "test-missing", ae.SWEEP_FAILED))]
    sent: list[int] = []
    rep = _run(tmp_path, hub, lambda b: sent.append(1) or TIMED_OUT)
    assert sent == [1] and rep["counts"] == {"env": 1}
    saved = rep["prs"][url]
    assert saved["head"] == new and saved["env_failures"] == 1 and "result" not in saved

    sent.clear()
    rep = _run(tmp_path, hub, lambda b: sent.append(1) or TIMED_OUT)
    assert sent == [1] and rep["counts"] == {"env": 1}  # the new commit is re-validated, not skipped
    assert rep["prs"][url]["head"] == new and "result" not in rep["prs"][url]
    assert rep["prs"][url]["env_failures"] == 2


def test_a_run_stopped_half_way_keeps_what_it_handed_over(tmp_path):
    """The record alone says a commit was given up on: lost, the next night posts the same handoff again."""
    first, second = _pr(labels=(ae.LABEL, "test-missing")), {**_pr(), "number": 8, "url": "u/8"}
    answers = iter([WEAK])

    def post(body):
        for answer in answers:
            return answer
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, FakeHub([first, second]), post)
    first["labels"] += [ae.NEEDS_HUMAN, ae.SWEEP_FAILED]
    hub = FakeHub([first])
    assert _run(tmp_path, hub, lambda b: WEAK)["outcomes"] == [] and hub.comments == []


@pytest.mark.parametrize("draft", [True, False])
def test_a_proven_pr_still_on_hold_says_a_person_takes_the_label_off(tmp_path, draft):
    """needs-human from an earlier failed try stays: the comment names it, not the PR's Draft: line."""
    pr = {**_pr(labels=(ae.LABEL, ae.NEEDS_HUMAN, ae.SWEEP_FAILED)), "draft": draft, "body": "Draft: evidence\n"}
    hub = FakeHub([pr])
    assert _run(tmp_path, hub, lambda b: _passed(PACK))["counts"] == {"proven": 1} and hub.ready == []
    body = hub.comments[0][1]
    assert "`needs-human` is still on" in body and "`Draft:` line" not in body and "already ready" not in body


@pytest.mark.parametrize("labels", [
    ("human-only",), ("human-only", ae.NEEDS_HUMAN, "agent-cant-fix"), (ae.NEEDS_HUMAN,),
    (ae.NEEDS_HUMAN, "agent-cant-fix", "agent-unavailable"),
    (ae.NEEDS_HUMAN, ae.SWEEP_FAILED, "agent-unavailable"), ("human-only", ae.SWEEP_FAILED)])
def test_the_sweeper_leaves_what_a_person_holds(labels):
    assert not ae.selected(_pr(labels=(ae.LABEL, *labels)), {})


@pytest.mark.parametrize("why", ["agent-cant-fix", "fix-attempts-exhausted"])
def test_a_pr_an_agent_gave_up_on_still_gets_its_evidence_and_keeps_its_hold(tmp_path, why):
    """2026-12-24: ai-code-auditor #1522, #1592 and #1675 were handed over for CI, their evidence went stale, and the
    sweeper passed them by, so a person had nothing current to merge on."""
    pr = {**_pr(labels=(ae.LABEL, ae.NEEDS_HUMAN, "touches-secrets", why)), "draft": False}
    hub = FakeHub([pr])
    assert _run(tmp_path, hub, lambda b: _passed(PACK))["counts"] == {"proven": 1} and hub.ready == []
    assert all(n not in removed for _num, _add, removed in hub.label_calls for n in (ae.NEEDS_HUMAN, why))


def test_a_given_up_pr_takes_a_place_only_after_the_others(tmp_path):
    held = {**_pr(labels=(ae.LABEL, ae.NEEDS_HUMAN, "agent-cant-fix")), "url": "https://github.com/o/r/pull/1"}
    free = {**_pr(), "url": "https://github.com/o/r/pull/2"}
    rep = ae.run(tmp_path, hub=FakeHub([held, free]), post=lambda b: _passed(PACK), repos={free["repo"]}, limit=1)
    assert [o["url"] for o in rep["outcomes"]] == [free["url"]]


def _queue():
    held = (ae.LABEL, ae.NEEDS_HUMAN, "touches-secrets")
    rows = [(1, (*held, "agent-cant-fix"), "2026-12-01"), (2, held, "2026-12-02"), (3, held, "2026-12-30"),
            (4, (ae.LABEL,), "2026-12-31"), (5, (ae.LABEL,), "2026-12-29"), (6, (ae.LABEL,), "")]
    return [{**_pr(number=n, labels=labels), "waiting_since": since} for n, labels, since in rows]


def test_the_longest_waiting_pr_nobody_holds_goes_first(tmp_path):
    """2027-01-01: 34 PRs were eligible for 5 places, taken newest first, so #2735, which no person held, never got one."""
    rep = _run(tmp_path, FakeHub(_queue()), lambda b: _passed(PACK))
    assert [o["number"] for o in rep["outcomes"]] == [5, 4, 6, 2, 3, 1] and rep["not_reached"] == 0


def test_no_pr_is_started_once_the_time_is_used(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ae.time, "monotonic", lambda: now[0])

    def post(body):
        now[0] += 50 * 60
        return _passed(PACK)

    rep = _run(tmp_path, FakeHub(_queue()), post, minutes=90)
    assert [o["number"] for o in rep["outcomes"]] == [5, 4] and rep["not_reached"] == 4


def test_no_pr_is_started_too_late_in_the_night(tmp_path, monkeypatch):
    """2026-12-31: the sweep began 5 h 52 min into a night that is stopped at 8 h, with the trust steps still to come."""
    now, hub = [0.0], FakeHub(_queue())
    monkeypatch.setattr(ae.time, "monotonic", lambda: now[0])
    run = ae.run

    def post(body):
        now[0] += 14 * 60
        return _passed(PACK)

    monkeypatch.setattr(ae, "run", lambda out, **kw: run(out, hub=hub, post=post, repos={"ai-code-auditor"}, **kw))
    now[0] = began = 1000.0
    now[0] += (5 * 60 + 52) * 60
    assert ae.run_quietly(tmp_path, began=began) == {"proven": 3, "not_reached": 3}
    now[0] = began + 7 * 3600
    assert ae.run_quietly(tmp_path, began=began) == {"not_reached": 6}


def test_the_nightly_run_gives_the_sweep_its_start(tmp_path, monkeypatch):
    import re
    import time
    from pathlib import Path

    import pipelines.nightly_repo_audit as nightly
    from tests.test_nightly_repo_audit_batch4 import _harness

    _harness(tmp_path, monkeypatch, lambda *a, **k: [])
    got = {}
    monkeypatch.setattr(ae, "run_quietly", lambda out, **kw: got.update(kw))
    before = time.monotonic()
    nightly.run()
    assert before <= got["began"] <= time.monotonic()
    unit = Path(__file__).resolve().parents[1] / "contrib/systemd/user/ai-audit-batch-review.service"
    hours = int(re.search(r"^TimeoutStartSec=(\d+)h$", unit.read_text(), re.M)[1])
    assert ae.NIGHT_LAST_START_S <= (hours - 1.5) * 3600


def test_a_verdict_nobody_saw_is_tried_again(tmp_path):
    class Hub(FakeHub):
        def comment(self, slug, number, body):
            raise RuntimeError("comments down")

    hub = Hub([_pr(labels=(ae.LABEL, "test-missing"))])
    for _ in range(2):  # the labels were put back, so the PR says nothing of the first try
        assert _run(tmp_path, hub, lambda b: WEAK)["counts"] == {"weak": 1}


def test_a_readiness_pack_is_proven_by_its_check_on_the_patch(tmp_path):
    def answer(status):
        return {"passed": True, "patch_applied": True, "packs": [
            {"id": PACK, "status": "resolved", "evidence": "repro"},
            {"id": "pack-ready-ai-code-auditor-branch-rules", "status": "in_progress",
             "readiness_on_patch": {"check": "branch_rules", "status": status, "why": "what it read"}}]}

    both = [PACK, "pack-ready-ai-code-auditor-branch-rules"]
    result, _, evidence = ae.classify(answer("pass"), both)
    assert result == "proven" and "branch_rules passes" in evidence[both[1]]
    for status in ("fail", "unknown"):
        result, detail, _ = ae.classify(answer(status), both)
        assert result == "weak" and f"branch_rules is {status} on this change: what it read" in detail
    resolved = answer("pass")  # dev passes the check already, so the replay left the pack alone
    del resolved["packs"][1]["status"]
    resolved["packs"][1] |= {"updated": False, "stays": "resolved"}
    assert ae.classify(resolved, both)[0] == "proven"
    held = answer("pass")
    held["packs"][1] |= {"status": None, "updated": False, "reason": "1 'trust me' change(s) have a counterexample"}
    result, detail, _ = ae.classify(held, both)
    assert result == "weak" and "counterexample" in detail and "is pass" not in detail


def test_a_dry_run_validates_nothing_and_writes_nothing(tmp_path):
    hub, sent = FakeHub([_pr()]), []
    rep = _run(tmp_path, hub, lambda b: sent.append(b) or _passed(PACK), dry_run=True)
    assert rep["counts"] == {"dry_run": 1} and sent == []
    assert hub.comments == [] and hub.label_calls == [] and not (tmp_path / ae.REPORT_NAME).exists()


def _http(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b'{"detail":"unknown pack"}'))


def test_a_refused_request_goes_to_a_person_and_a_down_api_retries_uncounted(tmp_path):
    hub = FakeHub([_pr()])

    def down(body):
        raise _http(502)

    rep = _run(tmp_path, hub, down)
    assert rep["counts"] == {"error": 1} and hub.comments == [] and rep["prs"] == {}

    def refused(body):
        raise _http(422)

    rep = _run(tmp_path, hub, refused)
    assert rep["counts"] == {"rejected": 1} and "unknown pack" in hub.comments[0][1]
    assert hub.label_calls == _handed("evidence-stale")


@pytest.mark.parametrize("code", [409, 429])
def test_a_retryable_client_error_leaves_the_pr_for_the_next_night(tmp_path, code):
    """409/429 are transient (conflict, every validation slot busy), not a permanent rejection. A 408 counts like a
    timeout instead (test_no_answer_in_time_counts_toward_the_commit_so_it_cannot_retry_every_night)."""
    hub = FakeHub([_pr()])

    def limited(body):
        raise _http(code)

    rep = _run(tmp_path, hub, limited)
    assert rep["counts"] == {"error": 1}
    assert hub.comments == [] and hub.label_calls == [] and hub.ready == []
    assert rep["prs"] == {}


def test_packs_come_from_trailers_and_the_table_and_from_prose_only_without_them():
    """argus-ci #177 said another pack "is not in this PR"; the sweeper demanded its proof and handed the PR over."""
    other, third = "pack-ai-code-auditor-aaaaaaaaaa", "pack-ai-code-auditor-bbbbbbbbbb"
    prose = f"`{other}` is not in this PR: it is `wontfix`."
    trailer = [f"x\n\nPack: {PACK}\n"]
    assert ae.pack_ids({"messages": trailer, "body": prose}) == [PACK]
    assert ae.pack_ids({"messages": [], "body": f"{prose}\n\n| `{PACK}` `t` | x |\n"}) == [PACK]
    assert ae.pack_ids({"messages": trailer, "body": f"| `{PACK}` |\n| `{third}` `t` | x |\n{prose}"}) == [PACK, third]
    assert ae.pack_ids({"messages": ["x"], "body": f"Fixes {other}, {other}."}) == [other]  # it says nothing else


def test_a_pack_word_in_the_body_is_not_a_pack(tmp_path):
    """PR #1105: "pack-loop" in the description was sent as a pack, never resolved, and put the PR with a person."""
    pr = _pr() | {"body": "An empty pack-loop branch; see pack-summary.\n\n| Pack | Class |\n|---|---|\n"
                          f"| `{PACK}` `pack-loop race` | x |\n| `pack-class-fail-open` `t` | y |\n"}
    assert ae.pack_ids(pr) == [PACK, "pack-class-fail-open"]
    hub, sent = FakeHub([_pr() | {"body": "Draft: evidence\n\nAn empty pack-loop branch."}]), []
    _run(tmp_path, hub, lambda body: sent.append(body) or _passed(PACK))
    assert sent[0]["pack_ids"] == [PACK] and hub.ready


def test_the_report_keeps_only_prs_still_waiting(tmp_path):
    hub = FakeHub([_pr()])
    _run(tmp_path, hub, lambda b: TIMED_OUT)
    assert list(json.loads((tmp_path / ae.REPORT_NAME).read_text())["prs"]) == [_pr()["url"]]
    _run(tmp_path, hub, lambda b: _passed(PACK))
    assert json.loads((tmp_path / ae.REPORT_NAME).read_text())["prs"] == {}


def test_the_pipeline_tail_never_raises(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no token")

    monkeypatch.setattr(ae, "run", boom)
    assert ae.run_quietly(tmp_path) == {"error": "no token"}
    monkeypatch.setenv("AI_AUDIT_AWAITING_EVIDENCE", "0")
    assert "skipped" in ae.run_quietly(tmp_path)


def test_a_skip_a_retry_cannot_change_goes_to_a_person_at_once(tmp_path):
    hub = FakeHub([_pr()])
    skipped = {"passed": False, "skipped": True, "patch_applied": True, "errors": [],
               "skipped_reason": "no recognised project type (no pyproject.toml, package.json, go.mod, or Cargo.toml)"}
    rep = _run(tmp_path, hub, lambda b: skipped)
    assert rep["counts"] == {"unrunnable": 1} and "no recognised project type" in hub.comments[0][1]
    assert hub.label_calls == _handed("test-env-error")


def test_a_sandbox_that_failed_to_start_is_retried(tmp_path):
    hub = FakeHub([_pr()])
    skipped = {"passed": False, "skipped": True, "patch_applied": True, "errors": [],
               "skipped_reason": "network isolation failed, so the check didn't run: unshare: EPERM"}
    rep = _run(tmp_path, hub, lambda b: skipped)
    assert rep["counts"] == {"env": 1} and hub.comments == []


def _paged_hub(monkeypatch, n_commits: int) -> ae.GitHubHub:
    """A GitHubHub whose REST calls answer from a PR of *n_commits* commits, 100 to a page as GitHub does."""
    hub = ae.GitHubHub(token="t")

    def call(method, path, body=None, accept="application/vnd.github+json"):
        if "diff" in accept:
            return "diff --git a/x b/x\n"
        if "/commits" not in path:
            return {"title": "t", "head": {"sha": HEAD}}
        page = int(path.rsplit("page=", 1)[1]) if "&page=" in path else 1
        start = (page - 1) * 100
        return [{"commit": {"message": f"c{i}"}} for i in range(start, min(start + 100, n_commits))]

    monkeypatch.setattr(hub, "_call", call)
    return hub


def test_pull_reads_every_page_of_a_prs_commits(monkeypatch) -> None:
    # A Pack: trailer on commit 150 must reach merge_trust: the first page alone stops at 100.
    msgs = _paged_hub(monkeypatch, 180).pull("o/r", 1)["messages"]
    assert msgs == [f"c{i}" for i in range(180)]


def test_pull_refuses_a_pr_at_githubs_commit_listing_cap(monkeypatch) -> None:
    # GitHub lists no more than 250: past that, a trust decision would rest on a list cut short.
    with pytest.raises(RuntimeError, match="commit messages can't all be read"):
        _paged_hub(monkeypatch, ae.PR_COMMITS_CAP).pull("o/r", 1)


def _files_hub(monkeypatch, n_files: int, *, fail_page: int = 0) -> ae.GitHubHub:
    """A GitHubHub whose PR has *n_files* files, 100 to a page; *fail_page* raises on that page."""
    hub = ae.GitHubHub(token="t")

    def call(method, path, body=None, accept="application/vnd.github+json"):
        if "diff" in accept:
            return "diff --git a/x b/x\n"
        if "/commits" in path:
            return []
        if "/files" not in path:
            return {"title": "t", "head": {"sha": HEAD}}
        page = int(path.rsplit("page=", 1)[1])
        if page == fail_page:
            raise OSError("GitHub is down")
        start = (page - 1) * 100
        return [{"filename": f"f{i}", "status": "modified", "sha": f"{i:040x}", "patch": "x"}
                for i in range(start, min(start + 100, n_files))]

    monkeypatch.setattr(hub, "_call", call)
    return hub


def _search_hub(monkeypatch, n_commits: int, *, has_previous: bool | None):
    """GraphQL search returns only the last 100 commit messages; REST pages the whole PR, as GitHub does."""
    hub = ae.GitHubHub(token="t")
    queried: list[str] = []

    def graphql(query, variables):
        queried.append(query)
        commits: dict = {"nodes": [{"commit": {"message": f"recent {i}"}}
                                    for i in range(max(0, n_commits - 100), n_commits)]}
        if has_previous is not None:
            commits["pageInfo"] = {"hasPreviousPage": has_previous}
        return {"search": {"pageInfo": {"hasNextPage": False}, "nodes": [{
            "id": "PR_1", "number": 1, "url": "https://github.com/o/r/pull/1", "isDraft": True, "body": "",
            "headRefOid": HEAD, "baseRefName": "dev",
            "repository": {"name": "r", "nameWithOwner": "o/r"},
            "labels": {"nodes": [{"name": ae.LABEL}]},
            "commits": commits,
        }]}}

    def call(method, path, body=None, accept="application/vnd.github+json"):
        assert "/commits" in path, path
        page = int(path.rsplit("page=", 1)[1]) if "&page=" in path else 1
        start = (page - 1) * 100
        return [{"commit": {"message": f"Fix\n\nPack: {PACK}\n" if i == 0 else f"c{i}"}}
                for i in range(start, min(start + 100, n_commits))]

    monkeypatch.setattr(hub, "_graphql", graphql)
    monkeypatch.setattr(hub, "_call", call)
    return hub, queried


def test_open_prs_does_not_drop_commit_messages_past_100(monkeypatch) -> None:
    """A Pack: trailer older than the search query's commits(last: 100) must still be re-validated."""
    hub, queried = _search_hub(monkeypatch, 180, has_previous=True)
    prs = hub.open_prs("smk762", ae.LABEL)
    assert "hasPreviousPage" in queried[0]
    assert prs[0]["messages"][0].startswith("Fix")
    assert ae.pack_ids(prs[0]) == [PACK]
    assert len(prs[0]["messages"]) == 180


def test_open_prs_refetches_a_full_page_that_does_not_say_it_is_complete(monkeypatch) -> None:
    # Without pageInfo, 100 nodes is indistinguishable from a list GitHub cut off. Don't trust it.
    hub, _queried = _search_hub(monkeypatch, 100, has_previous=None)
    assert ae.pack_ids(hub.open_prs("smk762", ae.LABEL)[0]) == [PACK]


def test_open_prs_keeps_a_short_commit_list_without_another_read(monkeypatch) -> None:
    hub = ae.GitHubHub(token="t")

    def graphql(query, variables):
        return {"search": {"pageInfo": {"hasNextPage": False}, "nodes": [{
            "id": "PR_1", "number": 1, "url": "https://github.com/o/r/pull/1", "isDraft": True, "body": "",
            "headRefOid": HEAD, "baseRefName": "dev",
            "repository": {"name": "r", "nameWithOwner": "o/r"},
            "labels": {"nodes": [{"name": ae.LABEL}]},
            "commits": {"pageInfo": {"hasPreviousPage": False},
                        "nodes": [{"commit": {"message": f"Fix\n\nPack: {PACK}\n"}}]},
        }]}}

    def call(*_a, **_k):
        raise AssertionError("short page is complete")

    monkeypatch.setattr(hub, "_graphql", graphql)
    monkeypatch.setattr(hub, "_call", call)
    assert ae.pack_ids(hub.open_prs("smk762", ae.LABEL)[0]) == [PACK]


def test_open_prs_refuses_when_github_cannot_list_every_commit(monkeypatch) -> None:
    hub, _queried = _search_hub(monkeypatch, ae.PR_COMMITS_CAP, has_previous=True)
    with pytest.raises(RuntimeError, match="commit messages can't all be read"):
        hub.open_prs("smk762", ae.LABEL)


def _search_pr(number: int) -> dict:
    return {
        "id": f"PR_{number}", "number": number, "url": f"https://github.com/o/r/pull/{number}",
        "isDraft": False, "body": "", "headRefOid": HEAD, "baseRefName": "dev",
        "repository": {"name": "r", "nameWithOwner": "o/r"},
        "labels": {"nodes": [{"name": ae.LABEL}]},
        "commits": {"pageInfo": {"hasPreviousPage": False}, "nodes": [{"commit": {"message": "c"}}]},
    }


def test_open_prs_says_when_the_evidence_label_last_went_on(monkeypatch) -> None:
    def event(at, name):
        return {"createdAt": at, "label": {"name": name}}

    relabelled = {**_search_pr(1), "createdAt": "2026-12-20", "timelineItems": {"nodes": [
        event("2026-12-21", ae.LABEL), event("2026-12-25", ae.LABEL), event("2026-12-28", "touches-auth"), None]}}
    no_events = {**_search_pr(2), "createdAt": "2026-12-22"}
    hub = ae.GitHubHub(token="t")
    monkeypatch.setattr(hub, "_graphql", lambda _query, _variables: {
        "search": {"pageInfo": {"hasNextPage": False}, "nodes": [relabelled, no_events]}})
    assert [p["waiting_since"] for p in hub.open_prs("smk762", ae.LABEL)] == ["2026-12-25", "2026-12-22"]


def test_open_prs_follows_search_pages_past_ten(monkeypatch) -> None:
    """The old ``range(10)`` stop dropped every later PR and returned the rest as if it were the full list.
    The nightly selection then never saw them. Page 11 must still be read."""
    hub = ae.GitHubHub(token="t")
    cursors: list[str | None] = []

    def graphql(_query, variables):
        cursors.append(variables.get("cursor"))
        page = len(cursors)
        return {"search": {
            "pageInfo": {"hasNextPage": page < 11, "endCursor": f"c{page}"},
            "nodes": [_search_pr(page)],
        }}

    monkeypatch.setattr(hub, "_graphql", graphql)
    prs = hub.open_prs("smk762", ae.LABEL)
    assert [p["number"] for p in prs] == list(range(1, 12))
    assert cursors == [None, *[f"c{i}" for i in range(1, 11)]]


def test_open_prs_refuses_a_search_that_still_has_another_page(monkeypatch) -> None:
    """GitHub search ends at 1000 hits. hasNextPage after that many pages is an incomplete list, not a result."""
    hub = ae.GitHubHub(token="t")

    def graphql(_query, _variables):
        return {"search": {"pageInfo": {"hasNextPage": True, "endCursor": "more"}, "nodes": []}}

    monkeypatch.setattr(hub, "_graphql", graphql)
    with pytest.raises(RuntimeError, match="truncated PR list"):
        hub.open_prs("smk762", ae.LABEL)


def test_open_prs_refuses_a_next_page_with_no_cursor(monkeypatch) -> None:
    hub = ae.GitHubHub(token="t")
    calls = 0

    def graphql(_query, _variables):
        nonlocal calls
        calls += 1
        return {"search": {"pageInfo": {"hasNextPage": True}, "nodes": [_search_pr(1)]}}

    monkeypatch.setattr(hub, "_graphql", graphql)
    with pytest.raises(RuntimeError, match="truncated PR list"):
        hub.open_prs("smk762", ae.LABEL)
    assert calls == 1  # do not re-read the same page until the cap and then pretend that was all


def test_open_prs_records_an_unfinished_search_when_told_to_tolerate_errors(monkeypatch) -> None:
    """tolerate_errors must not turn a cut-off search into a complete list: the caller sees an error row."""
    hub = ae.GitHubHub(token="t")

    def graphql(_query, _variables):
        return {"search": {"pageInfo": {"hasNextPage": True, "endCursor": "more"}, "nodes": []}}

    monkeypatch.setattr(hub, "_graphql", graphql)
    prs = hub.open_prs("smk762", ae.LABEL, tolerate_errors=True)
    assert prs and "truncated PR list" in str(prs[-1].get("error") or "")


def test_pull_lists_every_file_with_its_blob_or_none_when_it_cant(monkeypatch) -> None:
    """merge_trust matches a binary file by its blob at the PR's head (#546): a partial list must never stand in."""
    files = _files_hub(monkeypatch, 150).pull("o/r", 1)["files"]
    assert len(files) == 150 and files[149] == {"filename": "f149", "status": "modified", "sha": f"{149:040x}"}
    assert _files_hub(monkeypatch, ae.PR_FILES_CAP).pull("o/r", 1)["files"] is None  # GitHub cuts the list here
    assert _files_hub(monkeypatch, 150, fail_page=2).pull("o/r", 1)["files"] is None


def test_a_failed_label_removal_undoes_the_add_so_the_pr_stays_selectable(monkeypatch) -> None:
    """needs-human alone drops the PR from the nightly selection. If that add sticks and the needs-evidence
    remove then fails, the handoff comment never posts and no later night retries it."""
    hub = ae.GitHubHub(token="t")
    calls: list[tuple[str, str]] = []

    def call(method, path, body=None, accept="application/vnd.github+json"):
        calls.append((method, path))
        if method == "GET":
            return [{"name": ae.LABEL}]
        if method == "DELETE" and path.endswith("/labels/needs-evidence"):
            raise urllib.error.HTTPError("u", 500, "down", {}, io.BytesIO(b""))
        return {}

    monkeypatch.setattr(hub, "_call", call)
    with pytest.raises(urllib.error.HTTPError):
        hub.labels("o/r", 7, add=[ae.NEEDS_HUMAN], remove=[ae.LABEL])
    assert ("DELETE", "/repos/o/r/issues/7/labels/needs-human") in calls
    assert ("DELETE", "/repos/o/r/issues/7/labels/needs-evidence") in calls


def test_a_failed_label_removal_does_not_strip_a_label_already_on_the_pr(monkeypatch) -> None:
    """A person can add needs-human while validation runs. The add is then a no-op, and undoing it would take
    their hold off."""
    hub = ae.GitHubHub(token="t")
    calls: list[tuple[str, str]] = []

    def call(method, path, body=None, accept="application/vnd.github+json"):
        calls.append((method, path))
        if method == "GET":
            return [{"name": ae.NEEDS_HUMAN}]
        if method == "DELETE" and path.endswith("/labels/needs-evidence"):
            raise urllib.error.HTTPError("u", 500, "down", {}, io.BytesIO(b""))
        return {}

    monkeypatch.setattr(hub, "_call", call)
    with pytest.raises(urllib.error.HTTPError):
        hub.labels("o/r", 7, add=[ae.NEEDS_HUMAN], remove=[ae.LABEL])
    assert ("DELETE", "/repos/o/r/issues/7/labels/needs-human") not in calls
    assert ("DELETE", "/repos/o/r/issues/7/labels/needs-evidence") in calls


def test_a_failed_label_removal_undoes_nothing_when_the_labels_could_not_be_read(monkeypatch) -> None:
    """Which labels the PR had is then unknown, and one of them may be a person's hold."""
    hub = ae.GitHubHub(token="t")
    calls: list[tuple[str, str]] = []

    def call(method, path, body=None, accept="application/vnd.github+json"):
        calls.append((method, path))
        if method == "GET" or path.endswith("/labels/needs-evidence"):
            raise urllib.error.HTTPError("u", 502, "down", {}, io.BytesIO(b""))
        return {}

    monkeypatch.setattr(hub, "_call", call)
    with pytest.raises(urllib.error.HTTPError):
        hub.labels("o/r", 7, add=[ae.NEEDS_HUMAN, ae.SWEEP_FAILED], remove=[ae.LABEL])
    assert [path for method, path in calls if method == "DELETE"] == ["/repos/o/r/issues/7/labels/needs-evidence"]


def test_the_hub_sends_its_token_only_where_nobody_can_read_it(monkeypatch) -> None:
    from auditor import http_credential, http_open

    sent: list[str | None] = []

    def urlopen(req, timeout=60):
        sent.append(req.get_header("Authorization"))
        return io.BytesIO(b"{}")

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    with pytest.raises(http_credential.CredentialRefused):
        ae.GitHubHub("t", api="http://github.example").pr_state("o/r", 1)
    assert sent == []
    ae.GitHubHub("t").pr_state("o/r", 1)
    assert sent == ["Bearer t"]


def test_the_hub_refuses_an_answer_over_its_cap(monkeypatch) -> None:
    from argus_cortex.limits import TooLarge

    from auditor import http_open

    monkeypatch.setattr(ae, "MAX_GITHUB_RESPONSE_BYTES", 10)
    monkeypatch.setattr(http_open, "urlopen", lambda req, timeout=60: io.BytesIO(b'{"state": "open"}'))
    with pytest.raises(TooLarge):
        ae.GitHubHub("t").pr_state("o/r", 1)


def test_removing_a_label_encodes_its_name(monkeypatch) -> None:
    from auditor import http_open

    seen: list[tuple[str, str]] = []

    def urlopen(req, timeout=60):
        seen.append((req.method, req.full_url))
        return io.BytesIO(b"")

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    ae.GitHubHub("t").labels("o/r", 3, add=[], remove=["awaiting evidence", "a/b"])
    assert ("DELETE", "https://api.github.com/repos/o/r/issues/3/labels/awaiting%20evidence") in seen
    assert ("DELETE", "https://api.github.com/repos/o/r/issues/3/labels/a%2Fb") in seen


@pytest.mark.parametrize("failing,blind", [({ae.LABEL}, False), ({ae.LABEL, ae.LEGACY}, True)])
def test_a_sweep_is_blind_only_when_no_label_search_answered(tmp_path, monkeypatch, failing, blind):
    def open_prs(self, owner, label, **kw):
        return [{"url": "repo:x", "repo": "", "error": "search failed"}] if label in failing else []

    monkeypatch.setattr(ae.GitHubHub, "open_prs", open_prs)
    rep = ae.run(tmp_path, hub=ae.GitHubHub(token="t"), post=lambda body: {}, repos={"x"})
    assert (rep["blind"], rep["counts"]) == (blind, {"error": 1})


@pytest.mark.parametrize("skipped_reason", [
    "network isolation failed: container finished in time",
    "network isolation failed in timestamp setup",
    "isolation is unavailable in timely mode",
    "network isolation failed with timeout_s=1200",
])
def test_escalated_env_failure_with_in_time_phrase_is_not_labelled_timeout(tmp_path, skipped_reason):
    """Non-timeout env failures mentioning 'in time'/'in timestamp'/'timeout_s' must label test-env-error, not test-timeout."""
    hub = FakeHub([_pr(labels=(ae.LABEL, "test-env-error"))])
    skipped = {"passed": False, "skipped": True, "patch_applied": True, "errors": [],
               "skipped_reason": skipped_reason}
    for _ in range(ae.MAX_ENV_FAILURES):
        rep = _run(tmp_path, hub, lambda body: skipped)
    assert rep["counts"] == {"escalated": 1}
    assert hub.label_calls == [(7, [ae.NEEDS_HUMAN, ae.SWEEP_FAILED], [])]


def test_client_timeout_without_message_still_escalates_as_test_timeout(tmp_path):
    """A message-less TimeoutError still carries an explicit timeout phrase in detail and labels test-timeout."""
    hub = FakeHub([_pr()])

    def post(body):
        raise TimeoutError()

    for _ in range(ae.MAX_ENV_FAILURES):
        rep = _run(tmp_path, hub, post)
    assert rep["counts"] == {"escalated": 1}
    assert hub.label_calls == _handed("test-timeout")


@pytest.mark.parametrize(("detail", "expected_reason"), [
    ("tests timed out after 600s", "test-timeout"),
    ("HTTP Error 504: Gateway Timeout", "test-timeout"),
    ("network isolation failed in timestamp check", "test-env-error"),
    ("finished in time", "test-env-error"),
    ("in timely cleanup", "test-env-error"),
    ("timeout_s=1200", "test-env-error"),
])
def test_verdict_labels_matches_timeout_phrases_on_word_boundaries(detail, expected_reason):
    outcome = ae.Outcome(url=_pr()["url"], repo="ai-code-auditor", number=7, head=HEAD,
                         result="escalated", detail=detail)
    add, remove = ae.verdict_labels(outcome, [ae.LABEL, "test-env-error"])
    if expected_reason == "test-env-error":
        assert add == [ae.NEEDS_HUMAN, ae.SWEEP_FAILED]
        assert remove == []
    else:
        assert add == [ae.NEEDS_HUMAN, expected_reason, ae.SWEEP_FAILED]
        assert remove == ["test-env-error"]

