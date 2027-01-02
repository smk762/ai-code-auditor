"""The server-side merge (#546 task 5): POST /audit/autonomy/merge merges a PR itself only when every condition holds
on the PR's current head, refuses with the reason otherwise, and logs every call without a secret. GitHub is faked
throughout: no network, no real merge."""
from __future__ import annotations

import ast
import json
import re
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from auditor import (action_log, agent_tokens, audit_api, autonomy, landing_entries, merge_enforcement, merge_grants, merge_trust,
                     repo_readiness, server_merge, suspension, trust_policy, watchdog)

REAL_LOAD_CONFIG = autonomy.load_config  # the fixture replaces it; the policy-file tests need the real loader
CC = "claude-code:claude-opus-5.5"
OTHER = "cursor"
SHARED = "shared-" + "s" * 30
MERGE_SECRET = "merge-identity-" + "m" * 30
READ_SECRET = "read-token-" + "r" * 30
HEAD = "a" * 40
MOVED = "b" * 40
MERGE_SHA = "c" * 40
DEV, OLD_DEV, TEST_MERGE = "d" * 40, "e" * 40, "f" * 40


def _diff(*files: str) -> str:
    return "".join(f"diff --git a/{f} b/{f}\nindex 1111111..2222222 100644\n--- a/{f}\n+++ b/{f}\n"
                   f"@@ -1,2 +1,2 @@\n ctx\n-a\n+b\n" for f in files)


FIX = _diff("app/x.py")


PERSON = {"__typename": "User", "login": "reviewer"}
BOT = {"__typename": "Bot", "login": "review-bot"}


def _held(labels: tuple[str, ...] = (), reviews: tuple[dict, ...] = (), threads: tuple[dict, ...] = (),
          cut: str = "") -> dict:
    """What GitHub answers about a PR's holds; *cut* names the list it gave only part of."""
    lists = {"labels": [{"name": n} for n in labels], "latestOpinionatedReviews": list(reviews),
             "reviewThreads": list(threads)}
    return {k: {"pageInfo": {"hasNextPage": k == cut}, "nodes": v} for k, v in lists.items()}


def _review(state: str, author: dict | None = PERSON) -> dict:
    return {"state": state, "author": author}


def _thread(author: dict | None = PERSON, *, resolved: bool = False, outdated: bool = False) -> dict:
    return {"isResolved": resolved, "isOutdated": outdated, "comments": {"nodes": [{"author": author}]}}


def _contexts(cut: bool = False, **checks: str) -> dict:
    """A rollup's checks: name -> conclusion, "" while it runs."""
    return {"pageInfo": {"hasNextPage": cut}, "nodes": [
        {"__typename": "CheckRun", "name": n, "status": "COMPLETED" if c else "IN_PROGRESS", "conclusion": c or None}
        for n, c in checks.items()]}


class FakeHub:
    """GitHub as the merge identity sees it. ``merges`` records every merge call."""

    def __init__(self) -> None:
        self.state = {"state": "open", "merged": False, "draft": False, "base": "dev", "head": HEAD,
                      "mergeable": True, "mergeable_state": "clean", "title": "Fix x"}
        self.ci: object = {"statusCheckRollup": {"state": "SUCCESS", "contexts": _contexts(pytest="SUCCESS")}}
        self.dev_runs: dict[str, dict[str, str]] = {DEV: {"pytest": "SUCCESS"}}  # dev commit -> its checks, tip first
        self.holds_commits: set[str] = set()  # the dev commits the PR's head has in its history
        self.replaced: dict[str, list[dict]] = {}  # dev commit -> the finished runs a rerun replaced
        self.merges: list[dict] = []
        self.merge_error: Exception | None = None
        self.change: dict | None = None  # the change pinned to a head; None: the world's own diff
        self.pinned: list[str] = []
        self.held: object = _held()
        self.dev = DEV
        self.dev_changed: dict[str, set[str] | None] = {}  # what dev changed since a commit; unnamed: nothing
        self.test: tuple[str, list[str]] = (TEST_MERGE, [DEV, HEAD])
        self.on_dev: dict | None = None  # the change the test merge makes; None: the world's own diff

    def pull_state(self, slug: str, number: int) -> dict:
        return dict(self.state)

    def rollup(self, slug: str, sha: str) -> object:
        return self.ci

    def dev_ci(self, slug: str, sha: str) -> object:
        order = list(self.dev_runs)
        older = order[order.index(sha) + 1:][:1]
        runs = self.dev_runs[sha]
        return {"parents": {"nodes": [{"oid": s} for s in older]},
                "statusCheckRollup": {"state": "?", "contexts": _contexts(**runs)} if runs else None}

    def finished_checks(self, slug: str, sha: str) -> list[dict]:
        return self.replaced.get(sha, [])

    def contains(self, slug: str, commit: str, head: str) -> bool:
        assert head == HEAD
        return commit in self.holds_commits

    def change_at(self, slug: str, base: str, sha: str) -> dict:
        self.pinned.append(f"{base}...{sha}")
        if sha == TEST_MERGE:
            return dict(self.on_dev or {"diff": self.world["diff"], "files": None})
        if self.change is not None:  # a pinned empty change is still the change: only None means the world's diff
            return dict(self.change)
        return {"diff": self.world["diff"], "files": self.world.get("files")}

    def tip(self, slug: str, branch: str) -> str:
        return self.dev if branch == "dev" else ""

    def changed_between(self, slug: str, old: str, new: str) -> set[str] | None:
        assert new == self.dev
        return self.dev_changed.get(old, set())

    def test_merge(self, slug: str, number: int) -> tuple[str, list[str]]:
        return self.test

    def holds(self, slug: str, number: int) -> object:
        return self.held

    def merge(self, slug: str, number: int, *, sha: str, message: str) -> dict:
        self.merges.append({"slug": slug, "number": number, "sha": sha, "message": message})
        if self.merge_error:
            raise self.merge_error
        return {"merged": True, "sha": MERGE_SHA, "message": "Pull Request successfully merged"}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A PR in repo demo whose exact diff CC's token validated, CC at merge in every tier, the ceiling at merge, CI
    green, the repo's CI a merge signal and the merge identity set. Each test breaks one thing."""
    assert not landing_entries.takes("demo")  # the route merges here itself; tests/test_landing_by_rank.py has the queue
    hub = FakeHub()
    w = {"hub": hub, "diff": FIX, "title": "Fix x", "draft": False, "head": HEAD, "out": tmp_path,
         "signal": repo_readiness.MergeSignal(True, "CI runs the tests and is green on dev")}
    hub.world = w
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", MERGE_SECRET)
    monkeypatch.setenv("GITHUB_TOKEN", READ_SECRET)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "owner/demo" if repo == "demo" else "")
    monkeypatch.setattr(merge_trust, "fetch_pr", lambda repo, n: {
        "title": w["title"], "draft": w["draft"], "head": w["head"], "messages": [], "diff": w["diff"],
        "files": w.get("files")})
    monkeypatch.setattr(server_merge, "GitHubMergeHub", lambda token: hub)
    monkeypatch.setattr(repo_readiness, "ci_merge_signal", lambda repo, out=None, now=None: w["signal"])
    w["cfg"] = autonomy.Config(**{**autonomy.load_config().__dict__, "ceiling": "merge"})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: w["cfg"])
    _validated(tmp_path, FIX, CC)
    _rank(tmp_path, CC, "merge")
    w["token"] = agent_tokens.add(CC, "work", note="test")
    w["client"] = TestClient(audit_api.app, raise_server_exceptions=False)
    return w


def _validated(out: Path, diff: str, agent: str, packs: list[dict] | None = None) -> None:
    assert merge_trust.record(out, repo="demo", patch=diff, agent=agent, base_sha="0123456789abcdef",
                              packs=packs if packs is not None else [{"id": "pack-demo-1", "class": "style"}])


def _rank(out: Path, agent: str, rank: str) -> None:
    path = out / autonomy.STATE_NAME
    units = json.loads(path.read_text())["units"] if path.exists() else {}
    units.update({autonomy.unit_key(agent, t): {"rank": rank, "reason": "test"} for t in ("LOW", "MEDIUM", "HIGH")})
    path.write_text(json.dumps({"units": units}))


def _merge(w: dict, token: str | None = None, **body) -> tuple[int, dict]:
    r = w["client"].post("/audit/autonomy/merge", json={"repo": "demo", "pr": 7, **body},
                         headers={"X-API-Token": w["token"] if token is None else token})
    data = r.json()
    return r.status_code, data.get("detail", data) if r.status_code != 200 else data


def _refused(w: dict, code: str, **kw) -> dict:
    status, body = _merge(w, **kw)
    assert status == 409, body
    assert body["merged"] is False and code in body["codes"], body
    assert w["hub"].merges == [], "a refused call must never reach GitHub's merge"
    return body


def test_authed_closes_an_http_error_before_retry_or_reraise() -> None:
    class Response:
        closed = False

        def close(self) -> None:
            self.closed = True

    class Source:
        refreshable = True

        def __init__(self) -> None:
            self.tokens = iter(("old", "new"))
            self.invalidated: list[str] = []

        def get(self) -> str:
            return next(self.tokens)

        def invalidate(self, stale: str) -> None:
            self.invalidated.append(stale)

    source = Source()
    response = Response()
    calls: list[str] = []

    def request(token: str) -> str:
        calls.append(token)
        if token == "old":
            raise urllib.error.HTTPError("u", 401, "Unauthorized", None, response)
        assert response.closed, "the failed response must be closed before retry"
        return "ok"

    assert server_merge.GitHubRest(source)._authed(request) == "ok"
    assert response.closed and calls == ["old", "new"] and source.invalidated == ["old"]

    final = Response()
    static = server_merge.GitHubRest(server_merge.StaticToken("token"))
    with pytest.raises(urllib.error.HTTPError):
        static._authed(lambda _: (_ for _ in ()).throw(
            urllib.error.HTTPError("u", 401, "Unauthorized", None, final)))
    assert final.closed


def _grant(w: dict, **kw) -> dict:
    now = datetime.now(UTC)
    args = {"agent": CC, "repos": ["demo"], "reason": "merge on green for epic 546, said the owner",
            "by": "owner", "expires": now + timedelta(days=7), "output_dir": w["out"], **kw}
    return merge_grants.add(**args)


# ── a merge ──────────────────────────────────────────────────────────────────

def test_a_validated_green_pr_at_merge_is_merged_by_the_server_pinned_to_its_head(world) -> None:
    status, body = _merge(world)
    assert status == 200, body
    assert body["merged"] is True and body["merge_sha"] == MERGE_SHA and body["head"] == HEAD
    assert body["attribution"] == {"agent": CC}
    [call] = world["hub"].merges
    assert call["sha"] == HEAD and call["slug"] == "owner/demo" and call["number"] == 7
    assert server_merge.MERGE_METHOD == "merge"  # a merge commit, as the house rules merge
    [row] = server_merge.read_log(world["out"])
    assert row["outcome"] == "merged" and row["merge_sha"] == MERGE_SHA and row["agent"] == CC
    assert row["repo"] == "demo" and row["pr"] == 7 and row["head"] == HEAD


# ── every refusal ────────────────────────────────────────────────────────────

def test_a_person_on_the_shared_token_is_refused(world) -> None:
    _refused(world, "no_agent_token", token=SHARED)


def test_without_the_merge_identity_nothing_merges_and_the_read_token_is_never_used(world, monkeypatch) -> None:
    # raising=False: the shell may already have no merge identity, and this test means to set that state itself
    # rather than depend on the world fixture having set it first (monkeypatch.delenv raises when it is absent).
    monkeypatch.delenv("AI_AUDIT_MERGE_TOKEN", raising=False)
    seen: list[str] = []
    monkeypatch.setattr(server_merge, "GitHubMergeHub", lambda token: seen.append(token) or world["hub"])
    body = _refused(world, "no_merge_credential")
    assert seen == [] and "AI_AUDIT_MERGE_TOKEN" in body["error"]


def test_every_delenv_in_this_module_forgives_a_variable_that_is_already_gone() -> None:
    """The refusals above remove the merge identity before the route reads it. ``monkeypatch.delenv`` raises on a
    variable that isn't there, so a delete without ``raising=False`` errors during setup the moment the fixture
    order or the shell changes: each one here says what to do when it has already gone."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "delenv":
            continue
        raising = next((keyword.value for keyword in node.keywords if keyword.arg == "raising"), None)
        if not isinstance(raising, ast.Constant) or raising.value is not False:
            offenders.append(f"{node.lineno}: delenv must use raising=False")
    assert offenders == [], ": ".join(offenders)


def test_a_repo_without_a_github_mirror_is_refused(world) -> None:
    _refused(world, "no_github_mirror", repo="elsewhere")


def test_a_pr_decide_cant_read_is_refused(world, monkeypatch) -> None:
    def down(repo, n):
        raise merge_trust.PrUnavailable("GitHub: URLError: down")

    monkeypatch.setattr(merge_trust, "fetch_pr", down)
    _refused(world, "pr_unreadable")


def test_a_pr_github_cant_read_for_the_merge_identity_is_refused(world, monkeypatch) -> None:
    def down(slug, n):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(world["hub"], "pull_state", down)
    _refused(world, "pr_unreadable")


def test_a_diff_no_validate_patch_run_matches_is_refused(world) -> None:
    world["diff"] = _diff("app/x.py", "app/y.py")  # changed after validating
    _refused(world, "no_credited_agent")


def test_the_caller_must_be_the_agent_whose_token_validated_the_diff(world) -> None:
    other = agent_tokens.add(OTHER, "work", note="test")
    _rank(world["out"], OTHER, "merge")
    body = _refused(world, "agent_mismatch", token=other)
    assert CC in body["error"] and OTHER in body["error"]


@pytest.mark.parametrize("rank", ["pr", "report"])
def test_below_merge_decide_refuses(world, rank: str) -> None:
    _rank(world["out"], CC, rank)
    _refused(world, "decide")


def test_with_the_ceiling_at_pr_and_no_grant_every_merge_is_refused(world, monkeypatch) -> None:
    cfg = autonomy.Config(**{**world["cfg"].__dict__, "ceiling": "pr"})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: cfg)
    assert cfg.ceiling == "pr"
    body = _refused(world, "decide")
    assert body["rank"] == "pr"


def test_the_checked_in_ceiling_is_merge() -> None:
    """Changing it is a person's later commit: on this PR nothing merges without a grant, unless earned the rank."""
    assert autonomy.load_config("config/autonomy.yaml").ceiling == "merge"


