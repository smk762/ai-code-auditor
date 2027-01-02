"""The landing queue (#2660): what counts as a person's approval, and that ``dev`` only gets a batch it was tested with."""
from __future__ import annotations

import fcntl
import io
import json
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from auditor import (
    agent_tokens,
    api_app,
    approval_list,
    github_auth,
    http_open,
    landing_queue,
    merge_trust,
    pr_labels,
    profile,
    server_merge,
    suspension,
)

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
PERSON = {"__typename": "User", "login": "Owner"}
CFG = landing_queue.Config(enabled=True, repos=("demo",), approvers=frozenset({"owner"}), max_batch=4,
                           ci_timeout=timedelta(minutes=60), workflows=frozenset({"Tests", "Lint"}))


def _at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _label(name: str = landing_queue.LABEL, at: float = -10, actor: dict | None = PERSON) -> dict:
    return {"createdAt": _at(at), "actor": actor, "label": {"name": name}}


class FakeGitHub:
    """A repo whose commits are the tuple of changes they hold. A commit is red when it holds a change in ``bad``."""

    def __init__(self) -> None:
        self.commits: dict[str, tuple[tuple[str, ...], list[str]]] = {"base": ((), [])}
        self.branches = {"dev": "base"}
        self.prs: dict[int, dict] = {}
        self.bad: set[str] = set()
        self.conflicts: set[frozenset[str]] = set()
        self.running = False
        self.checks: dict[str, list[tuple[str, str, str]]] = {}  # commit -> (workflow, check, conclusion), when set
        self.ci_runs: list[str] = []
        self.merge_errors: list[tuple[int, int]] = []  # (PR, status), each answered once
        self.owners = "/auditor/server_merge.py @owner\n/.github/ @owner\n"
        self.before_merge = lambda number: None

    def pr(self, number: int, *, events: list[dict] | None = None, pushed: float = -60, files: tuple[str, ...] = (),
           **kw: object) -> dict:
        head = f"head{number}"
        self.commits[head] = ((f"c{number}",), ["base"])
        self.prs[number] = {"number": number, "head": head, "state": "open", "draft": False, "mergeable": True, "ci": "SUCCESS",
                            "labels": [landing_queue.LABEL], "reviews": [], "fork": False, "pushed": pushed,
                            "events": events or [_label(at=-30 + number)], "retargeted": [], "forced": [], "files": {f"src/f{number}.py", *files}, **kw}
        return self.prs[number]

    def land_by_hand(self, change: str) -> None:
        self.branches["dev"] = self._commit((*self.commits[self.branches["dev"]][0], change), [self.branches["dev"]])

    def _commit(self, tree: tuple[str, ...], parents: list[str]) -> str:
        sha = f"m{len(self.commits)}"
        self.commits[sha] = (tree, parents)
        return sha

    # the queue's own calls
    def approved(self, slug: str) -> dict:
        def suite(name: str, event: str, at: float, branch: str) -> dict:
            return {"createdAt": _at(at), "branch": {"name": branch}, "workflowRun": {"event": event, "workflow": {"name": name}}}

        return {"nodes": [{
            "number": n, "title": f"Change {n}", "isCrossRepository": p["fork"], "headRefOid": p["head"], "headRefName": f"b{n}",
            "timelineItems": {"nodes": p["events"]}, "retargets": {"nodes": [{"createdAt": _at(t)} for t in p["retargeted"]]},
            "forced": {"nodes": [{"createdAt": _at(t)} for t in p["forced"]]},
            "labels": {"nodes": [{"name": x} for x in p["labels"]]},
            "commits": {"nodes": [{"commit": {"oid": p["head"], "checkSuites": {"nodes": [
                suite("Tests", "pull_request", p["pushed"], f"b{n}"), suite("PR schema", "pull_request", 5, f"b{n}"),
                suite("Tests", "pull_request", 5, "another-branch"), {"createdAt": _at(5), "branch": None, "workflowRun": None},
            ]}}}]}} for n, p in self.prs.items() if p["state"] == "open" and landing_queue.LABEL in p["labels"]]}

    def code_owners(self, slug: str) -> str:
        return self.owners

    def create_branch(self, slug: str, branch: str, sha: str) -> None:
        assert branch not in self.branches
        self.branches[branch] = sha
        if branch.startswith("landing/"):
            self.ci_runs.append(sha)

    def delete_branch(self, slug: str, branch: str) -> None:
        del self.branches[branch]

    def merge_into(self, slug: str, branch: str, sha: str, message: str) -> str:
        assert branch != "dev", "the queue lands through GitHub's merge of the PR, never by a push"
        tree, new = self.commits[self.branches[branch]][0], self.commits[sha][0]
        if any({x, c} in self.conflicts for c in tree for x in new):
            raise landing_queue.Conflict(sha)
        if not (more := [x for x in new if x not in tree]):
            return ""
        self.branches[branch] = self._commit((*tree, *more), [self.branches[branch], sha])
        return self.branches[branch]

    def commit(self, slug: str, sha: str) -> tuple[str, list[str]]:
        return repr(self.commits[sha][0]), self.commits[sha][1]

    # the merge route's
    def tip(self, slug: str, branch: str) -> str:
        return self.branches[branch]

    def pull_state(self, slug: str, number: int) -> dict:
        p = self.prs[number]
        return {"state": p["state"], "merged": p["state"] == "merged", "draft": p["draft"], "base": "dev", "head": p["head"],
                "mergeable": p["mergeable"]}

    def rollup(self, slug: str, sha: str) -> dict:
        state = next(p["ci"] for p in self.prs.values() if p["head"] == sha)
        return {"oid": sha, "statusCheckRollup": {"state": state, "contexts": {"pageInfo": {"hasNextPage": False}, "nodes": [
            {"__typename": "CheckRun", "name": "pytest", "status": "COMPLETED", "conclusion": state}]}}}

    def holds(self, slug: str, number: int) -> dict:
        def whole(nodes: list) -> dict:
            return {"pageInfo": {"hasNextPage": False}, "nodes": nodes}
        p = self.prs[number]
        return {"labels": whole([{"name": n} for n in p["labels"]]), "reviewThreads": whole([]),
                "latestOpinionatedReviews": whole([{"state": s, "author": PERSON} for s in p["reviews"]])}

    def changed_between(self, slug: str, old: str, new: str) -> set[str] | None:
        assert old == "dev"
        return next(p["files"] for p in self.prs.values() if p["head"] == new)

    def dev_ci(self, slug: str, sha: str) -> dict:
        tree, parents = self.commits[sha]
        red = sorted(self.bad & set(tree))
        rows = self.checks.get(sha) or [("Lint", "ruff", "SUCCESS"), ("Tests", "pytest", "FAILURE" if red else "SUCCESS")]
        return {"parents": {"nodes": [{"oid": x} for x in parents[:1]]}, "statusCheckRollup": {"contexts": {
            "pageInfo": {"hasNextPage": False}, "nodes": [
                {"__typename": "CheckRun", "name": n, "status": "IN_PROGRESS" if self.running else "COMPLETED",
                 "conclusion": None if self.running else c, "checkSuite": {"workflowRun": {"databaseId": 1, "workflow": {"name": w}}}}
                for w, n, c in rows]}}}

    def contains(self, slug: str, commit: str, head: str) -> bool:
        return set(self.commits[commit][0]) <= set(self.commits[head][0])

    def finished_checks(self, slug: str, sha: str) -> list[dict]:
        return []

    def merge(self, slug: str, number: int, *, sha: str, message: str) -> dict:
        self.before_merge(number)
        for err in self.merge_errors:
            if err[0] == number:
                self.merge_errors.remove(err)
                raise urllib.error.HTTPError("u", err[1], "no", Message(), None)
        p = self.prs[number]
        assert sha == p["head"] and p["state"] == "open"
        tree = self.commits[self.branches["dev"]][0]
        self.branches["dev"] = self._commit((*tree, *(x for x in self.commits[sha][0] if x not in tree)),
                                            [self.branches["dev"], sha])
        p["state"] = "merged"
        return {"merged": True, "sha": self.branches["dev"]}

    @property
    def dev(self) -> tuple[str, ...]:
        return self.commits[self.branches["dev"]][0]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", "ghs_" + "m" * 30)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "owner/demo" if repo == "demo" else "")

    class World:
        hub, out, told, minute = FakeGitHub(), tmp_path, [], 0.0

        def run(self, times: int = 1, cfg: landing_queue.Config = CFG) -> dict:
            for _ in range(times):
                got = landing_queue.run(self.out, cfg=cfg, hub=self.hub, now=T0 + timedelta(minutes=self.minute),
                                        notify=lambda slug, n, why: self.told.append((n, why)), sleep=lambda s: None)
                self.minute += 3
            return got

        @property
        def state(self) -> dict:
            return landing_queue.read_state(self.out)["demo"]

        def events(self, name: str) -> list[dict]:
            return [r for r in landing_queue.read_log(self.out) if r["event"] == name]

        def why(self, number: int) -> str:
            return next(q["code"] for q in self.state["queue"] if q["pr"] == number)

    return World()


