"""The trust page's state (#546 task 8): where each agent stands per tier, from the same functions the ranks and decide
use (``auditor/trust_status.py``, ``GET /audit/trust/ranks.json``, ``ai-audit trust status``, ``/ui/trust``).

Representative units: fresh, mid-run, broken (a revert; a harm label and who gave it), held back by effectiveness,
provisional, granted, suspended, pinned. The page's numbers are the ranks' own: every rank and reason is what decide
answers, every "needs" list is ``autonomy.promotion_needs``, the rule ``_place`` promotes on.
"""
from __future__ import annotations

import ast
import json
import random
import time
from datetime import timedelta
from pathlib import Path

import pytest

from auditor import autonomy as au
from auditor import cost_efficiency, harm_labels, merge_grants, risk, server_merge, suspension, trust_status
from tests.test_autonomy import CC, NEXT, NOW, _cand, _pr, _units, cfg
from tests.test_cost_efficiency import _imports

OTHER = "claude-code:claude-sonnet-5.5"


def _refresh(out: Path, by_unit: dict, c: au.Config, labels: dict | None = None) -> dict:
    return au.refresh(out, trust_report={"by_unit": by_unit}, cfg=c, now=NOW, labels=labels or {})


def _cell(doc: dict, agent: str, tier: str) -> dict:
    return next(c for c in doc["units"] if c["agent"] == agent and c["tier"] == tier)


def _codes(c: dict) -> list[str]:
    return [x["code"] for x in c["next"]["needs"]]


# ── representative units ─────────────────────────────────────────────────────

def test_a_fresh_unit_needs_the_whole_run_and_the_whole_sample(tmp_path: Path) -> None:
    c = cfg(ceiling="pr", effectiveness={"window": 300, "min_sample": 50, "tolerance": 0.06})
    _refresh(tmp_path, _units([]), c)
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    got = _cell(doc, CC, "LOW")
    assert (got["rank"], got["history"], got["run"]["run"], got["run"]["n"]) == ("pr", True, 0, 3)
    assert _codes(got) == ["harm_run", "effectiveness_short", "ceiling"]
    assert got["next"]["needs"][0]["text"] == "needs 3 more mature verified PR(s) with no harm (0 of 3)"
    assert got["next"]["needs"][1]["text"].startswith("needs 50 more verified pack(s) before effectiveness")
    assert got["last_harm"] is None and got["run"]["maturing"]["count"] == 0
    # a tier with nothing at all: a compact empty cell at the default rank, no details
    high = _cell(doc, CC, "HIGH")
    assert (high["history"], high["rank"], high["in_state"]) == (False, "pr", False)
    assert "default" in high["reason"]


def test_a_mid_run_unit_counts_its_run_and_when_the_oldest_pr_matures(tmp_path: Path) -> None:
    c = cfg()
    prs = [_pr(1, days_ago=30), _pr(2, days_ago=20), _pr(3, days_ago=5), _pr(4, days_ago=2)]
    _refresh(tmp_path, _units(prs), c)
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert (got["run"]["run"], got["run"]["n"], got["next"]["progress"]["fraction"]) == (2, 3, pytest.approx(2 / 3))
    assert got["next"]["needs"][0] == {"code": "harm_run", "more": 1, "have": 2, "need": 3,
                                       "text": "needs 1 more mature verified PR(s) with no harm (2 of 3)"}
    mat = got["run"]["maturing"]
    assert mat["count"] == 2 and [m["pr"] for m in mat["prs"]] == [prs[2]["url"], prs[3]["url"]]
    assert mat["oldest_matures_at"] == (NOW - timedelta(days=5) + timedelta(days=c.mature_days)).isoformat()


def test_a_broken_run_says_which_pr_broke_it_and_how(tmp_path: Path) -> None:
    c = cfg()
    prs = [_pr(1, days_ago=40), _pr(2, days_ago=35, reverts=("abc1234def",)), _pr(3, days_ago=30)]
    _refresh(tmp_path, _units(prs), c)
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    lh = got["last_harm"]
    assert (lh["pr"], lh["kind"], lh["reverts"], lh["at"]) == (prs[1]["url"], "revert", ["abc1234def"],
                                                               prs[1]["merged_at"])
    assert got["run"]["run"] == 1 and got["run"]["harms"] == 1 and "restarted after" in got["reason"]


def test_a_harm_label_names_who_labelled_it(tmp_path: Path) -> None:
    c = cfg()
    prs = [_pr(1, days_ago=40), _pr(2, days_ago=35, fixes=("f00d",))]
    report = {"by_unit": _units(prs)}
    harm_labels.add(_cand(2, "f00d"), "harmful", by="a person", note="broke the parser", output_dir=tmp_path,
                    report=report)
    _refresh(tmp_path, report["by_unit"], c, labels=harm_labels.harm_map(tmp_path))
    lh = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")["last_harm"]
    assert (lh["kind"], lh["candidate"], lh["labelled_by"], lh["note"]) == ("harm_label", _cand(2, "f00d"),
                                                                            "a person", "broke the parser")


