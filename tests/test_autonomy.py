"""Trust-gated autonomy (#61): promotion, demotion, per-agent scopes, the irreversible-action denylist."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from auditor import autonomy as au
from auditor import trust_metrics as tm

NOW = datetime(2026, 12, 20, tzinfo=UTC)
CC = "claude-code:claude-opus-5.5"
CUR = "cursor"
CLEAN = {"prs": 20, "packs": 30, "reverted": 0, "revert_rate": 0.0, "observed": 30, "regressed": 0,
         "recurrence_rate": 0.0, "no_tests": 0, "false_resolve_rate": 0.0, "unproven": 0}


def cfg(**kw) -> au.Config:
    base = {"irreversible": {"classes": ["secret_exposure", "fail_open"],
                             "paths": ["*migrations/*", "*auth*", "*.sql"],
                             "title_patterns": [r"\b(delete|drop|truncate)\b"]}}
    return _load(base | kw)


def _load(raw: dict) -> au.Config:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "autonomy.yaml"
        path.write_text(yaml.safe_dump(raw))
        return au.load_config(path)


# ── the nightly step ─────────────────────────────────────────────────────────

def test_promotion_needs_a_full_clean_window_evidence_and_a_month() -> None:
    c = cfg()
    month_ago = NOW - timedelta(days=31)
    assert au.step("draft_pr", month_ago, CLEAN, c, NOW, agent=CC)[0] == "ready_pr"
    level, why = au.step("draft_pr", month_ago, {**CLEAN, "prs": 19}, c, NOW, agent=CC)
    assert level == "draft_pr" and "19 of 20 mature agent PRs" in why
    level, why = au.step("draft_pr", month_ago, {**CLEAN, "unproven": 2}, c, NOW, agent=CC)
    assert level == "draft_pr" and "without evidence" in why
    level, why = au.step("draft_pr", NOW - timedelta(days=10), CLEAN, c, NOW, agent=CC)
    assert level == "draft_pr" and "10 of 30 days" in why


def test_nothing_is_promoted_past_the_ceiling() -> None:
    level, why = au.step("ready_pr", NOW - timedelta(days=90), CLEAN, cfg(), NOW, agent=CC)
    assert level == "ready_pr" and "ceiling" in why


@pytest.mark.parametrize("breach", [{"revert_rate": 0.05, "reverted": 1}, {"recurrence_rate": 0.06},
                                    {"false_resolve_rate": 0.1}])
def test_any_breach_demotes_one_level(breach: dict) -> None:
    level, why = au.step("ready_pr", NOW - timedelta(days=90), {**CLEAN, **breach}, cfg(), NOW, agent=CC)
    assert level == "draft_pr" and why.startswith("demoted")


def test_a_breach_never_demotes_below_the_floor_unless_configured() -> None:
    bad = {**CLEAN, "recurrence_rate": 0.25}
    level, why = au.step("draft_pr", NOW, bad, cfg(), NOW, agent=CC)
    assert level == "draft_pr" and "the floor" in why and "recurrence 25% > 5%" in why
    assert au.step("draft_pr", NOW, bad, cfg(floor="report"), NOW, agent=CC)[0] == "report"


def test_no_metrics_holds_the_level() -> None:
    level, why = au.step("draft_pr", NOW, None, cfg(), NOW, agent=CC)
    assert level == "draft_pr" and "0 of 20" in why


# ── refresh: state and history ───────────────────────────────────────────────

def test_refresh_moves_each_scope_one_step_and_appends_history(tmp_path: Path) -> None:
    c = cfg()
    report = {"by_scope": {f"a/ssrf/{CC}": CLEAN, f"a/unclassified/{CC}": {**CLEAN, "prs": 3}}}
    first = au.refresh(tmp_path, trust_report=report, cfg=c, now=NOW)
    assert {k: v["level"] for k, v in first["scopes"].items()} == {f"a/ssrf/{CC}": "draft_pr", f"a/unclassified/{CC}": "draft_pr"}
    later = NOW + timedelta(days=31)
    second = au.refresh(tmp_path, trust_report=report, cfg=c, now=later)
    assert second["scopes"][f"a/ssrf/{CC}"]["level"] == "ready_pr"
    assert second["scopes"][f"a/ssrf/{CC}"]["since"] == later.isoformat()
    assert second["scopes"][f"a/unclassified/{CC}"]["level"] == "draft_pr"
    # a scope the metrics no longer list keeps its level
    third = au.refresh(tmp_path, trust_report={"by_scope": {}}, cfg=c, now=later + timedelta(days=1))
    assert third["scopes"][f"a/ssrf/{CC}"]["level"] == "ready_pr"
    lines = [json.loads(x) for x in (tmp_path / au.HISTORY_NAME).read_text().splitlines()]
    assert len(lines) == 3 and lines[1]["changes"] == [
        {"scope": f"a/ssrf/{CC}", "from": "draft_pr", "to": "ready_pr", "reason": second["scopes"][f"a/ssrf/{CC}"]["reason"]}]


def test_lowering_the_ceiling_takes_effect_on_the_next_refresh(tmp_path: Path) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"scopes": {f"a/ssrf/{CC}": {"level": "ready_pr", "since": NOW.isoformat()}}}))
    st = au.refresh(tmp_path, trust_report={}, cfg=cfg(ceiling="draft_pr"), now=NOW)
    assert st["scopes"][f"a/ssrf/{CC}"]["level"] == "draft_pr"


def test_an_override_pins_a_scope(tmp_path: Path) -> None:
    c = cfg(overrides=[{"repo": "a", "class": "*", "level": "report", "reason": "release freeze"}])
    st = au.refresh(tmp_path, trust_report={"by_scope": {f"a/ssrf/{CC}": CLEAN}}, cfg=c, now=NOW)
    assert st["scopes"][f"a/ssrf/{CC}"]["level"] == "report"
    d = au.decide("a", "ssrf", agent=CC, output_dir=tmp_path, cfg=c)
    assert not d.may_open_pr and "release freeze" in d.reason


def test_refresh_quietly_keeps_yesterdays_levels_on_a_bad_config(tmp_path: Path, monkeypatch) -> None:
    bad = tmp_path / "autonomy.yaml"
    bad.write_text("ceiling: yolo\n")
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(bad))
    assert "error" in au.refresh_quietly(tmp_path)
    assert not (tmp_path / au.STATE_NAME).exists()


# ── decide: what the conductor asks ──────────────────────────────────────────

def test_an_unmeasured_scope_gets_the_default(tmp_path: Path) -> None:
    d = au.decide("a", "", agent=CC, output_dir=tmp_path, cfg=cfg())
    assert (d.level, d.scope, d.draft, d.may_open_pr) == ("draft_pr", f"a/unclassified/{CC}", True, True)
    assert au.decide("a", "", output_dir=tmp_path, cfg=cfg()).scope == "a/unclassified/unknown"


@pytest.mark.parametrize(("cls", "path", "title"), [
    ("secret_exposure", "app/x.py", "t"),
    ("ssrf", "app/migrations/0004_drop.py", "t"),
    ("ssrf", "src/svc/auth/tokens.py", "t"),
    ("ssrf", "schema.SQL", "t"),
    ("ssrf", "app/x.py", "Delete stale rows on startup"),
])
def test_irreversible_changes_never_go_above_draft_pr(tmp_path: Path, cls: str, path: str, title: str) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"scopes": {f"a/{cls}/{CC}": {"level": "ready_pr"}}}))
    c = cfg(ceiling="auto_merge")
    d = au.decide("a", cls, agent=CC, paths=[path], title=title, output_dir=tmp_path, cfg=c)
    assert d.level == "draft_pr" and d.irreversible and d.reason.startswith("irreversible")


def test_a_reversible_change_gets_the_scope_level(tmp_path: Path) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"scopes": {f"a/ssrf/{CC}": {"level": "ready_pr", "reason": "promoted"}}}))
    d = au.decide("a", "ssrf", agent=CC, paths=["app/client.py"], title="Pin outbound hosts", output_dir=tmp_path, cfg=cfg())
    assert (d.level, d.draft, d.irreversible) == ("ready_pr", False, False)


@pytest.mark.parametrize("raw", [{"ceiling": "yolo"}, {"default": "ready_pr", "ceiling": "draft_pr"},
                                 {"floor": "ready_pr"}, {"thresholds": {"revert_rate": 2}},
                                 {"thresholds": {"speed": 0.1}}, {"overrides": [{"repo": "a", "level": "report"}]},
                                 {"irreversible": {"title_patterns": ["("]}},
                                 {"overrides": [{"repo": "a", "agent": "Cursor Agent", "level": "report", "reason": "r"}]},
                                 # pack-ai-code-auditor-93a037a1cc: a YAML boolean is an int to isinstance, so
                                 # `revert_rate: true` loaded as 1.0 and `window_prs: false` as no window at all
                                 {"thresholds": {"revert_rate": True}}, {"window_prs": False},
                                 {"min_days_at_level": True}])
def test_a_bad_config_is_refused(raw: dict) -> None:
    with pytest.raises(ValueError):
        _load(raw)


def test_the_checked_in_config_loads() -> None:
    c = au.load_config()
    assert (c.floor, c.default, c.ceiling, c.window_prs) == ("draft_pr", "draft_pr", "ready_pr", 20)
    assert {"secret_exposure", "fail_open"} <= c.irreversible_classes


# ── the trust metrics it promotes on ─────────────────────────────────────────

def _pack(pid: str, repo: str, cls: str, note: str) -> tm.PackView:
    return tm.PackView(id=pid, kind="finding", repo=repo, path="x.py", line=1, title=pid, status="resolved",
                       detected_at=None, run_id="r", finding_class=cls,
                       history=[{"status": "resolved", "note": note, "at": "2026-11-01T00:00:00+00:00"}])


def test_scope_metric_counts_each_class_over_its_mature_prs() -> None:
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    packs = [_pack("p1", "a", "ssrf", ok), _pack("p2", "a", "ssrf", "validate_patch passed (repo=a, tool=lint_only)"),
             _pack("p3", "a", "", ok), _pack("p4", "a", "ssrf", "fixed by hand")]
    events = tm.resolution_events(packs)
    rows = [
        {"merged_at": "2026-11-02", "mature": True, "observed": True, "reverts": ["x"], "pack_ids": ["p1", "p3"],
         "agent": CC, "attribution": "verified", "verified_packs": ["p1", "p3"]},
        {"merged_at": "2026-11-03", "mature": True, "observed": True, "reverts": [], "pack_ids": ["p2", "p4"],
         "agent": CC, "attribution": "verified", "verified_packs": ["p2", "p4"]},
        {"merged_at": "2026-11-20", "mature": False, "observed": True, "reverts": [], "pack_ids": ["p1"],
         "agent": CC, "attribution": "verified", "verified_packs": ["p1"]},
    ]
    out = tm.scope_metric(packs, events, {"p1": "regressed", "p2": "held", "p3": "held"}, rows)
    s = out[f"a/ssrf/{CC}"]
    assert (s["prs"], s["packs"], s["reverted"], s["revert_rate"]) == (2, 3, 1, 0.5)
    assert (s["observed"], s["regressed"], s["no_tests"], s["unproven"]) == (2, 1, 1, 2)
    assert out[f"a/unclassified/{CC}"]["prs"] == 1 and out[f"a/unclassified/{CC}"]["packs"] == 1


def test_scope_window_keeps_the_latest_prs() -> None:
    packs = [_pack(f"p{i}", "a", "ssrf", "validate_patch passed (repo=a, tool=pytest, evidence=tests)") for i in range(25)]
    rows = [{"merged_at": f"2026-11-{i + 1:02d}", "mature": True, "observed": True, "reverts": ["r"] if i < 5 else [],
             "pack_ids": [f"p{i}"], "agent": CC, "attribution": "verified", "verified_packs": [f"p{i}"]} for i in range(25)]
    s = tm.scope_metric(packs, tm.resolution_events(packs), {}, rows)[f"a/ssrf/{CC}"]
    assert s["prs"] == 20 and s["reverted"] == 0 and s["oldest_merged_at"] == "2026-11-06"


# ── per-agent scopes ─────────────────────────────────────────────────────────

def test_one_agents_record_never_moves_another_agents_level(tmp_path: Path) -> None:
    """A Cursor revert demotes Cursor's scope only, and Claude's clean window promotes Claude's only."""
    c = cfg()
    start = {"scopes": {f"a/ssrf/{CC}": {"level": "draft_pr", "since": (NOW - timedelta(days=40)).isoformat()},
                        f"a/ssrf/{CUR}": {"level": "ready_pr", "since": (NOW - timedelta(days=40)).isoformat()}}}
    (tmp_path / au.STATE_NAME).write_text(json.dumps(start))
    report = {"by_scope": {f"a/ssrf/{CC}": CLEAN, f"a/ssrf/{CUR}": {**CLEAN, "reverted": 1, "revert_rate": 0.05}}}
    st = au.refresh(tmp_path, trust_report=report, cfg=c, now=NOW)
    assert st["scopes"][f"a/ssrf/{CC}"]["level"] == "ready_pr"
    assert st["scopes"][f"a/ssrf/{CUR}"]["level"] == "draft_pr"
    assert au.decide("a", "ssrf", agent=CC, paths=["x.py"], output_dir=tmp_path, cfg=c).level == "ready_pr"
    assert au.decide("a", "ssrf", agent=CUR, paths=["x.py"], output_dir=tmp_path, cfg=c).level == "draft_pr"
    # an agent with no record of its own gets the default, whoever else earned the scope
    assert au.decide("a", "ssrf", agent="antigravity:gemini-3.1-pro", paths=["x.py"], output_dir=tmp_path,
                     cfg=c).level == "draft_pr"


