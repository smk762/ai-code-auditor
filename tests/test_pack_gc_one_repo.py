"""A one-repo GC pass (after each merge) parses only the packs its plan reads, and plans what a full load would."""
from __future__ import annotations

import inspect
import json
import re
from pathlib import Path

import pytest
import yaml

from auditor import pack_gc, yamlio
from auditor.agent_pack import index_path, pack_file_path, rebuild_index, update_pack_status
from auditor.agent_pack import load_pack as stored
from tests.test_pack_gc import CODE, CONTROLS, FIXED, NOW, FakeMirror, at, controls, scan, snippet

RULE = "python.sql-injection"
CALC, FIXED_FILE = "app/calc.py", "app/fixed.py"
FILES = {CALC: CODE, FIXED_FILE: FIXED, "docs/a.md": FIXED, "app/controls.py": controls(330),
         "fixtures/bad.py": CODE, "third_party/lib.py": CODE}
KEEPERS = {"resolved": "resolved", "obsolete": "obsolete", "open": "open", "claimed": "claimed"}


def put(out: Path, pid: str, *, kind: str = "nightly", status: str = "open", path: str = CALC, repo: str = "x",
        note: str = "", source: str = "llm", finding_id: str = "", seen: float = 1, **gov) -> str:
    """Write one pack file; the index is built by the caller."""
    dest = pack_file_path(out, pid)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(yaml.safe_dump({
        "work_item_id": pid, "kind": kind, "status": status, "repo": {"name": repo},
        "location": {"file_path": path, "line": 2, "code_snippet": snippet(1, CODE)},
        "narrative": {"title": f"title of {pid}"}, "governance": gov,
        "provenance": {"detected_at": at(seen).isoformat(), "source": source, "finding_id": finding_id},
        "status_history": [{"status": status, "note": note, "at": at(2).isoformat()}] if note else []}))
    return pid


#: rule -> the pack in repo x that it closes or reopens. File names are out of rule order on purpose.
CASES = {
    "file_gone": {"path": "gone.py"},
    "not_rescanned": {"path": FIXED_FILE},
    "code_changed": {"kind": "diff_audit", "path": "docs/a.md"},
    "expired": {"kind": "diff_audit", "seen": -24 * 60},
    "rule_excluded": {"source": "semgrep", "finding_id": f"semgrep:{RULE}:/m/x/{CALC}:2"},
    "path_excluded": {"path": "fixtures/bad.py"},
    "vendored": {"path": "third_party/lib.py"},
    "wontfix_file_gone": {"status": "wontfix", "path": "gone.py"},
    "wontfix_code_changed": {"status": "wontfix", "path": "docs/a.md"},
    "wontfix_reason_changed": {"status": "wontfix", "note": "False positive: controls.py:330 validates the value"},
    "keeper_closed": {"status": "wontfix", "duplicate_of": "keeper-resolved"},
}


@pytest.fixture
def world(tmp_path: Path, monkeypatch, memdb):
    """Repo x with a pack for every rule and packs no rule touches, repo y beside it, and fakes for the rest."""
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.setattr("auditor.static_tools.dropped_rules", lambda: {RULE: "noise"})
    monkeypatch.setattr(pack_gc, "path_excludes", lambda: {"x": ("fixtures/**",)})
    scans = [scan(f"s{i}", 10 * i, [("app/other.py", "something else", 1)]) for i in (1, 2, 3)]
    monkeypatch.setattr(pack_gc, "load_scans", lambda session: scans)
    out = tmp_path / "reports"
    for rule, kw in CASES.items():
        put(out, f"pack-{sum(map(ord, rule)) % 97:02}-{rule}", **kw)
    for name, status in KEEPERS.items():
        put(out, f"keeper-{name}", status=status)
        put(out, f"y-keeper-{name}", status=status, repo="y")
    for status in ("claimed", "in_progress", "unverified", "resolved", "obsolete"):
        put(out, f"x-{status}", status=status, path="gone.py")
    put(out, "y-open", repo="y", path="gone.py")
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors: []\n")
    fake = {r: FakeMirror(FILES, {"app/controls.py": at(5)}, old={"app/controls.py": CONTROLS}) for r in "xy"}

    def run(repo: str = "x", **kw):
        return pack_gc.run(out, repo=repo, mirrors_path=mirrors, mirror_overrides=fake, now=NOW,
                           **{"dry_run": True, **kw})

    def both(**kw) -> dict:
        """The narrowed pass's report, checked against the same pass over every pack (order included)."""
        narrowed = run(**kw)
        with monkeypatch.context() as m:
            m.setattr(pack_gc, "_load_repo_packs", lambda o, repo: pack_gc.load_packs(o))
            assert run(**kw) == narrowed
        return narrowed

    run.out, run.both = out, both
    rebuild_index(out)
    return run


