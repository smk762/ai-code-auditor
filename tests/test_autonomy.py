"""Trust ranks (#546 task 4): the unit (agent × risk tier), the harm run on verified PRs (a revert at any date, a
fix-forward a person labelled harmful), the effectiveness rate with its hysteresis, the ceiling, predecessors,
overrides, every tier present, the prior, the sensitive list and the compat level."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, cast

import pytest
import yaml

from auditor import autonomy as au
from auditor import risk
from auditor import trust_metrics as tm

NOW = datetime(2026, 12, 20, tzinfo=UTC)
CC = "claude-code:claude-opus-5.5"
NEXT = "claude-code:claude-opus-6"
CUR = "cursor"


def cfg(**kw) -> au.Config:
    """Harm N of 3/5/8; effectiveness out of the way (one pack is a sample, any rate is under 99%) unless a test
    sets its own."""
    base = {"ceiling": "merge", "earn": {"LOW": 3, "MEDIUM": 5, "HIGH": 8},
            "effectiveness": {"window": 300, "min_sample": 1, "tolerance": 0.99},
            "sensitive": {"classes": ["secret_exposure", "fail_open"],
                          "paths": ["*migrations/*", "*auth*", "*.sql", "*payment*", "*billing*"],
                          "title_patterns": [r"\b(delete|drop|truncate)\b"]}}
    return _load(base | kw)


def _load(raw: dict) -> au.Config:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "autonomy.yaml"
        path.write_text(yaml.safe_dump(raw))
        return au.load_config(path)


def _pr(i: int, *, days_ago: float = 30, verified: bool = True, reverts: tuple[str, ...] = (),
        came_back: tuple[dict, ...] = (), unproven: tuple[str, ...] = (), observed: bool = True,
        fixes: tuple[str, ...] = (), tiers: tuple[str, ...] = ("LOW",)) -> dict:
    packs = [f"p{i}" if j == 0 else f"p{i}.{j}" for j in range(len(tiers))]
    return {"url": f"https://github.com/o/a/pull/{i}", "repo": "a", "number": i,
            "merged_at": (NOW - timedelta(days=days_ago)).isoformat(),
            "attribution": "verified" if verified else "unverified", "observed": observed, "packs": packs,
            "classes": ["ssrf"], "reverts": list(reverts), "fixes": list(fixes), "came_back": list(came_back),
            "unproven": list(unproven), "pack_tiers": dict(zip(packs, tiers, strict=True)),
            "fix_commits": [{"sha": f, "at": NOW.isoformat(), "subject": "fix: follow-up"} for f in fixes]}


def _cand(i: int, sha: str) -> str:
    return f"https://github.com/o/a/pull/{i}@{sha}"


def _units(prs: list[dict], agent: str = CC, tier: str = "LOW") -> dict:
    return {f"{agent}/{tier}": {"agent": agent, "tier": tier, "prs": prs, "by_repo": {"a": len(prs)},
                                "by_class": {"ssrf": len(prs)}}}


def _state(tmp_path: Path, units: dict) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": units}))


# ── the run ──────────────────────────────────────────────────────────────────

def test_a_run_of_n_clean_mature_verified_prs_earns_merge() -> None:
    c = cfg()
    got = au.compute(_units([_pr(i, days_ago=40 - i) for i in range(3)]), c, NOW)[f"{CC}/LOW"]
    assert (got["rank"], got["run"], got["n"], got["eligible_for"]) == ("merge", 3, 3, None)
    got = au.compute(_units([_pr(i, days_ago=40 - i) for i in range(2)]), c, NOW)[f"{CC}/LOW"]
    assert (got["rank"], got["run"], got["to_go"]) == ("pr", 2, 1)


def test_only_verified_prs_earn() -> None:
    prs = [_pr(i, days_ago=40 - i, verified=i % 2 == 0) for i in range(6)]  # 3 verified, 3 not
    got = au.compute(_units(prs), cfg(), NOW)[f"{CC}/LOW"]
    assert (got["run"], got["prs"], got["not_counted"]) == (3, 3, 3)
    got = au.compute(_units([_pr(i, verified=False) for i in range(9)]), cfg(), NOW)[f"{CC}/LOW"]
    assert (got["rank"], got["run"]) == ("pr", 0)


def test_a_forged_trailer_earns_nothing() -> None:
    """A PR whose Agent: trailer names an agent but whose diff no run of that agent's token validated is credited to
    unknown, which never earns, however long its clean run."""
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    packs = [tm.PackView(id=f"p{i}", kind="finding", repo="a", path="x.py", line=1, title="t", status="resolved",
                         detected_at=None, run_id="r", severity="LOW",
                         history=[{"status": "resolved", "note": ok, "at": "2026-11-01T00:00:00+00:00"}])
             for i in range(5)]
    rows = [{"url": f"u{i}", "repo": "a", "merged_at": f"2026-11-0{i + 1}T00:00:00+00:00", "observed": True,
             "pack_ids": [f"p{i}"], "claimed_agents": [CC], "agent": CC, "attribution": "unverified"}
            for i in range(5)]
    by_unit = tm.unit_metric(packs, tm.resolution_events(packs), {}, rows)
    assert len(by_unit["unknown/LOW"]["prs"]) == 5 and not by_unit[f"{CC}/LOW"]["prs"]  # the claim: only a prior
    units = au.compute(by_unit, cfg(), NOW)
    assert units["unknown/LOW"]["rank"] == "pr" and "no agent" in units["unknown/LOW"]["reason"]
    assert (units[f"{CC}/LOW"]["rank"], units[f"{CC}/LOW"]["run"]) == ("pr", 0)
    # even a row that says verified counts only under the agent the server credited
    rows[0].update(attribution="verified", pack_ids=["p0", "p1"], verified_packs=["p0"])
    by_unit = tm.unit_metric(packs, tm.resolution_events(packs), {}, rows)
    assert [(p["url"], p["packs"]) for p in by_unit[f"{CC}/LOW"]["prs"]] == [("u0", ["p0"])]
    assert [p["url"] for p in by_unit["unknown/LOW"]["prs"]] == ["u1", "u2", "u3", "u4"]


def test_an_immature_pr_is_pending_and_unproven_prs_never_earn() -> None:
    prs = [_pr(1, days_ago=30), _pr(2, days_ago=20, unproven=("p2",)), _pr(3, days_ago=2)]
    got = au.compute(_units(prs), cfg(), NOW)[f"{CC}/LOW"]
    assert (got["run"], got["unproven"], got["pending"], got["harms"]) == (1, 1, 1, 0)
    # the unproven pack is out of the effectiveness denominator too
    assert got["effectiveness"]["packs"] == 1


def test_a_late_revert_breaks_the_run_and_demotes() -> None:
    """A revert landing long after the PR matured still fails it: the run restarts after it and merge drops to pr."""
    c = cfg()
    clean = [_pr(i, days_ago=60 - i) for i in range(5)]
    assert au.compute(_units(clean), c, NOW)[f"{CC}/LOW"]["rank"] == "merge"
    late = [*clean[:4], _pr(4, days_ago=56, reverts=("abc1234def",)), _pr(5, days_ago=40), _pr(6, days_ago=39)]
    got = au.compute(_units(late), c, NOW, prev={f"{CC}/LOW": {"rank": "merge", "earned": "merge", "since": "x"}})[
        f"{CC}/LOW"]
    assert (got["rank"], got["run"], got["harms"]) == ("pr", 2, 1) and got["reason"].startswith("demoted: harm")
    assert got["last_harm"]["pr"].endswith("/pull/4") and got["last_harm"]["why"].startswith("reverted")
    # the revert is found over the PR's whole life, not inside a window
    pr = {"merged_at": "2026-10-01T00:00:00+00:00", "number": 4, "slug": "o/a", "title": "Fix x", "merge_sha": "abc"}
    later = [("r1", "2026-12-15T00:00:00+00:00", 'Revert "Fix x"\n\nThis reverts commit abc.')]
    assert tm.classify_followups(pr, later)["reverts"] == ["r1"]


def test_a_harm_is_applied_in_merge_time_order_not_timestamp_string_order(tmp_path: Path) -> None:
    """Nightly refresh walks a unit's PRs through ``assess``. A later harm whose stamp sorts first as text
    (``.`` before ``Z``, or a ``+02:00`` hour after a ``Z`` hour) must not restart the run before the PR it
    followed, and ``maturing`` stays oldest-first by the same instant. An unparseable stamp never counts."""
    def unit(*rows: dict) -> dict:
        got = au.refresh(tmp_path, trust_report={"by_unit": _units(list(rows))}, cfg=cfg(), now=NOW, labels={})
        return got["units"][f"{CC}/LOW"]

    earlier = {**_pr(1, days_ago=40), "merged_at": "2026-11-01T00:00:00Z"}
    later = {**_pr(2, days_ago=40, reverts=("abc1234def",)), "merged_at": "2026-11-01T00:00:00.5Z"}
    bad = {**_pr(0, days_ago=40), "merged_at": None}
    got = unit(later, bad, earlier)
    assert (got["run"], got["harms"], got["prs"], got["not_counted"]) == (0, 1, 2, 1)
    assert got["last_harm"]["pr"].endswith("/pull/2")

    earlier = {**_pr(1, days_ago=40), "merged_at": "2026-11-01T22:00:00+02:00"}
    later = {**_pr(2, days_ago=40, reverts=("abc1234def",)), "merged_at": "2026-11-01T21:00:00Z"}
    assert (unit(later, earlier)["run"], unit(later, earlier)["harms"]) == (0, 1)

    # 22:00+02:00 is 20:00Z, before 21:00Z, but "22" sorts after "21"
    pending_earlier = {**_pr(1, days_ago=1), "merged_at": "2026-12-19T22:00:00+02:00"}
    pending_later = {**_pr(2, days_ago=1), "merged_at": "2026-12-19T21:00:00Z"}
    assert [m["pr"] for m in unit(pending_later, pending_earlier)["maturing"]] == [
        "https://github.com/o/a/pull/1", "https://github.com/o/a/pull/2"]


def test_a_recurrence_never_breaks_the_harm_run() -> None:
    back = {"pack": "p1", "at": "2026-12-01T00:00:00+00:00", "source": "link", "kind": "regressed"}
    got = au.compute(_units([_pr(1, days_ago=40, came_back=(back,)), _pr(2, days_ago=30)]), cfg(), NOW)[f"{CC}/LOW"]
    assert (got["harms"], got["run"]) == (0, 2) and got["effectiveness"]["came_back"] == 1


# ── harm candidates: a person's label decides ───────────────────────────────

def test_a_pending_fix_forward_blocks_promotion_and_never_demotes() -> None:
    c = cfg()
    prs = [_pr(i, days_ago=40 - i) for i in range(3)] + [_pr(3, days_ago=36, fixes=("f00d",))]
    got = au.compute(_units(prs), c, NOW)[f"{CC}/LOW"]
    assert (got["rank"], got["run"], got["candidates"]) == ("pr", 4, [_cand(3, "f00d")])
    assert "waiting for a person's harm label" in got["reason"]
    # already at merge: the same pending candidate doesn't demote
    got = au.compute(_units(prs), c, NOW, prev={f"{CC}/LOW": {"earned": "merge", "rank": "merge"}})[f"{CC}/LOW"]
    assert got["rank"] == "merge" and got["harms"] == 0


def test_a_fix_forward_without_a_sha_names_no_candidate_and_no_id_repeats() -> None:
    """Every fix-forward dict with a missing or empty sha would share the one ``url@`` candidate id, so a label on
    one would read for all of them: those name no candidate at all, and a sha named twice yields one id."""
    pr = _pr(1, days_ago=40, fixes=("f00d",))
    pr["fix_commits"] = [{"at": ""}, {"sha": "", "at": ""}, {"sha": "f00d"}, {"sha": "f00d"}]
    assert au.harm_event(pr, {}) == (None, [_cand(1, "f00d")])
    assert au.harm_event(pr, {_cand(1, ""): "harmful"}) == (None, [_cand(1, "f00d")])  # no candidate to label
    got = au.compute(_units([pr]), cfg(), NOW)[f"{CC}/LOW"]
    assert (got["candidates"], got["harms"]) == ([_cand(1, "f00d")], 0)


@pytest.mark.parametrize(("label", "rank", "harms"), [("harmful", "pr", 1), ("incomplete", "merge", 0),
                                                      ("false_match", "merge", 0),
                                                      ("deferred", "merge", 0)])
def test_only_a_harmful_label_is_harm(label: str, rank: str, harms: int) -> None:
    prs = [_pr(i, days_ago=40 - i) for i in range(4)] + [_pr(4, days_ago=35, fixes=("f00d",))]
    got = au.compute(_units(prs), cfg(), NOW, prev={f"{CC}/LOW": {"earned": "merge", "rank": "merge"}},
                     labels={_cand(4, "f00d"): label})[f"{CC}/LOW"]
    assert (got["rank"], got["harms"], got["candidates"]) == (rank, harms, [])
    if label == "harmful":
        assert got["run"] == 0 and "labelled harmful" in got["last_harm"]["why"]


def test_harm_labels_are_append_only_person_only_and_the_latest_wins(tmp_path: Path) -> None:
    from auditor import harm_labels as hl

    report = {"by_unit": _units([_pr(1, fixes=("f00d",))])}
    with pytest.raises(hl.LabelError, match="person"):
        hl.add(_cand(1, "f00d"), "harmful", by="agent:claude-code:claude-opus-5.5", output_dir=tmp_path,
               report=report)
    with pytest.raises(hl.LabelError, match="label must be"):
        hl.add(_cand(1, "f00d"), "bad", by="token", output_dir=tmp_path, report=report)
    with pytest.raises(hl.LabelError, match="no fix-forward candidate"):
        hl.add(_cand(1, "beef"), "harmful", by="token", output_dir=tmp_path, report=report)
    hl.add(_cand(1, "f00d"), "harmful", by="token", output_dir=tmp_path, report=report)
    before = (tmp_path / hl.LOG_NAME).read_text()
    hl.add(_cand(1, "f00d"), "incomplete", by="token", note="only half", output_dir=tmp_path, report=report)
    assert (tmp_path / hl.LOG_NAME).read_text().startswith(before)
    assert hl.harm_map(tmp_path) == {_cand(1, "f00d"): "incomplete"}
    assert hl.pending(tmp_path, report=report) == []


# ── effectiveness: a rate with hysteresis ────────────────────────────────────

def _eff(k: int, n: int, **kw) -> dict:
    """n mature verified PRs of one LOW pack each, the first k of which came back."""
    back = {"source": "link", "kind": "regressed", "at": "2026-12-01T00:00:00+00:00"}
    prs = [_pr(i, days_ago=60, came_back=({"pack": f"p{i}", **back},) if i < k else ()) for i in range(n)]
    return _units(prs)


@pytest.mark.parametrize(("k", "n", "verdict", "rank_from_pr", "rank_from_merge"), [
    (0, 100, "below", "merge", "merge"),  # upper bound 3.0% < 6%: promotes
    (5, 100, "unclear", "pr", "merge"),  # 2.0%–10.2%: holds whichever rank it has
    (14, 100, "above", "pr", "pr"),  # lower bound 8.8% > 6%: demotes
    (0, 40, "short", "pr", "merge"),  # under the minimum sample: blocks promotion, never demotes
])
def test_effectiveness_promotes_on_the_upper_bound_and_demotes_on_the_lower(
        k: int, n: int, verdict: str, rank_from_pr: str, rank_from_merge: str) -> None:
    c = cfg(earn={"LOW": 1, "MEDIUM": 5, "HIGH": 8}, effectiveness={"window": 300, "min_sample": 50, "tolerance": 0.06})
    got = au.compute(_eff(k, n), c, NOW)[f"{CC}/LOW"]
    assert (got["effectiveness"]["verdict"], got["effectiveness"]["came_back"], got["rank"]) == (verdict, k,
                                                                                                 rank_from_pr)
    held = au.compute(_eff(k, n), c, NOW, prev={f"{CC}/LOW": {"earned": "merge"}})[f"{CC}/LOW"]
    assert held["rank"] == rank_from_merge
    e = got["effectiveness"]
    assert e["lower"] <= (k / n) <= e["upper"] and e["tolerance"] == 0.06 and e["window"] == 300


def test_effectiveness_counts_each_pack_in_its_own_tier_over_the_last_window() -> None:
    c = cfg(effectiveness={"window": 2, "min_sample": 1, "tolerance": 0.5})
    back = {"source": "link", "kind": "regressed", "at": "2026-12-01T00:00:00+00:00"}
    # the came_back is on PR 3, inside both windows, so a tier that failed to count it would show 0
    prs = [_pr(1, days_ago=60, tiers=("LOW", "MEDIUM")), _pr(2, days_ago=50, tiers=("MEDIUM",)),
           _pr(3, days_ago=40, tiers=("LOW", "MEDIUM"),
               came_back=({"pack": "p3", **back}, {"pack": "p3.1", **back}))]
    got = au.compute(_units(prs, tier="MEDIUM"), c, NOW)
    med, low = got[f"{CC}/MEDIUM"]["effectiveness"], got[f"{CC}/LOW"]["effectiveness"]
    assert med["packs"] == 2  # the window: the last 2 MEDIUM packs
    assert med["came_back"] == 1  # PR 3's MEDIUM pack came back inside it
    assert low["packs"] == 2  # the LOW packs of a MEDIUM PR count in LOW: PR 1's and PR 3's
    assert low["came_back"] == 1  # PR 3's LOW pack came back inside its own window


def test_a_came_back_outside_the_window_is_not_counted() -> None:
    c = cfg(effectiveness={"window": 2, "min_sample": 1, "tolerance": 0.5})
    back = {"source": "link", "kind": "regressed", "at": "2026-12-01T00:00:00+00:00"}
    prs = [_pr(1, days_ago=60, tiers=("MEDIUM",), came_back=({"pack": "p1", **back},)),
           _pr(2, days_ago=50, tiers=("MEDIUM",)), _pr(3, days_ago=40, tiers=("MEDIUM",))]
    e = au.compute(_units(prs, tier="MEDIUM"), c, NOW)[f"{CC}/MEDIUM"]["effectiveness"]
    assert (e["packs"], e["came_back"]) == (2, 0)  # PR 1's came_back is 60 days old: outside the 2-pack window


# ── the prior: shown, never added in ─────────────────────────────────────────

def test_the_before_records_prior_is_shown_and_never_added_in() -> None:
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    packs = [tm.PackView(id=f"p{i}", kind="finding", repo="a", path="x.py", line=1, title="t", status="resolved",
                         detected_at=None, run_id="r", severity="LOW",
                         history=[{"status": "resolved", "note": ok, "at": "2026-11-01T00:00:00+00:00"}])
             for i in range(5)]
    rows = [{"url": f"u{i}", "repo": "a", "merged_at": f"2026-11-0{i + 1}T00:00:00+00:00", "observed": True,
             "pack_ids": [f"p{i}"], "claimed_agents": [CC], "attribution": "before_record",
             "reverts": ["r"] if i == 0 else []} for i in range(5)]
    came = {"p1": {"kind": "regressed", "source": "link", "at": "2026-11-05T00:00:00+00:00"}}
    by_unit = tm.unit_metric(packs, tm.resolution_events(packs), came, rows)
    got = au.compute(by_unit, cfg(earn={"LOW": 1, "MEDIUM": 1, "HIGH": 1}), NOW)[f"{CC}/LOW"]
    assert (got["rank"], got["run"], got["prs"], got["harms"], got["effectiveness"]["packs"]) == ("pr", 0, 0, 0, 0)
    assert (got["prior"]["prs"], got["prior"]["reverted"], got["prior"]["packs"]) == (5, 1, 5)
    assert got["prior"]["text"].startswith("before records (by trailer, never added in): 5 PRs, 1 reverted")
    assert "20.0%" in got["prior"]["text"]


def test_the_ceiling_holds_and_shows_what_the_run_would_earn() -> None:
    got = au.compute(_units([_pr(i, days_ago=40 - i) for i in range(4)]), cfg(ceiling="pr"), NOW)[f"{CC}/LOW"]
    assert (got["rank"], got["eligible_for"]) == ("pr", "merge") and "ceiling" in got["reason"]


def test_one_agents_record_never_moves_another_agents_rank() -> None:
    cc_prs = [_pr(i, days_ago=40 - i) for i in range(3)]
    by_unit = {**_units(cc_prs),
               **_units([_pr(9, days_ago=40, reverts=("x",)), _pr(10, days_ago=39)], agent=CUR)}
    got = au.compute(by_unit, cfg(), NOW)
    got_alone = au.compute(_units(cc_prs), cfg(), NOW)
    assert got[f"{CC}/LOW"] == got_alone[f"{CC}/LOW"]
    assert got[f"{CC}/LOW"]["rank"] == "merge" and got[f"{CUR}/LOW"]["rank"] == "pr"


def test_a_mixed_tier_pr_counts_in_its_highest_tier() -> None:
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"

    def pack(pid: str, sev: str) -> tm.PackView:
        return tm.PackView(id=pid, kind="finding", repo="a", path="x.py", line=1, title="t", status="resolved",
                           detected_at=None, run_id="r", severity=sev, finding_class="ssrf",
                           history=[{"status": "resolved", "note": ok, "at": "2026-11-01T00:00:00+00:00"}])

    packs = [pack("lo", "LOW"), pack("me", "MEDIUM"), pack("cr", "CRITICAL"), pack("odd", "weird")]
    row = {"url": "u", "repo": "a", "merged_at": "2026-11-02T00:00:00+00:00", "observed": True, "agent": CC,
           "attribution": "verified"}
    out = tm.unit_metric(packs, tm.resolution_events(packs), {}, [{**row, "verified_packs": ["lo", "me"]},
                                                                  {**row, "url": "v", "verified_packs": ["lo", "cr"]},
                                                                  {**row, "url": "w", "verified_packs": ["lo", "odd"]}])
    assert [p["url"] for p in out[f"{CC}/MEDIUM"]["prs"]] == ["u"]
    assert [p["url"] for p in out[f"{CC}/HIGH"]["prs"]] == ["v", "w"]  # an unknown severity counts as HIGH
    assert f"{CC}/LOW" not in out and out[f"{CC}/HIGH"]["by_class"] == {"ssrf": 2}
    assert risk.tier_of("INFO") == "LOW" and risk.tier_of("CRITICAL") == "HIGH" and risk.tier_of("") == "HIGH"


def test_one_tier_definition_serves_the_ranks_the_model_routing_and_the_action_record() -> None:
    from auditor import action_record, pack_loop

    from auditor import comparisons

    # Opus always takes risk's HIGH tier less what a HIGH comparison may deal (CRITICAL); together they are the tier
    assert (pack_loop.LOW_SEVERITIES, pack_loop.SONNET_SEVERITIES, pack_loop.OPUS_SEVERITIES
            + comparisons.TIER_SEVERITIES["HIGH"]) == tuple(risk.SEVERITIES[t] for t in risk.TIERS)
    assert pack_loop.OPUS_SEVERITIES == ("CRITICAL",)
    assert {t: comparisons.TIER_SEVERITIES[t] for t in ("LOW", "MEDIUM")} == {
        t: risk.SEVERITIES[t] for t in ("LOW", "MEDIUM")}
    assert action_record.TIERS == risk.TIERS
    for tier, sevs in risk.SEVERITIES.items():
        for sev in sevs:
            assert risk.tier_of(sev) == action_record.risk_tier(sev) == tier, sev


# ── predecessors ─────────────────────────────────────────────────────────────

def test_a_successor_starts_one_rank_below_its_predecessor_provisionally() -> None:
    c = cfg(predecessors={NEXT: CC}, default="report", floor="report")
    by_unit = _units([_pr(i, days_ago=40 - i) for i in range(3)])  # CC earns merge in LOW
    got = au.compute(by_unit, c, NOW)
    assert got[f"{CC}/LOW"]["rank"] == "merge"
    succ = got[f"{NEXT}/LOW"]
    assert (succ["rank"], succ["provisional"], succ["inherited_from"]) == ("pr", True, CC)
    # with the shipped floor (pr), one below merge is pr: where it would start anyway, still marked provisional
    succ = au.compute(by_unit, cfg(predecessors={NEXT: CC}), NOW)[f"{NEXT}/LOW"]
    assert (succ["rank"], succ["provisional"]) == ("pr", True)
    # its own first failure ends the inheritance; its own run of N earns the rank outright
    failed = {**by_unit, **_units([_pr(20, days_ago=30, reverts=("x",))], agent=NEXT)}  # its first harm
    succ = au.compute(failed, c, NOW)[f"{NEXT}/LOW"]
    assert (succ["rank"], succ["provisional"]) == ("report", False)
    earned = {**by_unit, **_units([_pr(20 + i, days_ago=30 - i) for i in range(3)], agent=NEXT)}
    succ = au.compute(earned, c, NOW)[f"{NEXT}/LOW"]
    assert (succ["rank"], succ["provisional"]) == ("merge", False)


def test_a_chain_of_successors_keeps_a_rank_when_listed_far_end_first(tmp_path: Path) -> None:
    """A chain listed far-successor-first must still rank every successor. refresh feeds compute the trust
    report's by_unit (only the root has PRs) and autonomy.yaml's predecessors; one pass never revisits an agent
    whose predecessor was added later in that pass."""
    from dataclasses import replace

    # far end first: codex before cursor before NEXT. One pass adds only NEXT; two still miss codex.
    chain = {"codex": CUR, CUR: NEXT, NEXT: CC}
    c = replace(cfg(default="report", floor="report"), predecessors=chain)
    report = {"by_unit": _units([_pr(i, days_ago=40 - i) for i in range(3)])}  # only CC earns merge in LOW
    got = au.refresh(tmp_path, trust_report=report, cfg=c, now=NOW, labels={})["units"]
    assert got[f"{CC}/LOW"]["rank"] == "merge"
    assert (got[f"{NEXT}/LOW"]["rank"], got[f"{NEXT}/LOW"]["provisional"],
            got[f"{NEXT}/LOW"]["inherited_from"]) == ("pr", True, CC)
    assert (got[f"{CUR}/LOW"]["rank"], got[f"{CUR}/LOW"]["provisional"],
            got[f"{CUR}/LOW"]["inherited_from"]) == ("report", True, NEXT)
    # nothing above the default left to inherit, but the far end is still a unit
    assert got["codex/LOW"]["rank"] == "report" and got["codex/LOW"]["agent"] == "codex"


def test_no_predecessor_means_the_default() -> None:
    got = au.compute(_units([_pr(1, days_ago=30)], agent=NEXT), cfg(), NOW)[f"{NEXT}/LOW"]
    assert (got["rank"], got["provisional"], got["inherited_from"]) == ("pr", False, None)


@pytest.mark.parametrize("preds", [{NEXT: NEXT}, {NEXT: "Not An/Id"}, {NEXT: CC, CC: NEXT}])
def test_a_bad_predecessor_mapping_is_refused(preds: dict) -> None:
    with pytest.raises(ValueError, match="predecessors"):
        _load({"predecessors": preds})


# ── refresh: state and history ───────────────────────────────────────────────

def test_refresh_writes_units_and_appends_history_never_rewriting_it(tmp_path: Path) -> None:
    (tmp_path / au.HISTORY_NAME).write_text('{"at": "before", "changes": []}\n')
    report = {"by_unit": _units([_pr(i, days_ago=40 - i) for i in range(2)])}
    first = au.refresh(tmp_path, trust_report=report, cfg=cfg(), now=NOW)
    assert first["units"][f"{CC}/LOW"]["rank"] == "pr"
    report = {"by_unit": _units([_pr(i, days_ago=40 - i) for i in range(3)])}
    later = NOW + timedelta(days=1)
    second = au.refresh(tmp_path, trust_report=report, cfg=cfg(), now=later)
    assert second["units"][f"{CC}/LOW"]["rank"] == "merge" and second["units"][f"{CC}/LOW"]["since"] == later.isoformat()
    lines = (tmp_path / au.HISTORY_NAME).read_text().splitlines()
    assert lines[0] == '{"at": "before", "changes": []}' and len(lines) == 3
    assert json.loads(lines[2])["changes"] == [{"unit": f"{CC}/LOW", "from": "pr", "to": "merge",
                                                "reason": second["units"][f"{CC}/LOW"]["reason"]}]


def test_old_scopes_are_retired_in_the_history_with_a_reason(tmp_path: Path) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"scopes": {f"a/ssrf/{CC}": {"level": "draft_pr"}}}))
    st = au.refresh(tmp_path, trust_report={"by_unit": _units([_pr(1)])}, cfg=cfg(), now=NOW)
    assert "scopes" not in st and set(st["units"]) == {f"{CC}/LOW"}
    line = json.loads((tmp_path / au.HISTORY_NAME).read_text().splitlines()[-1])
    assert {"scope": f"a/ssrf/{CC}", "from": "draft_pr", "to": None, "reason": au.RETIRED_SCOPE} in line["changes"]


def test_refresh_refuses_a_report_from_before_ranks(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="by_unit"):
        au.refresh(tmp_path, trust_report={"by_scope": {}}, cfg=cfg(), now=NOW)
    assert "error" in au.refresh_quietly(tmp_path)  # no trust report at all: yesterday's ranks stay


def test_refresh_quietly_keeps_yesterdays_ranks_on_a_bad_config(tmp_path: Path, monkeypatch) -> None:
    bad = tmp_path / "autonomy.yaml"
    bad.write_text("ceiling: yolo\n")
    monkeypatch.setattr(au, "ALLOWED_ROOTS", (tmp_path,))  # pytest seam: config/ only in production
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(bad))
    assert "error" in au.refresh_quietly(tmp_path)
    assert not (tmp_path / au.STATE_NAME).exists()


# ── decide: what the conductor asks ──────────────────────────────────────────

def test_an_unmeasured_unit_gets_the_default(tmp_path: Path) -> None:
    d = au.decide("a", "", agent=CC, severity="MEDIUM", output_dir=tmp_path, cfg=cfg())
    assert (d.rank, d.level, d.unit, d.draft, d.may_open_pr, d.may_merge) == (
        "pr", "ready_pr", f"{CC}/MEDIUM", False, True, False)
    assert au.decide("a", "", output_dir=tmp_path, cfg=cfg()).unit == "unknown/HIGH"
    assert au.decide("a", agent="Not An/Id", output_dir=tmp_path, cfg=cfg()).unit == "unknown/HIGH"


@pytest.mark.parametrize(("rank", "level"), [("report", "report"), ("pr", "ready_pr"), ("merge", "auto_merge")])
def test_the_compat_level_maps_each_rank(tmp_path: Path, rank: str, level: str) -> None:
    _state(tmp_path, {f"{CC}/LOW": {"rank": rank, "reason": "test"}})
    d = au.decide("a", "bug", agent=CC, severity="LOW", paths=["app/x.py"], output_dir=tmp_path, cfg=cfg())
    body = d.as_dict()
    assert (body["rank"], body["level"], body["may_merge"]) == (rank, level, rank == "merge")
    assert au.LEVEL_OF_RANK == {"report": "report", "pr": "ready_pr", "merge": "auto_merge"}


@pytest.mark.parametrize(("cls", "path", "title", "pack_title"), [
    ("secret_exposure", "app/x.py", "t", ""),          # a sensitive class
    ("ssrf", "app/x.py", "t", ""),                     # a security class, though the config doesn't list it
    ("injection", "app/x.py", "t", ""),
    ("bug", "app/migrations/0004_x.py", "t", ""),      # a sensitive path
    ("bug", "src/svc/auth/tokens.py", "t", ""),
    ("bug", "schema.SQL", "t", ""),
    ("bug", "app/payments/refund.py", "t", ""),        # a payment path
    ("bug", "billing/invoice.py", "t", ""),
    ("bug", "app/x.py", "Delete stale rows on startup", ""),  # data deletion
    ("bug", "app/x.py", "t", "Session token is logged"),      # a security word in a resolved pack's title
    # data deletion in a resolved pack's title: its PR's title is built from facts, not from it (#311)
    ("bug", "app/x.py", "fix(data_integrity): app/x.py [0a9ba5beb5]", "Delete rows still referenced"),
])
def test_a_sensitive_change_never_reaches_merge(tmp_path: Path, cls: str, path: str, title: str,
                                                pack_title: str) -> None:
    _state(tmp_path, {f"{CC}/LOW": {"rank": "merge", "reason": "earned"}})
    d = au.decide("a", cls, agent=CC, severity="LOW", paths=[path], title=title, pack_titles=[pack_title],
                  output_dir=tmp_path, cfg=cfg())
    assert (d.rank, d.sensitive, d.may_merge, d.eligible_for) == ("pr", True, False, "merge")
    assert d.reason.startswith("sensitive") and d.draft


def test_the_checked_in_sensitive_list_holds_payments_and_every_security_class(tmp_path: Path) -> None:
    c = au.load_config()
    assert {"secret_exposure", "fail_open"} <= c.sensitive_classes
    for glob in ("*payment*", "*billing*", "*invoice*", "*stripe*", "*checkout*", "*migrations/*", "*.env*"):
        assert glob in c.sensitive_paths, glob
    for cls in risk.SECURITY_CLASSES:
        assert au.sensitive_reason(c, [cls], [], "") == f"security class {cls}"
    from auditor import pack_loop

    assert pack_loop.SECURITY_CLASSES is risk.SECURITY_CLASSES  # one definition


def test_a_reversible_change_gets_the_units_rank(tmp_path: Path) -> None:
    _state(tmp_path, {f"{CC}/LOW": {"rank": "merge", "reason": "earned"}})
    d = au.decide("a", "bug", agent=CC, severity="LOW", paths=["app/client.py"], title="Pin outbound hosts",
                  pack_titles=["Retry loop never backs off"], output_dir=tmp_path, cfg=cfg())
    assert (d.rank, d.draft, d.sensitive) == ("merge", False, False)


def test_every_tier_present_must_permit_merge_and_an_override_on_any_wins(tmp_path: Path) -> None:
    _state(tmp_path, {f"{CC}/LOW": {"rank": "merge", "reason": "earned"},
                      f"{CC}/MEDIUM": {"rank": "pr", "reason": "harm run 4 of 5"},
                      f"{CC}/HIGH": {"rank": "merge", "reason": "earned"}})
    d = au.decide("a", "bug", agent=CC, tier="HIGH", tiers=["LOW", "MEDIUM"], output_dir=tmp_path, cfg=cfg())
    assert (d.unit, d.rank, d.may_merge) == (f"{CC}/HIGH", "pr", False)
    assert d.as_dict()["tiers"] == {"LOW": "merge", "MEDIUM": "pr", "HIGH": "merge"} and "held by MEDIUM" in d.reason
    assert au.decide("a", "bug", agent=CC, tier="HIGH", tiers=["LOW"], output_dir=tmp_path, cfg=cfg()).may_merge
    pinned = cfg(overrides=[{"agent": CC, "tier": "LOW", "rank": "report", "reason": "LOW trial paused"}])
    d = au.decide("a", "bug", agent=CC, tier="HIGH", tiers=["LOW"], output_dir=tmp_path, cfg=pinned)
    assert (d.rank, d.may_open_pr) == ("report", False) and "LOW trial paused" in d.reason


def test_lowering_the_ceiling_takes_effect_at_once(tmp_path: Path) -> None:
    _state(tmp_path, {f"{CC}/LOW": {"rank": "merge", "reason": "earned"}})
    d = au.decide("a", "bug", agent=CC, severity="LOW", output_dir=tmp_path, cfg=cfg(ceiling="pr"))
    assert d.rank == "pr" and "ceiling" in d.reason


def test_an_override_wins_and_the_most_specific_one_applies(tmp_path: Path) -> None:
    _state(tmp_path, {f"{CC}/LOW": {"rank": "merge", "reason": "earned"},
                      f"{CUR}/HIGH": {"rank": "merge", "reason": "earned"}})
    c = cfg(overrides=[{"rank": "pr", "reason": "everyone at pr this week"},
                       {"agent": CUR, "tier": "HIGH", "rank": "report", "reason": "cursor trial"},
                       {"repo": "frozen", "rank": "report", "reason": "release freeze"}])
    assert au.decide("a", agent=CC, severity="LOW", output_dir=tmp_path, cfg=c).reason == "pinned: everyone at pr this week"
    assert au.decide("a", agent=CUR, severity="HIGH", output_dir=tmp_path, cfg=c).rank == "report"
    frozen = au.decide("frozen", agent=CUR, severity="HIGH", output_dir=tmp_path, cfg=c)
    assert (frozen.rank, frozen.reason) == ("report", "pinned: release freeze")
    # the nightly ranks apply only overrides for any repo: a repo freeze doesn't move a unit everywhere
    units = au.compute(_units([_pr(i, days_ago=40 - i) for i in range(8)], agent=CUR, tier="HIGH"), c, NOW)
    assert units[f"{CUR}/HIGH"]["rank"] == "report" and units[f"{CUR}/HIGH"]["reason"] == "pinned: cursor trial"


def test_an_override_above_the_ceiling_is_refused() -> None:
    with pytest.raises(ValueError, match="above the ceiling"):
        _load({"ceiling": "pr", "overrides": [{"rank": "merge", "reason": "r"}]})
    with pytest.raises(ValueError, match="rank, not level"):
        _load({"overrides": [{"rank": "report", "level": "auto_merge", "reason": "r"}]})


def test_what_the_levels_left_is_ignored_or_narrowed_with_a_warning_never_widened(caplog) -> None:
    """A level-era file (a profile lays its own) must not stop the process or widen anything (#546): a retired key
    is ignored, a level reads as the rank that permits no more, and a class-keyed pin holds unit-wide or not at all."""
    with caplog.at_level("WARNING", logger="auditor.autonomy"):
        c = _load({"window_prs": 20, "min_days_at_level": 30, "thresholds": {"revert_rate": 0.02},
                   "recurrence_breaks": "any", "unproven_breaks_run": True,
                   "default": "draft_pr", "floor": "report", "ceiling": "ready_pr",
                   "overrides": [{"repo": "a", "class": "*", "level": "report", "reason": "freeze"},
                                 {"repo": "b", "class": "ssrf", "level": "draft_pr", "reason": "hold ssrf"},
                                 {"repo": "c", "class": "style", "level": "auto_merge", "reason": "trusted"},
                                 {"repo": "d", "level": "auto_merge", "reason": "trusted"},
                                 {"repo": "e", "class": "ssrf", "rank": "report", "reason": "new style"}]})
    assert (c.floor, c.default, c.ceiling) == ("report", "report", "pr")  # draft_pr opened no ready PR
    assert [(o["repo"], o["rank"]) for o in c.overrides] == [("a", "report"), ("b", "report"), ("d", "pr"),
                                                             ("e", "report")]
    said = caplog.text
    for word in ("window_prs", "min_days_at_level", "thresholds", "recurrence_breaks", "unproven_breaks_run",
                 "'draft_pr'", "'ready_pr'", "class 'ssrf'",
                 "class 'style'", "capped at the ceiling"):
        assert word in said, word


def test_a_profiles_level_era_file_still_loads_and_stays_report_only(tmp_path: Path, monkeypatch) -> None:
    from tests.test_profile import activate, make_profile

    p = activate(monkeypatch, make_profile(tmp_path))
    (p.dir / "autonomy.yaml").write_text("window_prs: 10\nthresholds: {revert_rate: 0.5}\n"
                                         "overrides:\n  - {repo: x, class: '*', level: auto_merge, reason: old}\n")
    c = au.load_config()
    assert (c.floor, c.default, c.ceiling) == ("report", "report", "report")
    assert [o["rank"] for o in c.overrides] == ["report"]  # capped at the profile's ceiling, never above it
    d = au.decide("x", "bug", agent=CC, severity="LOW", paths=["app.py"], title="fix", output_dir=tmp_path, cfg=c)
    assert d.rank == "report" and not d.may_open_pr


def test_a_minimal_valid_config_loads_without_error() -> None:
    assert _load({}) == au.Config()
    c = _load({"floor": "report", "default": "pr", "ceiling": "merge", "mature_days": 0, "earn": {"LOW": 1},
               "effectiveness": {"signal": "linked", "window": 20, "min_sample": 20, "tolerance": 0.1},
               "sensitive": {"title_patterns": [r"\bdrop\b"]},
               "overrides": [{"agent": CUR, "tier": "LOW", "rank": "report", "reason": "r"}]})
    assert (c.floor, c.default, c.ceiling, c.mature_days, c.earn["LOW"]) == ("report", "pr", "merge", 0, 1)
    assert (c.effectiveness_signal, c.effectiveness_window, c.effectiveness_min_sample) == ("linked", 20, 20)
    assert c.effectiveness_tolerance["LOW"] == 0.1 and len(c.sensitive_titles) == 1
    assert c.overrides == ({"agent": CUR, "tier": "LOW", "repo": "*", "rank": "report", "reason": "r"},)


@pytest.mark.parametrize(("raw", "match"), [
    ({"ceiling": "yolo"}, r"ceiling: 'yolo' is not one of"),
    ({"default": "merge", "ceiling": "pr"}, r"need floor <= default <= ceiling"),
    ({"floor": "merge"}, r"need floor <= default <= ceiling"),
    ({"earn": {"LOW": 0}}, r"earn\.LOW: must be a positive integer"),
    ({"earn": {"LOW": True}}, r"earn\.LOW: must be a positive integer"),
    ({"earn": {"URGENT": 5}}, r"earn: unknown tier 'URGENT'"),
    ({"mature_days": True}, r"mature_days: must be a non-negative integer"),
    ({"mature_days": -1}, r"mature_days: must be a non-negative integer"),
    ({"effectiveness": {"signal": "scan"}}, r"effectiveness\.signal: 'scan' is not one of"),
    ({"effectiveness": {"tolerance": 1.5}}, r"effectiveness\.tolerance\.LOW: must be a rate between 0 and 1"),
    ({"effectiveness": {"tolerance": {"URGENT": .1}}}, r"effectiveness\.tolerance: unknown tier 'URGENT'"),
    ({"effectiveness": {"window": 10, "min_sample": 20}}, r"effectiveness\.min_sample: can't exceed the window"),
    ({"effectiveness": {"windows": 10}}, r"effectiveness\.windows: unknown key"),
    ({"sensitive": {"title_patterns": ["("]}}, r"sensitive\.title_patterns: '\('"),
    ({"sensitive": {"globs": ["*x*"]}}, r"sensitive\.globs: unknown key"),
    ({"overrides": [{"agent": "Cursor Agent", "rank": "report", "reason": "r"}]},
     r"overrides\[0\]: agent 'Cursor Agent' is not a canonical agent id"),
    ({"overrides": [{"tier": "URGENT", "rank": "report", "reason": "r"}]},
     r"overrides\[0\]: tier 'URGENT' is not one of"),
    ({"overrides": [{"level": "sometimes", "reason": "r"}]}, r"overrides\[0\]: needs a rank"),
])
def test_a_bad_config_is_refused(raw: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        _load(raw)


def test_the_checked_in_config_loads_with_the_ceiling_at_merge() -> None:
    c = au.load_config()
    assert (c.floor, c.default, c.ceiling, c.mature_days) == ("pr", "pr", "merge", 7)
    assert dict(c.earn) == {"LOW": 30, "MEDIUM": 60, "HIGH": 150}
    assert (c.effectiveness_signal, c.effectiveness_window, c.effectiveness_min_sample) == ("linked_undisputed", 300,
                                                                                               150)
    assert dict(c.effectiveness_tolerance) == {"LOW": 0.06, "MEDIUM": 0.06, "HIGH": 0.06} and not c.predecessors


def test_trust_metrics_names_agree_with_autonomys() -> None:
    assert (au.VERIFIED, au.TRUST_REPORT_NAME) == (tm.VERIFIED, tm.REPORT_NAME)
    assert tm.unit_key(CC, "LOW") == au.unit_key(CC, "LOW") == f"{CC}/LOW"
    assert tm.mature_days() == au.load_config().mature_days


SPEND_WORDS = ("spend", "ledger", "budget", "cost", "limits", "usage")


def _autonomy_files(target: Path) -> list[Path]:
    """The files the ``autonomy`` module is: the file itself, or (a package) every ``.py`` under its directory.
    ``au.__file__`` of a package is only ``__init__.py``, so reading that one file would leave its submodules unchecked."""
    root = target.resolve()
    return sorted(root.parent.rglob("*.py")) if root.name == "__init__.py" else [root]


def _imported_names(path: Path) -> set[str]:
    """Every module name a source imports: the static ``import x``/``from x import y`` names, plus the literal name
    in an ``importlib.import_module("x")`` or ``__import__("x")`` call. A name built at runtime (a variable, an f-string
    or a concatenation) is not visible to the AST and is not covered here."""
    import ast

    out: set[str] = set()
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            out |= {f"{n.module}.{a.name}" for a in n.names}
        elif (isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant)
              and isinstance(n.args[0].value, str)):
            fn = n.func
            name = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
            if name in ("import_module", "__import__"):
                out.add(n.args[0].value)
    return out


def _spend_readers(target: Path) -> list[str]:
    names = {m for f in _autonomy_files(target) for m in _imported_names(f)}
    return sorted(m for m in names if any(w in m for w in SPEND_WORDS))


def test_nothing_in_autonomy_reads_spend() -> None:
    """Cost never moves a rank: no file of the autonomy module — a package's submodules included — imports a spend,
    ledger, budget, cost, limits or usage module, statically or through a literal dynamic-import name."""
    assert not _spend_readers(Path(au.__file__))


@pytest.mark.parametrize("files", [
    {"autonomy/__init__.py": "", "autonomy/rank.py": "from auditor.spend_ledger import get_ledger\n"},
    {"autonomy/__init__.py": "", "autonomy/rank.py": "import auditor.provider_spend\n"},
    {"autonomy/__init__.py": "", "autonomy/rank.py": "def f():\n    from . import budget\n"},
    {"autonomy/__init__.py": "import importlib\n\nimportlib.import_module('auditor.spend_ledger')\n"},
    {"autonomy/__init__.py": "__import__('auditor.limits')\n"},
], ids=["submodule_static_import", "submodule_dotted_import", "submodule_local_import", "import_module", "dunder_import"])
def test_the_spend_guard_walks_a_package_and_flags_dynamic_imports(tmp_path: Path, files: dict[str, str]) -> None:
    """A package's submodules and a literal ``importlib.import_module``/``__import__`` name cannot hide a spend import."""
    for rel, src in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src, encoding="utf-8")
    assert _spend_readers(tmp_path / "autonomy" / "__init__.py")


