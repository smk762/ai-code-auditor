"""Pack GC's ``rule_excluded`` rule: open packs from a semgrep rule now in config/semgrep_exclude.yaml close as
obsolete, a wontfix one is never reopened by ``wontfix_reason_changed``, and a rule taken off the list brings its
packs back on the next report."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from auditor import pack_gc, static_tools
from auditor import trust_metrics as tm
from auditor.agent_pack import emit_packs_from_findings, load_pack
from auditor.contracts import Finding

RULE = "python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query"
EXCLUDED = {RULE: "43 of 50 packs wontfix"}
T0 = datetime(2026, 12, 1, tzinfo=UTC)
CODE = ["def q(db, t):", "    db.execute(f'select * from {T}')", "    return 1", ""]
SNIP = "\n".join(f"{i:>5}| {ln}" for i, ln in enumerate(CODE, start=1))


def pack(pid: str, *, source: str = "semgrep", finding_id: str | None = None, title: str = RULE,
         kind: str = "diff_audit", status: str = "open", history: list | None = None,
         description: str = "") -> tm.PackView:
    fid = f"semgrep:{RULE}:/tmp/x/app/db.py:2" if finding_id is None else finding_id
    return tm.pack_view({
        "work_item_id": pid, "kind": kind, "status": status, "repo": {"name": "x"},
        "location": {"file_path": "app/db.py", "line": 2, "code_snippet": SNIP},
        "narrative": {"title": title, "description": description},
        "provenance": {"source": source, "finding_id": fid, "detected_at": T0.isoformat(), "run_id": "r0"},
        "status_history": history or []})


class FakeMirror(pack_gc.Mirror):
    def __init__(self, files: dict[str, list[str]], changes: dict[str, datetime] | None = None):
        self.path, self.ref = Path("/m"), "origin/dev"
        self._files, self._text = set(files), dict(files)
        self._changes = changes or {}

    def last_landed(self, path: str) -> datetime | None:
        return self._changes.get(path)

    def last_change(self, path: str) -> datetime | None:
        return self._changes.get(path)

    def lines(self, path: str) -> list[str] | None:
        return self._text.get(path)


MIRRORS = {"x": FakeMirror({"app/db.py": CODE, "app/schema.py": ["T = 'x'"]})}


def _plan(packs, excluded=EXCLUDED):
    return pack_gc.plan(packs, [], MIRRORS, now=T0 + timedelta(days=2), excluded=excluded)


def test_an_open_pack_from_an_excluded_rule_closes_with_the_rule_and_its_reason():
    p = _plan([pack("diff"), pack("nightly", kind="nightly"), pack("old", finding_id="")])
    by = {c.pack_id: c for c in p["closures"]}
    assert set(by) == {"diff", "nightly", "old"}
    assert all(c.rule == "rule_excluded" and c.to_status == "obsolete" for c in by.values())
    assert RULE in by["diff"].reason and "43 of 50 packs wontfix" in by["diff"].reason
    assert _plan([pack("diff")], excluded={})["closures"] == []  # the rule back on: nothing to close


def test_only_the_scanner_record_counts_and_worked_or_asked_packs_are_left_alone():
    packs = [
        pack("scanner-rule"),
        pack("llm-about-it", source="llm", finding_id="llm:1", title=f"Excluding {RULE} hides SQL injection",
             description=f"{RULE} is cut repo-wide"),
        pack("other-rule", finding_id="semgrep:python.lang.security.audit.formatted-sql-query:/x/app/db.py:2",
             title="python.lang.security.audit.formatted-sql-query", description=f"see {RULE}"),
        pack("asked", kind="ask"),
        pack("claimed", status="claimed"), pack("working", status="in_progress"), pack("fixing", status="unverified"),
    ]
    closures = _plan(packs)["closures"]
    assert [c.pack_id for c in closures] == ["scanner-rule"]
    assert closures[0].rule == "rule_excluded" and closures[0].to_status == "obsolete"


def test_a_wontfix_pack_from_an_excluded_rule_is_not_reopened_when_its_reason_changes():
    decided = [{"status": "wontfix", "at": (T0 + timedelta(hours=1)).isoformat(),
                "note": "false positive: only T from app/schema.py:1 is interpolated"}]
    mirrors = {"x": FakeMirror({"app/db.py": CODE, "app/schema.py": ["T = 'y'"]},
                               changes={"app/schema.py": T0 + timedelta(days=1)})}
    packs = [pack("excluded", status="wontfix", history=decided),
             pack("kept-rule", status="wontfix", history=decided, title="python.lang.security.audit.formatted-sql-query",
                  finding_id="semgrep:python.lang.security.audit.formatted-sql-query:/x/app/db.py:2")]
    p = pack_gc.plan(packs, [], mirrors, now=T0 + timedelta(days=2), excluded=EXCLUDED)
    assert [(c.pack_id, c.rule, c.to_status) for c in p["closures"]] == [("kept-rule", "wontfix_reason_changed", "open")]


def test_a_pack_closed_by_the_rule_comes_back_when_the_rule_is_reported_again(tmp_path):
    """Taking a rule off the list: the next scan that reports its finding re-emits the same pack, which reopens
    with a note naming gc (rule_excluded), the note gc.reopen_rate counts as this rule's false close."""
    out = tmp_path / "out"

    def f(line: int = 2) -> Finding:
        return Finding(id=f"semgrep:{RULE}:/m/x/app/db.py:{line}", type="code_quality", severity="HIGH", repo="x",
                       file_path="/m/x/app/db.py", line=line, title=RULE, description="d", evidence="e",
                       recommendation="r", source="semgrep")
    [first] = emit_packs_from_findings([f()], output_dir=out, kind="nightly", run_id="run-1")
    plan = pack_gc.plan(tm.load_packs(out), [], {}, now=T0, excluded=EXCLUDED)
    assert [c.rule for c in plan["closures"]] == ["rule_excluded"]
    assert pack_gc.apply(out, plan["closures"]) == 1
    data = load_pack(out, first.work_item_id)
    assert data["status"] == "obsolete" and data["status_note"].startswith("gc (rule_excluded)")
    assert data["governance"]["gc"]["rule"] == "rule_excluded"

    [back] = emit_packs_from_findings([f()], output_dir=out, kind="nightly", run_id="run-2")  # rule back on
    assert back.work_item_id == first.work_item_id
    data = load_pack(out, first.work_item_id)
    assert data["status"] == "open" and "reported again after pack GC closed it (rule_excluded)" in data["status_note"]
    gc = tm.gc_metric(tm.load_packs(out))
    assert gc["by_rule"]["rule_excluded"]["closed"] == 1 and gc["by_rule"]["rule_excluded"]["reopened"] == 1


