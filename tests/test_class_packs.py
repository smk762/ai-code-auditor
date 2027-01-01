"""Class packs (#54): threshold, idempotent emit, guard proof, child closure rules, the gate."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import class_packs as cp
from auditor import trust_eval
from auditor.agent_pack import AgentCodingPack, build_pack_bundle, load_pack, packs_dir, rebuild_index, write_pack
from auditor.trust_metrics import PackView, Scan


def child(out: Path, pid: str, cls: str = "ssrf", repo: str = "r1", *, status: str = "open", kind: str = "nightly",
          path: str = "app/a.py", line: int = 10, title: str = "", snippet: str = "") -> None:
    d = packs_dir(out)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{pid}.yaml").write_text(json.dumps({
        "work_item_id": pid, "kind": kind, "status": status, "priority": {"severity": "HIGH", "score": 0.7},
        "repo": {"name": repo}, "location": {"file_path": path, "line": line, "code_snippet": snippet},
        "narrative": {"title": title or f"{pid} lets the caller pick the URL"},
        "governance": {"finding_class": {"id": cls, "guard": "helper"}} if cls else {}}))


def gov(out: Path, pid: str) -> dict:
    return (load_pack(out, pid) or {}).get("governance") or {}


# ── emission ─────────────────────────────────────────────────────────────────

def test_threshold_one_repo_needs_five(tmp_path: Path) -> None:
    for i in range(4):
        child(tmp_path, f"p{i}")
    assert cp.emit(tmp_path)["class_packs"] == []
    child(tmp_path, "p4")
    assert cp.emit(tmp_path)["class_packs"] == ["pack-class-ssrf"]


def test_two_repos_qualify_with_any_count_and_unguarded_classes_never_do(tmp_path: Path) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    for i in range(6):
        child(tmp_path, f"x{i}", cls="race_condition")  # guard: none
    child(tmp_path, "closed", repo="r3", status="resolved")
    rep = cp.emit(tmp_path)
    assert rep["class_packs"] == ["pack-class-ssrf"] and rep["linked"] == 2
    g = gov(tmp_path, "pack-class-ssrf")
    assert g["children"] == ["a", "b"] and g["class_id"] == "ssrf" and g["guard_type"] == "helper"
    assert gov(tmp_path, "a")["class_parent"] == "pack-class-ssrf" and "class_parent" not in gov(tmp_path, "x0")
    assert "class_parent" not in gov(tmp_path, "closed")


def test_children_without_a_repo_are_not_a_phantom_repo(tmp_path: Path) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="")
    assert not cp.qualifies([{"repo": {"name": "r1"}}, {"repo": {}}], min_instances=5, min_repos=2)
    assert cp.emit(tmp_path)["class_packs"] == []


def _instances_by_repo(data: dict) -> str:
    return next(ln for ln in data["narrative"]["description"].splitlines()
                if ln.startswith("**Open instances by repo:**"))


def test_repo_less_children_are_not_counted_as_a_repo_named_empty(tmp_path: Path) -> None:
    """Nightly emit reads child packs; a missing repo.name must not be a repo in the class pack."""
    child(tmp_path, "named", repo="alpha")
    for i in range(3):
        child(tmp_path, f"bare{i}", repo="")
    # scanner output that never set repo at all, not only an empty name
    (packs_dir(tmp_path) / "norepo.yaml").write_text(json.dumps({
        "work_item_id": "norepo", "kind": "nightly", "status": "open",
        "priority": {"severity": "HIGH", "score": 0.7},
        "location": {"file_path": "app/a.py", "line": 10},
        "narrative": {"title": "norepo lets the caller pick the URL"},
        "governance": {"finding_class": {"id": "ssrf", "guard": "helper"}},
    }))
    assert cp.emit(tmp_path)["class_packs"] == ["pack-class-ssrf"]
    data = load_pack(tmp_path, "pack-class-ssrf")
    assert data["repo"]["name"] == "alpha"  # the empty group is larger, but it is not a repo
    assert data["impact"]["impacted_repos"] == ["alpha"]
    assert data["governance"]["children_by_repo"] == {"alpha": 1}
    assert "in 1 repos" in data["narrative"]["title"]
    assert _instances_by_repo(data) == "**Open instances by repo:** alpha 1"
    assert "" not in data["governance"]["children_by_repo"]


def test_a_class_pack_with_no_named_repo_falls_back_to_ecosystem(tmp_path: Path) -> None:
    for i in range(5):
        child(tmp_path, f"none{i}", repo="")
    assert cp.emit(tmp_path)["class_packs"] == ["pack-class-ssrf"]
    data = load_pack(tmp_path, "pack-class-ssrf")
    assert data["repo"]["name"] == "ecosystem"
    assert data["impact"]["impacted_repos"] == []
    assert data["governance"]["children_by_repo"] == {}
    assert "in 0 repos" in data["narrative"]["title"]
    assert _instances_by_repo(data) == "**Open instances by repo:** "


def test_explicit_zero_thresholds_are_honoured(tmp_path: Path, monkeypatch, set_limits) -> None:
    set_limits({"class_packs.min_instances": 50})
    child(tmp_path, "a", repo="r1")
    assert cp.emit(tmp_path)["class_packs"] == []
    assert cp.emit(tmp_path, min_instances=0)["class_packs"] == ["pack-class-ssrf"]


def test_re_emit_is_idempotent_and_keeps_guards_and_status(tmp_path: Path) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    cp.emit(tmp_path)
    cp.record_guard(tmp_path, "pack-class-ssrf", repo="r1", commit="abcdef1000000000000000000000000000000000", proof_test="tests/test_g.py",
                    fixtures=["tests/fx/bad.py"])
    f = packs_dir(tmp_path) / "pack-class-ssrf.yaml"
    before = f.read_text()
    again = cp.emit(tmp_path)
    assert again["linked"] == 0 and f.read_text() == before          # nothing rewritten
    child(tmp_path, "c", repo="r3")
    cp.emit(tmp_path)
    data = load_pack(tmp_path, "pack-class-ssrf")
    assert data["status"] == "in_progress" and "r1" in data["governance"]["class_guard"]  # survives a change
    assert data["governance"]["children"] == ["a", "b", "c"]


def test_child_that_changes_class_is_unlinked(tmp_path: Path) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    cp.emit(tmp_path)
    from auditor.agent_pack import AgentCodingPack, write_pack

    p = AgentCodingPack.from_dict(load_pack(tmp_path, "b"))
    p.governance.pop("finding_class")       # the classifier dropped it; the link is still there
    write_pack(p, tmp_path, preserve_status=False)
    assert cp.emit(tmp_path)["unlinked"] == 1 and "class_parent" not in gov(tmp_path, "b")


def _during_emit(monkeypatch, change) -> None:
    """Run *change* once, after emit has read every pack and before it writes any."""
    real, done = cp.child_class, []

    def child_class(data):  # first called to group the packs once they are all read
        if not done:
            done.append(True)
            change()
        return real(data)

    monkeypatch.setattr(cp, "child_class", child_class)


def test_a_status_set_while_emit_runs_is_kept(tmp_path: Path, monkeypatch) -> None:
    from auditor.agent_pack import update_pack_status

    for pid, repo in (("a", "r1"), ("b", "r2"), ("c", "r3")):
        child(tmp_path, pid, repo=repo)
    rebuild_index(tmp_path)

    def change() -> None:
        update_pack_status(tmp_path, "a", "claimed", "mine")
        update_pack_status(tmp_path, "b", "wontfix", "not a bug: the URL is a constant")

    _during_emit(monkeypatch, change)
    assert cp.emit(tmp_path)["linked"] == 2  # a and c; b closed meanwhile, so it gets no new link
    a, b = load_pack(tmp_path, "a"), load_pack(tmp_path, "b")
    assert (a["status"], a["status_note"], len(a["status_history"])) == ("claimed", "mine", 1)
    assert a["governance"]["class_parent"] == "pack-class-ssrf"
    assert b["status"] == "wontfix" and "class_parent" not in b["governance"]
    index = json.loads((packs_dir(tmp_path) / "INDEX.json").read_text())
    assert {e["id"]: e["status"] for e in index["packs"]} == {
        "a": "claimed", "b": "wontfix", "c": "open", "pack-class-ssrf": "open"}


def test_a_guard_or_exemption_recorded_while_emit_runs_is_kept(tmp_path: Path, monkeypatch) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    cp.emit(tmp_path)
    child(tmp_path, "c", repo="r3")  # a new instance, so the class pack is written again

    def change() -> None:
        cp.record_guard(tmp_path, "pack-class-ssrf", repo="r1", commit="a" * 40, proof_test="tests/test_g.py",
                        fixtures=["tests/fx/bad.py"])
        cp.record_exemption(tmp_path, "pack-class-ssrf", repo="r2", reason="its only caller passes a constant URL")

    _during_emit(monkeypatch, change)
    cp.emit(tmp_path)
    g = gov(tmp_path, "pack-class-ssrf")
    assert g["children"] == ["a", "b", "c"]
    assert set(g["class_guard"]) == {"r1"} and set(g["class_exemptions"]) == {"r2"}


def test_what_only_the_emit_wrote_reaches_the_index(tmp_path: Path) -> None:
    """No later full rebuild is sure to follow (a merge refresh patches its own entry only)."""
    def index() -> dict[str, dict]:
        return {e["id"]: e for e in json.loads((packs_dir(tmp_path) / "INDEX.json").read_text())["packs"]}

    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    child(tmp_path, "other", cls="")
    rebuild_index(tmp_path)
    cp.run(tmp_path)  # a new class pack and two links
    got = index()
    assert "pack-class-ssrf" in got and "other" in got
    assert [got[i]["class_parent"] for i in ("a", "b", "other")] == ["pack-class-ssrf", "pack-class-ssrf", ""]

    unlinked = AgentCodingPack.from_dict(load_pack(tmp_path, "b"))
    unlinked.governance.pop("class_parent")
    write_pack(unlinked, tmp_path, preserve_status=False)
    rebuild_index(tmp_path)
    assert index()["b"]["class_parent"] == ""
    class_pack = (packs_dir(tmp_path) / "pack-class-ssrf.yaml").read_bytes()
    assert cp.run(tmp_path)["emit"]["linked"] == 1  # the link is the only change
    assert (packs_dir(tmp_path) / "pack-class-ssrf.yaml").read_bytes() == class_pack
    assert index()["b"]["class_parent"] == "pack-class-ssrf"
    patched = index()
    rebuild_index(tmp_path)
    assert patched == index()


def test_class_packs_are_not_findings_and_lead_the_bundle(tmp_path: Path) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    cp.emit(tmp_path)
    rebuild_index(tmp_path)
    assert PackView(id="x", kind=cp.KIND, repo="", path="", line=0, title="", status="open",
                    detected_at=None, run_id="").is_finding is False
    from auditor import pack_classes
    assert all(d.get("kind") != cp.KIND for d in pack_classes.finding_packs(tmp_path))
    b = build_pack_bundle(tmp_path, repo="r2", token_budget=20000)
    assert b["specialists"][0]["work_item_id"] == "pack-class-ssrf"
    brief = (packs_dir(tmp_path) / "b.md").read_text() if (packs_dir(tmp_path) / "b.md").exists() else ""
    assert "pack-class-ssrf" in brief


@pytest.mark.parametrize("kw,msg", [
    ({"commit": "zz-not-hex"}, "hex sha"),
    ({"commit": "3a7fa9d0"}, "full 40-char"),  # a prefix (here a mistyped one) would wait forever as pending
    ({"proof_test": "../escape.py"}, "inside the repo"),
    ({"proof_test": ""}, "required"),
    ({"fixtures": [""]}, "blank paths"),
    ({"fixtures": ["   "]}, "blank paths"),
])
def test_record_guard_validates(tmp_path: Path, kw: dict, msg: str) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    cp.emit(tmp_path)
    args = {"repo": "r1", "commit": "abcdef1000000000000000000000000000000000", "proof_test": "tests/test_g.py", "fixtures": [], **kw}
    with pytest.raises(ValueError, match=msg):
        cp.record_guard(tmp_path, "pack-class-ssrf", **args)
    with pytest.raises(LookupError):
        cp.record_guard(tmp_path, "a", repo="r1", commit="abcdef1000000000000000000000000000000000", proof_test="t.py", fixtures=[])


# ── proving a guard ──────────────────────────────────────────────────────────

def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def mirror(tmp_path: Path) -> SimpleNamespace:
    m = tmp_path / "mirror"
    m.mkdir()
    git(m, "init", "-q", "-b", "dev")
    git(m, "config", "user.email", "t@t")
    git(m, "config", "user.name", "t")
    (m / "app.py").write_text("x = 1\n")
    git(m, "add", ".")
    git(m, "commit", "-qm", "base")
    (m / "tests").mkdir()
    (m / "tests" / "test_guard.py").write_text("def test_fires():\n    assert True\n")
    (m / "tests" / "bad.py").write_text("requests.get(url)\n")
    git(m, "add", ".")
    git(m, "commit", "-qm", "guard")
    return SimpleNamespace(path=m, guard=git(m, "rev-parse", "HEAD"))


def fake_runner(patched: dict, base_outcome: str):
    def run(tree: Path, base, tests):
        assert (tree / "tests/test_guard.py").exists()
        before = base()
        assert before is not None and not (before / "tests/test_guard.py").exists()  # the tree before the guard
        b = dict.fromkeys(patched, base_outcome)
        return SimpleNamespace(patched=patched, repro=sorted(t for t, s in patched.items()
                                                              if s == "passed" and b[t] == "failed"), notes=[])
    return run


def rec(sha: str, **kw) -> dict:
    return {"commit": sha, "proof_test": "tests/test_guard.py", "fixtures": ["tests/bad.py"], **kw}


def test_proven_only_when_the_test_fails_without_the_guard(mirror) -> None:
    ok = cp.prove(rec(mirror.guard), mirror.path, fake_runner({"tests/test_guard.py::test_fires": "passed"}, "failed"))
    assert ok["status"] == "proven" and ok["repro"] and ok["merged_at"]
    vacuous = cp.prove(rec(mirror.guard), mirror.path,
                       fake_runner({"tests/test_guard.py::test_fires": "passed"}, "passed"))
    assert vacuous["status"] == "failed" and "without the guard" in vacuous["note"]
    broken = cp.prove(rec(mirror.guard), mirror.path, fake_runner({"tests/test_guard.py::t": "failed"}, "failed"))
    assert broken["status"] == "failed" and "failing on dev" in broken["note"]


def test_skipped_proof_test_is_not_proven(mirror) -> None:
    def skipped(repro):
        def run(tree, base, tests):
            return SimpleNamespace(patched={"tests/test_guard.py::test_fires": "skipped"}, repro=repro, notes=[])
        return run
    stale = cp.prove(rec(mirror.guard), mirror.path, skipped(["tests/test_guard.py::test_fires"]))
    assert stale["status"] == "failed" and "passed on dev" in stale["note"]
    none = cp.prove(rec(mirror.guard), mirror.path, skipped([]))
    assert none["status"] == "failed" and "passed on dev" in none["note"]


def test_not_proven_before_merge_or_without_the_files(mirror) -> None:
    git(mirror.path, "checkout", "-q", "-b", "feature")
    (mirror.path / "f.txt").write_text("x")
    git(mirror.path, "add", ".")
    git(mirror.path, "commit", "-qm", "unmerged")
    side = git(mirror.path, "rev-parse", "HEAD")
    git(mirror.path, "checkout", "-q", "dev")
    def never(*a):
        pytest.fail("ran")

    assert cp.prove(rec(side), mirror.path, never)["status"] == "pending"
    # a prefix is not an object id: pending would look like a mirror that hasn't synced
    short = cp.prove(rec("1234567deadbeef"), mirror.path, never)
    assert short["status"] == "failed" and "object id" in short["note"]
    missing = cp.prove(rec(mirror.guard, fixtures=["tests/gone.py"]), mirror.path, never)
    assert missing["status"] == "failed" and "tests/gone.py" in missing["note"]
    assert cp.prove(rec(mirror.guard), None, never)["status"] == "pending"


def test_a_ref_name_commit_read_from_a_pack_is_not_proven(mirror, tmp_path: Path, monkeypatch) -> None:
    """The nightly run re-reads the guard from the pack file. A symbolic commit must not resolve and be
    marked proven against whatever that name points at now (HEAD, the branch, HEAD~N)."""
    out = tmp_path / "reports"
    child(out, "a", repo="r1")
    child(out, "b", repo="r2")
    cp.emit(out)
    pid = "pack-class-ssrf"
    monkeypatch.setattr("auditor.pack_gc.mirror_paths", lambda *_: {"r1": mirror.path})
    called: list[str] = []

    def would_prove(tree, base, tests):
        called.append(tests[0])
        t = "tests/test_guard.py::test_fires"
        return SimpleNamespace(patched={t: "passed"}, repro=[t], notes=[])

    for name in ("HEAD", "dev", "HEAD~3"):
        called.clear()
        data = load_pack(out, pid)
        data["governance"]["class_guard"] = {
            "r1": {"commit": name, "proof_test": "tests/test_guard.py", "fixtures": ["tests/bad.py"],
                   "proof": {"status": "pending", "note": "recorded"}}}
        (packs_dir(out) / f"{pid}.yaml").write_text(json.dumps(data))
        rep = cp.run(out, runner=would_prove)
        proof = load_pack(out, pid)["governance"]["class_guard"]["r1"]["proof"]
        assert proof["status"] == "failed" and "object id" in proof["note"], (name, proof)
        assert called == [], name
        assert [(p["repo"], p["status"]) for p in rep["proofs"]] == [("r1", "failed")]


@pytest.mark.parametrize("bad", ["../outside_test.py", "/abs/test_x.py", "tests/../../outside_test.py"])
def test_guard_paths_outside_the_export_fail_and_never_run(mirror, bad: str) -> None:
    host = mirror.path.parent  # a host file next to the mirror, never in the exported tree
    for name in ("outside_test.py", "abs_test.py"):
        (host / name).write_text("def test_x():\n    assert True\n")
    path = str(host / "abs_test.py") if bad.startswith("/") else bad

    def never(*a):
        pytest.fail("ran")

    for r in (rec(mirror.guard, proof_test=path), rec(mirror.guard, fixtures=[path])):
        res = cp.prove(r, mirror.path, never)
        assert res["status"] == "failed" and "outside the repo" in res["note"]


def _files_under(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


def test_a_guard_test_that_lists_files_with_git_passes_in_the_proof_export(mirror) -> None:
    # #771: the export was a bare ``git archive``, so a guard test listing the repo with ``git ls-files``
    # (``tests/repo_files.repo_files()``, check=True) exited 128 and a working guard was recorded as failed.
    # Both sides are now git checkouts at their commit, with no remote, and the mirror is only read.
    from tests.repo_files import repo_files

    git(mirror.path, "remote", "add", "origin", "https://example.invalid/r.git")
    untouched = _files_under(mirror.path)
    seen: dict[str, object] = {}

    def run(tree: Path, base, tests):
        seen["dev"] = sorted(str(p.relative_to(tree)) for p in repo_files("*.py", root=tree))
        seen["dev_head"] = git(tree, "rev-parse", "HEAD")
        seen["remotes"] = git(tree, "remote")
        before = base()
        assert before is not None
        (before / "tests").mkdir()  # the proof test copied onto the tree before the guard, as run_repro does
        (before / "tests" / "test_guard.py").write_text((tree / "tests" / "test_guard.py").read_text())
        seen["before"] = sorted(str(p.relative_to(before)) for p in repo_files("*.py", root=before))
        seen["before_head"] = git(before, "rev-parse", "HEAD")
        t = "tests/test_guard.py::test_fires"
        return SimpleNamespace(patched={t: "passed"}, repro=[t], notes=[])

    res = cp.prove(rec(mirror.guard), mirror.path, run)
    assert res["status"] == "proven", res
    assert seen["dev"] == ["app.py", "tests/bad.py", "tests/test_guard.py"]
    assert seen["before"] == ["app.py", "tests/test_guard.py"]
    assert seen["dev_head"] == mirror.guard and seen["before_head"] == git(mirror.path, "rev-parse", "HEAD^")
    assert seen["remotes"] == ""  # local only: nothing in the export can fetch or push
    assert _files_under(mirror.path) == untouched


def test_a_proof_runs_under_a_tripwire_and_a_scope_that_allows_no_network(tmp_path: Path, monkeypatch) -> None:
    """The policy of the end-to-end proof in test_validate_fs, for hosts without Landlock (#771)."""
    from auditor import evidence, netns, tripwire
    from auditor.proc import child_env

    tree, seen = tmp_path / "run" / "dev", {}
    (tree / "scripts").mkdir(parents=True)

    def fake(t, base, tests, **kw):
        wire = tripwire.active()
        assert wire is not None
        seen.update(home=child_env()["HOME"], wire=str(wire.home), writable=netns.fs_paths(t / "scripts", ["python"])[1])
        return evidence.ReproResult(patched={"t": "passed"})

    monkeypatch.setattr(evidence, "run_repro", fake)
    res = cp.default_runner(tmp_path / "out")(tree, lambda: None, ["t.py"])
    assert res.patched == {"t": "passed"}
    assert seen["home"] == seen["wire"] and not Path(seen["home"]).exists()  # a decoy, gone with the run
    whole = str(tree.resolve())
    assert whole in seen["writable"]  # the whole export, not just the guard's own project
    assert tripwire.active() is None and whole not in netns.fs_paths(tree / "scripts", ["python"])[1]


def test_a_scoped_class_says_what_its_guard_covers(tmp_path: Path) -> None:
    """#771, the owner's scope: fail_open and unbounded_resource guard what a helper can fix, undecodable_input is
    check-only, and the brief says what to do with a repo whose findings are all outside the scope."""
    def desc(cls: str) -> str:
        kids = [{"work_item_id": f"{cls}{i}", "repo": {"name": f"r{i}"}, "priority": {"severity": "LOW"}}
                for i in range(2)]
        return cp.build(cls, kids).narrative["description"]

    for cls, helper in (("fail_open", "argus_cortex.auth"), ("unbounded_resource", "argus_cortex.limits")):
        assert "**Scope of the guard.**" in desc(cls) and helper in desc(cls) and "--exempt" in desc(cls)
    assert "**Scope of the guard.**" not in desc("ssrf")
    assert "**Guard type:** check" in desc("undecodable_input") and "No shared helper" in desc("undecodable_input")


def test_a_check_only_class_never_needs_a_helper_import() -> None:
    from auditor.class_coverage import coverage

    guard = {"r1": {"commit": "a" * 40, "proof_test": "t.py", "proof": {"status": "proven"}}}
    for kind, done in (("check", True), ("helper", False)):
        cov = coverage({"guard_type": kind, "class_guard": guard, "reference_helper": "argus_cortex.x"}, {"r1": 1})
        assert cov["done"] is done, kind


# ── closing children: only what the guard's own rule covers ─────────────────

NOW = datetime(2026, 11, 16, tzinfo=UTC)
RULE = {"tool": "ruff", "select": ["B905"]}
ZIP_TEXT = "zip() silently truncates clips when raw_paths and names differ in length"

BEFORE_SRC = """def build(raw_paths, names, a1, b1):
    clips = []
    for path, name in zip(raw_paths, names):
        clips.append((path, name))
    pairs = list(zip(a1, b1))
    return clips, pairs
"""


def view(kind: str = "diff_audit", **kw) -> PackView:
    return PackView(**{"id": "a", "kind": kind, "repo": "r1", "path": "app/clips.py", "line": 1,
                       "title": ZIP_TEXT, "status": "open", "detected_at": NOW, "run_id": "", **kw})


def scan(at: datetime, findings: list[dict]) -> Scan:
    return Scan(run_id=f"run-{at:%d%H}", repo="r1", at=at, findings=findings)


SAME = {"path": "app/clips.py", "line": 3, "title": ZIP_TEXT, "type": "bug"}


def zip_mirror(tmp_path: Path, guarded_src: str) -> SimpleNamespace:
    """A dev mirror: the zip code, then a guard commit that rewrites it to *guarded_src*."""
    from auditor.pack_gc import Mirror

    m = tmp_path / "zm"
    (m / "app").mkdir(parents=True)
    git(m, "init", "-q", "-b", "dev")
    git(m, "config", "user.email", "t@t")
    git(m, "config", "user.name", "t")
    (m / "app" / "clips.py").write_text(BEFORE_SRC)
    git(m, "add", ".")
    git(m, "commit", "-qm", "base")
    (m / "app" / "clips.py").write_text(guarded_src)
    (m / "tests").mkdir()
    (m / "tests" / "test_guard.py").write_text("def test_fires():\n    assert True\n")
    (m / "tests" / "bad.py").write_text("zip(a, b)\n")
    git(m, "add", ".")
    git(m, "commit", "-qm", "guard")
    sha = git(m, "rev-parse", "HEAD")
    return SimpleNamespace(path=m, guard=sha, mirror=Mirror(m), rec={"commit": sha, "rule": RULE})


FIXED = BEFORE_SRC.replace("zip(raw_paths, names)", "zip(raw_paths, names, strict=True)").replace(
    "zip(a1, b1)", "zip(a1, b1, strict=False)")
PROOF = {"status": "proven", "merged_at": (NOW - timedelta(days=1)).isoformat()}
AFTER = [scan(NOW + timedelta(days=1), [])]


def test_parse_rule() -> None:
    assert cp.parse_rule("ruff: s110, B905,B905") == {"tool": "ruff", "select": ["B905", "S110"]}
    assert cp.parse_rule("suite:data-path-join, cortex-fs-copy") == {
        "tool": "suite", "select": ["cortex-fs-copy", "data-path-join"]}
    assert cp.parse_rule("") is None
    for bad in ("B905", "semgrep:x", "ruff:", "ruff:B905;rm -rf", "suite:", "suite:B905 x", "suite:--root",
                "ruff:data-path-join"):
        with pytest.raises(ValueError, match="rule must be"):
            cp.parse_rule(bad)


def test_record_guard_stores_the_rule(tmp_path: Path) -> None:
    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    cp.emit(tmp_path)
    g = cp.record_guard(tmp_path, "pack-class-ssrf", repo="r1", commit="abcdef1000000000000000000000000000000000",
                        proof_test="tests/test_g.py", fixtures=[], rule="ruff:B905")
    assert g["rule"] == {"tool": "ruff", "select": ["B905"]}
    assert "rule" not in cp.record_guard(tmp_path, "pack-class-ssrf", repo="r2", proof_test="t.py", fixtures=[],
                                         commit="abcdef1000000000000000000000000000000000")


def test_attribution_needs_the_findings_own_identifiers() -> None:
    lines = BEFORE_SRC.splitlines()
    hit = cp.RuleHit(3, "B905", lines[2])
    assert cp.rule_attributed(hit, lines, ZIP_TEXT) == {"raw_paths", "names"}
    other = cp.RuleHit(5, "B905", lines[4])
    assert cp.rule_attributed(other, lines, ZIP_TEXT) == set()            # same rule, another zip
    assert cp.rule_attributed(hit, lines, "the path and name can differ") == set()  # nothing distinctive
    # names in comments or strings never count
    commented = ["x = 1  # raw_paths and names", "for p in zip(a, b):"]
    assert cp.rule_attributed(cp.RuleHit(2, "B905", commented[1]), commented, ZIP_TEXT) == set()
    # one distinctive name is enough when the hit's code is in the cited snippet
    snip = "  3|     for path, name in zip(raw_paths, names):"
    assert cp.rule_attributed(hit, lines, "raw_paths may be short", snip) == {"raw_paths"}
    assert cp.rule_attributed(hit, lines, "raw_paths may be short") == set()


def test_rule_hits_ignores_noqa_and_never_reads_a_failure_as_clean(monkeypatch) -> None:
    src = "def f(a, b):\n    return list(zip(a, b))  # noqa: B905 lengths match by construction\n"
    assert [(h.line, h.code) for h in cp.rule_hits(src, "m.py", RULE)] == [(2, "B905")]
    assert cp.rule_hits(src, "m.py", {"tool": "semgrep", "select": ["x"]}) is None
    monkeypatch.setattr(cp.shutil, "which", lambda _x: None)
    monkeypatch.setattr(cp.sys, "executable", "/nonexistent/python")
    assert cp.rule_hits(src, "m.py", RULE) is None


def test_rule_hits_follows_ruff_rows_not_splitlines() -> None:
    """A U+2028 in a string, or a form feed, is a line to str.splitlines() but not to ruff.

    The hit's text must be the row ruff numbered. A file ending on \\r, or with no trailing break,
    must still count that last row: a trailing break ends the line, it is not another one."""
    zip_line = "    return zip(a, b)"
    for src in (
        'x = "a\u2028b"\ndef pairs(a, b):\n' + zip_line + "\n",
        'x = "a\u2028b"\rdef pairs(a, b):\r' + zip_line + "\r",
        "x = 1\f\ndef pairs(a, b):\n" + zip_line,  # no trailing break; the last row must still count
    ):
        assert cp.rule_hits(src, "m.py", RULE) == [cp.RuleHit(3, "B905", zip_line)]


def _no_space(*_a, **_k):
    raise OSError(28, "No space left on device")


def test_suite_rule_hits_use_python_source_rows(monkeypatch) -> None:
    """Suite rule line numbers must not treat a form feed as a source line break."""
    import auditor.suite_rules as suite_rules

    monkeypatch.setattr(suite_rules, "source_hits", lambda *_args: [("a-join", 2)])
    source = "prefix\f\ntarget = BAD"
    assert cp.rule_hits(source, "m.py", cp.parse_rule("suite:a-join")) == [
        cp.RuleHit(2, "a-join", "target = BAD")
    ]


def test_a_suite_rule_runs_from_the_catalogue_and_never_reads_a_failure_as_clean(tmp_path: Path, monkeypatch) -> None:
    """#771: a guard can name argus-ci's rules. A stand-in catalogue flags each line holding BAD.

    Waiver handling is the real scan's, not the stand-in's: a waived line is still a hit, and the
    hit's text is the source line as written."""
    cdir = tmp_path / "suite-rules"
    cdir.mkdir()
    (cdir / "catalogue.toml").write_text("version = 1\n")
    (cdir / "check.py").write_text(
        "import json, pathlib, sys\n"
        "root = pathlib.Path(sys.argv[sys.argv.index('--root') + 1])\n"
        "hits = [{'rule': r, 'path': str(p.relative_to(root)), 'line': i}\n"
        "        for p in root.rglob('*.py') for i, x in enumerate(p.read_text().splitlines(), 1)\n"
        "        if 'BAD' in x for r in ('a-join', 'other')]\n"
        "print(json.dumps({'rules': {'a-join': {}, 'other': {}}, 'hits': hits}))\n")
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(cdir))
    rule = cp.parse_rule("suite:a-join")
    src = "x = 1\ny = BAD  # nosemgrep: a-join checked by the caller\nz = BAD  # noqa: X1 why\n"
    assert [(h.line, h.code) for h in cp.rule_hits(src, "pkg/m.py", rule)] == [(2, "a-join"), (3, "a-join")]
    assert cp.rule_hits(src, "pkg/m.py", rule)[0].text == src.splitlines()[1]  # as written, waiver included
    assert cp.rule_hits("x = 1\n", "m.py", rule) == []
    assert cp.rule_hits(src, "m.py", cp.parse_rule("suite:not-in-the-catalogue")) is None
    assert cp.rule_hits("def f(:\n", "m.py", rule) is None
    assert cp.rule_hits(src, "../m.py", rule) is None and not (tmp_path / "m.py").exists()
    assert [h.line for h in cp.rule_hits("\ufeff" + src, "m.py", rule)] == [2, 3]  # a BOM is not a syntax error
    full = (cdir / "check.py").read_text()
    for said in ("::warning file=m.py::semgrep Timeout running a-join on m.py: that rule did not check this file",
                 "semgrep could not fully read some files (1 PartialParsing); the parts it read were checked."):
        (cdir / "check.py").write_text(full + f"print({said!r}, file=sys.stderr)\n")
        assert cp.rule_hits(src, "m.py", rule) is None  # exit 0 and a hit list, but not all of it was checked
    (cdir / "check.py").write_text(full)
    assert cp.rule_hits(src + "#" * 1_000_000, "m.py", rule) is None  # semgrep skips a file this big and says nothing
    (cdir / "check.py").write_text(full.replace("'line': i}", "'line': 0}"))
    assert cp.rule_hits(src, "m.py", rule) is None  # a hit that can't be placed
    (cdir / "check.py").write_text("raise SystemExit(2)\n")
    assert cp.rule_hits(src, "m.py", rule) is None
    with monkeypatch.context() as mp:
        mp.setattr("auditor.suite_rules.tempfile.TemporaryDirectory", _no_space)
        assert cp.rule_hits(src, "m.py", rule) is None  # a full /tmp is a wait, not a crash of the nightly step
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(tmp_path / "none"))
    assert cp.rule_hits(src, "m.py", rule) is None