def test_a_waiting_fix_forward_is_a_blocker_with_the_label_page(tmp_path: Path) -> None:
    c = cfg()
    prs = [_pr(i, days_ago=40 - i) for i in range(3)] + [_pr(3, days_ago=36, fixes=("f00d",))]
    _refresh(tmp_path, _units(prs), c)
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    got = _cell(doc, CC, "LOW")
    assert _codes(got) == ["harm_labels"] and got["run"]["candidates"]["ids"] == [_cand(3, "f00d")]
    assert got["run"]["candidates"]["page"] == doc["harm_label_page"] == "/ui/harm-labels"


def test_a_full_run_held_back_by_effectiveness_names_that_as_the_blocker(tmp_path: Path) -> None:
    c = cfg(effectiveness={"window": 300, "min_sample": 5, "tolerance": 0.06})
    _refresh(tmp_path, _units([_pr(i, days_ago=40 - i) for i in range(3)]), c)
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert got["rank"] == "pr" and got["run"]["run"] == 3
    assert got["next"]["needs"] == [{"code": "effectiveness_short", "more": 2, "have": 3, "need": 5,
                                     "text": "needs 2 more verified pack(s) before effectiveness can be judged "
                                             "(3 of 5)"}]
    e = got["effectiveness"]
    assert (e["verdict"], e["packs"], e["min_sample"], e["sample_fraction"]) == ("short", 3, 5, pytest.approx(0.6))


def test_an_earned_rank_above_the_ceiling_is_eligible_and_the_ceiling_is_the_blocker(tmp_path: Path) -> None:
    c = cfg(ceiling="pr")
    _refresh(tmp_path, _units([_pr(i, days_ago=40 - i) for i in range(3)]), c)
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert (got["rank"], got["badges"]["eligible_for"], _codes(got)) == ("pr", "merge", ["ceiling"])


def test_a_provisional_successor_is_marked_with_its_predecessor(tmp_path: Path) -> None:
    c = cfg(predecessors={NEXT: CC}, default="report", floor="report")
    _refresh(tmp_path, _units([_pr(i, days_ago=40 - i) for i in range(3)]), c)
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    got = _cell(doc, NEXT, "LOW")
    assert NEXT in doc["agents"] and got["history"]
    assert (got["rank"], got["badges"]["provisional"], got["badges"]["inherited_from"]) == ("pr", True, CC)
    assert got["reason"].startswith("provisional: one rank below")
    assert _cell(doc, CC, "LOW")["rank"] == "merge" and _cell(doc, CC, "LOW")["next"]["rank"] is None


def test_a_granted_unit_shows_the_grant_its_expiry_and_what_it_adds(tmp_path: Path) -> None:
    c = cfg(ceiling="pr")
    _refresh(tmp_path, _units([_pr(1)]), c)
    g = merge_grants.add(agent=CC, repos=["a", "b"], reason="trial of the merge route on two repos", by="a person",
                         expires=NOW + timedelta(days=3), tier_ceiling="MEDIUM", output_dir=tmp_path, now=NOW)
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    low = _cell(doc, CC, "LOW")
    (shown,) = low["badges"]["grants"]
    assert (shown["id"], shown["repos"], shown["expires"], shown["by"]) == (g["id"], ["a", "b"], g["expires"],
                                                                           "a person")
    assert low["unlocks"]["route_may_merge_by_grant"] and not low["unlocks"]["may_merge"]
    assert any(g["id"] in line and "applies now" in line for line in low["unlocks"]["lines"])
    # MEDIUM is under the grant's tier ceiling and has no PR yet: still a unit with history (the grant); HIGH isn't
    assert _cell(doc, CC, "MEDIUM")["badges"]["grants"] and _cell(doc, CC, "MEDIUM")["history"]
    assert not _cell(doc, CC, "HIGH")["badges"]["grants"]
    # a grant for an agent with no PR makes it a row of its own
    merge_grants.add(agent=OTHER, repos=["a"], reason="a person vouches for this agent's history", by="a person",
                     expires=NOW + timedelta(days=1), output_dir=tmp_path, now=NOW)
    assert _cell(trust_status.build(tmp_path, cfg=c, now=NOW), OTHER, "HIGH")["badges"]["grants"]


def test_a_grant_or_suspension_without_an_agent_is_not_listed_as_one(tmp_path: Path) -> None:
    """A grant or suspension row with no agent (missing key, or null) is not an agent named None.

    ``merge_grants.live`` keeps a row that has an id, dates and repos even when ``agent`` is absent.
    ``trust_status.build`` (``GET /audit/trust/ranks.json`` and ``ai-audit trust status``) passes those
    rows to ``_agents``, which used to stringify the missing value and keep it.
    """
    at = NOW.isoformat(timespec="seconds")
    exp = (NOW + timedelta(days=2)).isoformat(timespec="seconds")
    rows = [
        {"action": "grant", "id": "mg-real", "at": at, "expires": exp, "repos": ["demo"], "agent": CC,
         "reason": "a named grant", "by": "a person"},
        {"action": "grant", "id": "mg-missing", "at": at, "expires": exp, "repos": ["demo"],
         "reason": "written with no agent", "by": "a person"},
        {"action": "grant", "id": "mg-null", "at": at, "expires": exp, "repos": ["other"], "agent": None,
         "reason": "agent was null", "by": "a person"},
    ]
    (tmp_path / merge_grants.LOG_NAME).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (tmp_path / suspension.LOG_NAME).write_text("".join(json.dumps(r) + "\n" for r in (
        {"action": "suspend", "id": "sus-missing", "at": at, "reason": "no agent key", "by": "a person"},
        {"action": "suspend", "id": "sus-null", "at": at, "agent": None, "reason": "agent was null", "by": "a person"},
    )), encoding="utf-8")
    c = cfg()
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    assert CC in doc["agents"]
    assert "none" not in doc["agents"] and "None" not in doc["agents"]
    assert all(u["agent"] not in {"none", "None"} for u in doc["units"])