@pytest.fixture
def parsed(monkeypatch) -> list[str]:
    """The id of every pack parsed, in order."""
    seen: list[str] = []
    real = yamlio.safe_load

    def counting(text):
        data = real(text)
        if isinstance(data, dict) and data.get("work_item_id"):
            seen.append(data["work_item_id"])
        return data

    monkeypatch.setattr(yamlio, "safe_load", counting)
    return seen


def closed(report: dict) -> dict[str, str]:
    return {c["pack_id"]: c["rule"] for c in report["closures"]}


def edit_index(out: Path, change) -> None:
    doc = json.loads(index_path(out).read_text())
    change(doc["packs"])
    index_path(out).write_text(json.dumps(doc))


# ── the same plan ────────────────────────────────────────────────────────────

def test_every_rule_plans_the_same_from_the_packs_the_index_picks(world) -> None:
    source = inspect.getsource(pack_gc._judge) + inspect.getsource(pack_gc._judge_wontfix)
    assert set(re.findall(r'close\("(\w+)"', source)) == set(CASES)  # a new rule needs a case here
    rep = world.both()
    assert {rule for rule in closed(rep).values()} == set(CASES)
    assert all(pid.endswith(rule) for pid, rule in closed(rep).items()) and rep["planned"] == len(CASES)
    order = [c["pack_id"] for c in rep["closures"]]
    assert order == sorted(order)  # file-name order, as the full load has it


@pytest.mark.parametrize("keeper, closes", [
    ("keeper-resolved", True), ("keeper-obsolete", True), ("keeper-open", False), ("keeper-claimed", False),
    ("y-keeper-resolved", True), ("y-keeper-obsolete", True), ("y-keeper-open", False), ("no-such-pack", False)])
def test_a_duplicate_follows_its_keeper_wherever_it_is(world, keeper: str, closes: bool) -> None:
    put(world.out, "dup", status="wontfix", path="gone.py", duplicate_of=keeper)
    rebuild_index(world.out)
    assert closed(world.both()).get("dup") == ("keeper_closed" if closes else None)


def test_the_hold_counts_the_same_packs(world) -> None:
    for i in range(12):
        put(world.out, f"mass-{i:02}", path="gone.py")
    rebuild_index(world.out)
    rep = world.both()
    assert re.match(r"would close 19 of 20 open packs", rep["held"]["x"])
    assert not any(pid.startswith("mass-") for pid in closed(rep))
    assert world.both(force=True)["planned"] == len(CASES) + 12


# ── what is parsed ───────────────────────────────────────────────────────────

def test_a_one_repo_pass_parses_the_same_files_however_many_others_there_are(world, parsed) -> None:
    world()
    first = sorted(parsed)
    want = {f"pack-{sum(map(ord, r)) % 97:02}-{r}" for r in CASES} | {"keeper-open", "keeper-resolved"}
    assert set(first) == want and len(first) == len(want)  # each once
    for i in range(30):
        put(world.out, f"more-y-{i}", repo="y")
        put(world.out, f"more-x-{i}", status="resolved")
    rebuild_index(world.out)
    parsed.clear()
    world()
    assert sorted(parsed) == first