@pytest.mark.parametrize("waiver", [
    "# nosemgrep", "# nosem", "# checked above, nosemgrep: a-join", "# noqa: S108", "# NOQA", "# ruff: noqa: S108",
    "# ruff: disable[S108]", "#ruff:ignore[S108]", "# flake8: noqa"])
def test_every_waiver_form_is_taken_out_before_a_suite_rule_runs(waiver: str, tmp_path: Path, monkeypatch) -> None:
    """The stand-in catalogue flags each line still holding code, unless the file holds any waiver."""
    (tmp_path / "catalogue.toml").write_text("version = 1\n")
    (tmp_path / "check.py").write_text(
        "import json, pathlib, re, sys\n"
        "src = (pathlib.Path(sys.argv[sys.argv.index('--root') + 1]) / 'm.py').read_text()\n"
        "waived = re.search(r'nosem|noqa|# *ruff', src, re.I)\n"
        "hits = [] if waived else [{'rule': 'a-join', 'path': 'm.py', 'line': 2}]\n"
        "print(json.dumps({'rules': {'a-join': {}}, 'hits': hits}))\n")
    monkeypatch.setenv("AI_AUDIT_SUITE_RULES_DIR", str(tmp_path))
    hits = cp.rule_hits(f"{waiver}\ny = BAD  {waiver}\n", "m.py", cp.parse_rule("suite:a-join"))
    assert [(h.line, h.text) for h in hits] == [(2, f"y = BAD  {waiver}")]