# ── landing ──────────────────────────────────────────────────────────────────

def test_approved_prs_are_tested_together_once_and_dev_gets_the_tested_tree(world) -> None:
    for n in (3, 1, 2):
        world.hub.pr(n)
    world.run()
    assert world.hub.dev == () and len(world.hub.ci_runs) == 1, "nothing lands before CI answered"
    tested = world.hub.commits[world.hub.ci_runs[0]][0]
    world.run()
    assert world.hub.dev == tested == ("c1", "c2", "c3"), "oldest approval first"
    assert len(world.hub.ci_runs) == 1 and set(world.hub.branches) == {"dev"}, "its branches are gone"
    done = world.events("batch_landed")[0]
    assert done["as_tested"] is True and done["prs"] == [1, 2, 3]
    assert set(server_merge.merged_shas(world.out)) == {r["merge_sha"] for r in world.events("landed")}
    assert world.told == []


def test_a_batch_waits_for_every_workflow_not_for_the_first_to_pass(world) -> None:
    world.hub.pr(1)
    world.run()
    sha = world.hub.ci_runs[0]
    world.hub.checks[sha] = [("Lint", "ruff", "SUCCESS")]
    world.run()
    assert world.hub.dev == ()
    world.hub.checks[sha] = [("Lint", "ruff", "SUCCESS"), ("Tests", "pytest", "SKIPPED")]
    world.run()
    assert world.hub.dev == ()
    world.hub.checks[sha] = [("Lint", "ruff", "SUCCESS"), ("Tests", "pytest", "SUCCESS")]
    world.run()
    assert world.hub.dev == ("c1",)


