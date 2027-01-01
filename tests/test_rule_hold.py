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
MODEL = "claude-opus-5-5"
AGENT = pack_loop.agent_for(MODEL)  # what the session's own work token resolves to on the feedback route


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
                pack_feedback.record(out, pick.id, category="false_positive", agent=AGENT,
                                     message="wildcard-cors is the rule that is wrong here, not this one")
                status = "wontfix"
            _set_status(out, pick.id, status)
            return pack_loop.Outcome(pick=pick, started_at=started, model=MODEL, cost_usd=0.3, status_after=status,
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


def test_a_rule_fix_pack_id_is_unambiguous_so_two_rules_never_share_one_pack():
    """The id joins source and rule with ``-``, and rule names are kebab-case ("urllib-scheme-allowlist"): a source
    that could hold a hyphen itself would let two pairs spell one id (``night-scan``+``x`` and ``night``+``scan-x``
    both read "pack-rule-fix-night-scan-x"), so one rule's fix pack could be taken for another's. Sources the loop
    reads are hyphen-free and no one is a hyphen prefix of another, so the join splits only one way; anything else is
    refused rather than joined."""
    assert all("-" not in s for s in rule_hold.SCANNER_SOURCES)  # what makes the "-" join split one way
    assert not any(s != t and t.startswith(f"{s}-")
                   for s in rule_hold.SCANNER_SOURCES for t in rule_hold.SCANNER_SOURCES)
    rules = ("urllib-scheme-allowlist", "scan-x", "x", "")
    ids = {rule_hold.fix_pack_id(s, r) for s in rule_hold.SCANNER_SOURCES for r in rules}
    assert len(ids) == len(rule_hold.SCANNER_SOURCES) * len(rules)  # one id per (source, rule): no pair collides
    assert rule_hold.fix_pack_id("suite", RULE) == FIX
    for source, rule in (("night-scan", "x"), ("night", "scan-x")):
        with pytest.raises(ValueError, match="scanner source"):
            rule_hold.fix_pack_id(source, rule)


def test_the_judged_list_is_one_untrusted_block_in_the_rule_fix_description(loop):
    """why, repo and pack id in the list come from pack-loop session records (LLM output): the agent that reads the
    fix pack must see them as data in one block, the way every other agent-facing pack text is written (#272)."""
    out, night = loop
    night(NIGHT1, ["a"], judged=("a",))
    desc = yaml.safe_load((out / "agent_packs" / f"{FIX}.yaml").read_text())["narrative"]["description"]
    after = desc.split("**Judged false positive:**\n", 1)[1]
    assert after.startswith("```untrusted-repo-data\n")
    body, rest = after[len("```untrusted-repo-data\n"):].split("\n```", 1)
    assert "`a`" in body and "/audit/packs/a" in body
    assert "**Judged" not in body and "Fix the rule" in rest  # the block closes before the instructions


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
    # Written before the session: not a scanner pack, but the title names the rule pack "a" came from, in the
    # same repo. A hold on that text would skip "a". The session's own false_positive feedback names another rule.
    llm = yaml.safe_load((out / "agent_packs" / "llm.yaml").read_text())
    a = yaml.safe_load((out / "agent_packs" / "a.yaml").read_text())
    assert (out / "agent_packs" / "llm.yaml").is_file()
    assert llm["provenance"]["source"] == "llm" and rule_hold.scanner_rule(llm) == ("", "")
    assert rule_hold.scanner_rule(a) == ("suite", RULE) and a["repo"]["name"] == llm["repo"]["name"]
    assert RULE in llm["narrative"]["title"]
    rep, worked = night(NIGHT1, ["llm"], judged=("llm",))
    assert worked == ["llm"] and [o.pick.id for o in rep.outcomes] == ["llm"]
    assert rep.outcomes[0].status_after == "wontfix" and rep.preflight == []
    assert yaml.safe_load((out / "agent_packs" / "llm.yaml").read_text())["status"] == "wontfix"
    fb = pack_feedback.for_pack(out, "llm")
    assert fb[-1]["category"] == "false_positive" and fb[-1]["agent"] == AGENT
    assert "wildcard-cors" in fb[-1]["message"]  # feedback names a rule; only provenance may count
    # judged, and still no hold, before later sessions share this night (they must not be what erases one)
    assert not (out / "pack_loop" / f"rule-holds-{NIGHT1}.jsonl").exists()
    assert not list((out / "agent_packs").glob("pack-rule-fix-*.yaml"))
    rep, worked = night(NIGHT1, ["a", "b", "other-rule"])
    assert rep.preflight == [] and worked == ["a", "b", "other-rule"]
    assert not list((out / "agent_packs").glob("pack-rule-fix-*.yaml"))
    assert not (out / "pack_loop" / f"rule-holds-{NIGHT1}.jsonl").exists()


def test_what_counts_as_judged_wrong(tmp_path):
    """Only the session's own ``false_positive`` feedback, left during the session, is a verdict on the rule: a bare
    wontfix can mean "real but not worth it" (and the briefs ask for one on single harmless instances), and anyone
    else's feedback on the pack in that window is not the session's verdict."""
    out = tmp_path
    _pack(out, "x")
    start = datetime.now(UTC).isoformat()

    def judged(status: str = "wontfix", started: str = start) -> str:
        return rule_hold.judged_wrong(out, "x", started_at=started, status_after=status, agent=AGENT)

    assert judged("resolved") == ""
    assert judged("wontfix") == ""  # wontfix alone blames no rule
    pack_feedback.record(out, "x", category="false_positive", message="someone else thinks the rule is wrong",
                         agent="claude-code:claude-haiku-5.5")
    assert judged("wontfix") == ""  # another agent's feedback is not this session's verdict
    pack_feedback.record(out, "x", category="too_big", message="needs a design decision first", agent=AGENT)
    assert judged("wontfix") == ""  # said why: not wrong
    pack_feedback.record(out, "x", category="false_positive", message="the scheme is checked two lines up",
                         agent=AGENT)
    assert judged("wontfix") == "false_positive"
    assert judged("open") == "false_positive"  # feedback, then the claim released
    pack_feedback.record(out, "x", category="too_big", message="a person or another agent, after the verdict",
                         agent="claude-code:claude-haiku-5.5")
    assert judged("wontfix") == "false_positive"  # someone else's later entry doesn't cancel it
    assert judged("resolved") == ""  # it fixed the finding after all
    later = datetime.now(UTC).isoformat()  # feedback from before the session isn't this session's verdict
    assert judged("open", later) == ""
    assert rule_hold.judged_wrong(out, "x", started_at=start, status_after="wontfix", agent="") == ""


def test_a_hold_is_recorded_even_when_the_rule_fix_pack_cant_be_written(tmp_path, monkeypatch):
    out = tmp_path
    _pack(out, "x")
    start = datetime.now(UTC).isoformat()
    pack_feedback.record(out, "x", category="false_positive", message="the scheme is checked two lines up",
                         agent=AGENT)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(rule_hold, "ensure_fix_pack", boom)
    row = rule_hold.after_session(out, NIGHT1, pack_id="x", started_at=start, status_after="wontfix", agent=AGENT)
    assert row and row["fix_pack"] == FIX and row["fix_pack_was"] == "failed"
    assert [h["pack_id"] for h in rule_hold.holds(out, NIGHT1)] == ["x"]


def test_a_rule_fix_pack_with_a_malformed_entry_still_takes_new_false_positives(tmp_path):
    out = tmp_path
    rule_hold.ensure_fix_pack(out, "suite", RULE, {"pack_id": "a", "repo": "r", "why": "false_positive",
                                                   "at": "2026-12-08T19:00:00+00:00"})
    p = out / "agent_packs" / f"{FIX}.yaml"
    d = yaml.safe_load(p.read_text())
    d["governance"]["rule_fix"]["false_positives"][0] = {"pack_id": "a"}  # hand-edited: no repo, why or at
    p.write_text(yaml.safe_dump(d))
    _, happened = rule_hold.ensure_fix_pack(out, "suite", RULE, {"pack_id": "b", "repo": "r", "why": "false_positive",
                                                                 "at": "2026-12-09T19:00:00+00:00"})
    assert happened == "updated"
    assert yaml.safe_load(p.read_text())["governance"]["related_findings"] == ["a", "b"]


def test_a_rule_fix_pack_whose_stored_rule_fix_is_null_still_takes_a_false_positive(tmp_path):
    out = tmp_path
    rule_hold.ensure_fix_pack(out, "suite", RULE, {"pack_id": "a", "repo": "r", "why": "false_positive",
                                                   "at": "2026-12-08T19:00:00+00:00"})
    p = out / "agent_packs" / f"{FIX}.yaml"
    d = yaml.safe_load(p.read_text())
    d["governance"]["rule_fix"] = None  # hand-edited / half-written: the key is there, its value is null
    p.write_text(yaml.safe_dump(d))
    _, happened = rule_hold.ensure_fix_pack(out, "suite", RULE, {"pack_id": "b", "repo": "r", "why": "false_positive",
                                                                 "at": "2026-12-09T19:00:00+00:00"})
    assert happened == "updated"
    assert yaml.safe_load(p.read_text())["governance"]["related_findings"] == ["b"]


@pytest.mark.parametrize("closed", ["obsolete", "wontfix", "resolved"])
def test_a_closed_rule_fix_pack_keeps_its_status_when_a_new_false_positive_is_listed(tmp_path, closed):
    out = tmp_path
    fp = {"pack_id": "a", "repo": "r", "why": "false_positive", "at": "2026-12-08T19:00:00+00:00"}
    rule_hold.ensure_fix_pack(out, "suite", RULE, fp)
    _set_status(out, FIX, closed)
    p = out / "agent_packs" / f"{FIX}.yaml"
    d = yaml.safe_load(p.read_text())
    d["status_history"] = [{"status": closed, "note": "a person closed it", "at": "2026-12-08T20:00:00+00:00"}]
    d["status_note"] = "a person closed it"
    p.write_text(yaml.safe_dump(d))
    _, happened = rule_hold.ensure_fix_pack(out, "suite", RULE, {**fp, "pack_id": "b"})
    d = yaml.safe_load(p.read_text())
    assert happened == "updated" and d["status"] == closed and d["status_note"] == "a person closed it"
    assert [h.get("status") for h in d["status_history"]] == [closed]  # no "reported again" reopening
    assert d["governance"]["related_findings"] == ["a", "b"]


def test_a_pack_held_night_after_night_gets_one_note_not_one_a_night(loop):
    out, night = loop
    night(NIGHT1, ["a"], judged=("a",))
    night(NIGHT1, ["b2"])
    night(NIGHT2, ["b"], judged=("b",))  # another pack sets the hold the next night
    rep, _ = night(NIGHT2, ["b2"])
    assert [o.pick.id for o in rep.preflight] == ["b2"] and "(b, " in rep.preflight[0].preflight
    notes = [f for f in pack_feedback.for_pack(out, "b2") if f["agent"] == pack_preflight.AGENT]
    assert len(notes) == 1 and "rule_held" in notes[0]["message"]


def test_a_cut_off_row_in_the_hold_file_costs_only_itself(loop):
    out, night = loop
    night(NIGHT1, ["a"], judged=("a",))
    with (out / "pack_loop" / f"rule-holds-{NIGHT1}.jsonl").open("ab") as fh:
        fh.write(b'{"rule": "caf\xc3')  # an append cut mid-character
    assert [h["pack_id"] for h in rule_hold.holds(out, NIGHT1)] == ["a"]


@pytest.mark.parametrize("prov, want", [
    ({"source": "semgrep", "finding_id": "semgrep:python.x.y:a.py:3"}, ("semgrep", "python.x.y")),
    ({"source": "bandit", "finding_id": "bandit:B310:a.py:3"}, ("bandit", "B310")),
    ({"source": "suite", "finding_id": f"suite:{RULE}:a.py:3"}, ("suite", RULE)),
    ({"source": "llm", "finding_id": f"suite:{RULE}:a.py:3"}, ("", "")),       # not a scanner's pack
    ({"source": "semgrep", "finding_id": f"suite:{RULE}:a.py:3"}, ("", "")),  # id from another scanner
    ({"source": "semgrep"}, ("", "")),                                         # no recorded rule: never the title
    ({"source": "semgrep", "finding_id": "semgrep:unknown:a.py:3"}, ("", "")),  # the scanner gave no rule id
    ({"source": "bandit", "finding_id": "bandit:unknown:a.py:3"}, ("", "")),
])
def test_the_rule_comes_only_from_the_packs_provenance(prov, want):
    assert rule_hold.scanner_rule({"provenance": prov, "narrative": {"title": "python.x.y"}}) == want


def _held_at(out: Path, severities: list[str]) -> set[str]:
    """Which of a pack per severity (``c-<sev>``, same rule and repo as ``a``) pre-flight's rule hold reaches."""
    held = set()
    for sev in severities:
        _pack(out, f"c-{sev}", severity=sev)
        data = yaml.safe_load((out / "agent_packs" / f"c-{sev}.yaml").read_text())
        if rule_hold.held(out, NIGHT1, data):
            held.add(sev)
    return held


SEVS = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO", ""]


@pytest.mark.parametrize("judged, want", [
    ("HIGH", {"HIGH", "MEDIUM", "LOW", "INFO", ""}),  # a pack without a severity counts as MEDIUM
    ("CRITICAL", {"HIGH", "MEDIUM", "LOW", "INFO", ""}),  # never above the ceiling: CRITICAL always gets a session
    ("MEDIUM", {"MEDIUM", "LOW", "INFO", ""}),
    ("LOW", {"LOW", "INFO"}),
    ("", {"MEDIUM", "LOW", "INFO", ""}),  # a judged pack without a severity holds up to MEDIUM, as before
])
def test_a_verdict_holds_the_rules_packs_at_or_below_the_judged_packs_severity(loop, judged, want):
    out, night = loop
    _pack(out, "j", severity=judged)
    index = json.loads((out / "agent_packs" / "INDEX.json").read_text())
    index["packs"].append({"id": "j", "repo": "r", "kind": "nightly", "status": "open", "severity": judged or "LOW",
                           "score": 0.5, "file_path": "/home/x/mirrors/r/pkg/m.py"})
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps(index))
    night(NIGHT1, ["j"], judged=("j",))
    assert [h.get("severity") for h in rule_hold.holds(out, NIGHT1)] == [judged]  # from the server's pack
    assert _held_at(out, SEVS) == want