def test_child_closes_only_when_its_rule_hit_is_gone(tmp_path: Path) -> None:
    z = zip_mirror(tmp_path, FIXED)
    verdict, why = cp.judge_child(view(), PROOF, AFTER, z.mirror, z.rec, ZIP_TEXT)
    assert verdict == "close" and "B905 at app/clips.py:3" in why and "raw_paths" in why
    assert cp.judge_child(view(), PROOF, [], z.mirror, z.rec, ZIP_TEXT)[0] == "wait"   # no scan since the guard
    assert cp.judge_child(view(), PROOF, [scan(NOW + timedelta(days=1), [SAME])], z.mirror, z.rec,
                          ZIP_TEXT)[0] == "exception"
    # the scan's silence alone closes nothing: a finding the rule never fired on stays open
    assert cp.judge_child(view(title="Upload size is unbounded"), PROOF, AFTER, z.mirror, z.rec,
                          "Upload size is unbounded in read_upload")[0] == "unattributed"
    assert cp.judge_child(view(), PROOF, AFTER, z.mirror, {"commit": z.guard}, ZIP_TEXT)[0] == "unattributed"
    assert cp.judge_child(view(), PROOF, AFTER, z.mirror, z.rec, ZIP_TEXT,
                          runner=lambda *a: None)[0] == "wait"                       # rule couldn't run