def test_a_sensitive_change_is_refused(world) -> None:
    world["diff"] = _diff("app/auth.py")
    _validated(world["out"], world["diff"], CC)
    _refused(world, "decide")


def test_a_change_to_the_merge_policy_is_refused(world) -> None:
    world["diff"] = _diff("auditor/server_merge.py")
    _validated(world["out"], world["diff"], CC)
    body = _refused(world, "decide")
    assert "merge policy" in body["error"]


@pytest.mark.parametrize("grant", [False, True])
def test_a_change_to_a_workflow_is_refused_and_decide_says_so(world, grant: bool) -> None:
    """The merge App has no Workflows permission, so GitHub would refuse its merge: the route refuses first with its
    own code, at rank merge and on a grant, and decide's route block says it wouldn't merge."""
    if grant:
        _rank(world["out"], CC, "pr")
        _grant(world)
    world["diff"] = _diff("app/x.py", ".github/workflows/ci.yml")
    _validated(world["out"], world["diff"], CC)
    route = _decide(world)["route"]
    assert route["would_merge"] is False and "workflow_change" in route["codes"], route
    body = _refused(world, "workflow_change")
    assert "Workflows permission" in body["error"] and "a person merges" in body["error"]


def test_a_suspended_agent_is_refused(world) -> None:
    suspension.suspend(reason="a reason of at least twenty characters", repo="demo", agent=CC,
                       output_dir=world["out"])
    _refused(world, "decide")


@pytest.mark.parametrize("change, code", [
    ({"draft": True}, "draft"),
    ({"base": "main"}, "base_not_dev"),
    ({"state": "closed"}, "not_open"),
    ({"merged": True, "state": "closed"}, "not_open"),
    ({"mergeable": False}, "not_mergeable"),
    ({"mergeable": None}, "mergeable_unknown"),
    ({"head": MOVED}, "head_moved"),
])
def test_the_pr_as_github_has_it_now_must_be_open_ready_on_dev_mergeable_and_on_the_judged_head(
        world, change: dict, code: str) -> None:
    world["hub"].state.update(change)
    _refused(world, code)


def test_main_as_the_base_is_refused_whatever_decide_says(world) -> None:
    world["hub"].state["base"] = "main"
    body = _refused(world, "base_not_dev")
    assert "never main" in body["error"]


@pytest.mark.parametrize("ci", [
    None,
    {"statusCheckRollup": None},
    {"statusCheckRollup": {"state": "PENDING"}},
    {"statusCheckRollup": {"state": "EXPECTED"}},
    {"statusCheckRollup": {"state": "FAILURE", "contexts": {"nodes": [{"name": "tests", "conclusion": "FAILURE"}]}}},
], ids=["no_commit", "no_ci", "pending", "expected", "red"])
def test_ci_that_is_not_green_on_the_head_is_refused(world, ci) -> None:
    world["hub"].ci = ci
    said = json.dumps(_refused(world, "ci_not_green"))
    # the refusal names the commit it read, the PR's head, never dev's tip
    assert "the PR head" in said and "dev's commit" not in said and "on dev (" not in said, said


def test_ci_that_cant_be_read_is_refused(world, monkeypatch) -> None:
    def boom(slug, sha):
        raise RuntimeError("graphql down")

    monkeypatch.setattr(world["hub"], "rollup", boom)
    _refused(world, "ci_not_green")


# ── a person's hold (#1156) ──────────────────────────────────────────────────

@pytest.mark.parametrize("held, code", [
    (_held(labels=("bug", "needs-human")), "needs_human"),
    (_held(labels=("Needs-Human",)), "needs_human"),
    (_held(labels=("human-only",)), "needs_human"),
    (_held(reviews=(_review("APPROVED", {"__typename": "User", "login": "other"}), _review("CHANGES_REQUESTED"))),
     "changes_requested"),
    (_held(reviews=(_review("CHANGES_REQUESTED", None),)), "changes_requested"),
    (_held(threads=(_thread(resolved=True), _thread())), "open_thread"),
    (_held(threads=(_thread(None),)), "open_thread"),
], ids=["label", "label_case", "human_only", "changes", "changes_deleted_account", "thread", "thread_deleted_account"])
def test_a_persons_hold_refuses_and_lifting_it_merges_the_same_head(world, held: dict, code: str) -> None:
    world["hub"].held = held
    assert _refused(world, code)["codes"] == [code]
    assert code in _decide(world)["route"]["not_checked"]
    world["hub"].held = _held()
    status, body = _merge(world)
    assert status == 200 and body["head"] == HEAD, body


@pytest.mark.parametrize("held", [
    _held(labels=("bug", "needs-human-docs")),
    _held(reviews=(_review("APPROVED"), _review("DISMISSED"))),
    _held(reviews=(_review("CHANGES_REQUESTED", BOT),)),
    _held(threads=(_thread(resolved=True), _thread(outdated=True), _thread(BOT))),
], ids=["other_labels", "approved_or_dismissed", "bot_review", "settled_or_bot_threads"])
def test_what_holds_nothing_does_not_stop_a_merge(world, held: dict) -> None:
    world["hub"].held = held
    status, body = _merge(world)
    assert status == 200, body


@pytest.mark.parametrize("held", [
    None, {},
    _held(cut="labels"), _held(cut="latestOpinionatedReviews"), _held(cut="reviewThreads"),
    {**_held(), "reviewThreads": None},
    {**_held(), "labels": {"nodes": []}},
    _held(threads=({"isResolved": None, "isOutdated": False, "comments": {"nodes": []}},)),
], ids=["no_pr", "empty", "cut_labels", "cut_reviews", "cut_threads", "no_threads", "no_page_info", "thread_unknown"])
def test_holds_that_cant_be_read_whole_refuse(world, held: object) -> None:
    world["hub"].held = held
    assert _refused(world, "holds_unreadable")["codes"] == ["holds_unreadable"]


def test_a_failed_read_of_the_holds_refuses(world, monkeypatch) -> None:
    def boom(slug, n):
        raise RuntimeError("graphql down")

    monkeypatch.setattr(world["hub"], "holds", boom)
    _refused(world, "holds_unreadable")


def test_the_holds_are_the_last_read_before_the_merge(world, monkeypatch) -> None:
    """A label put on while the route reads the rest still holds the PR."""
    hub, calls = world["hub"], []
    for name in ("pull_state", "rollup", "change_at", "holds", "merge"):
        monkeypatch.setattr(hub, name, lambda *a, _n=name, _f=getattr(hub, name), **k: calls.append(_n) or _f(*a, **k))
    assert _merge(world)[0] == 200
    assert calls[-2:] == ["holds", "merge"] and calls.count("holds") == 1


def test_the_hub_asks_for_the_holds_of_the_one_pr(monkeypatch) -> None:
    from auditor import pr_intel

    asked: list[tuple[str, dict]] = []

    def graphql(token: str):
        return lambda q, v: asked.append((q, v)) or {"repository": {"pullRequest": _held(labels=("x",))}}

    monkeypatch.setattr(pr_intel, "github_graphql", graphql)
    assert server_merge.GitHubMergeHub(MERGE_SECRET).holds("owner/demo", 7) == _held(labels=("x",))
    assert asked == [(server_merge.HOLDS_QUERY, {"owner": "owner", "name": "demo", "number": 7})]


def test_a_repo_whose_ci_is_no_merge_signal_is_refused(world) -> None:
    world["signal"] = repo_readiness.MergeSignal(False, "ci_green: unknown: CI on dev is pending")
    body = _refused(world, "no_merge_signal")
    assert "ci_green" in body["error"]


def test_the_ci_rollup_is_read_for_the_exact_head(world, monkeypatch) -> None:
    asked: list[str] = []
    real = world["hub"].rollup
    monkeypatch.setattr(world["hub"], "rollup", lambda slug, sha: asked.append(sha) or real(slug, sha))
    assert _merge(world)[0] == 200
    assert asked == [HEAD]


def test_every_refusal_code_is_a_listed_condition() -> None:
    src = Path(server_merge.__file__).read_text(encoding="utf-8")
    codes = (set(re.findall(r"""refuse\(\s*["']([a-z_]+)["']""", src))
             | set(re.findall(r"""["']([a-z_]+)["'] if m is False else""", src)))
    codes |= {"mergeable_unknown"}
    assert {"pr_unreadable", "not_open", "head_moved"} <= codes, "the scan found too few refusal codes to mean anything"
    assert codes <= set(server_merge.CONDITIONS), codes - set(server_merge.CONDITIONS)


# ── a red dev ────────────────────────────────────────────────────────────────

D2, D3 = "2" * 40, "3" * 40


@pytest.mark.parametrize("runs, red_at", [
    ({DEV: {"pytest": "FAILURE"}}, DEV),
    ({DEV: {"pytest": ""}, D2: {"pytest": "FAILURE"}}, D2),  # the tip still runs: the last finished run stands
    ({DEV: {}, D2: {"pytest": "FAILURE"}}, D2),  # nothing started on the tip yet
    ({DEV: {"pytest": "CANCELLED"}, D2: {"pytest": "FAILURE"}}, D2),  # a cancelled run tested nothing
    ({DEV: {"pytest": "CANCELLED", "lint": "SUCCESS"}, D2: {"pytest": "FAILURE"}}, D2),  # nor when others finished
    ({DEV: {"pytest": "", "lint": "SUCCESS"}, D2: {"pytest": "TIMED_OUT", "lint": "FAILURE"}}, D2),
])
def test_nothing_merges_onto_a_red_dev(world, runs: dict, red_at: str) -> None:
    hub = world["hub"]
    hub.dev_runs = {**runs, D3: {"pytest": "SUCCESS"}}
    body = _refused(world, "dev_red")
    assert body["red_on_dev"] == {"pytest": red_at}
    assert "pytest" in body["error"] and "merge origin/dev" in body["error"]


@pytest.mark.parametrize("runs", [
    {DEV: {"pytest": "SUCCESS"}, D2: {"pytest": "FAILURE"}},  # fixed since
    {DEV: {"pytest": ""}, D2: {"pytest": "SUCCESS"}, D3: {"pytest": "FAILURE"}},
    {DEV: {"pytest": "SUCCESS", "deploy": "FAILURE"}},  # a check the PR didn't run can't be shown fixed by one
    {DEV: {}},  # no CI on dev at all: the merge signal's question, not this one's
])
def test_a_dev_that_is_not_red_for_the_pr_holds_nothing(world, runs: dict) -> None:
    world["hub"].dev_runs = runs
    assert _merge(world)[0] == 200


def _suite_run(name: str, conclusion: str, suite: int) -> dict:
    return {"__typename": "CheckRun", "name": name, "status": "COMPLETED" if conclusion else "QUEUED",
            "conclusion": conclusion or None, "checkSuite": {"databaseId": suite}}


def _tip(world, monkeypatch, *nodes: dict) -> None:
    """dev's tip has the checks *nodes*; the commit before it passed."""
    hub = world["hub"]
    hub.dev_runs = {DEV: {}, D2: {"pytest": "SUCCESS"}}
    real = hub.dev_ci
    monkeypatch.setattr(hub, "dev_ci", lambda slug, sha: real(slug, sha) if sha != DEV else {
        "parents": {"nodes": [{"oid": D2}]},
        "statusCheckRollup": {"contexts": {"pageInfo": {"hasNextPage": False}, "nodes": list(nodes)}}})


def test_a_failure_on_dev_holds_while_it_is_rerun(world, monkeypatch) -> None:
    """The rollup shows the queued rerun in place of the failure: the commit before it must not answer instead."""
    hub = world["hub"]
    _tip(world, monkeypatch, _suite_run("pytest", "", 5))
    failed = {"id": 1, "name": "pytest", "status": "completed", "conclusion": "failure", "check_suite": {"id": 5}}
    hub.replaced = {DEV: [failed]}
    assert _refused(world, "dev_red")["red_on_dev"] == {"pytest": DEV}
    hub.replaced = {DEV: [{**failed, "check_suite": {"id": 6}}]}  # another workflow's check of that name
    assert _merge(world)[0] == 200