def test_prs_that_name_no_agent_earn_no_autonomy(tmp_path: Path) -> None:
    level, why = au.step("draft_pr", NOW - timedelta(days=90), CLEAN, cfg(), NOW, agent="")
    assert level == "draft_pr" and "credited to no agent" in why
    st = au.refresh(tmp_path, trust_report={"by_scope": {"a/ssrf/unknown": CLEAN}}, cfg=cfg(),
                    now=NOW + timedelta(days=90))
    st = au.refresh(tmp_path, trust_report={"by_scope": {"a/ssrf/unknown": CLEAN}}, cfg=cfg(),
                    now=NOW + timedelta(days=180))
    assert st["scopes"]["a/ssrf/unknown"]["level"] == "draft_pr"
    # an unknown agent still demotes: a breach is a signal whoever made it
    assert au.step("ready_pr", NOW, {**CLEAN, "recurrence_rate": 0.5}, cfg(), NOW, agent="")[0] == "draft_pr"
    # a malformed agent id is the unknown agent, never a scope of its own
    assert au.decide("a", "ssrf", agent="Not An/Id", output_dir=tmp_path, cfg=cfg()).scope == "a/ssrf/unknown"


def test_a_scope_from_before_per_agent_scopes_is_retired(tmp_path: Path) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"scopes": {"a/ssrf": {"level": "ready_pr"}}}))
    st = au.refresh(tmp_path, trust_report={"by_scope": {f"a/ssrf/{CC}": CLEAN}}, cfg=cfg(), now=NOW)
    assert set(st["scopes"]) == {f"a/ssrf/{CC}"} and st["scopes"][f"a/ssrf/{CC}"]["level"] == "draft_pr"
    line = json.loads((tmp_path / au.HISTORY_NAME).read_text().splitlines()[-1])
    assert {"scope": "a/ssrf", "from": "ready_pr", "to": None, "reason": "retired: scopes are per agent now"} \
        in line["changes"]