def test_cli_text_shows_a_granted_unit_that_has_no_history() -> None:
    # pack-ai-code-auditor-16a5b1a65a: only_history hid a grant, pin or suspension with an empty history
    doc = {
        "policy": {"ceiling": "pr", "earn": {"LOW": 3},
                   "effectiveness": {"tolerance": {"LOW": 0.1}, "min_sample": 1}},
        "units": [{
            "unit": "cursor:grok-4.7/LOW", "rank": "pr", "history": False, "reason": "granted",
            "badges": {"provisional": False, "pinned": False, "suspended": False,
                       "grants": [{"id": "g1", "by": "a person", "expires": "2026-12-31", "repos": ["a"]}]},
            "run": {"run": 0, "n": 3, "maturing": {"count": 0, "oldest_matures_at": None},
                    "candidates": {"count": 0}},
            "next": {"rank": None, "needs": []},
            "effectiveness": {"verdict": "short", "came_back": 0, "packs": 0},
            "last_harm": None, "prior": None, "cost": {"rows": []}, "recent": [],
        }],
        "state_has_ranks": True,
    }
    text = "\n".join(trust_status.text(doc))
    assert "cursor:grok-4.7/LOW" in text and "granted" in text
    assert "No unit has a history" not in text


@pytest.mark.parametrize("typed", [CC, CC.replace("5.5", "5-5")], ids=["canonical", "dashed_model_id"])
def test_a_suspended_unit_answers_report_and_says_a_person_lifts_it(tmp_path: Path, typed: str) -> None:
    # a suspension typed with the model id's dashed form holds the agent (suspension.covering), so the page must
    # name it too, not show a unit held at report with nothing holding it
    c = cfg()
    _refresh(tmp_path, _units([_pr(i, days_ago=40 - i) for i in range(3)]), c)
    sus = suspension.suspend(reason="a bad night: stop everything this agent does", agent=typed, output_dir=tmp_path)
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert got["rank"] == "report" and got["reason"].startswith(f"suspended ({sus['id']})")
    assert got["badges"]["suspended_everywhere"] and got["badges"]["suspended"][0]["id"] == sus["id"]
    assert got["next"]["rank"] == "pr" and _codes(got) == ["lifted"] and sus["id"] in got["next"]["needs"][0]["text"]
    assert not got["unlocks"]["may_open_pr"]


def test_a_null_agent_suspension_is_consistent_in_badge_and_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A null suspension agent is the global suspension default in both checks."""
    c = cfg()
    _refresh(tmp_path, _units([]), c)
    row = {"action": "suspend", "id": "sus-null", "at": NOW.isoformat(timespec="seconds"),
           "agent": None, "reason": "agent was null", "by": "a person"}
    monkeypatch.setattr(suspension, "active", lambda output_dir=None: [row])

    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")

    assert got["badges"]["suspended"][0]["id"] == "sus-null"
    assert got["history"]


def test_an_automatic_suspension_says_it_lifts_itself_when_its_gate_passes(tmp_path: Path) -> None:
    c = cfg()
    _refresh(tmp_path, _units([_pr(1)]), c)
    sus = suspension.suspend(reason="zero-tolerance gate(s) failed: evidence.seeded_recall", by="auto:evidence.seeded_recall",
                             gates=["evidence.seeded_recall"], output_dir=tmp_path)
    [need] = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")["next"]["needs"]
    assert sus["id"] in need["text"] and "lifts by itself the night evidence.seeded_recall passes" in need["text"]


def test_an_automatic_suspension_with_no_gate_names_no_night_and_no_plural(tmp_path: Path) -> None:
    """A hand-completed automatic row can name no gates: 'the night  pass' with no gate, and a plural for none,
    is wrong in the report-to-pr step's own text."""
    c = cfg()
    _refresh(tmp_path, _units([_pr(1)]), c)
    row = {"action": "suspend", "id": "sus-nogates", "at": NOW.isoformat(timespec="seconds"),
           "repo": "*", "finding_class": "*", "agent": "*", "reason": "automatic hold that names no gate",
           "by": "auto:rules", "gates": []}
    (tmp_path / suspension.LOG_NAME).write_text(json.dumps(row) + "\n", encoding="utf-8")

    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")

    assert got["rank"] == "report" and _codes(got) == ["lifted"]
    text = got["next"]["needs"][0]["text"]
    assert "the night" not in text
    assert text == (
        "suspension sus-nogates: automatic hold that names no gate. "
        "It lifts by itself once the gates pass on a fresh run, or a person lifts it")


def test_a_pinned_unit_shows_the_pin(tmp_path: Path) -> None:
    c = cfg(overrides=[{"agent": CC, "tier": "LOW", "rank": "report", "reason": "findings only while we look"},
                       {"agent": CC, "repo": "a", "rank": "report", "reason": "release freeze on a"}])
    _refresh(tmp_path, _units([_pr(1)]), c)
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert got["rank"] == "report" and got["reason"] == "pinned: findings only while we look"
    assert got["badges"]["pinned"]["reason"] == "findings only while we look"
    assert [p["repo"] for p in got["badges"]["repo_pins"]] == ["a"]