def test_a_dev_that_moved_has_the_batch_built_again_on_it(world) -> None:
    world.hub.pr(1)
    world.run()
    world.hub.land_by_hand("x")
    world.run()
    assert world.hub.dev == ("x",) and world.hub.commits[world.hub.ci_runs[1]][0] == ("x", "c1")
    world.run()
    assert world.hub.dev == ("x", "c1")


def test_someone_merging_between_two_of_its_prs_stops_the_batch(world) -> None:
    for n in (1, 2, 3):
        world.hub.pr(n)
    world.run()
    world.hub.before_merge = lambda n: world.hub.land_by_hand("x") if n == 2 and "x" not in world.hub.dev else None
    world.run()
    assert world.hub.dev == ("c1", "x", "c2"), "3 waits: what it would land on was never tested"
    assert world.events("batch_stopped")[0]["landed"] == [1, 2]
    world.run()
    assert world.hub.dev == ("c1", "x", "c2", "c3")


@pytest.mark.parametrize(("status", "outcome"), [(409, "refused"), (502, "error")])
def test_a_merge_github_doesnt_make_stops_the_batch_there(world, status: int, outcome: str) -> None:
    for n in (1, 2, 3):
        world.hub.pr(n)
    world.run()
    world.hub.merge_errors = [(2, status)]
    world.run()
    assert world.hub.dev == ("c1",) and server_merge.read_log(world.out)[-1]["outcome"] == outcome


def test_a_merge_github_isnt_ready_for_is_tried_again(world) -> None:
    world.hub.pr(1)
    world.hub.pr(2)
    world.run()
    world.hub.merge_errors = [(2, 405), (2, 405)]
    world.run()
    assert world.hub.dev == ("c1", "c2")


# ── a red batch ──────────────────────────────────────────────────────────────

def test_a_red_batch_is_halved_until_the_bad_pr_is_found_and_the_rest_land(world) -> None:
    for n in (1, 2, 3, 4):
        world.hub.pr(n)
    world.hub.bad = {"c3"}
    world.run(12)
    assert set(world.hub.dev) == {"c1", "c2", "c4"}
    assert [n for n, _ in world.told] == [3] and "pytest" in world.told[0][1]
    assert [r["code"] for r in world.events("left")] == ["fails_ci"]
    before = len(world.hub.ci_runs)
    world.run(3)
    assert len(world.hub.ci_runs) == before, "a PR that left isn't built again though its label is still on"
    world.hub.prs[3]["events"].append(_label(at=100))
    world.hub.bad = set()
    world.run(2)
    assert "c3" in world.hub.dev, "a new label is a new approval"


def test_one_flaky_run_costs_no_pr_its_place(world) -> None:
    world.hub.pr(1)
    world.run()
    world.hub.checks[world.hub.ci_runs[0]] = [("Lint", "ruff", "SUCCESS"), ("Tests", "pytest", "FAILURE")]
    world.run(2)
    assert world.hub.dev == ("c1",) and world.told == []


def test_a_failure_dev_has_too_blames_nobody_and_the_fix_still_lands(world) -> None:
    world.hub.land_by_hand("broken")
    world.hub.bad = {"broken"}
    world.hub.pr(1)
    world.run(6)
    assert len(world.hub.ci_runs) == 2 and world.told == [], "one more try for a flaky test, then it waits"
    world.hub.pr(2)  # the fix
    dev_ci = world.hub.dev_ci
    world.hub.dev_ci = lambda slug, sha: (_green if "c2" in world.hub.commits[sha][0] else dict)(dev_ci(slug, sha))
    world.run(2)
    assert world.hub.dev == ("broken", "c2"), "the fix doesn't wait with the others"
    world.run(3)
    assert world.hub.dev == ("broken", "c2", "c1") and world.told == []


@pytest.mark.parametrize("others", [4, 6])
def test_the_fix_for_a_red_dev_lands_past_a_full_or_split_batch(world, others: int) -> None:
    world.hub.land_by_hand("broken")
    world.hub.bad = {"broken", "c2"}
    dev_ci = world.hub.dev_ci
    for n in range(1, others + 1):
        world.hub.pr(n)
    world.hub.conflicts = {frozenset({"c3", "c4"})}
    world.run(4)
    ran = len(world.hub.ci_runs)
    world.run(3)
    assert len(world.hub.ci_runs) == ran and world.told == [], "it waits, whatever its batch looked like"
    world.hub.pr(9)
    world.hub.bad = {"c2"}
    world.hub.checks[world.hub.branches["dev"]] = [("Tests", "pytest", "FAILURE")]
    world.hub.dev_ci = dev_ci
    world.run(20)
    assert set(world.hub.dev) >= {"broken", "c9", "c1", "c3"} and world.hub.dev[1] == "c9"
    assert sorted(n for n, _ in world.told) == [2, 4], "2 fails CI, and 4 conflicts with 3 once that is on dev"


def _green(commit: dict) -> dict:
    for c in commit["statusCheckRollup"]["contexts"]["nodes"]:
        c["conclusion"] = "SUCCESS"
    return commit


