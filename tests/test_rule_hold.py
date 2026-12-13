"""Rule holds (#639): a session that judges a scanner rule's finding a false positive holds that rule's other packs in
that repo for the rest of the night, and opens one rule-fix pack."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from auditor import pack_feedback, pack_loop, pack_preflight, rule_hold

RULE = "urllib-scheme-allowlist"
NIGHT1, NIGHT2 = "2026-12-08", "2026-12-09"
FIX = rule_hold.fix_pack_id("suite", RULE)


def _pack(out: Path, pid: str, *, repo: str = "r", rule: str = RULE, source: str = "suite",
          severity: str = "MEDIUM", title: str = "") -> dict:
    d = out / "agent_packs"
    d.mkdir(parents=True, exist_ok=True)
    prov = {"source": source, "detected_at": "2026-12-01T00:00:00+00:00"}
    if source in rule_hold.SCANNER_SOURCES:
        prov["finding_id"] = f"{source}:{rule}:pkg/m.py:{len(pid)}"
    (d / f"{pid}.yaml").write_text(yaml.safe_dump({
        "work_item_id": pid, "kind": "nightly", "status": "open", "repo": {"name": repo},
        "priority": {"severity": severity, "score": 0.5},
        "narrative": {"title": title or f"{rule}: a URL is opened without a scheme check"},
        "location": {"file_path": f"/home/x/mirrors/{repo}/pkg/m.py", "line": 11, "code_snippet": ""},
        "provenance": prov}))
    return {"id": pid, "repo": repo, "kind": "nightly", "status": "open", "severity": severity, "score": 0.5,
            "file_path": f"/home/x/mirrors/{repo}/pkg/m.py"}


def _set_status(out: Path, pid: str, status: str) -> None:
    p = out / "agent_packs" / f"{pid}.yaml"
    d = yaml.safe_load(p.read_text())
    d["status"] = status
    p.write_text(yaml.safe_dump(d))


@pytest.fixture
def loop(tmp_path, monkeypatch):
    """Packs in repos r and r2, checkouts for both, no mirrors; ``night(n, ids, judged)`` runs one pack-loop run on
    night *n* over *ids*, where the session on each id in *judged* ends wontfix with false_positive feedback (the
    feedback names some other rule: only the pack's provenance counts) and every other session resolves."""
    out = tmp_path / "out"
    entries = [
        _pack(out, "a"), _pack(out, "b"), _pack(out, "b2", severity="LOW"),
        _pack(out, "high", severity="HIGH"),           # HIGH+: never held
        _pack(out, "other-repo", repo="r2"),           # same rule, another repo
        _pack(out, "other-rule", rule="wildcard-cors"),  # another rule, same repo
        _pack(out, "llm", source="llm", title=f"{RULE} is wrong here"),  # not from a scanner rule
    ]
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))
    cos = {}
    for repo in ("r", "r2"):
        (tmp_path / repo / "pkg").mkdir(parents=True)
        (tmp_path / repo / "pyproject.toml").write_text("")
        cos[repo] = tmp_path / repo
    monkeypatch.setattr(pack_loop, "checkouts", lambda: cos)
    monkeypatch.setattr(pack_preflight, "mirror_paths", dict)

    def night(n: str, ids: list[str], judged: tuple[str, ...] = ()) -> tuple[pack_loop.Report, list[str]]:
        worked: list[str] = []

        def worker(pick, **_kw):
            started = datetime.now(UTC).isoformat()
            worked.append(pick.id)
            status = "resolved"
            if pick.id in judged:
                pack_feedback.record(out, pick.id, category="false_positive",
                                     message="wildcard-cors is the rule that is wrong here, not this one")
                status = "wontfix"
            _set_status(out, pick.id, status)
            return pack_loop.Outcome(pick=pick, started_at=started, cost_usd=0.3, status_after=status,
                                     result_line="RESULT: gave_up")

        rep = pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", limit=None, budget_usd=100,
                            per_pack_usd=5, ci=lambda *_a, **_k: [], worker=worker, ids=ids,
                            month_left=lambda: 100.0, report=pack_loop.Report(started_at=f"{n}T19:00:00+00:00"))
        return rep, worked

    return out, night