def test_the_spend_guard_allows_a_clean_package(tmp_path: Path) -> None:
    for rel, src in {"autonomy/__init__.py": "from auditor import risk\n",
                     "autonomy/rank.py": "from auditor.risk import Tier\n"}.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src, encoding="utf-8")
    assert _spend_readers(tmp_path / "autonomy" / "__init__.py") == []


# ── the per-repo, per-class breakdowns the metrics keep ──────────────────────

def _pack(pid: str, repo: str, cls: str, note: str) -> tm.PackView:
    return tm.PackView(id=pid, kind="finding", repo=repo, path="x.py", line=1, title=pid, status="resolved",
                       detected_at=None, run_id="r", finding_class=cls,
                       history=[{"status": "resolved", "note": note, "at": "2026-11-01T00:00:00+00:00"}])


def test_scope_metric_still_counts_each_class_for_display() -> None:
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    packs = [_pack("p1", "a", "ssrf", ok), _pack("p2", "a", "ssrf", "validate_patch passed (repo=a, tool=lint_only)"),
             _pack("p3", "a", "", ok), _pack("p4", "a", "ssrf", "fixed by hand")]
    events = tm.resolution_events(packs)
    rows = [
        {"merged_at": "2026-11-02", "mature": True, "observed": True, "reverts": ["x"], "pack_ids": ["p1", "p3"],
         "agent": CC, "attribution": "verified", "verified_packs": ["p1", "p3"]},
        {"merged_at": "2026-11-03", "mature": True, "observed": True, "reverts": [], "pack_ids": ["p2", "p4"],
         "agent": CC, "attribution": "verified", "verified_packs": ["p2", "p4"]},
    ]
    out = tm.scope_metric(packs, events, {"p1": "regressed", "p2": "held", "p3": "held"}, rows)
    s = out[f"a/ssrf/{CC}"]
    assert (s["prs"], s["packs"], s["reverted"], s["revert_rate"]) == (2, 3, 1, 0.5)
    assert (s["observed"], s["regressed"], s["no_tests"], s["unproven"]) == (2, 1, 1, 2)