def test_a_pr_that_conflicts_with_dev_leaves_and_one_that_conflicts_with_the_batch_waits(world) -> None:
    world.hub.land_by_hand("x")
    for n in (1, 2, 3):
        world.hub.pr(n)
    world.hub.conflicts = {frozenset({"x", "c1"}), frozenset({"c2", "c3"})}
    world.run()
    assert [n for n, _ in world.told] == [1]
    assert world.events("built")[0]["prs"] == [2]
    world.hub.conflicts = set()
    world.run(3)
    assert world.hub.dev == ("x", "c2", "c3")


def _broken_dev(world, *, fix: int) -> None:
    """``dev`` holds "broken", which is red until PR *fix* is in; that PR has merged ``dev`` in."""
    world.hub.land_by_hand("broken")
    world.hub.pr(fix)
    world.hub.commits[f"head{fix}"] = (("broken", f"c{fix}"), ["base"])
    dev_ci = world.hub.dev_ci

    def ci(slug: str, sha: str) -> dict:
        tree = world.hub.commits[sha][0]
        red = "broken" in tree and f"c{fix}" not in tree or world.hub.bad & set(tree)
        world.hub.checks.setdefault(sha, [("Lint", "ruff", "SUCCESS"), ("Tests", "pytest", "FAILURE" if red else "SUCCESS")])
        return dev_ci(slug, sha)
    world.hub.dev_ci = ci


def test_the_fix_for_dev_lands_though_it_was_batched_with_a_pr_that_breaks_the_same_check(world) -> None:
    _broken_dev(world, fix=1)
    world.hub.pr(2)
    world.hub.pr(3)
    world.hub.bad = {"c2"}
    world.run(3)
    assert world.hub.dev == ("broken", "c1"), "it goes first, alone"
    world.run(12)
    assert world.hub.dev == ("broken", "c1", "c3") and [n for n, _ in world.told] == [2]


def test_a_pr_that_never_ran_the_check_dev_fails_isnt_taken_for_its_fix(world) -> None:
    world.hub.land_by_hand("broken")
    for n in (1, 2):
        world.hub.pr(n)
        world.hub.commits[f"head{n}"] = (("broken", f"c{n}"), ["base"])
    dev_ci = world.hub.dev_ci
    red = [("Lint", "ruff", "SUCCESS"), ("Tests", "pytest", "SUCCESS"), ("Web app", "browser", "FAILURE")]

    def ci(slug: str, sha: str) -> dict:
        world.hub.checks[sha] = red
        return dev_ci(slug, sha)
    world.hub.dev_ci = ci
    world.run(10)
    assert world.told == [] and world.why(1) == world.why(2) == "dev_red"


def test_a_flaky_run_of_the_fix_for_dev_doesnt_park_it(world) -> None:
    _broken_dev(world, fix=1)
    world.run()
    world.hub.checks[world.hub.ci_runs[0]] = [("Lint", "ruff", "SUCCESS"), ("Tests", "pytest", "FAILURE")]
    world.run(2)
    assert world.hub.dev == ("broken", "c1")


def test_two_prs_that_fix_dev_only_together_land_once_they_are_approved_again(world) -> None:
    world.hub.land_by_hand("broken")
    dev_ci = world.hub.dev_ci

    def ci(slug: str, sha: str) -> dict:
        world.hub.bad = set() if {"c1", "c2"} <= set(world.hub.commits[sha][0]) else {"broken"}
        return dev_ci(slug, sha)
    world.hub.dev_ci = ci
    world.hub.pr(1)
    world.run(4)
    world.hub.pr(2)
    world.run(6)
    assert world.why(1) == world.why(2) == "dev_red" and world.told == []
    for n in (1, 2):
        world.hub.prs[n]["events"].append(_label(at=world.minute))
    world.run(3)
    assert world.hub.dev == ("broken", "c1", "c2")


@pytest.mark.parametrize("status", [403, 502])
def test_an_outage_fails_the_pass_and_costs_no_pr_its_place(world, status: int) -> None:
    world.hub.pr(1)
    world.hub.merge_errors = [(1, status)] * 5
    got = [world.run()["repos"]["demo"] for _ in range(12)]
    assert sum("failed" in g for g in got) == 5 and world.told == [] and world.hub.dev == ("c1",)


def test_a_title_cant_switch_ci_off(world) -> None:
    said = []
    world.hub.pr(1)
    merge_into, merge, approved = world.hub.merge_into, world.hub.merge, world.hub.approved

    def titled(slug: str) -> dict:
        got = approved(slug)
        for n in got["nodes"]:
            n["title"] = "Change [skip ci]"
        return got
    world.hub.approved = titled
    world.hub.merge_into = lambda slug, branch, sha, message: (said.append(message), merge_into(slug, branch, sha, message))[1]
    world.hub.merge = lambda slug, n, *, sha, message: (said.append(message), merge(slug, n, sha=sha, message=message))[1]
    world.run(2)
    assert len(said) == 2 and not any("[skip ci]" in m for m in said)


def test_ci_that_never_ends_for_one_pr_doesnt_hold_up_the_others(world) -> None:
    for n in (1, 2):
        world.hub.pr(n)
    dev_ci = world.hub.dev_ci

    def hangs(slug: str, sha: str) -> dict:
        world.hub.running = "c1" in world.hub.commits[sha][0]
        return dev_ci(slug, sha)
    world.hub.dev_ci = hangs
    world.run(200)
    assert world.hub.dev == ("c2",) and [n for n, _ in world.told] == [1]