def test_the_exclude_reasons_come_from_the_file(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    f = tmp_path / "x.yaml"
    f.write_text(f"rules:\n  - id: {RULE}\n    reason: noise on bound params\npaths: []\n")
    assert static_tools.semgrep_exclude_reasons(f) == {RULE: "noise on bound params"}
    monkeypatch.setenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", "a.b")
    assert static_tools.semgrep_exclude_reasons(f) == {"a.b": "excluded by AI_AUDIT_SEMGREP_EXCLUDE_RULES"}


def test_a_listed_rule_with_no_reason_is_blamed_on_the_config_not_the_env(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    f = tmp_path / "x.yaml"
    f.write_text(f"rules:\n  - id: {RULE}\n    reason: ''\npaths: []\n")
    assert static_tools.semgrep_exclude_reasons(f) == {RULE: "excluded by semgrep exclude config (no reason given)"}


# ── bandit: a test left out of the curated set (static_tools.BANDIT_LEFT_OUT) ────────────────────────────────────

B608_WHY = "0 of 88 packs was a real injection path"


def bandit_pack(pid: str, *, test: str = "B608", **kw) -> tm.PackView:
    kw.setdefault("finding_id", f"bandit:{test}:/tmp/x/app/db.py:2")
    return pack(pid, source="bandit", title=kw.pop("title", "hardcoded_sql_expressions"), **kw)


def test_an_open_pack_from_a_bandit_test_left_out_closes_naming_the_test_and_its_reason():
    p = _plan([bandit_pack("b608"), bandit_pack("b608-nightly", kind="nightly"), bandit_pack("b602", test="B602")],
              excluded={"B608": B608_WHY})
    assert [(c.pack_id, c.rule, c.to_status) for c in p["closures"]] == [("b608", "rule_excluded", "obsolete"),
                                                                          ("b608-nightly", "rule_excluded", "obsolete")]
    reason = p["closures"][0].reason
    assert reason.startswith("bandit test B608 is left out of the bandit tests the scans run") and B608_WHY in reason


def test_bandit_packs_worked_asked_resolved_or_only_quoting_the_test_are_left_alone():
    decided = [{"status": "wontfix", "at": (T0 + timedelta(hours=1)).isoformat(),
                "note": "false positive: only T from app/schema.py:1 is interpolated"}]
    mirrors = {"x": FakeMirror({"app/db.py": CODE, "app/schema.py": ["T = 'y'"]},
                               changes={"app/schema.py": T0 + timedelta(days=1)})}
    packs = [
        bandit_pack("asked", kind="ask"), bandit_pack("claimed", status="claimed"),
        bandit_pack("working", status="in_progress"), bandit_pack("fixing", status="unverified"),
        bandit_pack("fixed", status="resolved"),
        bandit_pack("no-id", finding_id=""),  # a bandit title is the test's name, never its id
        pack("llm", source="llm", finding_id="llm:1", title="B608 hides an injection", description="bandit B608"),
        bandit_pack("decided", status="wontfix", history=decided),  # the decision stands: never reopened
    ]
    p = pack_gc.plan(packs, [], mirrors, now=T0 + timedelta(days=2), excluded={"B608": B608_WHY})
    assert p["closures"] == []


def test_the_bandit_tests_left_out_are_the_ones_not_run(monkeypatch):
    monkeypatch.delenv("AI_AUDIT_BANDIT_TESTS", raising=False)
    monkeypatch.delenv("AI_AUDIT_SEMGREP_EXCLUDE_RULES", raising=False)
    left_out = static_tools.bandit_left_out()
    assert "B608" in left_out and "B608" not in static_tools.bandit_tests().split(",")
    assert static_tools.dropped_rules()["B608"] == static_tools.BANDIT_LEFT_OUT["B608"]
    assert RULE in static_tools.dropped_rules()  # and the semgrep excludes
    monkeypatch.setenv("AI_AUDIT_BANDIT_TESTS", "B602,B608")  # turned back on: its packs aren't closed
    assert "B608" not in static_tools.bandit_left_out() and "B608" not in static_tools.dropped_rules()


def test_every_mapped_bandit_test_is_run_or_left_out_with_a_reason():
    """The finding classes map each bandit test the scans may report; each one is either in the curated set or
    in BANDIT_LEFT_OUT with its reason, never both and never neither."""
    import yaml

    mapped = set(yaml.safe_load((Path(__file__).resolve().parent.parent / "config" / "finding_classes.yaml")
                                .read_text())["static_rules"]["bandit"])
    run = set(static_tools.DEFAULT_BANDIT_TESTS.split(","))
    left_out = set(static_tools.BANDIT_LEFT_OUT)
    assert not run & left_out and run | left_out == mapped
    assert all(len(why) > 20 for why in static_tools.BANDIT_LEFT_OUT.values())


def test_a_bandit_pack_closed_by_the_rule_comes_back_when_the_test_is_run_again(tmp_path):
    out = tmp_path / "out"
    f = Finding(id="bandit:B608:/m/x/app/db.py:2", type="security", severity="MEDIUM", repo="x",
                file_path="/m/x/app/db.py", line=2, title="hardcoded_sql_expressions", description="d", evidence="e",
                recommendation="r", source="bandit")
    [first] = emit_packs_from_findings([f], output_dir=out, kind="nightly", run_id="run-1")
    plan = pack_gc.plan(tm.load_packs(out), [], {}, now=T0, excluded={"B608": B608_WHY})
    assert pack_gc.apply(out, plan["closures"]) == 1
    assert load_pack(out, first.work_item_id)["status"] == "obsolete"
    [back] = emit_packs_from_findings([f], output_dir=out, kind="nightly", run_id="run-2")  # B608 run again
    data = load_pack(out, back.work_item_id)
    assert back.work_item_id == first.work_item_id and data["status"] == "open"
    assert "reported again after pack GC closed it (rule_excluded)" in data["status_note"]
