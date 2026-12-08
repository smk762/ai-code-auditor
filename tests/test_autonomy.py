"""Trust ranks (#546 task 4): the unit (agent × risk tier), earning on verified PRs, failing at any date, the ceiling,
predecessors, overrides, the sensitive list and the compat level."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
    base = {"ceiling": "merge", "earn": {"LOW": 3, "MEDIUM": 5, "HIGH": 8},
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
        came_back: tuple[dict, ...] = (), unproven: tuple[str, ...] = (), observed: bool = True) -> dict:
    return {"url": f"https://github.com/o/a/pull/{i}", "repo": "a", "number": i,
            "merged_at": (NOW - timedelta(days=days_ago)).isoformat(),
            "attribution": "verified" if verified else "unverified", "observed": observed, "packs": [f"p{i}"],
            "classes": ["ssrf"], "reverts": list(reverts), "fixes": [], "came_back": list(came_back),
            "unproven": list(unproven)}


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
    assert set(by_unit) == {"unknown/LOW"}
    got = au.compute(by_unit, cfg(), NOW)["unknown/LOW"]
    assert got["rank"] == "pr" and "no agent" in got["reason"]
    # even a row that says verified counts only under the agent the server credited
    rows[0].update(attribution="verified", verified_packs=["p0"])
    assert set(tm.unit_metric(packs, tm.resolution_events(packs), {}, rows)) == {f"{CC}/LOW", "unknown/LOW"}


def test_an_immature_pr_is_pending_and_unproven_prs_never_earn() -> None:
    prs = [_pr(1, days_ago=30), _pr(2, days_ago=20, unproven=("p2",)), _pr(3, days_ago=2)]
    got = au.compute(_units(prs), cfg(), NOW)[f"{CC}/LOW"]
    assert (got["run"], got["unproven"], got["pending"]) == (1, 1, 1)
    # unproven_breaks_run: the PR without evidence restarts the count
    got = au.compute(_units(prs), cfg(unproven_breaks_run=True), NOW)[f"{CC}/LOW"]
    assert got["run"] == 0 and "without validate_patch evidence" in got["last_break"]["why"] and got["failures"] == 0


def test_a_late_revert_breaks_the_run_and_demotes() -> None:
    """A revert landing long after the PR matured still fails it: the run restarts after it and merge drops to pr."""
    c = cfg()
    clean = [_pr(i, days_ago=60 - i) for i in range(5)]
    assert au.compute(_units(clean), c, NOW)[f"{CC}/LOW"]["rank"] == "merge"
    late = [*clean[:4], _pr(4, days_ago=56, reverts=("abc1234def",)), _pr(5, days_ago=40), _pr(6, days_ago=39)]
    got = au.compute(_units(late), c, NOW, prev={f"{CC}/LOW": {"rank": "merge", "since": "x"}})[f"{CC}/LOW"]
    assert (got["rank"], got["run"], got["failures"]) == ("pr", 2, 1)
    assert got["last_break"]["pr"].endswith("/pull/4") and got["last_break"]["why"].startswith("reverted")
    # the revert is found over the PR's whole life, not inside a window
    pr = {"merged_at": "2026-10-01T00:00:00+00:00", "number": 4, "slug": "o/a", "title": "Fix x", "merge_sha": "abc"}
    later = [("r1", "2026-12-15T00:00:00+00:00", 'Revert "Fix x"\n\nThis reverts commit abc.')]
    assert tm.classify_followups(pr, later)["reverts"] == ["r1"]


@pytest.mark.parametrize(("rule", "came_back", "breaks"), [
    ("linked_undisputed", {"source": "link", "kind": "regressed"}, True),
    ("linked_undisputed", {"source": "link", "kind": "disputed"}, False),
    ("linked_undisputed", {"source": "scan", "kind": "regressed"}, False),
    ("linked", {"source": "link", "kind": "disputed"}, True),
    ("linked", {"source": "pack", "kind": "regressed"}, False),
    ("any", {"source": "scan", "kind": "regressed"}, True),
    ("any", {"source": "link", "kind": "disputed"}, False),
])
def test_what_breaks_a_run_follows_recurrence_breaks(rule: str, came_back: dict, breaks: bool) -> None:
    prs = [_pr(1, days_ago=40, came_back=({"pack": "p1", "at": "2026-12-01T00:00:00+00:00", **came_back},)),
           _pr(2, days_ago=30)]
    got = au.compute(_units(prs), cfg(recurrence_breaks=rule), NOW)[f"{CC}/LOW"]
    assert (got["failures"], got["run"]) == ((1, 1) if breaks else (0, 2))


def test_the_ceiling_holds_and_shows_what_the_run_would_earn() -> None:
    got = au.compute(_units([_pr(i, days_ago=40 - i) for i in range(4)]), cfg(ceiling="pr"), NOW)[f"{CC}/LOW"]
    assert (got["rank"], got["eligible_for"]) == ("pr", "merge") and "ceiling" in got["reason"]


def test_one_agents_record_never_moves_another_agents_rank() -> None:
    by_unit = {**_units([_pr(i, days_ago=40 - i) for i in range(3)]),
               **_units([_pr(9, days_ago=40, reverts=("x",)), _pr(10, days_ago=39)], agent=CUR)}
    got = au.compute(by_unit, cfg(), NOW)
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

    assert (pack_loop.LOW_TRIAL_SEVERITIES, pack_loop.SONNET_SEVERITIES, pack_loop.OPUS_SEVERITIES) == tuple(
        risk.SEVERITIES[t] for t in risk.TIERS)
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
    failed = {**by_unit, **_units([_pr(20, days_ago=30, reverts=("x",))], agent=NEXT)}
    succ = au.compute(failed, c, NOW)[f"{NEXT}/LOW"]
    assert (succ["rank"], succ["provisional"]) == ("report", False)
    earned = {**by_unit, **_units([_pr(20 + i, days_ago=30 - i) for i in range(3)], agent=NEXT)}
    succ = au.compute(earned, c, NOW)[f"{NEXT}/LOW"]
    assert (succ["rank"], succ["provisional"]) == ("merge", False)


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
    for word in ("window_prs", "min_days_at_level", "thresholds", "'draft_pr'", "'ready_pr'", "class 'ssrf'",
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


@pytest.mark.parametrize("raw", [{"ceiling": "yolo"}, {"default": "merge", "ceiling": "pr"}, {"floor": "merge"},
                                 {"earn": {"LOW": 0}}, {"earn": {"LOW": True}}, {"earn": {"URGENT": 5}},
                                 {"mature_days": True}, {"mature_days": -1}, {"recurrence_breaks": "scan"},
                                 {"unproven_breaks_run": "no"}, {"sensitive": {"title_patterns": ["("]}},
                                 {"sensitive": {"globs": ["*x*"]}},
                                 {"overrides": [{"agent": "Cursor Agent", "rank": "report", "reason": "r"}]},
                                 {"overrides": [{"tier": "URGENT", "rank": "report", "reason": "r"}]},
                                 {"overrides": [{"level": "sometimes", "reason": "r"}]}])
def test_a_bad_config_is_refused(raw: dict) -> None:
    with pytest.raises(ValueError):
        _load(raw)


def test_the_checked_in_config_loads_with_the_ceiling_at_pr() -> None:
    c = au.load_config()
    assert (c.floor, c.default, c.ceiling, c.mature_days) == ("pr", "pr", "pr", 7)
    assert dict(c.earn) == {"LOW": 30, "MEDIUM": 60, "HIGH": 150}
    assert (c.recurrence_breaks, c.unproven_breaks_run, dict(c.predecessors)) == ("linked_undisputed", False, {})


def test_trust_metrics_names_agree_with_autonomys() -> None:
    assert (au.VERIFIED, au.TRUST_REPORT_NAME) == (tm.VERIFIED, tm.REPORT_NAME)
    assert tm.unit_key(CC, "LOW") == au.unit_key(CC, "LOW") == f"{CC}/LOW"
    assert tm.mature_days() == au.load_config().mature_days


def test_nothing_in_autonomy_reads_spend() -> None:
    """Cost never moves a rank: autonomy imports no spend, ledger, budget or limits module."""
    import ast

    tree = ast.parse(Path(au.__file__).read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert not [m for m in names if any(w in m for w in ("spend", "ledger", "budget", "cost", "limits", "usage"))]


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