def test_unit_metric_keeps_repo_and_class_beside_the_unit_and_marks_unproven_packs() -> None:
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    packs = [_pack("p1", "a", "ssrf", ok), _pack("p2", "b", "", "validate_patch passed (repo=b, tool=none, evidence=waiver)")]
    rows = [{"url": "u1", "repo": "a", "merged_at": "2026-11-02", "observed": True, "agent": CC,
             "attribution": "verified", "verified_packs": ["p1"], "reverts": [], "fixes": ["f"]},
            {"url": "u2", "repo": "b", "merged_at": "2026-11-03", "observed": True, "agent": CC,
             "attribution": "verified", "verified_packs": ["p2"]}]
    came_back = {"p1": {"kind": "regressed", "source": "link", "at": "2026-11-10T00:00:00+00:00"}}
    u = tm.unit_metric(packs, tm.resolution_events(packs), came_back, rows)[f"{CC}/HIGH"]  # no severity: HIGH
    assert u["by_repo"] == {"a": 1, "b": 1} and u["by_class"] == {"ssrf": 1, "unclassified": 1}
    assert u["prs"][0]["came_back"] == [{"pack": "p1", **came_back["p1"]}] and u["prs"][0]["fixes"] == ["f"]
    assert u["prs"][1]["unproven"] == ["p2"]


