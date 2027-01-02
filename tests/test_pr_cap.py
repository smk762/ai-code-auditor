"""The cap on open PRs agents can finish: who it holds back, who it never does, and that nobody is stuck behind it."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, api_app, limits, opened_prs, pack_feedback, pack_loop, pr_cap, pr_lease, pr_scanner, pre_escalation, review_records, server_merge, suspension, unblock
from auditor.agent_pack import rebuild_index, update_pack_status, write_pack
from tests.open_pr_board import GROK, HAIKU, MODEL, NOW, OPUS, Board, check, install, review
from tests.test_agent_pack import _mk_pack

SONNET = "claude-code:claude-sonnet-5.6"
LIMIT = 3
MEANS = {"per_pack_usd": 5.0, "budget_left": lambda *_provider: 50.0}  # what a night has to spend on a PR's session


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Board:
    got = install(tmp_path, monkeypatch)
    real = limits.count
    monkeypatch.setattr(limits, "count", lambda key: LIMIT if key == pr_cap.LIMIT else real(key))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared")
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "https://audit.example")
    for pid, severity in (("low", "LOW"), ("medium", "MEDIUM"), ("high", "HIGH"), ("critical", "CRITICAL")):
        write_pack(_mk_pack(f"pack-{pid}", repo="demo", kind="nightly", severity=severity), tmp_path)
    rebuild_index(tmp_path)
    return got


@pytest.fixture
def full(board: Board) -> Board:
    """At the limit: three red PRs Opus opened, the oldest first by age and not by number."""
    for number, days in ((11, 2), (12, 9), (13, 5)):
        board.red(number, days=days)
    return board


class Api:
    def __init__(self) -> None:
        self.http, self.tokens = TestClient(api_app.app, raise_server_exceptions=False), {}

    def headers(self, agent: str) -> dict[str, str]:
        if agent and agent not in self.tokens:
            self.tokens[agent] = agent_tokens.add(agent, "work")
        return {"X-API-Token": self.tokens[agent]} if agent else {}

    def claim(self, agent: str, pack: str, status: str = "claimed", **body):
        return self.http.post(f"/audit/packs/{pack}/status", headers=self.headers(agent), json={"status": status, **body})

    def get(self, path: str, agent: str = "", **params) -> dict:
        r = self.http.get(path, headers=self.headers(agent), params=params)
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
def api() -> Api:
    return Api()


# ── the claim ────────────────────────────────────────────────────────────────

def test_a_new_pack_is_refused_at_the_limit_with_what_to_clear(full: Board, api: Api) -> None:
    for status in ("claimed", "in_progress"):
        r = api.claim(OPUS, "pack-medium", status)
        assert r.status_code == 409, r.text
    said = r.json()["detail"]
    assert [p["number"] for p in said["clear_first"]["prs"]] == [12, 13, 11], "oldest first"
    assert said["clear_first"]["count"] == LIMIT == said["clear_first"]["limit"]
    text = said["error"]
    assert text.index("#12") < text.index("#13") < text.index("#11") and "red CI: fix it" in text
    assert "unblock_list" in text and "/audit/work/unblock/demo/<number>/claim" in text
    assert "Change 12" not in text, "a PR's title is the repo's text"
    row = action_log.read(full.out)[-1]
    assert row["detail"]["refusal"] == "open_pr_cap" and row["detail"]["pr_cap"] == "over" and row["detail"]["agent_prs"] == LIMIT


def test_under_the_limit_a_claim_goes_through_without_asking_github(board: Board, api: Api) -> None:
    board.red(1), board.red(2)
    assert api.claim(OPUS, "pack-medium").status_code == 200
    assert board.reads == 0, "agents have fewer PRs open than the limit: no count is needed"


def test_prs_waiting_for_a_person_never_count(board: Board, api: Api) -> None:
    for number in range(1, 10):
        board.red(number, labels=("needs-human",))
    assert api.claim(OPUS, "pack-medium").status_code == 200 and board.reads == 1


def test_critical_and_high_packs_are_never_held_back(full: Board, api: Api) -> None:
    assert api.claim(OPUS, "pack-high").status_code == api.claim(OPUS, "pack-critical").status_code == 200
    assert full.reads == 0


def test_a_pack_raised_to_high_is_one(full: Board, api: Api, monkeypatch) -> None:
    monkeypatch.setattr(pre_escalation, "load_store", lambda out: {"packs": {"pack-low": {}}})
    assert api.claim(OPUS, "pack-low").status_code == 200
    assert api.claim(OPUS, "pack-medium").status_code == 409


def test_a_pack_a_person_named_passes_and_is_on_record(full: Board, api: Api) -> None:
    assert api.claim(OPUS, "pack-medium", take_past_cap=True).status_code == 200
    assert action_log.read(full.out)[-1]["detail"]["pr_cap"] == "named"


def test_a_fix_for_a_red_dev_passes_only_while_dev_is_red(full: Board, api: Api) -> None:
    assert api.claim(OPUS, "pack-medium", fixes_dev=True).status_code == 409
    full.dev_red = True
    (full.out / "pr_sort" / "demo.json").unlink()
    assert api.claim(OPUS, "pack-medium", fixes_dev=True).status_code == 200
    assert action_log.read(full.out)[-1]["detail"]["pr_cap"] == "fixes_dev"
    assert api.claim(OPUS, "pack-low").status_code == 409, "a red dev alone opens nothing"


def test_work_already_taken_goes_on(board: Board, api: Api) -> None:
    assert api.claim(OPUS, "pack-medium").status_code == 200
    for number in (1, 2, 3):
        board.red(number)
    assert api.claim(OPUS, "pack-low").status_code == 409
    for status in ("in_progress", "open"):  # its next step, then its release
        assert api.claim(OPUS, "pack-medium", status).status_code == 200
    assert api.claim(OPUS, "pack-low", "wontfix", note="not a defect: the input is checked").status_code == 200


def test_a_person_is_never_held_back(full: Board) -> None:
    gate = pr_cap.check(full.out, "demo", "", severity="LOW")
    assert not gate.capped and gate.code == "person" and gate.count == LIMIT and gate.over
    assert pr_cap.check(full.out, "demo", agent_tokens.JOB_AGENT, severity="LOW") == gate, "a job's token takes no pack"


def test_a_pack_a_person_closed_is_refused_as_theirs_and_not_for_the_cap(full: Board, api: Api) -> None:
    update_pack_status(full.out, "pack-medium", "wontfix", "Read it, and it is meant to be so.", person="token")
    for body in ({}, {"take_past_cap": True}):
        r = api.claim(OPUS, "pack-medium", **body)
        assert r.status_code == 403 and "clear_first" not in r.text, r.text
        assert action_log.read(full.out)[-1]["detail"]["refusal"] == "person_closed"
    update_pack_status(full.out, "pack-medium", "open", person="token")
    assert api.claim(OPUS, "pack-medium").status_code == 409, "reopened, it is a new pack like any other"
    assert api.claim(OPUS, "pack-medium", take_past_cap=True).status_code == 200


@pytest.mark.parametrize("broken", ["github", "the code"])
def test_a_count_nobody_can_make_holds_nobody_back(full: Board, api: Api, broken: str, monkeypatch) -> None:
    if broken == "github":
        full.down = True
    else:
        monkeypatch.setattr(pr_cap.pr_sort, "rows", lambda *a, **k: 1 / 0)
    r = api.claim(OPUS, "pack-medium")
    assert r.status_code == 200 and "isn't known" in r.json()["cap_note"]
    assert action_log.read(full.out)[-1]["detail"]["pr_cap"] == "unknown"
    assert not pr_cap.for_loop(full.out, "demo", **MEANS).capped
    assert api.get("/audit/work/clear-first", OPUS, repo="demo")["count"] is None


def test_claims_in_a_row_cost_one_read(full: Board, api: Api) -> None:
    for _ in range(5):
        assert api.claim(OPUS, "pack-medium").status_code == 409
    assert full.reads == 1


# ── nobody is stuck ──────────────────────────────────────────────────────────

def test_an_agent_none_of_them_is_open_to_may_claim_and_is_told(full: Board, api: Api) -> None:
    """Every PR counted is Opus's to fix. Sonnet can do nothing about them, so it isn't made to wait."""
    r = api.claim(SONNET, "pack-medium")
    assert r.status_code == 200 and "none that" in r.json()["cap_note"] and SONNET in r.json()["cap_note"]
    got = api.get("/audit/work/clear-first", SONNET, repo="demo")
    assert got["capped"] is got["over"] is False and got["code"] == "none_workable" and got["count"] == LIMIT
    assert api.claim(OPUS, "pack-low").status_code == 409


def test_one_review_it_may_do_is_enough_to_hold_it(full: Board, api: Api) -> None:
    full.add(14, checks=[check(), review("FAILURE", "needs a review")])
    assert api.claim(SONNET, "pack-medium").status_code == 409
    got = api.get("/audit/work/clear-first", SONNET, repo="demo")
    assert [p["number"] for p in got["prs"] if p["yours"]] == [14]
    assert "#14" in got["prompt"] and "#12" not in got["prompt"] and "3 more" in got["prompt"]


def _record_review(api: Api, board: Board, agent: str, number: int, *, marker: bool = False, head: str = "", **more) -> None:
    """Send the command ``unblock.steps`` gives a reviewer, with the fields it has and no others, to the real route."""
    node = next(n for n in board.nodes if n["number"] == number)
    item = {"repo": "demo", "number": number, "url": node["url"], "branch": node["headRefName"], "state": "review"}
    [sent] = re.findall(r"/audit/prs/reviewed .*? -d '(\{.*?\})'", " ".join(unblock.steps("https://audit.example", item)))
    body = json.loads(sent)
    assert set(body) == {"repo", "pr", "head", "level"}
    read = body["head"] = head or node["headRefOid"]
    comments = [{"author_association": "OWNER", "user": {"login": "o", "type": "User"},
                 "body": f"<!-- pre-merge-review head={read} level=high -->\nread"}] if marker else []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(review_records, "lookup", lambda repo, pr: review_records.Forge(
            url=node["url"], head=node["headRefOid"], commits=(read, node["headRefOid"]), comments=comments))
        r = api.http.post("/audit/prs/reviewed", headers=api.headers(agent), json={**body, **more})
    assert r.status_code == 200 and r.json()["recorded"], r.text


def _again(board: Board) -> None:
    (board.out / "pr_sort" / "demo.json").unlink(missing_ok=True)


def _push(board: Board, number: int, head: str) -> None:
    node = next(n for n in board.nodes if n["number"] == number)
    node["headRefOid"] = node["tip"]["nodes"][0]["commit"]["oid"] = head
    _again(board)


def test_a_review_done_as_told_no_longer_holds_back_who_made_it(full: Board, api: Api) -> None:
    """The command names no findings, and a review that left one has no marker: that is how most are recorded."""
    full.add(14, author=GROK, checks=[check(), review("FAILURE", "needs a review")])
    assert api.claim(SONNET, "pack-medium").status_code == 409
    _record_review(api, full, SONNET, 14, head="e" * 40)  # an older commit: the newest is still to be read
    assert api.claim(SONNET, "pack-medium").status_code == 409
    _record_review(api, full, SONNET, 14)
    got = api.get("/audit/work/clear-first", SONNET, repo="demo")
    assert got["code"] == "none_workable" and "your review" in next(p for p in got["prs"] if p["number"] == 14)["what"]
    assert api.claim(SONNET, "pack-medium").status_code == 200
    _push(full, 14, "d" * 40)  # its author answers: that is new to read
    assert api.claim(SONNET, "pack-low").status_code == 409


def test_a_review_that_pushed_its_fixes_is_done_at_the_fixed_commit(full: Board, api: Api) -> None:
    full.add(14, author=GROK, checks=[check(), review("FAILURE", "needs a review")])
    _record_review(api, full, SONNET, 14, head="e" * 40, fix_head=full.nodes[-1]["headRefOid"])
    assert api.claim(SONNET, "pack-medium").status_code == 200, "its own fixes wait for a second reviewer"


def test_a_review_that_says_it_found_nothing_still_owes_its_marker(full: Board, api: Api) -> None:
    full.add(14, author=GROK, checks=[check(), review("FAILURE", "needs a review")])
    _record_review(api, full, SONNET, 14, findings=[])
    got = api.claim(SONNET, "pack-medium")
    assert got.status_code == 409 and "post its marker comment" in got.json()["detail"]["error"]


def test_a_review_whose_marker_ci_hasnt_read_yet_is_done(full: Board, api: Api) -> None:
    full.add(14, author=GROK, checks=[check(), review("FAILURE", "needs a review")])
    _record_review(api, full, SONNET, 14, marker=True)
    assert api.claim(SONNET, "pack-medium").status_code == 200


def _merges(out: Path, *rows: dict) -> None:
    (out / server_merge.LOG_NAME).write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_a_merge_the_route_just_refused_holds_back_neither_who_asked_nor_the_loop(board: Board, api: Api) -> None:
    for number in (1, 2, 3):
        board.add(number, author=HAIKU)
        board.routed[number] = {"would_merge": True, "agent": HAIKU, "codes": [], "reasons": []}

    def refused(minutes: int, **more) -> None:
        at = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        _merges(board.out, *({"at": at, "repo": "demo", "pr": n, "head": f"{n:040x}", "agent": HAIKU, "outcome": "refused",
                              "codes": ["dev_unreadable"], **more} for n in (1, 2, 3)))

    for kw in ({"minutes": 90}, {"minutes": 5, "head": "f" * 40}, {"minutes": 5, "repo": "other"}):
        refused(**kw)
        assert api.claim(HAIKU, "pack-medium").status_code == 409, kw
        assert pr_cap.for_loop(board.out, "demo", **MEANS).capped, kw
    refused(5)
    assert not pr_cap.for_loop(board.out, "demo", **MEANS).capped
    assert api.claim(HAIKU, "pack-medium").status_code == 200


FAILING = [check(conclusion="FAILURE"), review()]


def _node(board: Board, **fields) -> None:
    board.nodes[0].update(fields)


@pytest.mark.parametrize("kw, follow", [
    ({"checks": FAILING}, lambda b: _node(b, tip={"nodes": [{"commit": {"oid": b.nodes[0]["headRefOid"], "statusCheckRollup": {
        "contexts": {"pageInfo": {"hasNextPage": False}, "nodes": [check(conclusion=None)]}}}}]})),
    ({"checks": FAILING}, lambda b: _node(b, labels={"nodes": [{"name": "blocked-by-dev"}]})),
    ({"checks": FAILING}, lambda b: _node(b, labels={"nodes": [{"name": "waiting-for-pr"}]})),
    ({"checks": FAILING}, lambda b: _node(b, labels={"nodes": [{"name": "needs-human"}, {"name": "agent-cant-fix"}]})),
    ({"mergeable": "CONFLICTING"}, lambda b: _node(b, mergeable="MERGEABLE")),
    ({"labels": ("test-missing",)}, lambda b: _push(b, 1, "d" * 40)),
    ({"labels": ("test-failing",)}, lambda b: _push(b, 1, "d" * 40)),
], ids=["pushed or rerun", "blocked by dev", "waits for a PR", "given up", "dev merged in", "test added", "test fixed"])
def test_each_step_an_agent_is_told_to_take_clears_what_it_was_told_about(board: Board, api: Api, kw: dict, follow) -> None:
    """The refusal's steps, one PR each way: followed, the repo is under its limit. Reviews and merges: the tests above."""
    board.add(1, body="| `pack-high` |", **kw)
    board.red(2), board.red(3)
    (board.out / "awaiting_evidence.json").write_text(json.dumps({"prs": {
        board.nodes[0]["url"]: {"head": board.nodes[0]["headRefOid"], "result": "weak"}}}))
    assert api.claim(OPUS, "pack-medium").status_code == 409
    follow(board)
    _again(board)
    assert api.claim(OPUS, "pack-medium").status_code == 200