# ── the page's numbers are the ranks' own ────────────────────────────────────

def test_every_rank_and_reason_is_what_decide_answers(tmp_path: Path) -> None:
    c = cfg(predecessors={NEXT: CC})
    prs = [_pr(i, days_ago=40 - i) for i in range(3)]
    by_unit = {**_units(prs), **_units([_pr(9, days_ago=20, tiers=("MEDIUM",))], tier="MEDIUM"),
               **_units([_pr(8, days_ago=50, reverts=("x",))], agent=OTHER)}
    _refresh(tmp_path, by_unit, c)
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    assert len(doc["units"]) == len(doc["agents"]) * len(risk.TIERS)
    for cell in doc["units"]:
        d = au.decide("", agent=cell["agent"], tier=cell["tier"], output_dir=tmp_path, cfg=c)
        assert (cell["rank"], cell["reason"], cell["decide"]) == (d.rank, d.reason, d.as_dict())


def test_the_needs_are_promotion_needs_and_place_promotes_exactly_when_there_are_none(tmp_path: Path) -> None:
    """``_place`` and the page read one rule: over random records, a unit's earned rank is merge (from pr) exactly
    when ``promotion_needs`` is empty, and the page shows merge exactly then too. Otherwise its needs, aside from a
    ceiling or a pin, are that list."""
    rnd = random.Random(546)
    for trial in range(40):
        c = cfg(earn={"LOW": rnd.randint(1, 5), "MEDIUM": 5, "HIGH": 8},
                effectiveness={"window": 300, "min_sample": rnd.randint(1, 6), "tolerance": rnd.choice([0.06, 0.99])})
        back = {"source": "link", "kind": "regressed", "at": "2026-12-01T00:00:00+00:00"}
        prs = [_pr(i, days_ago=rnd.choice([2, 20, 40]) + i / 10, fixes=("f00d",) if rnd.random() < 0.1 else (),
                   reverts=("bad",) if rnd.random() < 0.05 else (),
                   came_back=({"pack": f"p{i}", **back},) if rnd.random() < 0.2 else ()) for i in range(rnd.randint(0, 8))]
        out = tmp_path / str(trial)
        out.mkdir()
        unit = _refresh(out, _units(prs), c)["units"][f"{CC}/LOW"]
        needs = au.promotion_needs(unit["n"], unit["run"], len(unit["candidates"]), unit["effectiveness"])
        assert (unit["earned"] == "merge") == (not needs), (trial, unit["reason"], needs)
        cell = _cell(trust_status.build(out, cfg=c, now=NOW), CC, "LOW")
        # A ceiling or a pin is not a promotion need. Empty needs must be merge on the page; a non-empty list
        # must not be, and must be exactly what the page shows once those holds are set aside.
        shown = [x for x in cell["next"]["needs"] if x["code"] not in ("ceiling", "pinned")]
        if not needs:
            assert cell["rank"] == "merge", (trial, cell["rank"], cell["reason"], needs)
        else:
            assert cell["rank"] != "merge", (trial, cell["rank"], cell["reason"], needs)
            assert shown == needs, (trial, cell["rank"], shown, needs)


def test_the_state_keeps_the_maturing_prs_and_how_the_last_harm_happened() -> None:
    c = cfg()
    prs = [_pr(1, days_ago=40, reverts=("abc",)), _pr(2, days_ago=3)]
    got = au.compute(_units(prs), c, NOW)[f"{CC}/LOW"]
    assert got["last_harm"] == {"pr": prs[0]["url"], "at": prs[0]["merged_at"], "why": "reverted (abc)",
                                "kind": "revert", "reverts": ["abc"]}
    assert got["maturing"] == [{"pr": prs[1]["url"], "merged_at": prs[1]["merged_at"],
                                "matures_at": (NOW - timedelta(days=3) + timedelta(days=7)).isoformat()}]
    # a harm after a maturing PR clears the list with the run
    got = au.compute(_units([_pr(1, days_ago=3), _pr(2, days_ago=2, reverts=("x",))]), c, NOW)[f"{CC}/LOW"]
    assert got["maturing"] == [] and got["pending"] == 0


def test_an_old_state_without_the_new_fields_still_renders(tmp_path: Path) -> None:
    """A state written before this change (no ``maturing``, no harm ``kind``) shows what it has."""
    c = cfg()
    unit = au.compute(_units([_pr(1, days_ago=40, reverts=("abc",)), _pr(2, days_ago=3)]), c, NOW)[f"{CC}/LOW"]
    unit.pop("maturing")
    unit["last_harm"].pop("kind")
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": {f"{CC}/LOW": unit}}))
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert got["run"]["maturing"]["count"] == 1 and got["run"]["maturing"]["listed"] is False
    assert got["last_harm"]["kind"] == "revert"