@pytest.mark.parametrize("where", ["merge", "merge_into"])
def test_a_pr_github_keeps_refusing_leaves_and_the_others_land(world, where: str) -> None:
    for n in (1, 2):
        world.hub.pr(n)
    if where == "merge":
        world.hub.merge_errors = [(1, 422)] * 9
    else:
        real = world.hub.merge_into

        def refuse(slug: str, branch: str, sha: str, message: str) -> str:
            if sha == "head1":
                raise urllib.error.HTTPError("u", 422, "no", Message(), None)
            return real(slug, branch, sha, message)
        world.hub.merge_into = refuse
    world.run()
    assert world.told == [], "one pass is one try"
    world.run(12)
    assert world.hub.dev == ("c2",) and [n for n, _ in world.told] == [1]


def test_a_dev_that_moves_while_the_prs_are_read_gets_nothing_untested(world) -> None:
    world.hub.pr(1)
    world.run()
    approved = world.hub.approved
    world.hub.approved = lambda slug: (world.hub.land_by_hand("x") if world.hub.dev == () else None, approved(slug))[1]
    world.run()
    assert world.hub.dev == ("x",)
    world.run()
    assert world.hub.dev == ("x", "c1")


def test_a_pr_whose_commits_another_one_holds_keeps_its_place(world) -> None:
    world.hub.pr(1)
    world.hub.pr(2)
    world.hub.commits["head1"] = (("c1", "c2"), ["base"])
    world.hub.bad = {"c1"}
    world.run(8)
    assert world.hub.dev == ("c2",) and [n for n, _ in world.told] == [1]


def test_a_batch_ci_never_answers_is_built_again(world) -> None:
    world.hub.pr(1)
    world.hub.running = True
    world.run()
    world.minute = 61
    world.run()
    assert world.events("ci_timeout") and len(world.hub.ci_runs) == 2


# ── what an approval is ──────────────────────────────────────────────────────

@pytest.mark.parametrize(("kw", "code"), [
    ({"events": [_label(actor={"__typename": "Bot", "login": "owner"})]}, "not_an_approver"),
    ({"events": [_label(actor={"__typename": "User", "login": "stranger"})]}, "not_an_approver"),
    ({"events": [_label(actor=None)]}, "not_an_approver"),
    ({"events": [_label(at=-20), _label(at=-5, actor={"__typename": "Bot", "login": "helper"})]}, "not_an_approver"),
    ({"pushed": -5}, "pushed_since"),
    ({"pushed": -29}, "pushed_since"),
    ({"forced": [-5]}, "pushed_since"),  # back to a commit whose CI ran before the approval: no new run
    ({"fork": True}, "fork"),
    ({"retargeted": [-5]}, "retargeted"),
    ({"mergeable": False}, "conflict"),
    ({"files": ("auditor/server_merge.py",)}, "code_owned"),
    ({"files": (".github/workflows/tests.yml",)}, "code_owned"),
], ids=lambda v: v if isinstance(v, str) else None)
def test_what_isnt_a_persons_approval_of_this_commit_leaves_and_never_lands(world, kw: dict, code: str) -> None:
    world.hub.pr(1, **kw)
    world.run(3)
    assert world.hub.dev == () and world.hub.ci_runs == []
    assert [r["code"] for r in world.events("left")] == [code] and len(world.told) == 1, "it is told once"


@pytest.mark.parametrize(("kw", "code"), [
    ({"draft": True}, "draft"),
    ({"ci": "FAILURE"}, "ci_not_green"),
    ({"ci": "PENDING"}, "ci_not_green"),
    ({"mergeable": None}, "mergeable_unknown"),
    ({"reviews": ["CHANGES_REQUESTED"]}, "changes_requested"),
    ({"events": [_label(at=-20), _label("needs-human", at=-10)], "labels": [landing_queue.LABEL, "needs-human"]}, "held"),
    ({"events": [_label(at=-20), _label("human-only", at=-10)], "labels": [landing_queue.LABEL, "human-only"]}, "held"),
    ({"events": [_label(at=-20), _label("test-failing", at=-10)], "labels": [landing_queue.LABEL, "test-failing"]}, "held"),
    ({"events": [_label(at=-20), _label("needs-evidence", at=-10)], "labels": [landing_queue.LABEL, "needs-evidence"]}, "held"),
    ({"events": [_label(at=-20), _label("waiting-for-pr", at=-10)], "labels": [landing_queue.LABEL, "waiting-for-pr"]}, "parked"),
    ({"events": [_label(at=-20), _label("blocked-by-dev", at=-10)], "labels": [landing_queue.LABEL, "blocked-by-dev"]}, "parked"),
], ids=lambda v: v if isinstance(v, str) else None)
def test_a_pr_that_isnt_ready_waits_with_its_label_on(world, kw: dict, code: str) -> None:
    world.hub.pr(1, **kw)
    world.run(2)
    assert world.hub.ci_runs == [] and world.told == [] and world.why(1) == code


@pytest.mark.parametrize("name", ["needs-human", "human-only", "waiting-for-pr", "blocked-by-dev", "needs-evidence",
                                  "test-failing", "evidence-stale", "awaiting-evidence", "Needs-Human"])