def test_reviews_of_its_own_prs_are_listed_but_dont_hold_it(board: Board, api: Api) -> None:
    """A session may not review what it wrote, and a token doesn't tell two sessions of one agent apart."""
    for number in (1, 2, 3):
        board.add(number, checks=[check(), review("FAILURE", "needs a review")])
    assert api.claim(OPUS, "pack-medium").status_code == 200
    assert api.claim(SONNET, "pack-low").status_code == 409


def test_a_green_pr_holds_only_the_agent_the_route_merges_it_for(board: Board, api: Api) -> None:
    for number in (1, 2, 3):
        board.add(number, author=HAIKU)
        board.routed[number] = {"would_merge": True, "agent": HAIKU, "codes": [], "reasons": []}
    assert api.claim(HAIKU, "pack-medium").status_code == 409
    assert api.claim(OPUS, "pack-medium").status_code == 200


def test_green_prs_behind_a_red_dev_hold_nobody_back(board: Board, api: Api) -> None:
    """The route merges nothing while dev is red, so asking it would clear none of them."""
    for number in (1, 2, 3):
        board.add(number, author=HAIKU)
        board.routed[number] = {"would_merge": True, "agent": HAIKU, "codes": [], "reasons": []}
    board.dev_red = True
    assert api.claim(HAIKU, "pack-medium").status_code == 200
    assert not pr_cap.for_loop(board.out, "demo", **MEANS).capped
    board.dev_red = False
    (board.out / "pr_sort" / "demo.json").unlink()
    got = api.claim(HAIKU, "pack-low")
    assert got.status_code == 409 and pr_cap.for_loop(board.out, "demo", **MEANS).capped
    assert "only waits, for dev to be green" in got.json()["detail"]["error"], "a label would hold a good PR"