def test_a_stored_zero_threshold_is_the_threshold_and_to_go_counts_from_it(tmp_path: Path) -> None:
    """``n`` and ``to_go`` are the same numbers: a stored ``n`` of 0 is a value, not a missing key."""
    c = cfg()
    unit = au.compute(_units([]), c, NOW)[f"{CC}/LOW"]
    unit["run"], unit["n"] = 0, 0
    unit.pop("to_go")
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": {f"{CC}/LOW": unit}}))
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert got["run"]["n"] == 0 and got["run"]["to_go"] == 0, "to_go comes from the stored n and run"
    assert got["next"]["progress"]["n"] == 0
    # a unit from before n was stored at all still takes the tier's earn, and its to_go that same earn
    for key in ("n", "to_go"):
        unit.pop(key, None)
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": {f"{CC}/LOW": unit}}))
    old = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert (old["run"]["n"], old["run"]["to_go"]) == (c.earn["LOW"], c.earn["LOW"])


def test_a_state_from_before_ranks_is_said_so(tmp_path: Path) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"generated_at": "2026-12-08T00:00:00+00:00", "scopes": {}}))
    doc = trust_status.build(tmp_path, cfg=cfg(), now=NOW)
    assert doc["state_has_ranks"] is False and doc["units"] == []
    assert "No unit" in "\n".join(trust_status.text(doc)) and "before ranks" in "\n".join(trust_status.text(doc))


# ── the merge route's answers, cost, comparisons ─────────────────────────────

def _log(out: Path, rows: list[dict]) -> None:
    server_merge.log_path(out).write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_recent_merges_and_refusals_say_who_and_each_code_in_words(tmp_path: Path) -> None:
    c = cfg(ceiling="pr")
    _refresh(tmp_path, _units([_pr(1)]), c)
    g = merge_grants.add(agent=CC, repos=["a"], reason="trial of the merge route on one repo", by="a person",
                         expires=NOW + timedelta(days=3), output_dir=tmp_path, now=NOW)
    _log(tmp_path, [
        {"at": "2026-12-19T01:00:00+00:00", "repo": "a", "pr": 5, "outcome": "refused", "agent": CC,
         "codes": ["ci_not_green", "decide"], "reasons": ["CI on the head is not green"], "unit": f"{CC}/LOW"},
        {"at": "2026-12-19T02:00:00+00:00", "repo": "a", "pr": 6, "outcome": "merged", "agent": CC, "grant": g["id"],
         "rank": "merge", "codes": [], "unit": f"{CC}/LOW", "merge_sha": "abc"},
        {"at": "2026-12-19T03:00:00+00:00", "repo": "a", "pr": 7, "outcome": "refused", "codes": ["decide"],
         "unit": f"{OTHER}/HIGH"}])
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    merged, refused = _cell(doc, CC, "LOW")["recent"]
    assert merged["pr"] == 6 and g["id"] in merged["who"] and "a person" in merged["who"]
    assert [x["code"] for x in refused["codes"]] == ["ci_not_green", "decide"]
    assert refused["codes"][0]["text"] == server_merge.CONDITIONS["ci_not_green"]
    assert OTHER in doc["agents"] and _cell(doc, OTHER, "HIGH")["recent"][0]["pr"] == 7


def test_a_merge_outside_the_route_is_shown_on_the_unit_of_its_pr(tmp_path: Path) -> None:
    from auditor import merge_enforcement

    c = cfg()
    prs = [_pr(1)]
    _refresh(tmp_path, _units(prs), c)
    (tmp_path / au.TRUST_REPORT_NAME).write_text(json.dumps({"by_unit": _units(prs)}))
    (tmp_path / merge_enforcement.REPORT_NAME).write_text(json.dumps({"repos": {"a": {"outside_route": [
        {"pr": 1, "url": prs[0]["url"], "merged_at": prs[0]["merged_at"], "merged_by": "someone",
         "category": "owner"}]}}}))
    (row,) = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")["recent"]
    assert row["who"].startswith("someone on GitHub, outside the route") and row["source"] == merge_enforcement.REPORT_NAME


def test_a_merge_whose_route_call_errored_says_so_on_its_unit(tmp_path: Path) -> None:
    from auditor import merge_enforcement

    c = cfg()
    prs = [_pr(1)]
    _refresh(tmp_path, _units(prs), c)
    (tmp_path / au.TRUST_REPORT_NAME).write_text(json.dumps({"by_unit": _units(prs)}))
    merge = {"pr": 1, "url": prs[0]["url"], "merged_at": prs[0]["merged_at"], "merged_by": "someone",
             "category": "person_or_unattributed"}
    said = []
    for row in (merge, {**merge, "route_call_errored": True}):
        (tmp_path / merge_enforcement.REPORT_NAME).write_text(json.dumps({"repos": {"a": {"outside_route": [row]}}}))
        (shown,) = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")["recent"]
        said.append(merge_enforcement.UNPROVEN_WHY in shown["who"])
    assert said == [False, True]