def test_after_one_false_positive_the_rules_other_packs_in_that_repo_wait_out_the_night(loop):
    out, night = loop
    rep, worked = night(NIGHT1, ["a"], judged=("a",))
    assert worked == ["a"]
    rest = ["b", "b2", "high", "other-repo", "other-rule", "llm"]
    rep, worked = night(NIGHT1, rest)
    held = {o.pick.id: o.preflight for o in rep.preflight}
    assert set(held) == {"b", "b2"}, held  # same rule, same repo, MEDIUM and below
    assert all(w.startswith(f"rule_held: a session tonight judged suite rule {RULE} a false positive in r")
               for w in held.values())
    assert worked == ["high", "other-repo", "other-rule", "llm"]  # HIGH+, another repo, another rule, not a scanner's
    for pid in ("b", "b2"):  # skipped, never closed: still open, with the reason on the pack
        assert yaml.safe_load((out / "agent_packs" / f"{pid}.yaml").read_text())["status"] == "open"
        fb = pack_feedback.for_pack(out, pid)
        assert fb[-1]["category"] == "other" and "rule_held" in fb[-1]["message"]
        assert "next night" in fb[-1]["message"]


def test_the_rule_fix_pack_is_created_once_and_names_every_false_positive(loop):
    out, night = loop
    night(NIGHT1, ["a"], judged=("a",))
    fix = yaml.safe_load((out / "agent_packs" / f"{FIX}.yaml").read_text())
    assert fix["kind"] == "rule_fix" and fix["status"] == "open" and fix["repo"]["name"] == "argus-ci"
    assert RULE in fix["narrative"]["title"] and "`a`" in fix["narrative"]["description"]
    assert fix["governance"]["related_findings"] == ["a"]
    assert "wildcard-cors" not in fix["narrative"]["title"]  # the rule is the pack's own, not the feedback's
    # a person claims it; a second false positive the same night and one on the next night add to it
    _set_status(out, FIX, "claimed")
    night(NIGHT1, ["other-repo"], judged=("other-repo",))
    night(NIGHT2, ["b"], judged=("b",))
    fixes = [p for p in (out / "agent_packs").glob("pack-rule-fix-*.yaml")]
    assert len(fixes) == 1
    fix = yaml.safe_load(fixes[0].read_text())
    assert fix["governance"]["related_findings"] == ["a", "other-repo", "b"]
    assert fix["status"] == "claimed"  # never reset by a new false positive
    index = json.loads((out / "agent_packs" / "INDEX.json").read_text())["packs"]
    assert [e["id"] for e in index].count(FIX) == 1
    # the unattended loop never works it, even open: a rule change needs a person and a harness-change
    _set_status(out, FIX, "open")
    index = [{**e, "status": "open"} if e["id"] == FIX else e for e in index]
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": index}))
    co = out / "co"
    co.mkdir()
    (co / "pyproject.toml").write_text("")
    picks, skipped = pack_loop.select(out, checkout_map={"argus-ci": co})
    assert FIX not in {p.id for p in picks}
    assert [s["why"] for s in skipped if s["id"] == FIX] == [
        "a class guard or rule fix: a guard or scanner-rule change needs a harness-change record and a person"]


def test_the_hold_is_gone_the_next_night(loop):
    out, night = loop
    night(NIGHT1, ["a"], judged=("a",))
    rep, _ = night(NIGHT1, ["b"])
    assert [o.pick.id for o in rep.preflight] == ["b"]
    rep, worked = night(NIGHT2, ["b", "b2"])
    assert rep.preflight == [] and worked == ["b", "b2"]
    assert (out / "pack_loop" / f"rule-holds-{NIGHT1}.jsonl").exists()
    assert not (out / "pack_loop" / f"rule-holds-{NIGHT2}.jsonl").exists()


def test_a_pack_not_from_a_scanner_rule_never_holds_anything(loop):
    out, night = loop
    night(NIGHT1, ["llm"], judged=("llm",))  # its title and feedback both name rules
    rep, worked = night(NIGHT1, ["a", "b", "other-rule"])
    assert rep.preflight == [] and worked == ["a", "b", "other-rule"]
    assert not list((out / "agent_packs").glob("pack-rule-fix-*.yaml"))
    assert not (out / "pack_loop" / f"rule-holds-{NIGHT1}.jsonl").exists()