def test_the_nightly_pass_still_loads_every_pack(world, parsed) -> None:
    index_path(world.out).write_text("not json")  # it doesn't ask the index
    rep = world(repo="")
    assert len(parsed) == len(list((world.out / "agent_packs").glob("*.yaml")))
    assert closed(rep)["y-open"] == "file_gone" and set(closed(rep).values()) == set(CASES)


# ── an index that can't be used, or is behind ────────────────────────────────

BROKEN = {
    "missing": lambda out: index_path(out).unlink(),
    "corrupt": lambda out: index_path(out).write_text('{"packs": ['),
    "wrong shape": lambda out: index_path(out).write_text('{"packs": null}'),
    "not a mapping": lambda out: index_path(out).write_text("[]"),
    "an entry without a status": lambda out: edit_index(out, lambda packs: [p.pop("status") for p in packs]),
    "a path outside the output dir": lambda out: edit_index(
        out, lambda packs: [p.update(path="../../elsewhere.yaml") for p in packs]),
    "an entry too few": lambda out: edit_index(out, lambda packs: packs.pop()),
    "a file too few": lambda out: pack_file_path(out, "y-open").unlink(),
}


@pytest.mark.parametrize("how", BROKEN)
def test_an_index_that_cannot_pick_the_packs_loads_them_all_and_says_why(world, parsed, caplog, how: str) -> None:
    BROKEN[how](world.out)
    n = len(list((world.out / "agent_packs").glob("*.yaml")))
    rep = world()
    assert len(set(parsed)) == n
    assert set(closed(rep).values()) == set(CASES)
    [said] = [r.getMessage() for r in caplog.records if "loading every pack for x" in r.getMessage()]
    if how == "an entry too few":
        assert f"lists {n - 1} packs and there are {n} files" in said


def test_a_stale_entry_never_closes_a_pack_and_only_delays_one(world) -> None:
    gone = next(p for p in closed(world()) if p.endswith("-file_gone") and "wontfix" not in p)

    def stale(packs: list[dict]) -> None:
        by_id = {p["id"]: p for p in packs}
        by_id["x-resolved"]["status"] = by_id["x-claimed"]["status"] = "open"  # the files say otherwise
        by_id["y-open"]["repo"] = "x"
        by_id[gone]["status"] = "claimed"  # its file is open
    edit_index(world.out, stale)
    rep = closed(world())
    assert not {"x-resolved", "x-claimed", "y-open", gone} & set(rep) and len(rep) == len(CASES) - 1
    assert closed(world(repo=""))[gone] == "file_gone"  # the nightly pass closes it


def test_a_keeper_is_judged_by_its_file_not_its_entry(world) -> None:
    def swap(packs: list[dict]) -> None:
        for p in packs:
            if p["id"] == "keeper-resolved":
                p["status"] = "claimed"
            if p["id"] == "keeper-open":
                p["status"] = "resolved"
    put(world.out, "dup", status="wontfix", duplicate_of="keeper-open")
    rebuild_index(world.out)
    edit_index(world.out, swap)
    rep = closed(world())
    assert "dup" not in rep and "keeper_closed" in rep.values()


def test_a_pack_claimed_between_planning_and_apply_is_left_alone(world, monkeypatch) -> None:
    real, claimed = pack_gc.apply, []

    def claim_first(out, closures, **kw):
        claimed.append(next(c.pack_id for c in closures if c.rule == "file_gone"))
        update_pack_status(out, claimed[0], "claimed", "agent A")
        return real(out, closures, **kw)

    monkeypatch.setattr(pack_gc, "apply", claim_first)
    rep = world(dry_run=False)
    assert rep["planned"] == len(CASES) and rep["closed"] == len(CASES) - 1
    assert stored(world.out, claimed[0])["status"] == "claimed"
    after = {c["pack_id"]: stored(world.out, c["pack_id"])["status"] for c in rep["closures"]}
    assert sorted(set(after.values())) == ["claimed", "obsolete", "open"]