@pytest.mark.parametrize("tip", [None, ""])  # the failed commit is dev's tip, or lies below one still running
def test_a_failure_on_dev_holds_after_its_rerun_is_cancelled(world, monkeypatch, tip: str | None) -> None:
    hub = world["hub"]
    commits = [(D2, _suite_run("pytest", "CANCELLED", 5)), (D3, _suite_run("pytest", "SUCCESS", 4))]
    if tip is not None:
        commits.insert(0, (DEV, _suite_run("pytest", tip, 6)))
    hub.dev = commits[0][0]
    monkeypatch.setattr(hub, "changed_between", lambda slug, old, new: set())

    def dev_ci(slug: str, sha: str) -> dict:
        i = [s for s, _ in commits].index(sha)
        return {"parents": {"nodes": [{"oid": s} for s, _ in commits[i + 1:i + 2]]}, "statusCheckRollup": {
            "contexts": {"pageInfo": {"hasNextPage": False}, "nodes": [commits[i][1]]}}}
    monkeypatch.setattr(hub, "dev_ci", dev_ci)
    failed = {"id": 1, "name": "pytest", "status": "completed", "conclusion": "failure", "check_suite": {"id": 5}}
    hub.replaced = {D2: [failed, {**failed, "id": 2, "conclusion": "cancelled"}]}
    assert _refused(world, "dev_red")["red_on_dev"] == {"pytest": D2}
    hub.replaced = {D2: [{**failed, "conclusion": "cancelled"}]}  # never failed, only cancelled: the pass before it stands
    assert _merge(world)[0] == 200


def test_the_hub_reads_every_page_of_the_finished_checks(monkeypatch) -> None:
    hub = server_merge.GitHubMergeHub("t")
    asked: list[str] = []

    def call(method, path, **kw):
        asked.append(path)
        return {"total_count": 3, "check_runs": [{"id": 1}, {"id": 2}] if path.endswith("page=1") else [{"id": 3}]}
    monkeypatch.setattr(hub, "_call", call)
    assert [r["id"] for r in hub.finished_checks("o/r", DEV)] == [1, 2, 3] and len(asked) == 2
    assert all("filter=all" in path for path in asked)


def test_the_fix_merges_onto_a_red_dev_only_with_the_broken_commit_in_it(world) -> None:
    hub = world["hub"]
    hub.dev_runs = {DEV: {"pytest": "FAILURE"}}
    _refused(world, "dev_red")  # green, but on a dev from before the break: it proves nothing
    hub.holds_commits = {D2}
    _refused(world, "dev_red")
    hub.holds_commits = {DEV}
    status, body = _merge(world)
    assert status == 200 and body["red_on_dev"] == {}


def test_a_pr_that_fixes_one_of_two_breaks_waits(world) -> None:
    hub = world["hub"]
    hub.ci = {"statusCheckRollup": {"state": "SUCCESS", "contexts": _contexts(pytest="SUCCESS", web="SUCCESS")}}
    hub.dev_runs = {DEV: {"pytest": "FAILURE", "web": ""}, D2: {"web": "FAILURE"}}
    hub.holds_commits = {D2}
    assert _refused(world, "dev_red")["red_on_dev"] == {"pytest": DEV}


def test_devs_ci_that_cant_be_read_whole_refuses(world, monkeypatch) -> None:
    hub = world["hub"]
    good = hub.dev_ci
    cut = {"statusCheckRollup": {"contexts": _contexts(cut=True, pytest="SUCCESS")}}
    for answer in (None, cut, {"statusCheckRollup": {"contexts": None}}):
        monkeypatch.setattr(hub, "dev_ci", lambda slug, sha, a=answer: a)
        _refused(world, "dev_ci_unreadable")
    monkeypatch.setattr(hub, "dev_ci", good)

    def boom(*a, **k):
        raise RuntimeError("compare failed")
    hub.dev_runs = {DEV: {"pytest": "FAILURE"}}
    monkeypatch.setattr(hub, "contains", boom)
    _refused(world, "dev_ci_unreadable")


def test_dev_is_read_back_no_further_than_its_limit(world, monkeypatch) -> None:
    hub = world["hub"]
    hub.dev_runs = {DEV: {"pytest": ""}, **{f"{i:040d}": {"pytest": ""} for i in range(server_merge.DEV_COMMITS * 2)}}
    read: list[str] = []
    real = hub.dev_ci
    monkeypatch.setattr(hub, "dev_ci", lambda slug, sha: read.append(sha) or real(slug, sha))
    assert _merge(world)[0] == 200 and len(read) == server_merge.DEV_COMMITS


def test_the_hub_says_whether_a_head_holds_a_commit(monkeypatch) -> None:
    hub = server_merge.GitHubMergeHub("t")
    for status, holds in (("ahead", True), ("identical", True), ("diverged", False), ("behind", False), (None, False)):
        asked: list[str] = []
        monkeypatch.setattr(hub, "_call", lambda method, path, s=status, a=asked, **kw: a.append(path) or {"status": s})
        assert hub.contains("o/r", DEV, HEAD) is holds
        assert asked == [f"/repos/o/r/compare/{DEV}...{HEAD}?per_page=1"]


# ── the sha race ─────────────────────────────────────────────────────────────

def test_a_push_between_decide_and_the_github_read_is_refused(world) -> None:
    world["hub"].state["head"] = MOVED  # decide judged HEAD; GitHub now says MOVED
    _refused(world, "head_moved")


def test_a_push_after_the_checks_fails_the_pinned_merge_closed(world) -> None:
    world["hub"].merge_error = urllib.error.HTTPError("u", 409, "Head branch was modified", cast(Any, {}), None)
    status, body = _merge(world)
    assert status == 409 and body["merged"] is False and "merge_refused" in body["codes"]
    assert [m["sha"] for m in world["hub"].merges] == [HEAD]  # the call carried the checked sha
    assert "head moved" in body["error"]


def test_a_merge_call_that_errors_is_recorded_as_error_not_merged(world) -> None:
    world["hub"].merge_error = TimeoutError("read timed out")
    status, body = _merge(world)
    assert status == 409 and body["outcome"] == "error" and "merge_error" in body["codes"]
    assert server_merge.merged_shas(world["out"]) == {}


@pytest.mark.parametrize("body", [b"<html>", b"[" * 100_000 + b"]" * 100_000])
def test_an_unreadable_merge_reply_raises_instead_of_reading_as_not_merged(
        body: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub may have merged it: {} would be recorded as a refusal, where the route's answer is "unknown"."""
    import io

    from auditor import http_open

    monkeypatch.setattr(http_open, "urlopen", lambda *_a, **_k: io.BytesIO(body))
    with pytest.raises((ValueError, RecursionError)):
        server_merge.GitHubMergeHub("t").merge("o/r", 1, sha="a" * 40, message="m")


def test_a_server_error_on_the_merge_call_is_error_not_a_refusal(world) -> None:
    """A 502 after the PUT doesn't say GitHub didn't merge: it is unknown, as a timeout is."""
    world["hub"].merge_error = urllib.error.HTTPError("u", 502, "Bad Gateway", cast(Any, {}), None)
    status, body = _merge(world)
    assert status == 409 and body["outcome"] == "error" and body["codes"] == ["merge_error"]


# ── grants ───────────────────────────────────────────────────────────────────

def test_a_grant_pin_does_not_raise_the_ceiling_for_other_tiers(world) -> None:
    """A grant for one tier in one repo pins that pair. It does not lift the ceiling."""
    cfg = autonomy.Config(**{**world["cfg"].__dict__, "ceiling": "pr"})
    grants = {"LOW": {"id": "g1", "by": "owner", "expires": "2099-01-01", "reason": "one tier"}}
    lifted = server_merge._with_grants(cfg, CC, "demo", grants)
    assert lifted.ceiling == "pr"
    units = {autonomy.unit_key(CC, "HIGH"): {"rank": "merge", "reason": "stale, above the live ceiling"},
             autonomy.unit_key(CC, "LOW"): {"rank": "pr", "reason": "held at pr"}}
    high, *_ = autonomy._unit_rank(lifted, CC, "HIGH", "demo", units)
    low, *_ = autonomy._unit_rank(lifted, CC, "LOW", "demo", units)
    elsewhere, *_ = autonomy._unit_rank(lifted, CC, "LOW", "elsewhere", units)
    assert high == "pr" and low == "merge" and elsewhere == "pr"
    assert server_merge._with_grants(cfg, CC, "demo", {}).ceiling == "pr"


def test_a_live_grant_merges_while_the_rank_is_pr(world) -> None:
    _rank(world["out"], CC, "pr")
    _refused(world, "decide")
    g = _grant(world)
    status, body = _merge(world)
    assert status == 200 and body["grant"] == g["id"], body
    assert world["hub"].merges[0]["sha"] == HEAD


def _decide(w: dict, token: str | None = None) -> dict:
    headers = {"X-API-Token": token} if token else {}
    r = w["client"].get("/audit/autonomy/decide", params={"repo": "demo", "pr": 7}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_decide_says_a_grant_lets_the_route_merge_while_may_merge_stays_the_ranks(world, monkeypatch) -> None:
    """A grant authorises the route, not the agent's own gh pr merge: may_merge and level stay the rank's, and the
    route block, worked out by the route's own steps, says the route would merge, without merging or logging."""
    _rank(world["out"], CC, "pr")
    body = _decide(world)
    assert (body["may_merge"], body["rank"], body["level"]) == (False, "pr", "ready_pr")
    assert body["route"]["would_merge"] is False and "decide" in body["route"]["codes"] and body["route"]["grant"] is None
    g = _grant(world)
    reads: list[int] = []
    real = merge_trust.fetch_pr
    monkeypatch.setattr(merge_trust, "fetch_pr", lambda repo, n: reads.append(n) or real(repo, n))
    body = _decide(world)
    assert (body["may_merge"], body["rank"], body["level"]) == (False, "pr", "ready_pr")
    route = body["route"]
    assert route["would_merge"] is True and route["grant"] == g["id"] and route["agent"] == CC, route
    assert route["codes"] == [] and route["rank"] == "merge"
    assert set(route["not_checked"]) == set(server_merge.NOT_PREVIEWED) and "ci_not_green" in route["not_checked"]
    assert reads == [7]  # decide and the route's answer share one read of the PR
    assert world["hub"].merges == [] and server_merge.read_log(world["out"]) == []  # a read: nothing merged or logged
    status, merged = _merge(world)
    assert status == 200 and merged["grant"] == g["id"]  # and the route agrees


@pytest.mark.parametrize("breaks, code", [
    ("sensitive", "decide"), ("policy", "decide"), ("suspended", "decide"), ("unvalidated", "no_credited_agent"),
    ("no_signal", "no_merge_signal"), ("draft", "decide"), ("no_credential", "no_merge_credential"),
])
def test_decides_route_answer_refuses_as_the_route_does(world, monkeypatch, breaks: str, code: str) -> None:
    _rank(world["out"], CC, "pr")
    _grant(world)
    if breaks in ("sensitive", "policy"):
        world["diff"] = _diff("app/auth.py" if breaks == "sensitive" else "auditor/merge_grants.py")
        _validated(world["out"], world["diff"], CC)
    elif breaks == "suspended":
        suspension.suspend(reason="a reason of at least twenty characters", repo="demo", agent=CC,
                           output_dir=world["out"])
    elif breaks == "unvalidated":
        world["diff"] = _diff("app/z.py")
    elif breaks == "no_signal":
        world["signal"] = repo_readiness.MergeSignal(False, "no readiness report")
    elif breaks == "draft":
        world["draft"] = True
        world["hub"].state["draft"] = True
    elif breaks == "no_credential":
        monkeypatch.delenv("AI_AUDIT_MERGE_TOKEN", raising=False)
    route = _decide(world)["route"]
    assert route["would_merge"] is False and code in route["codes"], route
    assert code in _refused(world, code)["codes"]


def test_decides_route_answer_is_for_the_credited_agent_only(world) -> None:
    """decide takes no token: its route answer names the agent whose token validated the diff, the only caller the
    route merges for; anyone else asking the route is refused."""
    _rank(world["out"], CC, "pr")
    _grant(world)
    other = agent_tokens.add(OTHER, "work", note="test")
    assert _decide(world, other)["route"]["agent"] == CC
    _refused(world, "agent_mismatch", token=other)


def test_what_only_the_route_checks_on_github_is_listed_not_judged(world) -> None:
    _rank(world["out"], CC, "pr")
    _grant(world)
    world["hub"].ci = {"statusCheckRollup": {"state": "FAILURE"}}
    route = _decide(world)["route"]
    assert route["would_merge"] is True and "ci_not_green" in route["not_checked"]
    _refused(world, "ci_not_green")  # the route itself still checks it


def test_an_untracked_policy_file_refuses_the_merge_and_decide_fails_closed(world, tmp_path: Path,
                                                                            monkeypatch) -> None:
    """AI_AUDIT_AUTONOMY_CONFIG outside config/: the route refuses with policy_untracked, decide answers 200 with no
    merge and the reason, never a 500."""
    _grant(world)
    monkeypatch.setattr(autonomy, "load_config", REAL_LOAD_CONFIG)
    outside = tmp_path / "elsewhere.yaml"
    outside.write_text("default: merge\nceiling: merge\n")
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(outside))
    body = _refused(world, "policy_untracked")
    assert any("AI_AUDIT_AUTONOMY_CONFIG" in r for r in body["reasons"]), body
    d = _decide(world)
    assert d["may_merge"] is False and d["route"]["would_merge"] is False, d
    assert d["route"]["codes"] == ["policy_untracked"] and "AI_AUDIT_AUTONOMY_CONFIG" in d["route"]["reasons"][0]
    assert "AI_AUDIT_AUTONOMY_CONFIG" in d["reason"]
    r = world["client"].get("/audit/autonomy/decide", params={"repo": "demo"})
    assert r.status_code == 200 and r.json()["may_merge"] is False
    route = server_merge.preview("demo", 7, output_dir=tmp_path)
    assert route["would_merge"] is False and route["codes"] == ["policy_untracked"]


def test_decide_on_a_refused_policy_names_no_server_path_and_keeps_ignored(world, tmp_path: Path,
                                                                           monkeypatch) -> None:
    """Decide needs no login: a refused policy's answer names no server path, and still lists what it ignored."""
    monkeypatch.setattr(autonomy, "load_config", REAL_LOAD_CONFIG)
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(tmp_path / "elsewhere.yaml"))
    r = world["client"].get("/audit/autonomy/decide", params={"repo": "demo", "pr": 7, "class": "x"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["route"]["codes"] == ["policy_untracked"] and body["ignored"]["params"] == ["class"], body
    text = json.dumps(body)
    assert str(tmp_path) not in text and str(Path(autonomy.__file__).resolve().parents[1]) not in text, text


@pytest.mark.parametrize("bad_pr, exc_name", [("not-a-number", "ValueError"), (None, "TypeError")])
def test_preview_never_raises_on_non_numeric_pr(tmp_path: Path, bad_pr: object, exc_name: str) -> None:
    route = server_merge.preview("demo", cast(Any, bad_pr), output_dir=tmp_path)
    assert route["would_merge"] is False
    assert route["codes"] == ["internal_error"]
    assert exc_name in route["reasons"][0]
    assert route["not_checked"] == server_merge.NOT_PREVIEWED
    assert server_merge.read_log(tmp_path) == []


@pytest.mark.parametrize("bad_pr, exc_name", [("not-a-number", "ValueError"), (None, "TypeError"),
                                              (True, "TypeError"), (12.5, "TypeError"), (0, "ValueError"),
                                              (-3, "ValueError")])
def test_merge_records_a_refusal_instead_of_raising_on_a_non_numeric_pr(tmp_path: Path, bad_pr: object,
                                                                        exc_name: str) -> None:
    """A non-numeric pr is coerced inside the guard: the call refuses and is recorded, it does not raise."""
    o = server_merge.merge("demo", cast(Any, bad_pr), agent=CC, output_dir=tmp_path)
    assert o.merged is False and o.outcome == "refused" and o.codes == ["internal_error"], o.as_dict()
    assert exc_name in o.reasons[0]
    rows = server_merge.read_log(tmp_path)
    assert len(rows) == 1, rows
    assert o.pr == 0 and rows[0]["repo"] == "demo" and rows[0]["pr"] == 0
    assert rows[0]["outcome"] == "refused" and rows[0]["codes"] == ["internal_error"]
    assert exc_name in rows[0]["reasons"][0]


def test_a_grant_merges_with_the_checked_in_ceiling_at_pr(world, monkeypatch) -> None:
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: autonomy.Config(
        **{**world["cfg"].__dict__, "ceiling": "pr"}))
    _rank(world["out"], CC, "pr")
    _grant(world, agent="*")
    assert _merge(world)[0] == 200


@pytest.mark.parametrize("breaks, code", [
    ("sensitive", "decide"), ("policy", "decide"), ("suspended", "decide"), ("unvalidated", "no_credited_agent"),
    ("red_ci", "ci_not_green"), ("no_signal", "no_merge_signal"), ("draft", "decide"), ("main", "base_not_dev"),
])
def test_a_grant_never_beats_the_rules_decide_and_the_route_hold(world, breaks: str, code: str) -> None:
    _rank(world["out"], CC, "pr")
    _grant(world)
    if breaks in ("sensitive", "policy"):
        world["diff"] = _diff("app/auth.py" if breaks == "sensitive" else "auditor/merge_grants.py")
        _validated(world["out"], world["diff"], CC)
    elif breaks == "suspended":
        suspension.suspend(reason="a reason of at least twenty characters", repo="demo", agent=CC,
                           output_dir=world["out"])
    elif breaks == "unvalidated":
        world["diff"] = _diff("app/z.py")
    elif breaks == "red_ci":
        world["hub"].ci = {"statusCheckRollup": {"state": "FAILURE"}}
    elif breaks == "no_signal":
        world["signal"] = repo_readiness.MergeSignal(False, "no readiness report")
    elif breaks == "draft":
        world["draft"] = True
        world["hub"].state["draft"] = True
    elif breaks == "main":
        world["hub"].state["base"] = "main"
    _refused(world, code)


def test_a_grant_never_beats_a_pinned_rank(world, monkeypatch) -> None:
    _rank(world["out"], CC, "pr")
    pin = {"agent": "*", "tier": "*", "repo": "demo", "rank": "pr", "reason": "release freeze on demo"}
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: autonomy.Config(
        **{**world["cfg"].__dict__, "overrides": (pin,)}))
    _grant(world)
    body = _refused(world, "decide")
    assert body["grant"] is None