def test_cost_sits_beside_the_unit_never_in_its_rank(tmp_path: Path) -> None:
    c = cfg()
    _refresh(tmp_path, _units([_pr(1)]), c)
    without = trust_status.build(tmp_path, cfg=c, now=NOW)
    assert without["cost"]["by_agent"] is False and "nightly refresh" in without["cost"]["missing"]
    rows = [{"action_type": "session", "agent": CC, "model": "claude-opus-5-5", "tier": "LOW", "n": 4, "resolved": 3,
             "usd_per_success": 0.5, "tokens_per_success": 1000},
            {"action_type": "interactive", "agent": CC, "model": "claude-opus-5-5", "tier": "LOW", "n": 9,
             "resolved": 7, "usd_per_success": None, "estimate_per_success": 0.7},
            {"action_type": "session", "agent": CC, "model": "claude-opus-5-5", "tier": "HIGH", "n": 1, "resolved": 1}]
    (tmp_path / cost_efficiency.REPORT_NAME).write_text(json.dumps({"generated_at": "x", "efficiency_by_agent": rows}))
    got = _cell(trust_status.build(tmp_path, cfg=c, now=NOW), CC, "LOW")
    assert [(r["action_type"], r["is_estimate"]) for r in got["cost"]["rows"]] == [("session", False),
                                                                                  ("interactive", True)]
    assert got["cost"]["note"] == "efficiency, never moves a rank"
    without_cell = _cell(without, CC, "LOW")
    assert (got["rank"], got["reason"], got["next"]) == (without_cell["rank"], without_cell["reason"],
                                                         without_cell["next"])


def test_the_cost_report_keeps_rows_per_agent() -> None:
    from datetime import UTC, datetime

    def w(agent: str, bucket: str, usd: float) -> cost_efficiency.Work:
        return cost_efficiency.Work(kind="session", id=f"{agent}{bucket}{usd}", at=datetime(2026, 12, 1, tzinfo=UTC),
                                    agent=agent, model="claude-opus-5-5", tier="LOW", repo="a", pack_id="p",
                                    bucket=bucket, cause=None, billing="api", usd=usd)

    work = [w(CC, "resolved", 1.0), w(CC, "nothing", 1.0), w(NEXT, "resolved", 3.0)]
    by = {r["agent"]: r for r in cost_efficiency.efficiency_rows(work, by_agent=True)}
    assert (by[CC]["n"], by[CC]["usd_per_success"], by[NEXT]["usd_per_success"]) == (2, 2.0, 3.0)
    assert "agent" not in cost_efficiency.efficiency_rows(work)[0]


def test_the_build_reads_nothing_on_github_and_stays_fast(tmp_path: Path, monkeypatch) -> None:
    import urllib.request

    def no_network(*a, **kw):
        raise AssertionError("trust_status must not call GitHub")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    monkeypatch.setattr("auditor.merge_trust.fetch_pr", no_network)
    c = cfg()
    agents = [f"claude-code:claude-opus-{i}.0" for i in range(10)]
    by_unit = {}
    for a in agents:
        for t in risk.TIERS:
            by_unit |= _units([_pr(i, days_ago=40 - i / 10, tiers=(t,)) for i in range(40)], agent=a, tier=t)
    _refresh(tmp_path, by_unit, c)
    start = time.perf_counter()
    doc = trust_status.build(tmp_path, cfg=c, now=NOW)
    assert len(doc["units"]) == 30 and time.perf_counter() - start < 5


# ── the route, the CLI, the page ─────────────────────────────────────────────

def test_the_route_serves_build_and_filters(client, tmp_path: Path, monkeypatch) -> None:
    from auditor import trust_status as ts

    _refresh(tmp_path, _units([_pr(1)]), au.load_config())
    r = client.get("/audit/trust/ranks.json")
    assert r.status_code == 200 and {c["unit"] for c in r.json()["units"]} >= {f"{CC}/LOW"}
    one = client.get("/audit/trust/ranks.json", params={"agent": CC, "tier": "LOW"}).json()
    assert [c["unit"] for c in one["units"]] == [f"{CC}/LOW"]
    assert client.get("/audit/trust/ranks.json", params={"tier": "HUGE"}).status_code == 422
    assert client.post("/audit/trust/ranks.json").status_code == 405
    seen = {}
    doc = ts.build(tmp_path)
    monkeypatch.setattr(ts, "build", lambda out, **kw: seen.setdefault("args", (out, kw)) and doc)
    assert client.get("/audit/trust/ranks.json?agent=x").json() == doc
    assert seen["args"] == (str(tmp_path), {"agent": "x", "tier": ""})


def test_the_cli_gives_the_same_answer(tmp_path: Path, monkeypatch, capsys) -> None:
    import cli

    c = au.load_config()
    _refresh(tmp_path, _units([_pr(1, days_ago=3)]), c)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["ai-audit", "trust", "status", "--agent", CC, "--tier", "LOW", "--json"])
    cli.main()
    got = json.loads(capsys.readouterr().out)
    want = trust_status.build(tmp_path, agent=CC, tier="LOW")
    got.pop("generated_at"), want.pop("generated_at")
    assert got == want
    monkeypatch.setattr("sys.argv", ["ai-audit", "trust", "status"])
    cli.main()
    text = capsys.readouterr().out
    assert f"{CC}/LOW: pr" in text and "maturing 1" in text and "toward merge: needs" in text


def test_the_api_docstring_lists_the_route() -> None:
    from auditor import audit_api

    assert "GET  /audit/trust/ranks.json " in (audit_api.__doc__ or "")