def test_a_pr_it_gave_up_on_or_took_leaves_the_count(full: Board, api: Api) -> None:
    assert api.claim(OPUS, "pack-medium").status_code == 409
    pr_lease.claim(full.out, full.nodes[0]["url"], OPUS)
    assert api.claim(OPUS, "pack-medium").status_code == 200
    (full.out / "pack_loop" / "pr_leases.json").unlink()
    assert api.claim(OPUS, "pack-low").status_code == 409
    full.nodes[0]["labels"]["nodes"] = [{"name": "needs-human"}, {"name": "agent-cant-fix"}]
    (full.out / "pr_sort" / "demo.json").unlink()
    assert api.claim(OPUS, "pack-low").status_code == 200


# ── what hands packs out ─────────────────────────────────────────────────────

def test_the_bundle_keeps_high_packs_and_opens_with_what_to_clear(full: Board, api: Api) -> None:
    got = api.get("/audit/packs/bundle", OPUS, repo="demo")
    assert {p["work_item_id"] for p in got["specialists"]} == {"pack-high", "pack-critical"}
    assert got["held_back"] == 2 and got["briefs_markdown"].startswith("Clear open PRs first") and got["clear_first"]["count"] == LIMIT
    free = api.get("/audit/packs/bundle", SONNET, repo="demo")
    assert len(free["specialists"]) == 4 and free["clear_first"] is None and free["held_back"] == 0
    # one agents refused waits for a person, whatever the cap: it is counted there, not as held back
    pack_feedback.record(full.out, "pack-low", category="needs_human", message="a new major version, or leave it?")
    got = api.get("/audit/packs/bundle", OPUS, repo="demo")
    assert (got["held_back"], got["refused"]) == (1, 1) and any("triage" in h for h in got["hints"])