@pytest.mark.parametrize("dated", [-40, -20, None], ids=["before", "the same second", "event not shown"])
def test_a_blocking_label_already_on_turns_the_approval_down(world, caplog, name: str, dated: float | None) -> None:
    """The label comes off (``told`` is the call that does it), once, and the log says which label was in the way."""
    world.hub.pr(1, events=[*([_label(name, at=dated)] if dated else []), _label(at=-20)], labels=[landing_queue.LABEL, name],
                 ci="PENDING")
    world.hub.pr(2)
    world.run(3)
    assert world.hub.dev == ("c2",)
    [(number, why)] = world.told
    [row] = world.events("left")
    assert number == row["pr"] == 1 and row["code"] == "blocked" and row["by"] == "Owner" and name.lower() in why
    assert f"owner/demo#1 left (blocked): {why}" in caplog.text


def test_once_the_blocking_label_is_off_a_new_approval_lands(world) -> None:
    p = world.hub.pr(1, events=[_label("needs-human", at=-40), _label(at=-20)], labels=[landing_queue.LABEL, "needs-human"])
    world.run()
    p["labels"].remove("needs-human")
    p["events"].append(_label(at=1))
    world.run(2)
    assert world.hub.dev == ("c1",)


def test_the_turn_down_says_what_gets_past_the_label_and_that_is_true(world) -> None:
    """``needs-evidence`` taken off by hand comes back though the PR is approved, and ``needs-human`` doesn't with
    ``hold-lifted`` on: what the labeller does decides which advice works."""
    back = pr_labels.Verdict(want={"needs-evidence": "x", "test-env-error": "x", "needs-human": "x", "touches-auth": "x"},
                             evidence_known=True)
    assert pr_labels.plan([landing_queue.LABEL, "hold-lifted"], back)[0] == ["needs-evidence", "test-env-error"]
    assert "needs-human" in pr_labels.plan(["touches-auth"], back)[0]
    for n, name in enumerate(["needs-evidence", "needs-human", "waiting-for-pr"], 1):
        world.hub.pr(n, events=[_label(name, at=-40), _label(at=-20)], labels=[landing_queue.LABEL, name])
    world.run()
    told = dict(world.told)
    assert "merges it on GitHub" in told[1] and "hold-lifted" not in told[1]
    assert "hold-lifted" in told[2] and "merges it on GitHub" not in told[2]
    assert told[3] == "it was labelled waiting-for-pr when it was approved"


def test_a_draft_approved_before_it_was_marked_ready_lands_on_that_approval(world) -> None:
    """Lifting a hold has the server mark the draft ready (``pr_labeller.after_lifting``): no push, so the approval counts."""
    p = world.hub.pr(1, events=[_label("hold-lifted", at=-40), _label(at=-20)], labels=[landing_queue.LABEL, "hold-lifted"],
                     draft=True)
    world.run(2)
    assert world.hub.dev == () and landing_queue.LABEL in p["labels"] and world.told == []  # a draft waits
    p["draft"] = False
    world.run(2)
    assert world.hub.dev == ("c1",)


def test_what_a_pr_touches_doesnt_block_it(world) -> None:
    world.hub.pr(1, events=[_label("touches-auth", at=-40), _label(at=-20)], labels=[landing_queue.LABEL, "touches-auth", "hold-lifted"])
    world.run(2)
    assert world.hub.dev == ("c1",)


def test_a_hold_lifted_again_and_a_change_of_base_before_the_approval_dont_stop_it(world) -> None:
    world.hub.pr(1, events=[_label(at=-20), _label("needs-human", at=-10)], retargeted=[-25], forced=[-25])
    world.run(2)
    assert world.hub.dev == ("c1",)


def _relabel(p: dict) -> None:
    p["labels"].remove(landing_queue.LABEL)


def _push(p: dict) -> None:
    p["pushed"] = 1


def _forced_back(p: dict) -> None:
    p["forced"] = [1]


def _tests_fail(p: dict) -> None:
    p["labels"].append("test-failing")
    p["events"].append(_label("test-failing", at=1))


def _waits(p: dict) -> None:
    p["labels"].append("waiting-for-pr")


def _new_head(p: dict) -> None:
    p["head"] = "head9"


@pytest.mark.parametrize("change", [_relabel, _push, _forced_back, _tests_fail, _waits, _new_head, lambda p: p["reviews"].append("CHANGES_REQUESTED")])
def test_a_pr_that_changed_while_its_batch_was_tested_doesnt_land(world, change) -> None:
    world.hub.pr(1)
    world.hub.pr(2)
    world.run()
    world.hub.commits["head9"] = (("c9",), ["base"])
    change(world.hub.prs[1])
    if change is _new_head:
        world.hub.prs[1]["pushed"] = 1
    world.run(3)
    assert world.hub.dev == ("c2",)


def test_an_answer_github_owes_us_for_a_moment_keeps_the_tested_batch(world) -> None:
    p = world.hub.pr(1)
    world.run()
    p["mergeable"] = None
    world.run()
    assert world.hub.dev == () and len(world.hub.ci_runs) == 1
    p["mergeable"] = True
    world.run()
    assert world.hub.dev == ("c1",) and len(world.hub.ci_runs) == 1