_RANK_NAMES = frozenset({"run", "n", "tol", "upper", "lower", "tolerance", "earn"})
_ORDERING = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _rank_comparisons(src: str) -> list[str]:
    """Every ordering comparison in ``src`` that touches a run, N, the tolerance or a bound.

    Read the AST, not the text: an ``ast.Compare`` is one node whatever the spacing or line breaks, so ``run>=n``,
    ``run >=n``, ``cfg.earn[tier]<= x`` and a bound on the left (``tol>=x``) are all the same node."""
    found = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Compare) and any(isinstance(op, _ORDERING) for op in node.ops):
            names = {
                x.id if isinstance(x, ast.Name) else x.attr
                for side in (node.left, *node.comparators)
                for x in ast.walk(side)
                if isinstance(x, (ast.Name, ast.Attribute))
            }
            if names & _RANK_NAMES:
                found.append(ast.unparse(node))
    return found


def test_the_trust_status_module_reads_no_rank_rule_of_its_own() -> None:
    """The rank, its reason and the next rank's needs come from autonomy: the module never compares a run with N or
    a bound with the tolerance itself."""
    src = Path(trust_status.__file__).read_text(encoding="utf-8")
    assert "autonomy.decide(" in src and "autonomy.promotion_needs(" in src
    assert _rank_comparisons(src) == []
    # and nothing that ranks reads this module (cost is beside a rank, never in it)
    for mod in ("autonomy", "merge_trust", "trust_metrics", "server_merge", "merge_grants"):
        assert "trust_status" not in _imports(Path(trust_status.__file__).with_name(f"{mod}.py")), mod


@pytest.mark.parametrize("body", ["return run >= n", "return run>=n", "return run >=n", "return (run\n            >= n)",
                                  "return cfg.earn[tier] <= run", "return cfg.earn[tier] <= x",
                                  "return self.n <= x", "return cfg.tolerance < x",
                                  "if upper<tol:\n        return 1",
                                  "if lower>tol:\n        return 1", "if tol>=0.05:\n        return 1",
                                  "return [x for x in (1, 2) if run>x][0]"])
def test_the_rank_guard_reads_the_ast_and_sees_a_comparison_however_it_is_written(body: str) -> None:
    """pack-ai-code-auditor-40c2be273e: the guard was a plain substring list, so ``run>=n`` or a bound on the left
    walked through it. A comparison is an ``ast.Compare`` whatever the spacing, so the guard reads the AST."""
    assert _rank_comparisons(f"def f(self, cfg, tier, x, run, n, tol, upper, lower):\n    {body}\n") != []


@pytest.mark.parametrize("body", ["return run / n if n else 1.0", "n = int(u.get('n') or cfg.earn[tier])",
                                  "return 'an upper bound below the tolerance'", "tol = 0.05", "return cost > 0"])
def test_the_rank_guard_does_not_flag_arithmetic_or_words(body: str) -> None:
    assert _rank_comparisons(f"def f(cfg, tier, run, n, tol, upper, lower, cost):\n    {body}\n") == []


@pytest.mark.parametrize("line", ["from auditor import trust_status", "from auditor.trust_status import status",
                                  "import auditor.trust_status as ts", "from auditor import (\n    risk,\n    trust_status,\n)",
                                  "from . import trust_status", "from .trust_status import status",
                                  "def f():\n    from auditor.trust_status import status"])
def test_the_rank_guard_sees_every_way_of_importing_trust_status(tmp_path: Path, line: str) -> None:
    """pack-ai-code-auditor-0709bb3462: a symbol import, a parenthesised list, an alias, a relative or a deferred
    import of the module is still an import of it."""
    (tmp_path / "ranker.py").write_text(line + "\n", encoding="utf-8")
    assert "trust_status" in _imports(tmp_path / "ranker.py")


# ── tagging (#608) ───────────────────────────────────────────────────────────

def test_the_tagging_block_is_the_codes_own_words_and_reads_nothing_on_github(tmp_path: Path, monkeypatch) -> None:
    import urllib.request
    from datetime import UTC, datetime

    from auditor import server_tag, tag_grants

    def no_network(*a, **kw):
        raise AssertionError("the tagging block must not call GitHub")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    monkeypatch.setattr(server_tag, "decide", no_network)
    now = datetime.now(UTC)
    g = tag_grants.add(repo="demo", level="rc", reason="tagging levels for demo, said the owner", by="owner",
                       expires=now + timedelta(days=3), output_dir=tmp_path, now=now)
    log = server_tag.log_path(tmp_path)
    log.write_text("\n".join(json.dumps(r) for r in [
        {"at": "2026-12-08T01:30:00+00:00", "repo": "demo", "level": "nightly", "outcome": "tagged",
         "tag": "nightly-2026-12-08", "sha": "a" * 40, "caller": "nightly", "grant": g["id"]},
        {"at": "2026-12-09T01:30:00+00:00", "repo": "demo", "level": "nightly", "outcome": "refused",
         "tag": "nightly-2026-12-09", "codes": ["ci_not_green"]}, "not json"]) + "\n")
    (tmp_path / server_tag.NIGHTLY_REPORT).write_text(json.dumps({"at": "2026-12-09T01:30:00+00:00", "calls": []}))
    t = trust_status.build(tmp_path, cfg=au.load_config())["tagging"]
    assert [lv["level"] for lv in t["levels"]] == list(tag_grants.LEVELS)
    for lv in t["levels"]:
        assert lv["tags"] == server_tag.LEVEL_TAGS[lv["level"]]
        assert lv["requires"] == [{"code": c, "text": server_tag.CONDITIONS[c]}
                                  for c in server_tag.LEVEL_CODES[lv["level"]]]
    assert {c["code"] for c in t["every_level"]} >= {"no_grant", "no_credential"}
    assert [(x["repo"], x["level"], x["by"], x["expires"]) for x in t["grants"]] == [
        ("demo", "rc", "owner", g["expires"])]
    assert [r["tag"] for r in t["recent"]] == ["nightly-2026-12-08"], "only tags made, newest first"
    assert t["nightly"]["at"] == "2026-12-09T01:30:00+00:00" and t["forecast"] == "/audit/trust/tagging.json"
    text = "\n".join(trust_status.tagging_text(t))
    assert "up to rc, by owner" in text and "tagged demo nightly-2026-12-08" in text