def test_a_guard_commit_the_mirror_lacks_waits_instead_of_unattributed(tmp_path: Path) -> None:
    """An unfetched guard commit is transient, not 'the file wasn't there' (#2e80fda278)."""
    z = zip_mirror(tmp_path, FIXED)
    rec = {**z.rec, "commit": "f" * 40}
    verdict, why = cp.judge_child(view(), PROOF, AFTER, z.mirror, rec, ZIP_TEXT)
    assert verdict == "wait" and "before the guard" in why
    # a file genuinely absent before the guard is still unattributed
    assert cp.judge_child(view(path="tests/bad.py"), PROOF, AFTER, z.mirror, z.rec, ZIP_TEXT)[0] == "unattributed"


def test_a_waived_hit_is_not_a_closure(tmp_path: Path) -> None:
    waived = BEFORE_SRC.replace("zip(raw_paths, names):", "zip(raw_paths, names):  # noqa: B905 caller pairs them")
    z = zip_mirror(tmp_path, waived)
    verdict, why = cp.judge_child(view(), PROOF, AFTER, z.mirror, z.rec, ZIP_TEXT)
    assert verdict == "exception" and "still fires" in why


def test_hash_inside_a_string_is_not_a_comment_when_hits_are_matched(tmp_path: Path) -> None:
    """A cited snippet and a dev hit are matched through ``_norm_code``. ``#`` inside a string is not a
    comment start, so ``palette = "#fff"`` must not compare equal to ``palette = "#000"`` — otherwise a
    changed literal is judged still present and the child is marked an exception."""
    text = "palette hex is a hardcoded secret"
    cited = '  1| palette = "#fff"'
    # a different literal shares the name but not the line; a comment-blind strip makes both ``palette = "``
    assert cp.rule_attributed(
        cp.RuleHit(1, "S105", 'palette = "#000"'), ["palette = \"#000\""], text, cited) == set()
    # likewise inside a URL: the finding names the variable, so only the text after ``#`` keeps the lines apart
    url_hit, url_text = 'api_url = "https://x/#a"', "api_url is a hardcoded secret"
    assert cp.rule_attributed(cp.RuleHit(1, "S105", url_hit), [url_hit], url_text,
                              '  1| api_url = "https://x/#b"') == set()
    assert cp.rule_attributed(cp.RuleHit(1, "S105", url_hit), [url_hit], url_text, f"  1| {url_hit}") == {"api_url"}
    # the same literal still attributes, and a trailing comment does not change the key
    assert cp.rule_attributed(
        cp.RuleHit(1, "S105", 'palette = "#fff"  # noqa: S105'),
        ['palette = "#fff"  # noqa: S105'], text, cited) == {"palette"}

    m = tmp_path / "hashm"
    (m / "app").mkdir(parents=True)
    git(m, "init", "-q", "-b", "dev")
    git(m, "config", "user.email", "t@t")
    git(m, "config", "user.name", "t")
    (m / "app" / "clips.py").write_text('palette = "#fff"\n')
    git(m, "add", ".")
    git(m, "commit", "-qm", "base")
    (m / "app" / "clips.py").write_text('palette = "#000"\n')
    git(m, "add", ".")
    git(m, "commit", "-qm", "guard")
    from auditor.pack_gc import Mirror

    def runner(source, _path, _rule):
        return [cp.RuleHit(i + 1, "S105", line) for i, line in enumerate(source.splitlines()) if line.strip()]

    verdict, why = cp.judge_child(
        view(snippet=cited), PROOF, AFTER, Mirror(m),
        {"commit": git(m, "rev-parse", "HEAD"), "rule": {"tool": "ruff", "select": ["S105"]}},
        text, runner=runner)
    assert verdict == "close", why