def test_the_next_pack_is_a_high_one_or_the_prs_to_clear(full: Board, api: Api, monkeypatch) -> None:
    from auditor import repo_paths

    mirror = full.out / "mirrors" / "demo"
    mirror.mkdir(parents=True)
    (mirror / "pyproject.toml").write_text("[project]\nname='demo'\n")
    monkeypatch.setattr(repo_paths, "mirror_paths", lambda *a: {"demo": mirror})
    got = api.get("/audit/work/next", OPUS, repo="demo")
    assert got["pack"]["severity"] == "CRITICAL" and got["clear_first"] is None
    got = api.get("/audit/work/next", OPUS, repo="demo", severity="medium")
    assert got["pack"] is None and "clear one first" in got["none"]
    assert got["clear_first"]["prs"][0]["number"] == 12 and "unblock_list" in got["clear_first"]["prompt"]
    assert api.get("/audit/work/next", SONNET, repo="demo", severity="medium")["pack"]["id"] == "pack-medium"


def test_a_hand_off_opens_with_them_unless_a_person_named_its_packs(full: Board, api: Api) -> None:
    def prompt(ids: str, **kw) -> str:
        return api.get("/audit/work/handoff", ids=ids, **kw)["prompt"]

    led = prompt("pack-medium", repo="demo")
    assert led.startswith("Clear open PRs first: demo has 3") and "pack-medium" in led and "take_past_cap\":true}" not in led
    assert prompt("pack-medium,pack-high").startswith("Clear open PRs first")  # any number of repos
    assert prompt("pack-high,pack-critical", repo="demo").startswith("Work these 2 packs")
    for kw in ({"named": 1}, {"loop": 1}):
        free = prompt("pack-medium", repo="demo", **kw)
        assert free.startswith("Work this pack") and '"take_past_cap":true}' in free
    named = api.get("/audit/work/handoff", ids="pack-medium", repo="demo", named=1)
    assert "&named=1" in named["url"] and "&named=1" in named["instruction"]