def test_a_grant_covers_only_its_agent_repos_and_tiers(world) -> None:
    _rank(world["out"], CC, "pr")
    _grant(world, agent=OTHER)
    _refused(world, "decide")
    _grant(world, repos=["another-repo"])
    _refused(world, "decide")
    _grant(world, tier_ceiling="LOW")  # an unreadable pack counts HIGH, above LOW
    _refused(world, "decide")
    _grant(world, tier_ceiling="HIGH")
    assert _merge(world)[0] == 200


def test_an_expired_or_revoked_grant_grants_nothing(world) -> None:
    _rank(world["out"], CC, "pr")
    past = datetime.now(UTC) - timedelta(days=8)
    _grant(world, expires=past + timedelta(days=7), now=past)
    _refused(world, "decide")
    g = _grant(world)
    merge_grants.revoke(g["id"], reason="the epic is done, no more merges", by="owner", output_dir=world["out"])
    _refused(world, "decide")


def test_a_grant_needs_a_reason_an_expiry_within_30_days_and_named_repos(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    ok = {"agent": CC, "repos": ["demo"], "reason": "merge on green for epic 546", "by": "owner",
          "expires": now + timedelta(days=30), "output_dir": tmp_path, "now": now}
    assert merge_grants.add(**ok)["id"].startswith("mg-")
    for bad in ({"reason": "too short"}, {"expires": now + timedelta(days=31)}, {"expires": now - timedelta(1)},
                {"expires": "not a date"}, {"repos": []}, {"repos": ["*"]}, {"agent": "not an/agent"},
                {"tier_ceiling": "EXTREME"}, {"by": ""}):
        with pytest.raises(merge_grants.GrantError):
            merge_grants.add(**{**ok, **bad})


@pytest.mark.parametrize("at_days, expires_days", [
    (365 * 70, 365 * 5),   # `at` stamped far in the future: exp - at is negative
    (40, 35),              # `at` after the expiry
    (2, 31),               # `at` a little ahead, expiry past the cap from now
])
def test_a_grant_stamped_in_the_future_never_outlives_the_cap(tmp_path: Path, at_days: int, expires_days: int) -> None:
    """pack-ai-code-auditor-2f79412469: the 30-day cap read `exp - at` alone, so a future `at` let a grant live years."""
    now = datetime.now(UTC)
    g = merge_grants.add(agent=CC, repos=["demo"], reason="merge on green for epic 546", by="owner",
                         expires=now + timedelta(days=7), output_dir=tmp_path)
    assert merge_grants.live(tmp_path, now=now) == [g]
    row = {**g, "id": "mg-forged", "at": (now + timedelta(days=at_days)).isoformat(),
           "expires": (now + timedelta(days=expires_days)).isoformat()}
    with (tmp_path / merge_grants.LOG_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    assert [x["id"] for x in merge_grants.live(tmp_path, now=now)] == [g["id"]]


def test_a_grant_just_past_clock_skew_is_refused_on_that_clause_alone(tmp_path: Path) -> None:
    """pack-ai-code-auditor-2f79412469: `at` more than five minutes ahead is the skew clause by itself.
    ``(2, 31)`` also fails ``exp - now > MAX_DAYS``, so that case still passes if the skew check is removed.
    Five minutes ahead, with the expiry inside the cap from both ``now`` and ``at``, stays live."""
    now = datetime.now(UTC)
    g = merge_grants.add(agent=CC, repos=["demo"], reason="merge on green for epic 546", by="owner",
                         expires=now + timedelta(days=7), output_dir=tmp_path, now=now)
    within = {**g, "id": "mg-within-skew", "at": (now + merge_grants._AT_SKEW).isoformat(),
              "expires": (now + timedelta(days=7)).isoformat()}
    past = {**g, "id": "mg-past-skew", "at": (now + merge_grants._AT_SKEW + timedelta(seconds=1)).isoformat(),
            "expires": (now + timedelta(days=7)).isoformat()}
    with (tmp_path / merge_grants.LOG_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(within) + "\n")
        fh.write(json.dumps(past) + "\n")
    assert [x["id"] for x in merge_grants.live(tmp_path, now=now)] == [g["id"], "mg-within-skew"]


@pytest.mark.parametrize("broken", ["no_expiry", "no_repos", "star_repo", "bad_tier"])
def test_a_malformed_grant_reusing_an_id_does_not_cancel_the_valid_one(tmp_path: Path, broken: str) -> None:
    """pack-ai-code-auditor-87691788d8: the fold stored every row with an id and dropped the bad ones afterwards, so a
    later malformed row with a valid grant's id erased that grant. A row that isn't a whole grant grants nothing."""
    now = datetime.now(UTC)
    g = merge_grants.add(agent=CC, repos=["demo"], reason="merge on green for epic 546", by="owner",
                         expires=now + timedelta(days=7), output_dir=tmp_path, now=now)
    bad = {**g,
           "no_expiry": {**g, "expires": "not a date"},
           "no_repos": {**g, "repos": []},
           "star_repo": {**g, "repos": [merge_grants.ANY]},
           "bad_tier": {**g, "tier_ceiling": "ULTRA"}}[broken]
    with (tmp_path / merge_grants.LOG_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(bad) + "\n")
    assert [x["id"] for x in merge_grants.live(tmp_path, now=now)] == [g["id"]]


def test_an_expired_well_formed_regrant_cancels_the_earlier_grant(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    g = merge_grants.add(agent=CC, repos=["demo"], reason="merge on green for epic 546", by="owner",
                         expires=now + timedelta(days=7), output_dir=tmp_path, now=now)
    expired = {**g, "expires": (now - timedelta(seconds=1)).isoformat()}
    with (tmp_path / merge_grants.LOG_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(expired) + "\n")
    assert merge_grants.live(tmp_path, now=now) == []


def test_the_grant_record_is_append_only(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    g = merge_grants.add(agent="*", repos=["demo"], reason="merge on green for epic 546", by="owner",
                         expires=now + timedelta(days=1), output_dir=tmp_path)
    before = (tmp_path / merge_grants.LOG_NAME).read_text()
    merge_grants.revoke(g["id"], reason="the epic is done, no more merges", by="owner", output_dir=tmp_path)
    after = (tmp_path / merge_grants.LOG_NAME).read_text()
    assert after.startswith(before) and len(after.splitlines()) == 2
    assert merge_grants.live(tmp_path) == []


def test_only_a_person_can_add_or_revoke_a_grant_never_an_agent_token(world) -> None:
    c, out = world["client"], world["out"]
    body = {"agent": CC, "repos": ["demo"], "reason": "merge on green for epic 546", "by": "owner",
            "expires": (datetime.now(UTC) + timedelta(days=3)).isoformat()}
    admin = agent_tokens.add("ops-bot", "admin", note="test")
    for tok in (world["token"], admin):
        r = c.post("/audit/autonomy/grants", json=body, headers={"X-API-Token": tok})
        assert r.status_code == 403, r.text
    assert c.post("/audit/autonomy/grants", json=body).status_code == 401
    late = {**body, "expires": (datetime.now(UTC) + timedelta(days=31)).isoformat()}
    assert c.post("/audit/autonomy/grants", json=late, headers={"X-API-Token": SHARED}).status_code == 422
    assert c.post("/audit/autonomy/grants", json={**body, "tier_ceiling": "EXTREME"},
                  headers={"X-API-Token": SHARED}).status_code == 422
    assert merge_grants.live(out) == []
    r = c.post("/audit/autonomy/grants", json=body, headers={"X-API-Token": SHARED})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    assert [g["id"] for g in c.get("/audit/autonomy/grants.json").json()["grants"]] == [gid]
    rv = {"reason": "the epic is done, no more merges", "by": "owner"}
    for tok in (world["token"], admin):
        assert c.post(f"/audit/autonomy/grants/{gid}/revoke", json=rv, headers={"X-API-Token": tok}).status_code == 403
    assert c.post(f"/audit/autonomy/grants/{gid}/revoke", json=rv, headers={"X-API-Token": SHARED}).status_code == 200
    assert merge_grants.live(out) == []


def test_the_work_scope_gains_exactly_the_merge_route() -> None:
    assert ("POST", "/audit/autonomy/merge") in agent_tokens.WORK_ROUTES
    assert not [r for r in agent_tokens.WORK_ROUTES if "grant" in r[1]]
    # the tag route (#608), registering an opened PR (#1022) and the unblock claim and release (#1070),
    # asking for a cleanup bot's next pass to skip its retry wait, which lifts no cap (pr_scanner.request), and
    # recording a review one gave (#713) or an answer to a pre-merge audit (#617), which nothing that decides reads,
    # and moving a pack to the repo that owns its fix, which resolves nothing (pack_move)
    assert len(agent_tokens.WORK_ROUTES) == 14
    assert ("POST", "/audit/landing/submit") in agent_tokens.WORK_ROUTES
    assert ("POST", "/audit/packs/{pack_id}/move") in agent_tokens.WORK_ROUTES
    assert ("POST", "/audit/prs/reviewed") in agent_tokens.WORK_ROUTES
    assert ("POST", "/audit/prs/audit/answers") in agent_tokens.WORK_ROUTES
    assert ("POST", "/audit/cleanup/{bot}/run") in agent_tokens.WORK_ROUTES
    assert ("POST", "/audit/autonomy/tag") in agent_tokens.WORK_ROUTES


def test_the_policy_page_lists_live_grants_and_the_routes_conditions(world) -> None:
    from auditor import trust_policy

    g = _grant(world)
    p = trust_policy.build(world["out"])
    assert [x["id"] for x in p["overrides"]["merge_grants"]["live"]] == [g["id"]]
    assert {c["code"] for c in p["unlocks"]["merge_route"]["conditions"]} == set(server_merge.CONDITIONS)
    cred = p["unlocks"]["merge_route"]["credential"]
    assert (cred["kind"], cred["set"], cred["setting"], cred["problem"]) == ("static_token", True,
                                                                            "AI_AUDIT_MERGE_TOKEN", None)
    assert cred["source"].startswith("auditor/github_auth.py: merge_credential")


# ── the merge policy covers its own gate ─────────────────────────────────────

@pytest.mark.parametrize("path", ["auditor/server_merge.py", "auditor/merge_grants.py", "auditor/repo_readiness.py",
                                  "auditor/agent_tokens.py", "auditor/github_auth.py",
                                  "config/models.yaml", "auditor/model_registry.py", "config/limits.yaml",
                                  "auditor/merge_app.py", "auditor/merge_enforcement.py"])
def test_policy_paths_cover_the_merge_route_and_the_grants_store(path: str, tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # the paths are the repo's, so the check must not depend on where pytest was started
    assert autonomy.policy_reason([path])
    assert (Path(__file__).resolve().parents[1] / path).is_file()


# ── logging, and no secret anywhere ──────────────────────────────────────────

def test_every_call_is_logged_with_agent_repo_pr_head_and_codes_and_no_secret(world) -> None:
    _merge(world)  # merged
    world["hub"].state["base"] = "main"
    _merge(world)  # refused
    _merge(world, token=SHARED)  # refused: no agent
    log = Path(action_log.log_path()).read_text()
    rows = [json.loads(x) for x in log.splitlines() if '"/audit/autonomy/merge"' in x]
    assert len(rows) == 3
    merged, refused, person = rows
    assert merged["caller"] == f"agent:{CC}" and merged["detail"]["outcome"] == "merged"
    assert merged["detail"]["repo"] == "demo" and merged["detail"]["pr"] == 7 and merged["detail"]["head"] == HEAD
    assert merged["detail"]["merge_sha"] == MERGE_SHA
    assert refused["detail"]["outcome"] == "refused" and "base_not_dev" in refused["detail"]["codes"]
    assert person["caller"] == "token" and "no_agent_token" in person["detail"]["codes"]
    ledger = server_merge.log_path(world["out"]).read_text()
    assert len(ledger.splitlines()) == 3 and "never main" in ledger
    for secret in (MERGE_SECRET, READ_SECRET, SHARED, world["token"]):
        assert secret not in log and secret not in ledger


def test_a_reason_that_quotes_a_token_is_scrubbed(world, monkeypatch) -> None:
    def leaky(slug, n):
        raise RuntimeError(f"Authorization: Bearer {MERGE_SECRET} rejected; read {READ_SECRET}")

    monkeypatch.setattr(world["hub"], "pull_state", leaky)
    body = _refused(world, "pr_unreadable")
    text = json.dumps(body) + server_merge.log_path(world["out"]).read_text()
    assert MERGE_SECRET not in text and READ_SECRET not in text and "[redacted]" in text


def test_the_merge_identity_is_its_own_setting_and_never_the_read_token(monkeypatch) -> None:
    from auditor import github_auth

    monkeypatch.delenv("AI_AUDIT_MERGE_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", READ_SECRET)
    monkeypatch.setenv("GH_TOKEN", READ_SECRET)
    assert github_auth.merge_token() == ""
    with pytest.raises(ValueError):
        server_merge.GitHubMergeHub("")


# ── MCP ──────────────────────────────────────────────────────────────────────

def test_the_mcp_tools_are_registered_and_in_the_tool_reference() -> None:
    from auditor import mcp_server

    assert mcp_server.TOOLS["merge_decide"] == "read" and mcp_server.TOOLS["merge_pr"] == "write"
    ref = mcp_server.tool_reference()
    assert "### `merge_decide(repo, pr)`" in ref and "### `merge_pr(repo, pr)`" in ref
    doc = (Path(__file__).resolve().parents[1] / "docs" / "mcp.md").read_text(encoding="utf-8")
    assert "### `merge_pr(repo, pr)`" in doc and "### `merge_decide(repo, pr)`" in doc


# ── on the forge: the check and the reconciliation ───────────────────────────

class ReadHub:
    def __init__(self, answers: dict[str, tuple[int, object]]) -> None:
        self.answers = answers
        self.requests: list[tuple[str, str]] = []
        self.paths: list[str] = []

    def get(self, path: str) -> tuple[int, object]:
        self.requests.append(("GET", path))
        self.paths.append(path)
        hits = [p for p in self.answers if path.startswith(p)]  # the longest prefix wins, whatever the order
        if hits:
            return self.answers[max(hits, key=len)]
        return 404, {}


def test_requires_pr_is_unknown_not_false_when_the_rules_or_classic_protection_arent_read() -> None:
    no_rules = ReadHub({"/repos/o/a/branches/dev/protection": (200, {"enforce_admins": {"enabled": False}}),
                        "/repos/o/a/branches/dev": (200, {"protected": True}),
                        "/repos/o/a/rules/branches/dev": (500, {})})
    assert merge_enforcement.check_repo("a", "o/a", no_rules)["requires_pr"] is None
    no_classic = ReadHub({"/repos/o/b/branches/dev/protection": (403, {}),
                          "/repos/o/b/branches/dev": (200, {"protected": True}),
                          "/repos/o/b/rules/branches/dev": (200, [])})
    assert merge_enforcement.check_repo("b", "o/b", no_classic)["requires_pr"] is None
    classic_pr = ReadHub({"/repos/o/c/branches/dev/protection": (200, {"required_pull_request_reviews": {"required_approving_review_count": 1}}),
                          "/repos/o/c/branches/dev": (200, {"protected": True}),
                          "/repos/o/c/rules/branches/dev": (200, [])})
    assert merge_enforcement.check_repo("c", "o/c", classic_pr)["requires_pr"] is True
    unprotected = ReadHub({"/repos/o/d/branches/dev": (200, {"protected": False}),
                           "/repos/o/d/rules/branches/dev": (200, [])})
    assert merge_enforcement.check_repo("d", "o/d", unprotected)["requires_pr"] is False
    ruleset_only = ReadHub({"/repos/o/e/branches/dev/protection": (404, {"message": "Branch not protected"}),
                            "/repos/o/e/branches/dev": (200, {"protected": True}),
                            "/repos/o/e/rules/branches/dev": (200, [])})
    assert merge_enforcement.check_repo("e", "o/e", ruleset_only)["requires_pr"] is False
    assert merge_enforcement.check_repo("e", "o/e", ruleset_only)["status"] == merge_enforcement.OPEN
    ruleset_pr = ReadHub({"/repos/o/f/branches/dev/protection": (404, {"message": "Branch not protected"}),
                          "/repos/o/f/branches/dev": (200, {"protected": True}),
                          "/repos/o/f/rules/branches/dev": (200, [{"type": "pull_request"}])})
    assert merge_enforcement.check_repo("f", "o/f", ruleset_pr)["requires_pr"] is True
    unexplained_404 = ReadHub({"/repos/o/g/branches/dev/protection": (404, {}),
                               "/repos/o/g/branches/dev": (200, {"protected": True}),
                               "/repos/o/g/rules/branches/dev": (200, [])})
    assert merge_enforcement.check_repo("g", "o/g", unexplained_404)["requires_pr"] is None


def test_the_real_hub_keeps_github_s_error_body_so_a_ruleset_only_dev_reads_as_known() -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.endswith("/branches/dev/protection"):
                body, code = b'{"message": "Branch not protected"}', 404
            elif "/rules/" in self.path:
                body, code = b"[]", 200
            else:
                body, code = b'{"protected": true}', 200
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        hub = merge_enforcement.GitHubReadHub(token="t", api=f"http://127.0.0.1:{server.server_port}")
        assert hub.get("/repos/o/e/branches/dev/protection") == (404, {"message": "Branch not protected"})
        r = merge_enforcement.check_repo("e", "o/e", hub)
        assert r["requires_pr"] is False and r["status"] == merge_enforcement.OPEN
    finally:
        server.shutdown()
        server.server_close()


def test_the_read_fake_answers_a_longer_path_with_its_own_answer_whatever_the_order() -> None:
    hub = ReadHub({"/repos/o/a/branches/dev": (200, {"short": True}),
                   "/repos/o/a/branches/dev/protection": (403, {"long": True})})  # the shorter prefix is first
    assert hub.get("/repos/o/a/branches/dev/protection") == (403, {"long": True})
    assert hub.get("/repos/o/a/branches/dev") == (200, {"short": True})


def test_the_enforcement_check_reads_dev_as_restricted_open_or_unknown(tmp_path: Path) -> None:
    restricted = ReadHub({"/repos/o/a/branches/dev/protection": (403, {}), "/repos/o/a/branches/dev": (200, {"protected": True}),
                          "/repos/o/a/rules/branches/dev": (200, [{"type": "update", "ruleset_id": 9},
                                                                    {"type": "pull_request", "ruleset_id": 9}]),
                          "/repos/o/a/rulesets/9": (200, {"bypass_actors": [{"actor_type": "Integration", "actor_id": 5,
                                                                             "bypass_mode": "always"}]})})
    r = merge_enforcement.check_repo("a", "o/a", restricted)
    assert r["status"] == "restricted" and r["requires_pr"] is True and r["who"] == ["Integration:5 (always)"]
    opened = ReadHub({"/repos/o/b/branches/dev/protection": (200, {"required_pull_request_reviews": {}}),
                      "/repos/o/b/branches/dev": (200, {"protected": True}),
                      "/repos/o/b/rules/branches/dev": (200, [])})
    assert merge_enforcement.check_repo("b", "o/b", opened)["status"] == "open"
    unknown = ReadHub({"/repos/o/c/branches/dev/protection": (403, {}), "/repos/o/c/branches/dev": (200, {"protected": True}),
                       "/repos/o/c/rules/branches/dev": (200, [])})
    assert merge_enforcement.check_repo("c", "o/c", unknown)["status"] == "unknown"
    gone = ReadHub({})
    assert merge_enforcement.check_repo("d", "o/d", gone)["status"] == "unknown"
    rep = merge_enforcement.check(hub=restricted, output_dir=tmp_path, targets=[("a", "o/a")])
    assert rep["counts"] == {"restricted": 1}
    assert all(method == "GET" and not path.startswith(("PUT", "POST")) for method, path in restricted.requests)  # reads only
    assert not any(method in ("PUT", "POST", "PATCH", "DELETE") for method, _ in restricted.requests)


def test_the_enforcement_check_surfaces_report_write_failures(tmp_path: Path, monkeypatch, caplog) -> None:
    restricted = ReadHub({"/repos/o/a/branches/dev/protection": (403, {}),
                          "/repos/o/a/branches/dev": (200, {"protected": True}),
                          "/repos/o/a/rules/branches/dev": (200, [{"type": "update", "ruleset_id": 9}]),
                          "/repos/o/a/rulesets/9": (200, {"bypass_actors": []})})
    ok = merge_enforcement.check(hub=restricted, output_dir=tmp_path, targets=[("a", "o/a")])
    assert "write_error" not in ok

    def fail_write(*_args, **_kwargs) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(merge_enforcement, "atomic_write_text", fail_write)
    with caplog.at_level("WARNING", logger="auditor.merge_enforcement"):
        rep = merge_enforcement.check(hub=restricted, output_dir=tmp_path, targets=[("a", "o/a")])

    assert rep["counts"] == {"restricted": 1}
    assert rep["write_error"] == "disk full"
    assert any(r.levelname == "WARNING" and "disk full" in r.message for r in caplog.records)

    def fail_write_empty(*_args, **_kwargs) -> None:
        raise OSError()

    monkeypatch.setattr(merge_enforcement, "atomic_write_text", fail_write_empty)
    rep_empty = merge_enforcement.check(hub=restricted, output_dir=tmp_path, targets=[("a", "o/a")])
    assert rep_empty["write_error"] == "OSError"


def _prs(now: datetime, *rows: tuple[int, str]) -> list[dict]:
    return [{"number": n, "html_url": f"u{n}", "merged_at": now.isoformat(), "merge_commit_sha": sha,
             "updated_at": now.isoformat()} for n, sha in rows]


def _github(prs: list[dict], merged_by: dict[int, str | None]) -> ReadHub:
    answers: dict[str, tuple[int, object]] = {"/repos/owner/demo/pulls?": (200, prs)}
    for n, login in merged_by.items():
        answers[f"/repos/owner/demo/pulls/{n}"] = (200, {"merged_by": {"login": login} if login else None})
    return ReadHub(answers)


def test_the_reconciliation_tells_the_route_the_owner_and_anyone_else_apart(world) -> None:
    assert _merge(world)[0] == 200  # the route merges PR 7 as MERGE_SHA
    now = datetime.now(UTC)
    prs = _prs(now, (7, MERGE_SHA), (8, "d" * 40), (9, "e" * 40), (10, "f" * 40), (11, "0" * 40))
    hub = _github(prs, {7: "audit-merge-bot", 8: "Owner-Login", 9: "someone-else", 10: "audit-merge-bot", 11: None})
    rep = merge_enforcement.reconcile(world["out"], hub=hub, targets=[("demo", "owner/demo")], now=now,
                                      identity="audit-merge-bot", owners={"owner-login"})
    cats = {r["pr"]: r["category"] for r in rep["repos"]["demo"]["outside_route"]}
    assert cats == {8: "owner", 9: "other", 10: "identity_unlogged", 11: "unread"}
    assert rep["by_route"] == 1 and rep["merged"] == 5 and rep["share_by_route"] == 0.2
    assert sorted(u["pr"] for u in rep["flagged"]) == [9, 10, 11]  # never the owner's
    checks = {c.name: c for c in watchdog.check_merges(report=merge_enforcement.load_reconciliation(world["out"]))}
    assert checks["merges:identity_unlogged"].status == "fail" and "demo#10" in checks["merges:identity_unlogged"].detail
    assert checks["merges:outside_route"].status == "warn"
    assert "demo#9" in checks["merges:outside_route"].detail and "demo#8" not in checks["merges:outside_route"].detail


def test_the_reconciliation_settles_a_merge_call_that_errored(world) -> None:
    """A merge call recorded as error has no merge sha in the log: GitHub naming the merge identity for that PR
    settles it as the route's own merge, not a credential used outside the route."""
    world["hub"].merge_error = TimeoutError("read timed out")
    assert _merge(world)[1]["outcome"] == "error"
    now = datetime.now(UTC)
    hub = _github(_prs(now, (7, MERGE_SHA)), {7: "audit-merge-bot"})
    rep = merge_enforcement.reconcile(world["out"], hub=hub, targets=[("demo", "owner/demo")], now=now,
                                      identity="audit-merge-bot", owners=set())
    assert rep["by_route"] == 1 and not rep["flagged"]


@pytest.mark.parametrize(("identity", "merged_by", "category", "alerts"), [
    ("audit-merge-bot", "Audit-Merge-Bot", "route", False),  # logins compare case-insensitively
    ("audit-merge-bot", "owner-login", "owner", False),
    ("audit-merge-bot", "someone-else", "other", True),
    ("audit-merge-bot", None, "unread", True),
    ("", "someone-else", "person_or_unattributed", False),
])
def test_an_errored_call_settles_only_the_merge_identitys_merge(world, identity: str, merged_by: str | None,
                                                               category: str, alerts: bool) -> None:
    """#1600: the errored call stands in for a log row only where GitHub names the merge identity. Anyone else's
    merge of that PR is sorted as if the call had never been made: the owner's hand merge stays the owner's, and
    with no identity configured nothing counts as the route's."""
    world["hub"].merge_error = TimeoutError("read timed out")
    assert _merge(world)[1]["outcome"] == "error"
    now = datetime.now(UTC)
    kw: dict[str, Any] = {"targets": [("demo", "owner/demo")], "now": now, "identity": identity,
                          "owners": {"owner-login"}}
    rep = merge_enforcement.reconcile(world["out"], hub=_github(_prs(now, (7, MERGE_SHA)), {7: merged_by}), **kw)
    assert rep["counts"][category] == 1 and rep["by_route"] == (category == "route")
    assert bool(rep["flagged"]) == alerts
    # with no identity, a notice that names it (#1601's follow-up); never flagged
    assert [c.status for c in watchdog.check_merges(report=rep)] == (["warn"] if alerts or not identity else ["ok"])


def _errored_and_a_persons(w: dict, identity: str) -> dict[str, Any]:
    """PR 7's route call errored and it was merged; PR 8 is a person's merge the route was never asked for."""
    w["hub"].merge_error = TimeoutError("read timed out")
    assert _merge(w)[1]["outcome"] == "error"
    now = datetime.now(UTC)
    hub = _github(_prs(now, (7, MERGE_SHA), (8, "d" * 40)), {7: identity or "someone", 8: "owner-login"})
    return merge_enforcement.reconcile(w["out"], hub=hub, targets=[("demo", "owner/demo")], now=now,
                                       identity=identity, owners={"owner-login"})


def test_with_no_identity_a_merge_whose_route_call_errored_is_named_and_noticed_once(
        world, monkeypatch, capsys) -> None:
    """Nothing proves who made such a merge, so it is named until the identity is configured: one notice per PR
    over any number of runs, none for an ordinary merge, and the category counts as they were."""
    import cli

    rep = _errored_and_a_persons(world, "")
    assert {c: n for c, n in rep["counts"].items() if n} == {"person_or_unattributed": 2}
    assert (rep["by_route"], rep["flagged"]) == (0, [])
    assert [(u["repo"], u["pr"]) for u in rep["unproven"]] == [("demo", 7)]
    [check] = watchdog.check_merges(report=rep)
    assert (check.name, check.status) == ("merges:unproven:demo#7", "warn")
    assert "unproven" in check.detail and "AI_AUDIT_MERGE_IDENTITY" in check.next_step
    sent: list[dict] = []
    first, second = (watchdog.alert(watchdog.check_merges(report=rep), world["out"], notify=sent.append)
                     for _ in range(2))
    assert first == {"sent": [], "recovered": [], "notices": ["merges:unproven:demo#7"]}
    assert second["notices"] == [] and len(sent) == 1

    monkeypatch.setattr(merge_enforcement, "reconcile", lambda *a, **k: rep)
    args = cli._build_parser().parse_args(["merge-enforcement", "reconcile"])
    cli._run_merge_enforcement(args)
    printed = capsys.readouterr().out
    assert "1 merge(s) with an errored route call: demo#7\n" in printed and "AI_AUDIT_MERGE_IDENTITY" in printed


def test_with_an_identity_configured_no_merge_is_unproven(world) -> None:
    rep = _errored_and_a_persons(world, "audit-merge-bot")
    assert {c: n for c, n in rep["counts"].items() if n} == {"route": 1, "owner": 1}
    assert rep["unproven"] == [] and [c.name for c in watchdog.check_merges(report=rep)] == ["merges"]


def test_an_app_whose_login_couldnt_be_read_is_not_a_missing_identity(world, monkeypatch, capsys) -> None:
    """The GitHub App is configured but GitHub doesn't say its login this run: no notice tells anyone to configure
    an identity, and the list is null (not known), never an empty one."""
    import cli
    from auditor import github_auth

    world["hub"].merge_error = TimeoutError("read timed out")
    assert _merge(world)[1]["outcome"] == "error"
    monkeypatch.setattr(github_auth, "merge_identity", lambda: "")
    now = datetime.now(UTC)

    def run() -> dict[str, Any]:
        return merge_enforcement.reconcile(world["out"], hub=_github(_prs(now, (7, MERGE_SHA)), {7: "the-app[bot]"}),
                                           targets=[("demo", "owner/demo")], now=now, owners=set())

    assert [u["pr"] for u in run()["unproven"]] == [7]  # a static token and no identity: the setting is missing
    monkeypatch.setattr(github_auth, "merge_credential", lambda: github_auth.MergeCredential(github_auth.APP))
    rep = run()
    assert rep["unproven"] is None and rep["counts"]["person_or_unattributed"] == 1
    assert "route_call_errored" not in rep["repos"]["demo"]["outside_route"][0]
    assert [c.name for c in watchdog.check_merges(report=rep)] == ["merges"]
    monkeypatch.setattr(merge_enforcement, "reconcile", lambda *a, **k: rep)
    assert merge_enforcement.reconcile_quietly(world["out"])["unproven"] is None
    cli._run_merge_enforcement(cli._build_parser().parse_args(["merge-enforcement", "reconcile"]))
    printed = capsys.readouterr().out
    assert "login couldn't be read" in printed and "AI_AUDIT_MERGE_IDENTITY" not in printed


def test_an_unproven_merge_is_not_noticed_again_after_a_night_without_it(world) -> None:
    """A stale or partial reconciliation doesn't list the merge; when it is back it is not news. Another PR is."""
    rep = _errored_and_a_persons(world, "")
    sent: list[dict] = []

    def notices(r: dict[str, Any]) -> list[str]:
        return watchdog.alert(watchdog.check_merges(report=r), world["out"], notify=sent.append)["notices"]

    assert notices(rep) == ["merges:unproven:demo#7"]
    assert notices({**rep, "unproven": []}) == [] and notices(rep) == []
    assert notices({**rep, "unproven": [*rep["unproven"], {"repo": "demo", "pr": 9}]}) == ["merges:unproven:demo#9"]


def test_the_reconciliation_reads_who_merged_each_merge_once(world) -> None:
    """#638: merged_by never changes once a PR is merged, so the next night reads only new merges; an unread one
    is asked again, and a merge that left the window leaves the cache."""
    now = datetime.now(UTC)
    old = [{"number": 6, "html_url": "u6", "merged_at": (now - timedelta(days=20)).isoformat(),
            "merge_commit_sha": "c" * 40, "updated_at": now.isoformat()}]
    hub = _github(old + _prs(now, (8, "d" * 40), (9, "e" * 40)), {6: "owner-login", 8: "owner-login", 9: None})
    kw = {"targets": [("demo", "owner/demo")], "identity": "audit-merge-bot", "owners": {"owner-login"}}
    first = merge_enforcement.reconcile(world["out"], hub=hub, now=now, **kw)
    assert (first["lookups"], first["cached"]) == (2, 0)
    hub.paths.clear()
    hub.answers["/repos/owner/demo/pulls/9"] = (200, {"merged_by": {"login": "someone-else"}})
    second = merge_enforcement.reconcile(world["out"], hub=hub, now=now, **kw)
    assert [p for p in hub.paths if "/pulls/" in p] == ["/repos/owner/demo/pulls/9"]  # 8 from the cache
    assert (second["lookups"], second["cached"]) == (1, 1)
    assert {r["pr"]: r["category"] for r in second["repos"]["demo"]["outside_route"]} == {8: "owner", 9: "other"}
    cache = json.loads((Path(world["out"]) / merge_enforcement.CACHE_NAME).read_text())
    assert set(cache) == {"d" * 40, "e" * 40}
    later = merge_enforcement.reconcile(world["out"], hub=hub, now=now + timedelta(days=15), **kw)
    assert later["merged"] == 0
    assert json.loads((Path(world["out"]) / merge_enforcement.CACHE_NAME).read_text()) == {}


def test_the_owners_merges_alone_never_alert(world) -> None:
    now = datetime.now(UTC)
    hub = _github(_prs(now, (8, "d" * 40)), {8: "owner-login"})
    rep = merge_enforcement.reconcile(world["out"], hub=hub, targets=[("demo", "owner/demo")], now=now,
                                      identity="audit-merge-bot", owners={"owner-login"})
    assert rep["counts"]["owner"] == 1 and rep["flagged"] == []
    assert [c.status for c in watchdog.check_merges(report=rep)] == ["ok"]


@pytest.mark.parametrize(("age_s", "name"), [
    (0, "merges"), (-60, "merges"), (47 * 3600, "merges"),     # a minute ahead is clock skew, not a bad stamp
    (-3600, "merges:stale"), (-400 * 86400, "merges:stale"),   # a future stamp would have read as fresh until then
    (49 * 3600, "merges:stale"),
])
def test_a_reconciliation_dated_in_the_future_is_stale(age_s: int, name: str) -> None:
    now = datetime(2026, 12, 10, tzinfo=UTC)
    rep = {"at": (now - timedelta(seconds=age_s)).isoformat(), "merged": 1, "days": 14}
    assert [c.name for c in watchdog.check_merges(report=rep, now=now.timestamp())] == [name]


def test_a_busy_repo_is_read_past_five_pages_and_a_partial_read_says_why() -> None:
    """2026-12-18: 627 closed PRs into dev in 14 days on one repo; the old 5-page cap left ~120 merges unreconciled."""
    now = datetime(2026, 12, 10, tzinfo=UTC)

    class Paged:
        def get(self, path: str) -> tuple[int, object]:
            page = int(path.rsplit("page=", 1)[1])
            rows = [] if page > 7 else _prs(now, *[(page * 100 + i, f"{page:02d}{i:038d}") for i in range(100)])
            return 200, rows

    merges, err = merge_enforcement.merged_into_dev("owner/demo", Paged(), now - timedelta(days=14))
    assert err == "" and len(merges) == 700

    class Endless:
        def get(self, path: str) -> tuple[int, object]:
            page = int(path.rsplit("page=", 1)[1])
            return 200, _prs(now, *[(page * 100 + i, f"{page:03d}{i:037d}") for i in range(100)])

    merges, err = merge_enforcement.merged_into_dev("owner/demo", Endless(), now - timedelta(days=14))
    assert len(merges) == merge_enforcement.MAX_PAGES * 100 and "more than" in err

    class Shifted:  # a PR updated between the two reads pushes page 1's last row onto page 2
        def get(self, path: str) -> tuple[int, object]:
            first = 0 if path.endswith("page=1") else 99
            return 200, _prs(now, *[(n, f"{n:040d}") for n in range(first, first + (100 if first == 0 else 10))])

    merges, err = merge_enforcement.merged_into_dev("owner/demo", Shifted(), now - timedelta(days=14))
    assert err == "" and len({m["merge_sha"] for m in merges}) == len(merges) == 109

    rep = {"at": now.isoformat(), "merged": 1, "days": 14, "errors": ["demo"],
           "repos": {"demo": {"error": "closed PRs couldn't be listed (HTTP 404)"}}}
    [check] = watchdog.check_merges(report=rep, now=now.timestamp())
    assert check.name == "merges:unread" and "demo: closed PRs couldn't be listed (HTTP 404)" in check.detail
    assert "read token" in check.next_step and "MAX_PAGES" not in check.next_step  # the fix for this cause only

    rep["repos"]["demo"]["error"] = "more than 2000 closed PRs updated in the window: the oldest weren't read"
    [check] = watchdog.check_merges(report=rep, now=now.timestamp())
    assert "MAX_PAGES" in check.next_step and "read token" not in check.next_step

    assert "rate limit" in merge_enforcement.fix_for("closed PRs couldn't be listed (HTTP 403)")
    malformed = {"errors": "demo", "repos": {"demo": "not a row"}}
    assert merge_enforcement.unread(malformed) == [
        {"repo": "demo", "error": "no reason recorded", "fix": merge_enforcement.fix_for("no reason recorded")}]
    assert merge_enforcement.unread({"errors": ["demo"], "repos": ["not", "a", "mapping"]})[0]["repo"] == "demo"


def test_with_no_merge_identity_configured_everything_is_a_persons_or_unattributed_and_nothing_alerts(
        world, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_MERGE_IDENTITY", raising=False)
    monkeypatch.setenv("AI_AUDIT_MERGE_OWNER", "owner-login")
    now = datetime.now(UTC)
    hub = _github(_prs(now, (8, "d" * 40), (9, "e" * 40)), {8: "someone-else", 9: None})
    rep = merge_enforcement.reconcile(world["out"], hub=hub, targets=[("demo", "owner/demo")], now=now)
    assert rep["merge_identity"] is None and rep["owners"] == ["owner-login"]
    assert rep["counts"]["person_or_unattributed"] == 2 and rep["flagged"] == []
    assert [c.status for c in watchdog.check_merges(report=rep)] == ["ok"]


def test_the_owner_and_identity_come_from_settings_not_code(monkeypatch) -> None:
    from auditor import github_auth

    monkeypatch.setenv("AI_AUDIT_MERGE_IDENTITY", "bot[bot]")
    monkeypatch.setenv("AI_AUDIT_MERGE_OWNER", "a, b")
    assert github_auth.merge_identity() == "bot[bot]" and github_auth.merge_owners() == {"a", "b"}
    src = Path(merge_enforcement.__file__).read_text(encoding="utf-8")
    assert "smk762" not in src


# ── every tier present (#558: decide takes the lowest rank over them) ─────────

def _two_tier_pr(w: dict) -> None:
    """The PR resolves a LOW pack and a HIGH one, both validated by CC's token."""
    from auditor.agent_pack import AgentCodingPack, write_pack

    for pid, sev in (("pack-demo-1", "LOW"), ("pack-demo-2", "HIGH")):
        write_pack(AgentCodingPack.from_dict({"work_item_id": pid, "kind": "nightly", "repo": {"name": "demo"},
                                              "priority": {"severity": sev}, "narrative": {"title": "Off by one"}}),
                   w["out"])
    _validated(w["out"], FIX, CC, packs=[{"id": "pack-demo-1", "class": ""}, {"id": "pack-demo-2", "class": ""}])


def test_the_merge_route_refuses_a_pr_with_a_lower_tier_pinned_at_report(world, monkeypatch) -> None:
    """CC may merge in HIGH, the PR's unit, but a pin holds its LOW tier at report: the route goes through decide's
    every-tier answer and refuses, and no grant lifts a pinned tier."""
    _two_tier_pr(world)
    pin = {"agent": CC, "tier": "LOW", "repo": "demo", "rank": "report", "reason": "LOW fixes regressed on demo"}
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: autonomy.Config(
        **{**world["cfg"].__dict__, "overrides": (pin,)}))
    body = _refused(world, "decide")
    assert body["decision"]["tiers"] == {"LOW": "report", "HIGH": "merge"}, body
    assert body["unit"] == f"{CC}/HIGH" and body["rank"] == "report", body
    _grant(world, tier_ceiling="HIGH")
    assert _refused(world, "decide")["grant"] is None
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: world["cfg"])
    assert _merge(world)[0] == 200  # unpinned, CC holds merge in both tiers


def test_a_grant_must_cover_every_tier_present_where_the_rank_is_pr(world) -> None:
    _two_tier_pr(world)
    _rank(world["out"], CC, "pr")
    _grant(world, tier_ceiling="LOW")  # covers LOW, not HIGH
    assert _refused(world, "decide")["grant"] is None
    g = _grant(world, tier_ceiling="HIGH")
    status, body = _merge(world)
    assert status == 200 and g["id"] in body["grant"].split(","), body


def test_a_grant_never_lifts_a_tier_earned_down_to_report(world) -> None:
    _two_tier_pr(world)
    _rank(world["out"], CC, "merge")
    state = json.loads((world["out"] / autonomy.STATE_NAME).read_text())
    state["units"][autonomy.unit_key(CC, "LOW")] = {"rank": "report", "reason": "a harm label"}
    (world["out"] / autonomy.STATE_NAME).write_text(json.dumps(state))
    _grant(world, tier_ceiling="HIGH")
    body = _refused(world, "decide")
    assert body["grant"] is None and body["decision"]["tiers"]["LOW"] == "report", body


# ── the change merged is the change judged ───────────────────────────────────

def test_the_route_refuses_when_the_diff_decide_judged_is_not_the_heads(world) -> None:
    """GitHub's PR read takes the head and the diff in parallel: a push between them pairs HEAD with the diff of
    another commit. Read again pinned to HEAD, the change differs, so nothing merges."""
    world["hub"].change = {"diff": _diff("app/x.py", "app/y.py"), "files": None}
    body = _refused(world, "diff_not_head")
    assert world["hub"].pinned == [f"dev...{HEAD}"], "the change is read pinned to the head sha decide judged"
    assert body["head"] == HEAD
    world["hub"].change = {"diff": _diff("app/x.py").replace(" ctx", " other"), "files": None}  # the same lines elsewhere
    _refused(world, "diff_not_head")
    world["hub"].change = None  # the same change at that sha
    assert _merge(world)[0] == 200 and world["hub"].merges[0]["sha"] == HEAD


def test_the_route_refuses_when_dev_changed_the_lines_around_the_change(world) -> None:
    hub = world["hub"]
    hub.dev_changed[HEAD] = {"app/x.py", "README.md"}  # the PR's file, since it branched
    hub.on_dev = {"diff": FIX.replace(" ctx", " other")}
    assert "merge dev" in _refused(world, "dev_moved_here")["reasons"][0]
    assert hub.pinned[-1] == f"{DEV}...{TEST_MERGE}"
    hub.dev_changed[HEAD] = {"README.md"}  # none of the PR's files: the test merge isn't even asked for
    hub.test = ("", [])
    assert _merge(world)[0] == 200


def test_a_change_dev_moved_but_left_alone_still_merges(world) -> None:
    hub = world["hub"]
    hub.dev_changed[HEAD] = None  # a list GitHub cut short: compared, as a change to the file is
    hub.on_dev = {"diff": FIX.replace("@@ -1,2 +1,2 @@", "@@ -41,2 +41,2 @@")}
    hub.test = (TEST_MERGE, [OLD_DEV, HEAD])  # made on an older dev, which left the file alone since
    assert _merge(world)[0] == 200


@pytest.mark.parametrize("test", [("", []), (TEST_MERGE, [DEV, "9" * 40]), (TEST_MERGE, [DEV]),
                                  (TEST_MERGE, [OLD_DEV, HEAD])])
def test_no_test_merge_of_this_head_on_this_dev_refuses(world, test) -> None:
    world["hub"].dev_changed = {HEAD: {"app/x.py"}, OLD_DEV: {"app/x.py"}}
    world["hub"].test = test
    _refused(world, "dev_unreadable")


def test_a_dev_that_cant_be_read_refuses(world, monkeypatch) -> None:
    world["hub"].dev = ""
    _refused(world, "dev_unreadable")

    def boom(*a, **k):
        raise RuntimeError("compare failed")
    world["hub"].dev = DEV
    monkeypatch.setattr(world["hub"], "changed_between", boom)
    _refused(world, "dev_unreadable")


def test_what_github_says_dev_changed_names_both_sides_of_a_rename_and_never_a_cut_list(monkeypatch) -> None:
    hub = server_merge.GitHubMergeHub("t")
    answers: dict[str, object] = {}
    monkeypatch.setattr(hub, "_call", lambda method, path, **kw: next(v for k, v in answers.items() if k in path))
    answers["/compare/a...b"] = {"files": [{"filename": "n.py", "previous_filename": "o.py"}, {"filename": "x.py"}]}
    assert hub.changed_between("o/d", "a", "b") == {"n.py", "o.py", "x.py"}
    for cut in ({}, {"files": [{"filename": f"{i}.py"} for i in range(server_merge.COMPARE_FILES_CAP)]}):
        answers["/compare/a...b"] = cut
        assert hub.changed_between("o/d", "a", "b") is None
    answers.update({"/pulls/7": {"merge_commit_sha": "m"}, "/git/commits/m": {"parents": [{"sha": "d"}, {"sha": "h"}]},
                    "/branches/dev": {"commit": {"sha": "d"}}})
    assert hub.test_merge("o/d", 7) == ("m", ["d", "h"]) and hub.tip("o/d", "dev") == "d"
    answers["/pulls/7"] = {"merge_commit_sha": None}
    assert hub.test_merge("o/d", 7) == ("", [])


def test_a_pinned_empty_change_is_read_as_empty_not_as_the_world_diff(world) -> None:
    world["hub"].change = {}  # GitHub pinned to the head says there is no change: it must not become the world's diff
    _refused(world, "diff_not_head")


@pytest.mark.parametrize("pinned", [{"diff": "", "files": None}, RuntimeError("compare failed")])
def test_a_change_that_cant_be_pinned_to_the_head_refuses(world, pinned, monkeypatch) -> None:
    if isinstance(pinned, Exception):
        def boom(*a, **k):
            raise pinned
        monkeypatch.setattr(world["hub"], "change_at", boom)
    else:
        world["hub"].change = pinned
    _refused(world, "diff_unreadable" if isinstance(pinned, Exception) else "diff_not_head")


def test_a_binary_files_blob_must_be_the_heads_too() -> None:
    blob = "diff --git a/img.png b/img.png\nindex 1111111..2222222 100644\nBinary files a/img.png and b/img.png differ\n"
    judged = {"diff": blob, "files": [{"filename": "img.png", "status": "modified", "sha": "1" * 40}]}

    class Hub:
        change: dict = {}

        def change_at(self, slug, base, sha):
            return self.change

    hub = Hub()
    for files, ok in (([{"filename": "img.png", "status": "modified", "sha": "1" * 40}], True),
                      ([{"filename": "img.png", "status": "modified", "sha": "2" * 40}], False), (None, False)):
        o = server_merge.Outcome(repo="demo", pr=7, head=HEAD)
        hub.change = {"diff": blob, "files": files}
        server_merge._pinned(o, hub, "owner/demo", judged)
        assert (o.codes == []) is ok, (files, o.reasons)


# ── fix-loop agents (#573) are agents like any other ─────────────────────────

def test_a_fix_loop_agent_merges_on_a_grant_and_reconciles_like_any_other(world) -> None:
    fl = "fix-loop:grok-4.1-fast"
    world["diff"] = _diff("app/q.py")
    _validated(world["out"], world["diff"], fl)
    world["token"] = agent_tokens.add(fl, "work", note="test")
    _rank(world["out"], fl, "pr")
    _refused(world, "decide")
    g = _grant(world, agent=fl)
    assert merge_grants.covering(fl, "demo", "HIGH", output_dir=world["out"])["id"] == g["id"]
    status, body = _merge(world)
    assert status == 200 and body["grant"] == g["id"] and body["attribution"] == {"agent": fl}, body["reasons"]
    [row] = [r for r in server_merge.read_log(world["out"]) if r["outcome"] == "merged"]
    assert row["agent"] == fl
    now = datetime.now(UTC)
    rep = merge_enforcement.reconcile(world["out"], hub=_github(_prs(now, (7, MERGE_SHA)), {7: "audit-merge-bot"}),
                                      targets=[("demo", "owner/demo")], now=now, identity="audit-merge-bot",
                                      owners={"owner-login"})
    assert rep["by_route"] == 1 and rep["flagged"] == []


# ── a GitHub App as the merge credential (auditor/merge_app.py) ──────────────

APP_TOKEN = "ghs_app-installation-" + "i" * 30


class FakeAppHub:
    """GitHub's App endpoints for the route's tests: installed on owner/demo, minting APP_TOKEN."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.installed = True

    def request(self, method, path, *, bearer, body=None):
        self.calls.append((method, path, body))
        if path == "/app":
            return 200, {"id": 777, "slug": "audit-merge"}, None
        if path.endswith("/installation"):
            return (200, {"id": 4242}, None) if self.installed else (404, {"message": "Not Found"}, None)
        if path.endswith("/access_tokens"):
            return 201, {"token": APP_TOKEN, "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}, None
        return 404, {}, None


@pytest.fixture
def app_world(world, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The world with a GitHub App as the merge credential instead of the static token."""
    monkeypatch.setenv("AI_AUDIT_VALIDATE_FS", "isolate")  # conftest's `allow` would refuse every key (exposed_reason)
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from auditor import merge_app

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    path = tmp_path / "keys" / "merge-app.pem"
    path.parent.mkdir()
    path.write_bytes(pem)
    monkeypatch.delenv("AI_AUDIT_MERGE_TOKEN", raising=False)
    monkeypatch.setenv(merge_app.APP_ID_ENV, "12345")
    monkeypatch.setenv(merge_app.APP_KEY_FILE_ENV, str(path))
    fake = FakeAppHub()
    monkeypatch.setattr(merge_app, "GitHubAppHub", lambda: fake)
    sources: list[object] = []
    monkeypatch.setattr(server_merge, "GitHubMergeHub", lambda cred: sources.append(cred) or world["hub"])
    world.update(app=fake, pem=pem.decode(), sources=sources)
    return world


def test_with_a_github_app_the_route_merges_on_a_token_minted_for_that_one_repo(app_world) -> None:
    status, body = _merge(app_world)
    assert status == 200 and body["merged"] is True, body
    [source] = app_world["sources"]
    assert source.get() == APP_TOKEN and source.slug == "owner/demo"
    [(_, path, req)] = [c for c in app_world["app"].calls if c[0] == "POST"]
    assert path == "/app/installations/4242/access_tokens"
    assert req == {"repositories": ["demo"], "permissions": {"contents": "write", "pull_requests": "read",
                                                             "checks": "read", "statuses": "read",
                                                             "metadata": "read"}}


@pytest.mark.parametrize("static", [True, False])
def test_both_credentials_or_a_half_set_app_refuse_every_merge(app_world, monkeypatch, static) -> None:
    from auditor import merge_app

    if static:
        monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", MERGE_SECRET)
    else:
        monkeypatch.delenv(merge_app.APP_KEY_FILE_ENV, raising=False)
    body = _refused(app_world, "merge_credential_misconfigured")
    assert app_world["sources"] == [] and app_world["app"].calls == []  # nothing minted, no hub built
    assert ("never a mix" if static else merge_app.APP_KEY_FILE_ENV) in body["error"]
    cred = trust_policy.build(app_world["out"])["unlocks"]["merge_route"]["credential"]
    assert cred["kind"] == "misconfigured" and cred["set"] is False and cred["problem"]
    assert app_world["app"].calls == []  # the policy page mints nothing


def test_a_mint_that_fails_refuses_and_never_falls_back_to_the_read_token(app_world, monkeypatch) -> None:
    app_world["app"].installed = False
    seen: list[object] = []
    monkeypatch.setattr(server_merge, "GitHubMergeHub", lambda cred: seen.append(cred) or app_world["hub"])
    body = _refused(app_world, "merge_credential_failed")
    assert seen == [] and "not_installed" in body["error"] and "install it there" in body["error"]
    assert READ_SECRET not in json.dumps(body)


def test_a_minted_token_and_the_key_appear_in_no_log_and_no_reason(app_world, monkeypatch, caplog) -> None:
    import logging

    caplog.set_level(logging.DEBUG)

    def leaky(slug, n):
        raise RuntimeError(f"Authorization: Bearer {APP_TOKEN} rejected")

    assert _merge(app_world)[0] == 200  # a token minted and used
    app_world["hub"].merges.clear()
    monkeypatch.setattr(app_world["hub"], "pull_state", leaky)
    body = _refused(app_world, "pr_unreadable")
    app_world["app"].installed = False
    from auditor import merge_app

    merge_app.reset()
    _refused(app_world, "merge_credential_failed")
    key_lines = [ln for ln in app_world["pem"].splitlines()[1:-1] if ln]  # every line of the key's body, not one
    text = (json.dumps(body) + server_merge.log_path(app_world["out"]).read_text()
            + Path(action_log.log_path()).read_text() + caplog.text)
    assert APP_TOKEN not in text and "PRIVATE KEY" not in text
    assert not any(ln in text for ln in key_lines)
    assert "[redacted]" in json.dumps(body)


def test_the_policy_row_names_the_app_without_minting(app_world, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_MERGE_IDENTITY", raising=False)
    cred = trust_policy.build(app_world["out"])["unlocks"]["merge_route"]["credential"]
    assert cred["kind"] == "app" and cred["set"] is True and cred["problem"] is None
    assert cred["permissions"]["contents"] == "write" and "GET /app" in cred["identity"]
    assert app_world["app"].calls == []


def test_in_app_mode_the_reconciliation_tells_the_routes_merges_by_the_apps_slug(app_world, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_MERGE_IDENTITY", raising=False)
    assert _merge(app_world)[0] == 200
    now = datetime.now(UTC)
    hub = _github(_prs(now, (7, MERGE_SHA), (8, "d" * 40)), {7: "audit-merge[bot]", 8: "someone-else"})
    rep = merge_enforcement.reconcile(app_world["out"], hub=hub, targets=[("demo", "owner/demo")], now=now,
                                      owners=set())
    assert rep["merge_identity"] == "audit-merge[bot]"
    assert {r["pr"]: r["category"] for r in rep["repos"]["demo"]["outside_route"]} == {8: "other"}
    assert rep["by_route"] == 1


def test_record_failure_after_merge_is_logged_and_surfaced_without_crashing(world, monkeypatch, caplog) -> None:
    """If _record fails after GitHub already merged the PR, the exception must not escape: the failure is logged,
    surfaced on the returned Outcome (with any secret scrubbed), and the merge outcome and sha are preserved."""
    import logging

    caplog.set_level(logging.ERROR, logger="auditor.server_merge")
    real_log_path = server_merge.log_path

    def bad_path(output_dir=None):
        raise ValueError(f"bad output_dir with {MERGE_SECRET}")

    monkeypatch.setattr(server_merge, "log_path", bad_path)
    status, body = _merge(world)
    assert status == 200, body
    assert body["merged"] is True and body["outcome"] == "merged" and body["merge_sha"] == MERGE_SHA
    assert body["record_error"] and "ValueError" in body["record_error"]
    assert MERGE_SECRET not in body["record_error"] and "[redacted]" in body["record_error"]
    assert any("could not append" in r.message for r in caplog.records)
    rows = [json.loads(x) for x in Path(action_log.log_path()).read_text().splitlines()
            if '"/audit/autonomy/merge"' in x]
    assert rows[-1]["detail"]["outcome"] == "merged" and rows[-1]["detail"]["record_error"] is True

    # OSError appending to server_merges.jsonl (path is a directory): logged and surfaced in Outcome.
    caplog.clear()
    monkeypatch.setattr(server_merge, "log_path", real_log_path)
    (world["out"] / server_merge.LOG_NAME).mkdir()
    o = server_merge.merge("demo", 7, agent=CC, output_dir=world["out"], hub=world["hub"], cfg=world["cfg"])
    assert o.merged is True and o.merge_sha == MERGE_SHA
    assert o.record_error and o.as_dict()["record_error"] == o.record_error
    assert any("could not append" in r.message for r in caplog.records)

    # Unexpected exception from _record itself: guarded in merge() too.
    caplog.clear()

    def boom(*a, **k):
        raise RuntimeError(f"record exploded {MERGE_SECRET}")

    monkeypatch.setattr(server_merge, "record_call", boom)
    o2 = server_merge.merge("demo", 7, agent=CC, output_dir=world["out"], hub=world["hub"], cfg=world["cfg"])
    assert o2.merged is True and o2.merge_sha == MERGE_SHA
    assert o2.record_error and "RuntimeError" in o2.record_error
    assert MERGE_SECRET not in o2.record_error and "[redacted]" in o2.record_error
    assert any("could not record" in r.message for r in caplog.records)


def test_record_failure_on_bad_output_dir_does_not_escape_on_refusal(caplog) -> None:
    import logging

    caplog.set_level(logging.ERROR, logger="auditor.server_merge")
    o = server_merge.merge("demo", 7, agent="", output_dir="bad\x00dir")
    assert o.outcome == "refused" and o.codes == ["no_agent_token"]
    assert o.record_error and o.as_dict()["record_error"] == o.record_error
    assert any("could not append" in r.message for r in caplog.records)



def test_a_missing_policy_file_answers_decide_fail_closed_never_a_500(world, tmp_path: Path, monkeypatch) -> None:
    """Outside a profile a missing autonomy.yaml is refused (the sensitive list lives there): the no-login decide
    route still answers 200 with no rank to merge on, and the merge route refuses."""
    monkeypatch.setattr(autonomy, "load_config", REAL_LOAD_CONFIG)
    monkeypatch.setattr(autonomy, "ALLOWED_ROOTS", (tmp_path,))
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(tmp_path / "autonomy.yaml"))  # allowed, and not there
    r = world["client"].get("/audit/autonomy/decide", params={"repo": "demo", "pr": 7})
    assert r.status_code == 200, r.text
    assert r.json()["may_merge"] is False and r.json()["route"]["codes"] == ["policy_untracked"], r.json()
    assert server_merge.preview("demo", 7, output_dir=tmp_path)["would_merge"] is False


def test_compare_calls_request_one_commit_page_and_keep_every_file_below_cap(monkeypatch) -> None:
    """GitHub's compare per_page paginates commits only; files come whole on page 1 up to COMPARE_FILES_CAP."""
    hub = server_merge.GitHubMergeHub("t")
    seen_paths: list[str] = []
    files = [{"filename": f"{i}.py", "status": "modified", "sha": str(i)} for i in range(150)]

    def call(method: str, path: str, body: Any = None, **kw: Any) -> Any:
        if path.startswith("/repos/o/d/branches/"):
            return {"commit": {"sha": "devtip"}}
        if kw.get("accept"):
            return "diff"
        seen_paths.append(path)
        return {"files": files}

    monkeypatch.setattr(hub, "_call", call)
    assert hub.changed_between("o/d", "a", "b") == {f"{i}.py" for i in range(150)}
    assert len(hub.change_at("o/d", "dev", "b")["files"] or []) == 150
    assert seen_paths == [
        "/repos/o/d/compare/a...b?per_page=1",
        "/repos/o/d/compare/devtip...b?per_page=1",
    ]
    files.extend({"filename": f"x{i}.py"} for i in range(server_merge.COMPARE_FILES_CAP))
    assert hub.changed_between("o/d", "a", "b") is None and hub.change_at("o/d", "dev", "b")["files"] is None


def test_change_at_pins_both_reads_to_the_base_commit_it_resolved_once(monkeypatch) -> None:
    """The drop happens between the diff and the metadata read: without one resolved base they describe two
    different comparisons, so the change *sha* makes against the base drifted mid-read."""
    import urllib.error

    hub = server_merge.GitHubMergeHub("t")
    dev, dropped = "devtip", "devtipmoved"
    base = {"ref": dev}  # dev's branch: it moves as soon as the diff has been read
    paths: list[str] = []

    def call(method: str, path: str, body: Any = None, **kw: Any) -> Any:
        paths.append(path)
        if path == "/repos/o/d/branches/dev":
            return {"commit": {"sha": base["ref"]}}
        if kw.get("accept"):
            if path == f"/repos/o/d/compare/{dev}...b":
                base["ref"] = dropped  # a push lands on dev before the metadata request is made
            return f"diff against {path.rsplit('/', 1)[-1].split('...')[0]}"
        against = path.rsplit("/", 1)[-1].split("...")[0].split("?")[0]
        if against != dev:
            raise urllib.error.HTTPError(path, 404, "Not Found", None, None)  # this comparison no longer exists
        return {"files": [{"filename": "a.py", "status": "modified", "sha": "aa"}]}

    monkeypatch.setattr(hub, "_call", call)
    got = hub.change_at("o/d", "dev", "b")
    assert got["diff"] == f"diff against {dev}" and got["files"] == [
        {"filename": "a.py", "status": "modified", "sha": "aa"}]
    assert paths == [
        "/repos/o/d/branches/dev",
        f"/repos/o/d/compare/{dev}...b",
        f"/repos/o/d/compare/{dev}...b?per_page=1",
    ]


def test_github_rest_refuses_oversized_response(monkeypatch) -> None:
    import io

    from argus_cortex.limits import TooLarge

    from auditor import http_open

    class _OversizedResp(io.BytesIO):
        headers = {"content-length": str(25 * 1024 * 1024)}

    monkeypatch.setattr(
        http_open,
        "urlopen",
        lambda *a, **k: _OversizedResp(b'{"commit": {"sha": "abc123"}}'),
    )
    hub = server_merge.GitHubMergeHub("t")
    with pytest.raises(TooLarge):
        hub.tip("o/d", "dev")


def test_flagged_merges_with_no_merge_sha_get_their_own_alert_keys() -> None:
    """A flagged merge with no merge sha (none, or the "None" the reconciliation writes for a null merge commit) is
    keyed by its repo and PR, so two different such merges don't share one alert key: a new one isn't hidden behind
    an old notice."""
    now = datetime.now(UTC)

    def key(*rows: dict[str, Any]) -> str:
        rep = {"at": now.isoformat(timespec="seconds"), "errors": [], "flagged": list(rows)}
        [check] = [c for c in watchdog.check_merges(report=rep) if c.name == "merges:identity_unlogged"]
        return check.alert_key

    def row(pr: int, merge_sha: object) -> dict[str, Any]:
        return {"repo": "demo", "pr": pr, "merged_by": "someone", "category": "identity_unlogged", "merge_sha": merge_sha}

    assert key(row(9, None)) != key(row(10, None))
    assert key(row(9, "None")) != key(row(10, "None"))
    assert key(row(9, "")) != key(row(10, ""))
    assert key(row(9, MERGE_SHA)) != key(row(10, "e" * 40))  # sha-keyed rows still differ