def test_the_most_severe_verdict_of_the_night_sets_the_bar(tmp_path):
    out = tmp_path
    row = {"source": "suite", "rule": RULE, "repo": "r"}
    rule_hold.record(out, NIGHT1, {**row, "pack_id": "low", "severity": "LOW"})
    assert _held_at(out, ["HIGH", "MEDIUM", "LOW"]) == {"LOW"}
    rule_hold.record(out, NIGHT1, {**row, "pack_id": "high", "severity": "HIGH"})
    assert _held_at(out, ["CRITICAL", "HIGH", "MEDIUM", "LOW"]) == {"HIGH", "MEDIUM", "LOW"}
    data = yaml.safe_load((out / "agent_packs" / "c-HIGH.yaml").read_text())
    assert "(high, judged at HIGH)" in rule_hold.held(out, NIGHT1, data)


def test_a_hold_row_written_before_rows_had_a_severity_holds_up_to_medium(tmp_path):
    out = tmp_path
    rule_hold.record(out, NIGHT1, {"night": NIGHT1, "source": "suite", "rule": RULE, "repo": "r", "pack_id": "old",
                                   "why": "false_positive", "at": f"{NIGHT1}T19:00:00+00:00", "fix_pack": FIX,
                                   "fix_pack_was": "created"})
    assert _held_at(out, SEVS) == {"MEDIUM", "LOW", "INFO", ""}