def test_the_clear_first_hand_off_is_a_route_with_its_text(full: Board, api: Api) -> None:
    got = api.get("/audit/work/clear-first", repo="demo")
    assert got["over"] and not got["capped"] and got["code"] == "person"
    assert "/audit/work/clear-first?repo=demo&format=text" in got["instruction"]
    text = api.http.get("/audit/work/clear-first", params={"repo": "demo", "format": "text"}).text
    assert text == got["prompt"] and text.startswith("Clear open PRs first")
    assert api.http.get("/audit/work/clear-first", params={"repo": "nope"}).status_code == 404
    revoked = api.headers(OPUS)
    agent_tokens.revoke(agent=OPUS)
    assert api.http.get("/audit/work/clear-first", params={"repo": "demo"}, headers=revoked).status_code == 401


# ── the night loops ──────────────────────────────────────────────────────────

def _night(tmp_path: Path, monkeypatch, packs: dict[str, str], **kw) -> pack_loop.Report:
    from tests.test_pack_loop import _checkout, _e, _index

    out = tmp_path / "night"
    _index(out, [_e(pid, severity=severity) for pid, severity in packs.items()])
    monkeypatch.setattr(pack_loop, "checkouts", lambda: _checkout(tmp_path))
    kw.setdefault("ci", lambda *_a, **_k: [])

    def work(pick, **_kw):
        return pack_loop.Outcome(pick=pick, started_at=NOW.isoformat(), cost_usd=1.0, status_after="resolved")

    return pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", limit=9, budget_usd=99, per_pack_usd=5,
                         worker=work, **kw)