@pytest.mark.parametrize(("rules", "path", "want"), [
    ("/a/ @o", "a/b/c.py", True), ("/a/ @o", "b/a/c.py", False), ("/a.py @o", "a.py", True), ("/a.py @o", "a.pyi", False),
    ("x.yaml @o", "config/x.yaml", True), ("/a/ @o\n/a/b.py", "a/b.py", False), ("# /a.py @o", "a.py", False),
    ("*.js @o", "a.py", True), ("docs/ @o", "a.py", True), ("/src/ @team\n*.py", "src/x.py", False), ("", "a.py", False),
    ("/a.py @o\n*.lock", "a.py", True), ("/a.py @o\ndocs/", "a.py", True), ("/a.py @o\n/b/*.py", "a.py", True),
])
def test_code_owners_are_read_as_github_reads_them_and_an_unknown_pattern_owns(rules: str, path: str, want: bool) -> None:
    assert landing_queue.owned(rules, path) is want


# ── when it does nothing ─────────────────────────────────────────────────────

def test_off_suspended_without_an_identity_or_in_a_profile_it_does_nothing(world, monkeypatch) -> None:
    from dataclasses import replace

    world.hub.pr(1)
    assert "off" in world.run(cfg=replace(CFG, enabled=False))["stopped"]
    with monkeypatch.context() as m:
        m.setattr(suspension, "covering", lambda repo="", **kw: {"id": "sus-1", "reason": "a test"} if repo == "demo" else None)
        assert "suspended" in world.run()["repos"]["demo"]["stopped"]
    monkeypatch.delenv("AI_AUDIT_MERGE_TOKEN")
    assert "merge identity" in world.run()["repos"]["demo"]["failed"]
    assert world.hub.ci_runs == []

    def refused(what: str) -> None:
        raise profile.ProfileRefused(what)
    monkeypatch.setattr(profile, "refuse", refused)
    with pytest.raises(profile.ProfileRefused):
        world.run()


def test_an_unreadable_answer_fails_the_pass_and_leaves_the_state_as_it_was(world) -> None:
    world.hub.pr(1)
    world.run()
    before = (world.out / landing_queue.STATE_NAME).read_text()
    world.hub.dev_ci = lambda slug, sha: None
    assert world.run()["repos"]["demo"] == {"failed": "ValueError"}
    assert world.hub.dev == () and (world.out / landing_queue.STATE_NAME).read_text() == before


def test_a_second_pass_at_the_same_time_does_nothing(world) -> None:
    world.hub.pr(1)
    with (world.out / landing_queue.LOCK_NAME).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert "still running" in world.run()["stopped"]
    assert world.hub.ci_runs == []


# ── its surfaces ─────────────────────────────────────────────────────────────

def test_the_configs_workflows_are_those_that_run_on_a_batch() -> None:
    on_batches = set()
    flows = (ROOT / ".github/workflows").glob("*.yml"), (ROOT / ".github/workflows").glob("*.yaml")  # GitHub reads both
    for f in (f for batch in flows for f in batch):
        flow = yaml.safe_load(f.read_text(encoding="utf-8"))
        push = (flow.get("on") or flow.get(True) or {}).get("push") or {}
        branches = push.get("branches") or []
        assert not any(b.startswith(landing_queue.BUILD_BRANCH) for b in branches)
        if landing_queue.BRANCH + "**" in branches:
            filtered = {"paths", "paths-ignore", "branches-ignore"} & set(push)
            assert not filtered, f"{f.name}: a filtered run would leave the batch waiting ({sorted(filtered)})"
            on_batches.add(flow["name"])
    assert landing_queue.load_config().workflows == on_batches
    assert not landing_queue.BUILD_BRANCH.startswith(landing_queue.BRANCH)


def test_the_summary_answers_the_trials_bar(world) -> None:
    for n in (1, 2):
        world.hub.pr(n, events=[_label(at=-n)])
    world.run(2)
    got = landing_queue.summary(landing_queue.read_log(world.out), now=T0)
    with (world.out / landing_queue.LOG_NAME).open("a") as f:
        f.write('{"at": "2026')  # a line a crash cut short
    assert landing_queue.status(world.out)["repos"]["demo"]["queue"] == []
    assert (got["landed_prs"], got["median_minutes"], got["batches"]["batch_landed"], got["not_as_tested"]) == (2, 4.5, 1, [])
    assert landing_queue.summary(landing_queue.read_log(world.out), now=T0 + timedelta(days=30))["landed_prs"] == 0
    # the trial's window is one week (#2660): a landing a week and a day old is no longer counted
    assert landing_queue.summary(landing_queue.read_log(world.out), now=T0 + timedelta(days=6))["landed_prs"] == 2
    assert landing_queue.summary(landing_queue.read_log(world.out), now=T0 + timedelta(days=8))["landed_prs"] == 0