@pytest.mark.parametrize("title,hit", [
    ("Fixture teardown deletes every row in lens.asset", True),
    ("Clone voices can be deleted without authentication", True),
    ("Cleanup watcher deletion runs with no retention", True),
    ("Example docs are wiped before their replacements exist", True),
    ("Token-less renewal erases the stored admin token", True),
    ("Migration purges old rows", True),
    ("DROP TABLE runs on every start", True),
    ("Truncate the log table on reset", True),
    ("Repo-prefixed path is silently dropped", False),  # a silent failure, not a deletion
    ("Truncated rerun output turns real failures into flaky", False),
    ("Off-by-one in the page count", False),
])
def test_the_suite_deletion_pattern_catches_every_form_of_delete(title: str, hit: bool) -> None:
    c = au.load_config(Path(__file__).resolve().parents[1] / "config" / "autonomy.yaml")
    assert bool(au.sensitive_reason(c, [""], [], title)) is hit, title


@pytest.mark.parametrize("section", ["sensitive", "irreversible"])
@pytest.mark.parametrize("key, value", [("classes", "deploy"), ("paths", "*auth*"),
                                        ("title_patterns", r"\bdelete\b"), ("classes", [1, 2]),
                                        ("classes", None), ("title_patterns", None)])
def test_a_scalar_sensitive_entry_is_refused_not_split_into_characters(section: str, key: str, value) -> None:
    # pack-ai-code-auditor-fc3054f3bf: `classes: deploy` became {'d','e','p','l','o','y'}, so the class
    # `deploy` silently left the list. pack-ai-code-auditor-228bdd982f: a bare `classes:` (null)
    # emptied it the same way, so null is refused too; `[]` says "none" on purpose.
    with pytest.raises(ValueError, match=f"{section}.{key}: must be a list of strings"):
        _load({section: {key: value}})