def test_the_loop_skips_new_packs_below_high_says_so_and_still_runs_its_ci_pass(tmp_path, monkeypatch) -> None:
    asked, passes = [], []

    def cap(repo: str, **_kw) -> pr_cap.Gate:
        asked.append(repo)
        return pr_cap.Gate(repo, True, "over", 16, 15, why="16 open PRs agents can finish")

    def ci(*_a, **_k) -> list:
        passes.append(1)
        return []

    packs = {"h": "HIGH", "m": "MEDIUM", "n": "MEDIUM", "l": "LOW"}
    rep = _night(tmp_path, monkeypatch, packs, pr_cap=cap, ci=ci)
    assert [o.pick.id for o in rep.outcomes] == ["h"] and passes
    [(repo, held)] = rep.held_back.items()
    assert held == {"why": "16 open PRs agents can finish", "packs": 3} and asked == [repo], "asked once over, for the run"
    assert f"No new pack below HIGH in {repo}" in pack_loop.render(rep)
    last = pack_loop.status(tmp_path / "night")["last"]
    assert last["held_back"] == [{"repo": repo, "why": held["why"], "packs": 3}]


def test_packs_a_person_gave_the_loop_by_id_run_all_the_same(tmp_path, monkeypatch) -> None:
    def cap(repo: str, **_kw) -> pr_cap.Gate:
        raise AssertionError("not asked")

    rep = _night(tmp_path, monkeypatch, {"m": "MEDIUM"}, pr_cap=cap, ids=["m"])
    assert [o.pick.id for o in rep.outcomes] == ["m"] and not rep.held_back


def test_the_loop_waits_only_for_prs_it_can_work_itself(board: Board) -> None:
    for number in (1, 2, 3):
        board.red(number, author="antigravity:gemini-4-carbon")
    gate = pr_cap.for_loop(board.out, "demo", **MEANS)
    assert not gate.capped and gate.code == "none_workable" and "none the loop can run" in gate.why
    board.red(4)
    (board.out / "pr_sort" / "demo.json").unlink()
    assert pr_cap.for_loop(board.out, "demo", **MEANS).capped


def test_the_loop_waits_for_no_pr_its_ci_pass_doesnt_follow(board: Board) -> None:
    """A PR registered by hand is its author's session's: the loop's CI pass works only those in its own record."""
    for number in (1, 2, 3):
        board.red(number, tracked=False)
        opened_prs.register(board.out, agent=OPUS, repo="demo", pr=number, head=f"{number:040x}", pack_backed=False)
    gate = pr_cap.for_loop(board.out, "demo", **MEANS)
    assert gate.count == LIMIT and not gate.capped and gate.code == "none_workable"