def test_only_the_hosts_jobs_and_people_may_start_a_pass_and_anyone_may_read_it(world, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-" + "t" * 25)
    monkeypatch.setattr(landing_queue, "run", lambda out: {"stopped": "", "repos": {}})
    client = TestClient(api_app.app, raise_server_exceptions=False)
    agent = agent_tokens.add("claude-code:claude-opus-5.6", "work", note="test")
    job = agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    assert client.post("/audit/landing/run").status_code == 401
    assert client.post("/audit/landing/run", headers={"X-API-Token": agent}).status_code == 403
    assert client.post("/audit/landing/run", headers={"X-API-Token": job}).status_code == 200
    got = client.get("/audit/landing.json").json()
    assert got["label"] == "approved-to-land" and got["summary"]["landed_prs"] == 0


def test_a_pr_is_told_why_with_the_labels_token_never_the_merge_identity(world, monkeypatch) -> None:
    labels_token = "ghp_" + "l" * 30
    monkeypatch.setattr(github_auth, "github_token", lambda: labels_token)
    sent: list[tuple[str, str, str, str]] = []

    def urlopen(req, timeout: float = 0):
        body = json.loads(req.data)["body"] if req.data else ""
        sent.append((req.get_method(), req.full_url.removeprefix("https://api.github.com"),
                     req.get_header("Authorization"), body))
        return io.BytesIO(b"{}")

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    world.hub.pr(7, mergeable=False)
    landing_queue.run(world.out, cfg=CFG, hub=world.hub, now=T0)
    issue = "/repos/owner/demo/issues/7"
    assert [call[:2] for call in sent] == [("POST", f"{issue}/comments"), ("DELETE", f"{issue}/labels/approved-to-land")]
    assert "it conflicts with dev" in sent[0][3]
    assert {call[2] for call in sent} == {f"Bearer {labels_token}"}  # world sets AI_AUDIT_MERGE_TOKEN to another one


def test_the_hubs_calls_are_githubs(monkeypatch) -> None:
    sent: list[tuple[str, str, object]] = []

    def urlopen(req, timeout: float = 0):
        path = req.full_url.removeprefix("https://api.github.com")
        sent.append((req.get_method(), path, json.loads(req.data) if req.data else None))
        for end, code in (("/merges", 409), ("CODEOWNERS?ref=dev", 404)):
            if path.endswith(end):
                raise urllib.error.HTTPError(path, code, "no", Message(), None)
        return io.BytesIO(b'{"tree": {"sha": "t"}, "parents": [{"sha": "p"}]}')

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    hub = landing_queue.GitHubQueueHub("token")
    hub.create_branch("o/r", "landing/1", "abc")
    hub.delete_branch("o/r", "landing/1")
    assert hub.commit("o/r", "abc") == ("t", ["p"]) and hub.code_owners("o/r") == ""
    with pytest.raises(landing_queue.Conflict):
        hub.merge_into("o/r", "landing-build/1", "abc", "m")
    assert sent[0] == ("POST", "/repos/o/r/git/refs", {"ref": "refs/heads/landing/1", "sha": "abc"})
    assert sent[1] == ("DELETE", "/repos/o/r/git/refs/heads/landing/1", None)
    assert sent[-1] == ("POST", "/repos/o/r/merges", {"base": "landing-build/1", "head": "abc", "commit_message": "m"})


def test_the_timer_asks_the_server_with_the_jobs_token_and_reads_the_status_with_none(monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_JOB_TOKEN", "job-" + "t" * 25)
    asked = []

    def urlopen(req, timeout: float = 0):
        asked.append((req.get_method(), req.full_url, req.get_header("X-api-token")))
        return io.BytesIO(b'{"stopped": "", "repos": {}}')

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    assert landing_queue.ask_server("http://127.0.0.1:8765/") == {"stopped": "", "repos": {}}
    landing_queue.ask_server("http://127.0.0.1:8765", status=True)
    assert asked == [("POST", "http://127.0.0.1:8765/audit/landing/run", "job-" + "t" * 25),
                     ("GET", "http://127.0.0.1:8765/audit/landing.json", None)]
    with pytest.raises(ValueError, match="http"):
        landing_queue.ask_server("file:///etc")


# ── the approval list's steps (auditor/approval_list.py) ─────────────────────

def _follow(pr: dict, steps: list[str], at: float) -> None:
    """Do what the steps say, in their order, a minute apart, on the landing queue's fake GitHub."""
    for n, step in enumerate(steps):
        if "Ready for review" in step:
            pr["draft"] = False
        if "Take needs-human off" in step:
            pr["labels"].remove("needs-human")
        for label in ("hold-lifted", "approved-to-land"):
            if f"add {label}" in step:
                pr["labels"].append(label)
                pr["events"].append(_label(label, at=at + n))


def test_following_the_steps_lands_the_pr(world) -> None:
    labels = ["needs-human", "touches-auth"]
    pr = world.hub.pr(1, labels=list(labels), draft=True, events=[_label("needs-human", at=-40), _label("touches-auth", at=-40)])
    _follow(pr, approval_list.steps({"labels": labels, "draft": True, "owned": False, "fork": False}, queue=True)["steps"], at=-20)
    world.run(2)
    assert world.hub.dev == ("c1",) and world.told == []


def test_approved_under_a_hold_it_is_turned_down_and_the_note_says_what_lands_it(world) -> None:
    pr = world.hub.pr(1, labels=["needs-human", "approved-to-land"], events=[_label("needs-human", at=-40), _label(at=-20)])
    world.run()
    assert [n for n, _ in world.told] == [1] and world.hub.dev == ()
    assert "Take needs-human off, then add approved-to-land once more" in approval_list.TURNED_DOWN
    pr["labels"].remove("needs-human")
    pr["events"].append(_label(at=1))
    world.run(2)
    assert world.hub.dev == ("c1",)