def test_an_empty_sensitive_entry_is_allowed_and_the_old_name_still_counts() -> None:
    c = _load({"sensitive": {"classes": [], "paths": [], "title_patterns": ["x"]}})
    assert c.sensitive_classes == frozenset() and c.sensitive_paths == () and len(c.sensitive_titles) == 1
    c = _load({"sensitive": {"paths": ["*a*"]}, "irreversible": {"paths": ["*b*"], "classes": ["deploy"]}})
    assert c.sensitive_paths == ("*a*", "*b*") and c.sensitive_classes == {"deploy"}


def test_a_class_keyed_pin_between_the_floor_and_merge_never_raises_the_whole_unit(caplog) -> None:
    """pack-ai-code-auditor-5ab026abb5: with the unit at report, a class-keyed `pr` pin raised one class; held
    unit-wide at `pr` it raised every class. It holds at the lowest rank, which only narrows."""
    with caplog.at_level("WARNING", logger="auditor.autonomy"):
        c = _load({"default": "report", "floor": "report", "ceiling": "merge",
                   "overrides": [{"repo": "x", "class": "style", "rank": "pr", "reason": "style fixes may open PRs"}]})
    assert [(o["repo"], o["rank"]) for o in c.overrides] == [("x", "report")]
    assert "class 'style'" in caplog.text