@pytest.mark.parametrize("stop", ["suspended", "its class suspended", "out of credit", "month cap", "no key"])
def test_the_loop_waits_for_no_pr_it_cant_start_a_session_on(board: Board, stop: str, monkeypatch) -> None:
    """What stops the CI pass from working a PR, it asks here by the same function (``pack_loop.session_for``)."""
    grok = pack_loop.session_agent("xai/grok-4.7")
    monkeypatch.setitem(MODEL, grok, "xai/grok-4.7")
    monkeypatch.setenv("XAI_API_KEY", "k")
    month = {"left": 50.0}
    monkeypatch.setattr("auditor.spend_ledger.get_ledger", lambda: SimpleNamespace(remaining=lambda *_a: month["left"]))
    for number in (1, 2, 3):
        board.red(number, author=grok)
    assert pr_cap.for_loop(board.out, "demo", **MEANS).capped
    means = MEANS
    if stop == "suspended":
        suspension.suspend(reason="this agent's sessions need a look", agent=grok, output_dir=board.out)
    elif stop == "its class suspended":
        monkeypatch.setattr(pack_loop, "finding_classes", lambda out: {f"pack-{n}": "injection" for n in (1, 2, 3)})
        suspension.suspend(reason="this class's guard is under review", finding_class="injection", output_dir=board.out)
    elif stop == "out of credit":
        means = {**MEANS, "budget_left": lambda *provider: 0.0 if provider == ("xai",) else 50.0}
    elif stop == "month cap":
        month["left"] = 0.0
    else:
        monkeypatch.delenv("XAI_API_KEY")
    gate = pr_cap.for_loop(board.out, "demo", **means)
    assert gate.count == LIMIT and not gate.capped and gate.code == "none_workable"


@pytest.mark.parametrize("stop", ["interactive", "credits another", "suspended", "bot off"])
def test_the_loop_waits_for_no_merge_the_merge_bot_wont_ask_for(board: Board, stop: str, monkeypatch) -> None:
    author = GROK if stop == "interactive" else HAIKU
    for number in (1, 2, 3):
        board.add(number, author=author)
        board.routed[number] = {"would_merge": True, "agent": OPUS if stop == "credits another" else author, "codes": [],
                                "reasons": []}
    if stop == "suspended":
        suspension.suspend(reason="this agent's merges need a look", agent=HAIKU, output_dir=board.out)
    elif stop == "bot off":
        monkeypatch.setattr(pr_scanner, "bot", lambda name: pr_scanner.Bot(name, "green", enabled=False))
    gate = pr_cap.for_loop(board.out, "demo", **MEANS)
    assert gate.count == LIMIT and not gate.capped and gate.code == "none_workable"


def test_a_night_that_couldnt_count_says_so_in_its_report(tmp_path, monkeypatch) -> None:
    def cap(repo: str, **_kw) -> pr_cap.Gate:
        return pr_cap.Gate(repo, code="unknown", why="GitHub couldn't be read (OSError)")

    rep = _night(tmp_path, monkeypatch, {"m": "MEDIUM", "l": "LOW"}, pr_cap=cap)
    assert len(rep.outcomes) == 2 and not rep.held_back
    [repo] = rep.cap_unknown
    assert f"Open PRs not counted in {repo}: GitHub couldn't be read" in pack_loop.render(rep)
    assert pack_loop.status(tmp_path / "night")["last"]["cap_unknown"] == [{"repo": repo, "why": "GitHub couldn't be read (OSError)"}]


def test_the_bundle_command_holds_back_what_the_route_does(full: Board, api: Api, monkeypatch, capsys) -> None:
    import cli

    def bundle(*more: str) -> str:
        monkeypatch.setattr("sys.argv", ["ai-audit", "packs", "--bundle", "--repo", "demo", *more])
        cli.main()
        return capsys.readouterr().out

    for agent in ("", OPUS, SONNET):
        monkeypatch.setenv("AI_AUDIT_AGENT_TOKEN", api.headers(agent).get("X-API-Token", ""))
        got, want = json.loads(bundle("--json")), api.get("/audit/packs/bundle", agent, repo="demo")
        for key in ("held_back", "clear_first"):
            assert got[key] == want[key], (agent, key)
        assert [p["work_item_id"] for p in got["specialists"]] == [p["work_item_id"] for p in want["specialists"]]
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKEN", api.headers(OPUS)["X-API-Token"])
    assert bundle().startswith("Clear open PRs first")


def test_an_agent_named_in_the_cap_is_read_from_its_token_alone(full: Board, api: Api) -> None:
    got = json.dumps(api.get("/audit/work/clear-first", GROK, repo="demo"))
    assert '"capped": false' in got and GROK in got