def test_a_deleted_file_closes_an_attributed_child(tmp_path: Path) -> None:
    z = zip_mirror(tmp_path, FIXED)
    git(z.path, "rm", "-q", "app/clips.py")
    git(z.path, "commit", "-qm", "drop")
    from auditor.pack_gc import Mirror

    assert cp.judge_child(view(), PROOF, AFTER, Mirror(z.path), z.rec, ZIP_TEXT)[0] == "close"


def _rescanned_after_the_guard(monkeypatch) -> None:
    """r1's nightly scan an hour after the guard landed, with no finding left: the scans run() reads from the DB."""
    later = datetime.now(UTC) + timedelta(hours=1)
    monkeypatch.setattr(cp, "_scans_by_repo", lambda *_: {"r1": [scan(later, [])]})


def test_run_closes_attributed_children_only(tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "reports"
    z = zip_mirror(tmp_path, FIXED)
    child(out, "a", cls="silent_failure", repo="r1", kind="diff_audit", path="app/clips.py", line=1, title=ZIP_TEXT)
    child(out, "b", cls="silent_failure", repo="r1", kind="nightly", path="app/clips.py", line=40,
          title="Webhook failures are swallowed")
    child(out, "c", cls="silent_failure", repo="r1", kind="diff_audit", path="app/clips.py", line=1,
          title="pairs drops entries when a1 and b1 differ")
    child(out, "d", cls="silent_failure", repo="r2")
    cp.emit(out)
    cp.record_guard(out, "pack-class-silent-failure", repo="r1", commit=z.guard, proof_test="tests/test_guard.py",
                    fixtures=["tests/bad.py"], rule="ruff:B905")
    monkeypatch.setattr("auditor.pack_gc.mirror_paths", lambda *_: {"r1": z.path})
    _rescanned_after_the_guard(monkeypatch)
    runner = fake_runner({"tests/test_guard.py::test_fires": "passed"}, "failed")

    dry = cp.run(out, runner=runner, dry_run=True)
    assert [c["pack"] for c in dry["closed"]] == ["a"] and load_pack(out, "a")["status"] == "open"

    rep = cp.run(out, runner=runner)
    # "c" names a1/b1, but neither is distinctive, so it isn't attributed: precision over recall
    assert [c["pack"] for c in rep["closed"]] == ["a"] and rep["unattributed"] == 2 and not rep["exceptions"]
    a = load_pack(out, "a")
    assert a["status"] == "resolved" and a["verification"]["evidence"]["rule"] == {"tool": "ruff", "select": ["B905"]}
    assert a["status_history"][-1]["note"].startswith("class_guard (pack-class-silent-failure): rule B905")
    for pid in ("b", "c", "d"):
        assert load_pack(out, pid)["status"] == "open" and "class_exception" not in gov(out, pid)
    assert cp.lifecycle_metric(out)["n"] == 1

    # Once nothing's left open, the class pack resolves itself.
    for pid, repo in (("b", "r1"), ("c", "r1"), ("d", "r2")):
        child(out, pid, cls="silent_failure", repo=repo, status="wontfix")
    cp.run(out, runner=lambda *a: pytest.fail("proof is not re-run once proven"))
    assert load_pack(out, "pack-class-silent-failure")["status"] == "resolved"


def test_lifecycle_gate_counts_rule_attributed_closures_only(tmp_path: Path) -> None:
    out = tmp_path
    d = packs_dir(out)
    d.mkdir(parents=True)
    ruled = [{"status": "resolved", "note": "class_guard (pack-class-ssrf): rule B905 at a.py:3 (x_y) fired",
              "at": "2026-11-01T00:00:00+00:00"}]
    silent = [{"status": "resolved", "note": "class_guard (pack-class-ssrf): not reported by scan s",
               "at": "2026-11-01T00:00:00+00:00"}]
    for i in range(12):
        later = [{"status": "open", "note": "reported again", "at": "2026-11-02T00:00:00+00:00"}] if i == 0 else []
        (d / f"k{i}.yaml").write_text(json.dumps({
            "work_item_id": f"k{i}", "kind": "nightly", "status": "open" if i == 0 else "resolved",
            "repo": {"name": "r"}, "location": {"file_path": "a.py"}, "narrative": {"title": "t"},
            "status_history": (silent if i >= 10 else ruled) + later}))
    m = cp.lifecycle_metric(out)
    assert (m["n"], m["held"], m["rate"]) == (10, 9, 0.9)      # the two silence-only closures don't count
    g = {x.id: x for x in trust_eval.build_gates(None, None, None, m)}["class_packs.lifecycle"]
    assert g.status == "fail" and g.n == 10
    assert {x.id: x for x in trust_eval.build_gates(None, None, None, {"n": 0})}["class_packs.lifecycle"].status \
        == "insufficient"


def test_board_filters_by_class_and_page_lists_children(tmp_path: Path) -> None:
    from auditor.agent_pack import AgentCodingPack
    from auditor.ui_repos import _class_meta, packs_board

    child(tmp_path, "a", repo="r1")
    child(tmp_path, "b", repo="r2")
    child(tmp_path, "z", repo="r1", cls="injection")
    cp.emit(tmp_path)
    rebuild_index(tmp_path)
    board = packs_board(tmp_path, cls="ssrf")
    ids = {pk["id"] for col in board["columns"] for pk in col["packs"]}
    assert ids == {"a", "b", "pack-class-ssrf"} and "ssrf" in board["facets"]["classes"]
    card = next(pk for col in board["columns"] for pk in col["packs"] if pk["id"] == "a")
    assert card["class_parent"] == "pack-class-ssrf" and card["finding_class"] == "ssrf"
    meta = _class_meta(tmp_path, AgentCodingPack.from_dict(load_pack(tmp_path, "pack-class-ssrf")))
    assert [k["id"] for k in meta["children"]] == ["a", "b"] and meta["guard_type"] == "helper"
    a = _class_meta(tmp_path, AgentCodingPack.from_dict(load_pack(tmp_path, "a")))
    assert a["class_parent"] == "pack-class-ssrf" and a["class_unverified"] is False  # no consensus: by
    pa = AgentCodingPack.from_dict(load_pack(tmp_path, "a"))
    pa.governance["finding_class"] = {**pa.governance["finding_class"], "by": "consensus:cls-v2"}
    assert _class_meta(tmp_path, pa)["class_unverified"] is True  # a model-given class is shown as unverified


def test_an_except_hit_is_attributed_through_its_try_body() -> None:
    lines = ["def load(state_path):", "    try:", "        data = read_state(state_path)",
             "    except Exception:", "        pass", "    x = parse_header(blob)", "    try:", "        y = 1",
             "    except Exception:", "        pass"]
    text = "Unreadable state file is silently reset: read_state(state_path) errors are swallowed"
    assert cp.rule_attributed(cp.RuleHit(4, "S110", lines[3]), lines, text) == {"read_state", "state_path"}
    assert cp.rule_attributed(cp.RuleHit(9, "S110", lines[8]), lines, text) == set()   # another try entirely


def test_a_fixture_that_flips_does_not_prove_a_proof_test_that_passes_either_way(mirror) -> None:
    """pack-ai-code-auditor-8bb559b061: the runner is given the fixtures too, and any repro it reported counted,
    so a fixture's test flipping proved a guard whose own proof test passes with or without it."""
    def run(tree: Path, base, tests):
        return SimpleNamespace(patched={"tests/test_guard.py::test_fires": "passed", "tests/bad.py::test_x": "passed"},
                               repro=["tests/bad.py::test_x"], notes=[])

    got = cp.prove(rec(mirror.guard), mirror.path, run)
    assert got["status"] == "failed" and "without the guard" in got["note"] and got["repro"] == [], got


def test_run_never_overwrites_a_decision_recorded_while_it_proves(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-4d5e9d87f1: the guard proof and the child closure were written from copies read before
    the proof ran, so a status or decision recorded meanwhile was lost."""
    out = tmp_path / "reports"
    z = zip_mirror(tmp_path, FIXED)
    child(out, "a", cls="silent_failure", repo="r1", kind="diff_audit", path="app/clips.py", line=1, title=ZIP_TEXT)
    child(out, "d", cls="silent_failure", repo="r2")
    cp.emit(out)
    cp.record_guard(out, "pack-class-silent-failure", repo="r1", commit=z.guard, proof_test="tests/test_guard.py",
                    fixtures=["tests/bad.py"], rule="ruff:B905")
    monkeypatch.setattr("auditor.pack_gc.mirror_paths", lambda *_: {"r1": z.path})
    _rescanned_after_the_guard(monkeypatch)
    inner = fake_runner({"tests/test_guard.py::test_fires": "passed"}, "failed")

    def runner(*a):  # a person acts on both packs while the proof runs
        for pid, edit in (("pack-class-silent-failure", {"status": "claimed"}), ("a", {"status": "wontfix"})):
            f = packs_dir(out) / f"{pid}.yaml"
            data = load_pack(out, pid)
            data.update(edit)
            data.setdefault("governance", {})["decided_by"] = "person"
            f.write_text(json.dumps(data))
        return inner(*a)

    got = cp.run(out, runner=runner)
    parent = load_pack(out, "pack-class-silent-failure")
    assert parent["status"] == "claimed" and parent["governance"]["decided_by"] == "person"
    assert parent["governance"]["class_guard"]["r1"]["proof"]["status"] == "proven"
    a = load_pack(out, "a")
    assert a["status"] == "wontfix" and a["governance"]["decided_by"] == "person"
    assert got["closed"] == [] and got["exceptions"] == [], got  # the run closed nothing, so reports nothing


def test_run_keeps_a_proof_off_a_guard_re_recorded_while_it_proves(tmp_path: Path, monkeypatch) -> None:
    """A guard re-recorded at the same commit (another proof test) during the proof waits for its own proof."""
    out = tmp_path / "reports"
    z = zip_mirror(tmp_path, FIXED)
    child(out, "a", cls="silent_failure", repo="r1", kind="diff_audit", path="app/clips.py", line=1, title=ZIP_TEXT)
    child(out, "d", cls="silent_failure", repo="r2")
    cp.emit(out)
    kw = {"repo": "r1", "commit": z.guard, "fixtures": ["tests/bad.py"], "rule": "ruff:B905"}
    cp.record_guard(out, "pack-class-silent-failure", proof_test="tests/test_guard.py", **kw)
    monkeypatch.setattr("auditor.pack_gc.mirror_paths", lambda *_: {"r1": z.path})
    _rescanned_after_the_guard(monkeypatch)
    inner = fake_runner({"tests/test_guard.py::test_fires": "passed"}, "failed")

    def runner(*a):
        cp.record_guard(out, "pack-class-silent-failure", proof_test="tests/test_other_guard.py", **kw)
        return inner(*a)

    got = cp.run(out, runner=runner)
    g = gov(out, "pack-class-silent-failure")["class_guard"]["r1"]
    assert g["proof_test"] == "tests/test_other_guard.py" and g["proof"]["status"] == "pending", g
    assert (load_pack(out, "a") or {})["status"] == "open" and got["closed"] == [], got


def test_run_does_not_close_children_if_guard_changes_or_is_removed_before_closure(tmp_path: Path, monkeypatch) -> None:
    """#1047: under pack_lock, re-check the parent's guard before closing children; a guard replaced or removed
    between proof and child closure must leave children open."""
    for action in ("re-record", "remove"):
        out = tmp_path / action / "reports"
        z = zip_mirror(tmp_path / action, FIXED)
        child(out, "a", cls="silent_failure", repo="r1", kind="diff_audit", path="app/clips.py", line=1, title=ZIP_TEXT)
        child(out, "d", cls="silent_failure", repo="r2")
        cp.emit(out)
        kw = {"repo": "r1", "commit": z.guard, "fixtures": ["tests/bad.py"], "rule": "ruff:B905"}
        cp.record_guard(out, "pack-class-silent-failure", proof_test="tests/test_guard.py", **kw)
        monkeypatch.setattr("auditor.pack_gc.mirror_paths", lambda *_: {"r1": z.path})
        _rescanned_after_the_guard(monkeypatch)
        real_judge = cp.judge_child

        def mutate_then_judge(*args, _act=action, _out=out, _kw=kw, _real=real_judge, **kwargs):
            res = _real(*args, **kwargs)
            if _act == "re-record":
                cp.record_guard(_out, "pack-class-silent-failure", proof_test="tests/test_other_guard.py", **_kw)
            else:
                f = packs_dir(_out) / "pack-class-silent-failure.yaml"
                pdata = load_pack(_out, "pack-class-silent-failure")
                assert pdata is not None
                pdata["governance"]["class_guard"].pop("r1", None)
                f.write_text(json.dumps(pdata))
            return res

        monkeypatch.setattr(cp, "judge_child", mutate_then_judge)
        got = cp.run(out, runner=fake_runner({"tests/test_guard.py::test_fires": "passed"}, "failed"))
        monkeypatch.setattr(cp, "judge_child", real_judge)
        assert got["closed"] == [] and got["exceptions"] == [], (action, got)
        a = load_pack(out, "a") or {}
        assert a.get("status") == "open" and not (a.get("verification") or {}).get("evidence"), (action, a)
        guards = gov(out, "pack-class-silent-failure").get("class_guard") or {}
        if action == "re-record":
            assert guards["r1"]["proof_test"] == "tests/test_other_guard.py"
            assert guards["r1"]["proof"]["status"] == "pending"
        else:
            assert "r1" not in guards


def test_emit_ranks_code_under_ignored_ancestor_dir_ahead_of_docs(tmp_path: Path) -> None:
    d = packs_dir(tmp_path)
    d.mkdir(parents=True, exist_ok=True)
    for pid, repo_cfg, fp, sev in (
        ("code-with-root", {"name": "r1", "path": "/srv/build/checkout"}, "/srv/build/checkout/app/a.py", "LOW"),
        ("code-by-name", {"name": "r2"}, "/srv/dist/r2/app/b.py", "LOW"),
        ("doc-high", {"name": "r3"}, "docs/guide.md", "HIGH"),
    ):
        (d / f"{pid}.yaml").write_text(json.dumps({
            "work_item_id": pid, "kind": "nightly", "status": "open",
            "priority": {"severity": sev, "score": 0.9 if sev == "HIGH" else 0.2},
            "repo": repo_cfg,
            "location": {"file_path": fp, "line": 10, "code_snippet": ""},
            "narrative": {"title": f"{pid} lets the caller pick the URL"},
            "governance": {"finding_class": {"id": "ssrf", "guard": "helper"}},
        }))
    cp.emit(tmp_path)
    parent = load_pack(tmp_path, "pack-class-ssrf")
    assert parent is not None
    ranked = json.loads(parent["location"]["evidence"])
    assert ranked.index("code-with-root") < ranked.index("doc-high")
    assert ranked.index("code-by-name") < ranked.index("doc-high")