def test_what_counts_as_judged_wrong(tmp_path):
    out = tmp_path
    _pack(out, "x")
    start = datetime.now(UTC).isoformat()
    assert rule_hold.judged_wrong(out, "x", started_at=start, status_after="resolved") == ""
    assert rule_hold.judged_wrong(out, "x", started_at=start, status_after="wontfix") == "wontfix"
    pack_feedback.record(out, "x", category="too_big", message="needs a design decision first")
    assert rule_hold.judged_wrong(out, "x", started_at=start, status_after="wontfix") == ""  # said why: not wrong
    pack_feedback.record(out, "x", category="false_positive", message="the scheme is checked two lines up")
    assert rule_hold.judged_wrong(out, "x", started_at=start, status_after="open") == "false_positive"
    later = datetime.now(UTC).isoformat()  # feedback from before the session isn't this session's verdict
    assert rule_hold.judged_wrong(out, "x", started_at=later, status_after="open") == ""


def test_a_pick_no_session_worked_or_closed_as_a_duplicate_holds_nothing(loop):
    out, night = loop
    hold_file = out / "pack_loop" / f"rule-holds-{NIGHT1}.jsonl"
    start = datetime.now(UTC).isoformat()
    pick = pack_loop.Pick(id="a", repo="r", severity="MEDIUM", score=0.5, status="open", checkout="")
    _set_status(out, "a", "wontfix")  # someone closed it between the pick and its session: the hand-off skips it
    for o in (pack_loop.Outcome(pick=pick, started_at=start, status_after="wontfix",
                                error="hand-off skipped it: status is wontfix"),
              pack_loop.Outcome(pick=pick, started_at=start, status_after="wontfix", limited=True, worktree="/wt")):
        pack_loop._hold_rule(out, NIGHT1, o)
    assert not hold_file.exists() and not list((out / "agent_packs").glob("pack-rule-fix-*.yaml"))
    p = out / "agent_packs" / "a.yaml"  # closed as another pack's duplicate: not a verdict on the rule
    p.write_text(yaml.safe_dump({**yaml.safe_load(p.read_text()), "governance": {"duplicate_of": "b"}}))
    assert rule_hold.after_session(out, NIGHT1, pack_id="a", started_at=start, status_after="wontfix") is None
    assert not hold_file.exists()
    rep, worked = night(NIGHT1, ["b", "b2"])
    assert rep.preflight == [] and worked == ["b", "b2"]


def test_the_hold_stands_when_the_rule_fix_pack_cant_be_written(loop, monkeypatch):
    out, night = loop

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(rule_hold, "ensure_fix_pack", broken)
    night(NIGHT1, ["a"], judged=("a",))
    rep, worked = night(NIGHT1, ["b"])
    assert [o.pick.id for o in rep.preflight] == ["b"] and worked == []
    assert rule_hold.holds(out, NIGHT1)[0]["fix_pack_was"] == "failed"


def test_a_pack_held_night_after_night_gets_one_note_not_one_a_night(loop):
    out, night = loop
    night(NIGHT1, ["a"], judged=("a",))
    night(NIGHT1, ["b2"])
    night(NIGHT2, ["b"], judged=("b",))  # another pack sets the hold the next night
    rep, _ = night(NIGHT2, ["b2"])
    assert [o.pick.id for o in rep.preflight] == ["b2"] and "(b)" in rep.preflight[0].preflight
    notes = [f for f in pack_feedback.for_pack(out, "b2") if f["agent"] == pack_preflight.AGENT]
    assert len(notes) == 1 and "rule_held" in notes[0]["message"]


@pytest.mark.parametrize("prov, want", [
    ({"source": "semgrep", "finding_id": "semgrep:python.x.y:a.py:3"}, ("semgrep", "python.x.y")),
    ({"source": "bandit", "finding_id": "bandit:B310:a.py:3"}, ("bandit", "B310")),
    ({"source": "suite", "finding_id": f"suite:{RULE}:a.py:3"}, ("suite", RULE)),
    ({"source": "llm", "finding_id": f"suite:{RULE}:a.py:3"}, ("", "")),       # not a scanner's pack
    ({"source": "semgrep", "finding_id": f"suite:{RULE}:a.py:3"}, ("", "")),  # id from another scanner
    ({"source": "semgrep"}, ("", "")),                                         # no recorded rule: never the title
])
def test_the_rule_comes_only_from_the_packs_provenance(prov, want):
    assert rule_hold.scanner_rule({"provenance": prov, "narrative": {"title": "python.x.y"}}) == want