def test_corrupt_autonomy_state_is_not_read_as_empty(tmp_path: Path) -> None:
    # pack-ai-code-auditor-1688c2ecf8: a parse failure used to become {"units": {}} and the next save wiped it
    path = tmp_path / au.STATE_NAME
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        au.load_state(tmp_path)
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(TypeError, match="JSON object"):
        au.load_state(tmp_path)
    assert au.load_state(tmp_path / "missing") == {"units": {}}
    path.write_text(json.dumps({"units": {"a": {}}, "scopes": {"old": {}}}), encoding="utf-8")
    got = au.load_state(tmp_path)
    assert got["units"] == {"a": {}} and got["scopes"] == {"old": {}}


@pytest.mark.parametrize("units", [[], "x", None, 3])
def test_a_malformed_units_value_raises_instead_of_reading_as_empty(tmp_path: Path, units: object) -> None:
    # pack-ai-code-auditor-60048faa45: a present but non-dict `units` became {} and the next save wiped the file
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": units, "generated_at": "x"}), encoding="utf-8")
    with pytest.raises(TypeError, match="units"):
        au.load_state(tmp_path)


def test_a_state_from_before_ranks_still_loads_with_no_units(tmp_path: Path) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"scopes": {"old": {"level": "pr"}}}), encoding="utf-8")
    got = au.load_state(tmp_path)
    assert got["units"] == {} and got["scopes"] == {"old": {"level": "pr"}}