def test_the_most_specific_override_wins(tmp_path: Path) -> None:
    c = cfg(overrides=[{"repo": "a", "level": "report", "reason": "repo freeze"},
                       {"repo": "a", "agent": CUR, "level": "draft_pr", "reason": "cursor trial"},
                       {"repo": "a", "class": "ssrf", "agent": CUR, "level": "report", "reason": "cursor ssrf"}])
    assert au.decide("a", "ssrf", agent=CC, output_dir=tmp_path, cfg=c).reason == "pinned: repo freeze"
    assert au.decide("a", "xss", agent=CUR, output_dir=tmp_path, cfg=c).reason == "pinned: cursor trial"
    assert au.decide("a", "ssrf", agent=CUR, output_dir=tmp_path, cfg=c).reason == "pinned: cursor ssrf"


def test_scope_metric_splits_by_agent_and_unattributed_prs_are_unknown() -> None:
    ok = "validate_patch passed (repo=a, tool=pytest, evidence=repro)"
    packs = [_pack("p1", "a", "ssrf", ok), _pack("p2", "a", "ssrf", ok), _pack("p3", "a", "ssrf", ok)]
    rows = [
        {"merged_at": "2026-11-02", "mature": True, "observed": True, "reverts": ["x"], "pack_ids": ["p1"],
         "agent": CUR, "attribution": "verified", "verified_packs": ["p1"]},
        {"merged_at": "2026-11-03", "mature": True, "observed": True, "reverts": [], "pack_ids": ["p2"],
         "agent": CC, "attribution": "verified", "verified_packs": ["p2"]},
        {"merged_at": "2026-11-04", "mature": True, "observed": True, "reverts": [], "pack_ids": ["p3"]},
    ]
    out = tm.scope_metric(packs, tm.resolution_events(packs), {}, rows)
    assert (out[f"a/ssrf/{CUR}"]["prs"], out[f"a/ssrf/{CUR}"]["reverted"]) == (1, 1)
    assert (out[f"a/ssrf/{CC}"]["prs"], out[f"a/ssrf/{CC}"]["reverted"]) == (1, 0)
    assert out["a/ssrf/unknown"]["prs"] == 1
    assert set(out) == {f"a/ssrf/{CUR}", f"a/ssrf/{CC}", "a/ssrf/unknown"}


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
    cfg = au.load_config(Path(__file__).resolve().parents[1] / "config" / "autonomy.yaml")
    assert bool(au.irreversible_reason(cfg, "", [], title)) is hit, title


@pytest.mark.parametrize("key, value", [("classes", "deploy"), ("paths", "*auth*"),
                                        ("title_patterns", r"\bdelete\b"), ("classes", [1, 2]),
                                        ("classes", None), ("title_patterns", None)])
def test_a_scalar_irreversible_entry_is_refused_not_split_into_characters(key: str, value) -> None:
    # pack-ai-code-auditor-fc3054f3bf: `classes: deploy` became {'d','e','p','l','o','y'}, so the class
    # `deploy` silently left the irreversible floor. pack-ai-code-auditor-228bdd982f: a bare `classes:` (null)
    # emptied it the same way, so null is refused too; `[]` says "none" on purpose.
    with pytest.raises(ValueError, match=f"irreversible.{key}: must be a list of strings"):
        _load({"irreversible": {key: value}})


def test_an_empty_irreversible_entry_is_still_allowed() -> None:
    c = _load({"irreversible": {"classes": [], "paths": [], "title_patterns": ["x"]}})
    assert c.irreversible_classes == frozenset() and c.irreversible_paths == () and len(c.irreversible_titles) == 1