def test_the_forecast_is_decide_per_granted_repo_and_level_and_the_route_caches_it(client, tmp_path: Path,
                                                                                   monkeypatch) -> None:
    from datetime import UTC, datetime

    from auditor import server_tag, tag_grants

    asked = []

    def decide(repo, level, **kw):
        asked.append((repo, level))
        ok = level == "nightly"
        return {"would_tag": ok, "tag": "nightly-x" if ok else "", "sha": "d" * 40, "codes": [] if ok else ["no_grant"],
                "reasons": [] if ok else ["no grant"], "text": "Would tag" if ok else "Would not tag",
                "facts": {"harm": {"blocking_kinds": ["revert"], "window": "in the last 2 nights", "came_back": 2,
                                   "unlabelled": 0, "where": {}, "note": "Not blocking: 2 pack(s) that came back"}}}

    monkeypatch.setattr(server_tag, "decide", decide)
    assert client.get("/audit/trust/tagging.json").json()["repos"] == [] and asked == []
    now = datetime.now(UTC)
    tag_grants.add(repo="demo", level="nightly", reason="tagging levels for demo, said the owner", by="owner",
                   expires=now + timedelta(days=3), output_dir=tmp_path, now=now)
    doc = client.get("/audit/trust/tagging.json").json()
    assert sorted(asked) == [("demo", lv) for lv in sorted(tag_grants.LEVELS)] and doc["cached"] is False
    [repo] = doc["repos"]
    assert [x["level"] for x in repo["levels"]] == list(tag_grants.LEVELS)
    assert repo["granted"] == ["nightly"] and [x["would_tag"] for x in repo["levels"]] == [True, False, False]
    assert repo["levels"][1]["codes"] == [{"code": "no_grant", "text": server_tag.CONDITIONS["no_grant"]}]
    assert repo["levels"][0]["harm"]["came_back"] == 2, "the harm that doesn't block is shown beside the answer"
    assert client.get("/audit/trust/tagging.json").json()["cached"] is True and len(asked) == 3, "GitHub read once"
    tag_grants.add(repo="other", level="nightly", reason="tagging levels for other, said the owner", by="owner",
                   expires=now + timedelta(days=3), output_dir=tmp_path, now=now)
    assert client.get("/audit/trust/tagging.json").json()["cached"] is False, "a new grant is read at once"


def test_the_forecast_asks_every_level_at_once_and_keeps_their_order(tmp_path: Path, monkeypatch) -> None:
    """Each answer is seconds of GitHub reads: asked one after another, three levels took over ten seconds."""
    import threading
    from datetime import UTC, datetime

    from auditor import server_tag, tag_grants

    now = datetime.now(UTC)
    for repo in ("forge", "harbour"):
        tag_grants.add(repo=repo, level="rc", reason="tagging levels here, said the owner", by="owner",
                       expires=now + timedelta(days=3), output_dir=tmp_path, now=now)
    together = threading.Barrier(len(tag_grants.LEVELS), timeout=10)

    def decide(repo, level, **kw):
        together.wait()  # never passes unless the levels are asked at the same time
        return {"would_tag": False, "codes": [], "reasons": [f"{repo} {level}"], "text": ""}

    monkeypatch.setattr(server_tag, "decide", decide)
    doc = trust_status.tag_forecast(tmp_path, now=now)
    assert [(r["repo"], x["level"], x["reasons"]) for r in doc["repos"] for x in r["levels"]] == [
        (repo, lv, [f"{repo} {lv}"]) for repo in ("forge", "harbour") for lv in tag_grants.LEVELS]


def test_a_grant_changed_in_place_is_read_again_not_served_from_the_forecast_cache(client, monkeypatch) -> None:
    from auditor import tag_grants, trust_status

    grants = [{"id": "g1", "repo": "demo", "level": "nightly", "expires": "2099-01-01T00:00:00+00:00"}]
    asked = []
    monkeypatch.setattr(tag_grants, "live", lambda out: [dict(g) for g in grants])
    doc = {"generated_at": "2026-12-30T00:00:00+00:00", "not_checked": {}, "source": "test", "repos": []}
    monkeypatch.setattr(trust_status, "tag_forecast", lambda out: asked.append(1) or dict(doc))
    assert client.get("/audit/trust/tagging.json").json()["cached"] is False
    assert client.get("/audit/trust/tagging.json").json()["cached"] is True
    grants[0]["level"] = "medium"
    assert client.get("/audit/trust/tagging.json").json()["cached"] is False, "a grant changed in place is read at once"
    assert len(asked) == 2