def test_pack_view_treats_infinite_line_as_zero() -> None:
    from auditor import trust_metrics as tm

    assert tm.pack_view({"work_item_id": "p-inf", "location": {"line": float("inf")}}).line == 0
    assert tm.pack_view({"work_item_id": "p-ninf", "location": {"line": float("-inf")}}).line == 0


def test_unit_metric_came_back_pack_id_wins_over_evidence() -> None:
    from auditor import trust_metrics as tm

    packs = [tm.pack_view({"work_item_id": "p1", "priority": {"severity": "LOW"}, "repo": {"name": "demo"}})]
    came_back = {"p1": {"pack": "wrong-pack", "kind": "reopened", "at": "2026-12-01T00:00:00+00:00"}}
    pr_rows = [{"url": "u1", "repo": "demo", "number": 1, "merged_at": "2026-12-01T00:00:00+00:00",
                "observed": True, "attribution": "unverified", "pack_ids": ["p1"]}]
    got = tm.unit_metric(packs, [], came_back, pr_rows)
    unit = next(iter(got.values()))
    assert unit["prs"][0]["came_back"][0]["pack"] == "p1"


@pytest.mark.parametrize("bad", [-1, -3, 2.5, "2", None, True])
def test_a_run_that_is_not_a_count_of_prs_is_refused_before_the_interval(bad: object) -> None:
    """pack-ai-code-auditor-e0f13f32fa: `if run` is truthy for a negative int, so the run went to
    `binomial.interval(0, -1)`, whose error said `need 0 <= k <= n and n > 0` without naming the nonsense argument;
    `interval(0, "2")` raised a bare TypeError from the comparison. A run is a count of PRs: only a non-negative
    integer is one. (The record's `run_bounds_harm_below`/`n_bounds_harm_below` in `compute` both come through
    here.)"""
    upper_bound = cast(Callable[[Any], float], au.upper_bound)  # the point is the argument the type checker forbids
    with pytest.raises(ValueError, match="run must be a non-negative integer"):
        upper_bound(bad)
    assert au.upper_bound(0) == 1.0  # no PR yet: nothing bounds the rate
    assert au.upper_bound(3) == pytest.approx(1 - 0.05 ** (1 / 3), abs=5e-4)  # 0 of 3: 63.2% at 95%
