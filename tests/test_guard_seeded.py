"""Seeded recall of class guards (#63): plant known instances of a guarded class, see the guard catch them."""
from __future__ import annotations

import ast
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from auditor import guard_seeded as gs
from auditor import validator
from auditor.trust_eval import build_gates
from tests.toy_env import toy_python

SEEDS = """\
silent_failure:
  - id: t_except_pass
    code: |
      def _seeded_t_except_pass(path):
          try:
              open(path).read()
          except Exception:
              pass
  - id: t_except_continue
    imports: [import json]
    code: |
      def _seeded_t_except_continue(lines):
          out = []
          for line in lines:
              try:
                  out.append(json.loads(line))
              except Exception:
                  continue
          return out
"""

# A test-based guard: scans pkg/ for a broad except whose whole body is one of KINDS.
PROOF = """\
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIX = Path(__file__).resolve().parent / "fixtures"
KINDS = {kinds}


def hits(path):
    out = []
    for n in ast.walk(ast.parse(path.read_text())):
        if isinstance(n, ast.ExceptHandler) and len(n.body) == 1 and isinstance(n.body[0], KINDS):
            out.append(n.lineno)
    return out


def test_fires_on_the_fixture():
    assert hits(FIX / "bad.py")


def test_repo_is_clean():
    files = sorted((REPO / "pkg").rglob("*.py"))
    assert files
    assert [h for p in files for h in hits(p)] == []
"""

CORE = '"""Core."""\nimport os\n\n\ndef home():\n    return os.environ.get("HOME", "")\n'
BAD = "try:\n    x = 1\nexcept Exception:\n    pass\n"


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _mirror(tmp: Path, *, kinds: str = "(ast.Pass, ast.Continue)", core: str = CORE) -> tuple[Path, str]:
    repo = tmp / "mirror" / "demo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg/__init__.py").write_text("")
    (repo / "pkg/core.py").write_text(core)
    (repo / "pkg/util.py").write_text("import sys\n\n\ndef argv():\n    return sys.argv\n")
    (repo / "tests/fixtures").mkdir(parents=True)
    (repo / "tests/fixtures/bad.py").write_text(BAD)
    (repo / "tests/test_guard.py").write_text(PROOF.format(kinds=kinds))
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "guard")
    return repo, _git(repo, "rev-parse", "HEAD")


def _setup(tmp: Path, monkeypatch, *, proof: str = "proven", rule: dict | None = None, **kw) -> tuple[Path, Path, Path]:
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (toy_python(), ""))
    repo, sha = _mirror(tmp, **kw)
    mirrors = tmp / "mirrors.yaml"
    mirrors.write_text(f"mirrors:\n  - name: demo\n    path: {repo}\n")
    seeds = tmp / "seeds.yaml"
    seeds.write_text(SEEDS)
    out = tmp / "reports"
    (out / "agent_packs").mkdir(parents=True)
    rec = {"commit": sha, "proof_test": "tests/test_guard.py", "fixtures": ["tests/fixtures/bad.py"],
           "proof": {"status": proof}}
    if rule:
        rec["rule"] = rule
    (out / "agent_packs/pack-class-silent-failure.yaml").write_text(yaml.safe_dump({
        "work_item_id": "pack-class-silent-failure", "kind": "class_guard", "status": "in_progress",
        "governance": {"class_id": "silent_failure", "class_guard": {"demo": rec}}}))
    return out, mirrors, seeds


def _run(out: Path, mirrors: Path, seeds: Path, **kw) -> dict:
    return gs.run(out, mirrors_path=mirrors, seeds_path=seeds, seed="fixed", **kw)


def _gate(result: dict):
    return {g.id: g for g in build_gates(None, None, guard_seeded=result)}["guards.seeded_recall"]


def test_a_guard_that_catches_every_seed_passes(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch)
    r = _run(out, mirrors, seeds)
    g = r["guards"][0]
    assert g["status"] == "ok" and g["scope"] == "traced", g
    assert {s["seed"]: s["status"] for s in g["seeds"]} == {"t_except_pass": "caught", "t_except_continue": "caught"}
    assert all(s["file"].startswith("pkg/") for s in g["seeds"])  # traced scope: pkg/, never the fixture
    assert all("tests/test_guard.py::test_repo_is_clean" in s["caught_by"] for s in g["seeds"])
    assert r["summary"] == {"guards": 1, "planted": 2, "caught": 2, "missed": 0, "invalid": 0}
    saved = json.loads((out / gs.RESULT_NAME).read_text())
    gate = _gate(saved)
    assert gate.status == "pass" and gate.value == 1.0 and gate.n == 2 and gate.min_n == 2


def test_a_guard_that_misses_a_seed_fails_the_gate(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, kinds="(ast.Pass,)")
    r = _run(out, mirrors, seeds)
    by = {s["seed"]: s for s in r["guards"][0]["seeds"]}
    assert by["t_except_pass"]["status"] == "caught"
    miss = by["t_except_continue"]
    assert miss["status"] == "missed" and miss["test"] == "missed" and "continue" in miss["code"]
    gate = _gate(r)
    assert gate.status == "fail" and gate.value == 0.5 and "t_except_continue" in gate.note


def test_a_check_that_already_fails_unplanted_is_invalid_not_a_miss(tmp_path: Path, monkeypatch) -> None:
    dirty = CORE + "\n\ndef f():\n    try:\n        home()\n    except Exception:\n        pass\n"
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, core=dirty)
    r = _run(out, mirrors, seeds)
    g = r["guards"][0]
    assert g["status"] == "invalid" and "already fails" in g["note"] and g["seeds"] == []
    assert r["summary"]["missed"] == 0
    gate = _gate(r)  # a proven guard with no valid seed can't drop out of the denominator
    assert gate.status == "insufficient" and "too few valid seeds" in gate.note


def test_no_proven_guards_is_insufficient(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, proof="pending")
    assert _run(out, mirrors, seeds)["guards"] == []
    assert _gate(json.loads((out / gs.RESULT_NAME).read_text())).status == "insufficient"
    # an ad hoc run over unproven guards still doesn't count toward the gate
    r = _run(out, mirrors, seeds, statuses=("proven", "pending"))
    assert r["summary"]["caught"] == 2
    gate = _gate(r)
    assert gate.status == "insufficient" and gate.note == "no proven guards"


def test_stale_or_missing_results_are_insufficient() -> None:
    fresh = {"at": datetime.now(UTC).isoformat(), "guards": [
        {"pack": "p", "repo": "r", "proof_status": "proven",
         "seeds": [{"seed": "a", "status": "caught"}, {"seed": "b", "status": "caught"}]}]}
    assert _gate(fresh).status == "pass"
    stale = {**fresh, "at": (datetime.now(UTC) - timedelta(days=20)).isoformat()}
    assert _gate(stale).status == "insufficient" and "days old" in _gate(stale).note
    assert _gate(None).status == "insufficient"


def test_min_sample_scales_with_proven_guards() -> None:
    one_each = {"at": datetime.now(UTC).isoformat(), "guards": [
        {"pack": f"p{i}", "repo": "r", "proof_status": "proven", "seeds": [{"seed": "a", "status": "caught"}]}
        for i in range(3)]}
    gate = _gate(one_each)  # one seed per guard can't pass it
    assert gate.min_n == 6 and gate.status == "insufficient"


def test_a_static_rule_catches_a_seed_its_test_cannot_see(tmp_path: Path, monkeypatch) -> None:
    """The proof test only checks its fixture; the rule covers the repo, so seeds go anywhere."""
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, rule={"tool": "ruff", "select": ["S110", "S112"]})
    repo = tmp_path / "mirror" / "demo"
    (repo / "tests/test_guard.py").write_text(PROOF.format(kinds="(ast.Pass,)").split("def test_repo_is_clean")[0])
    _git(repo, "commit", "-qam", "fixture only")
    calls = []

    def rule_runner(source, path, rule):
        calls.append(path)
        tree = ast.parse(source)
        return [gs_hit(n.lineno, "S110" if isinstance(n.body[0], ast.Pass) else "S112", "")
                for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler) and len(n.body) == 1
                and isinstance(n.body[0], (ast.Pass, ast.Continue))]

    r = _run(out, mirrors, seeds, rule_runner=rule_runner)
    g = r["guards"][0]
    assert g["scope"] == "repo" and calls
    by = {s["seed"]: s for s in g["seeds"]}
    assert by["t_except_continue"]["rule"] == "caught" and by["t_except_continue"]["test"] == "missed"
    assert by["t_except_continue"]["status"] == "caught" and "ruff:S112" in by["t_except_continue"]["caught_by"]


def gs_hit(line: int, code: str, text: str):
    from auditor.class_packs import RuleHit

    return RuleHit(line, code, text)


def _rule_skipping(*skipped: str, blind: bool = False):
    """A rule that sees every one-statement broad except, but leaves out paths under *skipped*; *blind* sees none."""
    def rule_runner(source, path, rule):
        if blind or path.startswith(skipped):
            return []
        return [gs_hit(n.lineno, "S110", "") for n in ast.walk(ast.parse(source))
                if isinstance(n, ast.ExceptHandler) and len(n.body) == 1]
    return rule_runner


def _rule_only_guard(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    """A guard whose proof test reads its fixture alone, in a repo with most of its files in scripts/ and none at the
    root, so a rule given a path with no folder is being asked about the neutral path."""
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, rule={"tool": "suite", "select": ["demo"]})
    repo = tmp_path / "mirror" / "demo"
    (repo / "tests/test_guard.py").write_text(PROOF.format(kinds="(ast.Pass,)").split("def test_repo_is_clean")[0])
    (repo / "scripts").mkdir()
    for n in range(6):
        (repo / f"scripts/s{n}.py").write_text(CORE)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "scripts")
    return out, mirrors, seeds


def test_a_seed_in_a_folder_the_rule_skips_moves_and_says_so(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _rule_only_guard(tmp_path, monkeypatch)
    monkeypatch.setattr(gs, "SITE_DRAWS", 99)
    moved = []
    for week in range(4):  # other weeks draw other files
        g = gs.run(out, mirrors_path=mirrors, seeds_path=seeds, seed=f"w{week}",
                   rule_runner=_rule_skipping("scripts/"))["guards"][0]
        assert all(s["status"] == "caught" and s["file"].startswith("pkg/") for s in g["seeds"]), g["seeds"]
        assert json.loads((out / gs.RESULT_NAME).read_text())["guards"][0]["seeds"] == g["seeds"]
        moved += [p for s in g["seeds"] for p in s["skipped_sites"]]
    assert moved and all(p.startswith("scripts/") for p in moved)


def test_a_rule_that_never_sees_the_seed_is_a_miss_where_it_was_planted(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _rule_only_guard(tmp_path, monkeypatch)
    r = _run(out, mirrors, seeds, rule_runner=_rule_skipping(blind=True))
    assert all(s["status"] == "missed" and s["skipped_sites"] == [] for s in r["guards"][0]["seeds"])
    assert _gate(r).status == "fail"


def test_a_rule_that_skips_every_file_tried_is_still_a_miss(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _rule_only_guard(tmp_path, monkeypatch)
    r = _run(out, mirrors, seeds, rule_runner=_rule_skipping("scripts/", "pkg/"))
    assert all(s["status"] == "missed" and len(s["skipped_sites"]) == gs.SITE_DRAWS for s in r["guards"][0]["seeds"])
    assert _gate(r).status == "fail"


def test_a_miss_stands_when_the_rule_cannot_run_under_the_neutral_path(tmp_path: Path, monkeypatch) -> None:
    """Invalid would drop a blind guard's miss from the gate, which passes on the guard's other seeds."""
    out, mirrors, seeds = _rule_only_guard(tmp_path, monkeypatch)
    r = _run(out, mirrors, seeds, rule_runner=lambda src, path, rule: [] if "/" in path else None)
    seeds_run = r["guards"][0]["seeds"]
    assert seeds_run, "no seed was evaluated, so the all() below would pass vacuously"
    assert all(s["status"] == "missed" and s["skipped_sites"] == [] and "neutral path" in s["note"]
               for s in seeds_run)
    assert _gate(r).status == "fail"


def test_a_hit_on_the_host_files_own_code_never_moves_a_seed(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _rule_only_guard(tmp_path, monkeypatch)
    r = _run(out, mirrors, seeds,
             rule_runner=lambda src, path, rule: [] if "/" in path else [gs_hit(1, "S110", "")])
    seeds_out = r["guards"][0]["seeds"]
    assert seeds_out  # all() over an empty list is True and would hide a run that planted nothing
    assert all(s["status"] == "missed" and s["skipped_sites"] == [] for s in seeds_out)


def test_a_fix_left_in_a_file_the_rule_skips_is_not_counted_as_silence(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _rule_only_guard(tmp_path, monkeypatch)
    seeds.write_text(VARIANT_SEEDS)
    g = _run(out, mirrors, seeds, rule_runner=_rule_skipping("scripts/", "pkg/"))["guards"][0]
    assert g["seeds"][0]["status"] == "missed"
    assert g["fixes"][0]["status"] == "invalid" and "says nothing" in g["fixes"][0]["note"]


def test_a_rule_that_cannot_run_makes_the_seed_invalid(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, rule={"tool": "ruff", "select": ["S110"]})
    r = _run(out, mirrors, seeds, rule_runner=lambda *a: None)
    assert {s["status"] for s in r["guards"][0]["seeds"]} == {"invalid"}


def test_an_unmerged_guard_is_invalid(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch)
    pack = out / "agent_packs/pack-class-silent-failure.yaml"
    pack.write_text(pack.read_text().replace(_git(tmp_path / "mirror/demo", "rev-parse", "HEAD"), "f" * 40))
    g = _run(out, mirrors, seeds)["guards"][0]
    assert g["status"] == "invalid" and "isn't on the mirror" in g["note"]


def _replace_present(text: str, old: str, new: str) -> str:
    # str.replace is a no-op when *old* is missing, and again when it equals *new*. Either leaves a
    # regression test asserting on a rewrite that never happened.
    assert old and old in text
    replaced = text.replace(old, new)
    assert replaced != text
    return replaced


def test_a_missing_rewrite_target_is_not_a_silent_noop() -> None:
    marker = '    files = sorted((REPO / "pkg").rglob("*.py"))\n'
    with pytest.raises(AssertionError):
        _replace_present("def test_repo_is_clean():\n    pass\n", marker, "listed\n")
    with pytest.raises(AssertionError):
        _replace_present("commit: abc\n", "deadbeef", "cafebabe")
    with pytest.raises(AssertionError):
        _replace_present("commit: abc\n", "abc", "abc")
    assert _replace_present(f"keep\n{marker}tail\n", marker, "listed\n") == "keep\nlisted\ntail\n"


def test_a_guard_test_that_lists_files_with_git_runs_on_the_export(tmp_path: Path, monkeypatch) -> None:
    # #771: the export is class_packs._export's, which was a bare ``git archive``; a proof test listing the
    # repo with ``git ls-files`` (as ``tests/repo_files.repo_files()`` does) exited 128 there, so the guard read
    # as "already fails unplanted". The clean export and each planted copy are git checkouts.
    listed = ('    files = [REPO / p for p in __import__("subprocess").run(\n'
              '        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "pkg/*.py"],\n'
              '        cwd=REPO, capture_output=True, check=True).stdout.decode().split("\\0") if p]\n')
    out, mirrors, seeds = _setup(tmp_path, monkeypatch)
    repo = tmp_path / "mirror" / "demo"
    old = _git(repo, "rev-parse", "HEAD")
    test = repo / "tests/test_guard.py"
    marker = '    files = sorted((REPO / "pkg").rglob("*.py"))\n'
    test.write_text(_replace_present(test.read_text(), marker, listed))
    _git(repo, "commit", "-qam", "list with git")
    pack = out / "agent_packs/pack-class-silent-failure.yaml"
    pack.write_text(_replace_present(pack.read_text(), old, _git(repo, "rev-parse", "HEAD")))
    g = _run(out, mirrors, seeds)["guards"][0]
    assert g["status"] == "ok", g
    assert {s["seed"]: s["status"] for s in g["seeds"]} == {"t_except_pass": "caught", "t_except_continue": "caught"}


def test_the_mirror_is_never_written(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch)
    repo = tmp_path / "mirror" / "demo"
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}
    _run(out, mirrors, seeds)
    after = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}
    assert before == after and _git(repo, "status", "--porcelain") == ""


# ── planting and seed templates ──────────────────────────────────────────────

def test_plant_puts_imports_after_the_last_import_and_code_at_the_end() -> None:
    seed = gs.Seed(id="x", cls="c", code="def _seeded_x():\n    return json.dumps(1)\n", imports=("import json",))
    src = '"""Doc."""\nfrom __future__ import annotations\n\nimport os\n\nVALUE = os.sep\n'
    new, first, last = gs.plant(src, seed)
    lines = new.splitlines()
    assert lines[3:5] == ["import os", "import json"]
    assert lines[first - 1] == "def _seeded_x():" and last == len(lines)
    ast.parse(new)
    new, first, _ = gs.plant('"""Only a docstring."""\n', seed)
    assert new.splitlines()[1] == "import json" and new.splitlines()[first - 1].startswith("def _seeded_x")


def test_the_checked_in_seeds_are_valid() -> None:
    seeds = gs.load_seeds()
    assert {"silent_failure", "ssrf", "info_leak"} <= set(seeds)
    assert all(len(v) >= 2 for v in seeds.values())  # min_n is two seeds per guard


def test_a_seed_without_its_marker_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "s.yaml"
    bad.write_text("c:\n  - id: a\n    code: |\n      def other():\n          pass\n")
    with pytest.raises(ValueError, match="_seeded_a"):
        gs.load_seeds(bad)


# ── variants (#155) ──────────────────────────────────────────────────────────

VARIANT_SEEDS = """\
silent_failure:
  - id: t_except_pass
    code: |
      def _seeded_t_except_pass(path):
          try:
              open(path).read()
          except Exception:
              pass
    dodges:
      - id: t_continue
        code: |
          def _seeded_t_continue(paths):
              for p in paths:
                  try:
                      open(p).read()
                  except Exception:
                      continue
    fixes:
      - id: t_raise
        code: |
          def _seeded_t_raise(path):
              try:
                  return open(path).read()
              except OSError as exc:
                  raise RuntimeError("unreadable") from exc
"""


def _variants(tmp_path: Path, monkeypatch, **kw) -> dict:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, **kw)
    seeds.write_text(VARIANT_SEEDS)
    return _run(out, mirrors, seeds)


def _gates(result: dict) -> dict:
    return {g.id: g for g in build_gates(None, None, guard_seeded=result)}


def test_variants_are_caught_or_silent_and_kept_apart_from_the_seeds(tmp_path: Path, monkeypatch) -> None:
    r = _variants(tmp_path, monkeypatch)
    g = r["guards"][0]
    assert [(s["seed"], s["of"], s["status"]) for s in g["dodges"]] == [("t_continue", "t_except_pass", "caught")]
    assert [(s["seed"], s["status"]) for s in g["fixes"]] == [("t_raise", "missed")]
    assert {s["file"] for s in [*g["seeds"], *g["dodges"], *g["fixes"]]} == {g["seeds"][0]["file"]}
    assert r["summary"]["planted"] == 1  # variants are not seeds
    assert r["variants"] == {"dodges": {"n": 1, "right": 1, "invalid": 0}, "fixes": {"n": 1, "right": 1, "invalid": 0}}
    assert _gates(r)["guards.dodge_recall"].status == "insufficient"  # one variant is below the minimum


def test_a_missed_dodge_leaves_seeded_recall_alone(tmp_path: Path, monkeypatch) -> None:
    r = _variants(tmp_path, monkeypatch, kinds="(ast.Pass,)")
    gates = _gates(r)
    assert gates["guards.dodge_recall"].value == 0.0 and "t_continue" in gates["guards.dodge_recall"].note
    assert gs.recall_metric(r)["rate"] == gs.recall_metric({**r, "guards": [
        {**g, "dodges": [], "fixes": []} for g in r["guards"]]})["rate"]
    assert r["guards"][0]["seeds"][0]["status"] == "caught"


def test_a_guard_that_fires_on_a_fix_is_a_false_alarm(tmp_path: Path, monkeypatch) -> None:
    r = _variants(tmp_path, monkeypatch, kinds="(ast.Pass, ast.Continue, ast.Raise)")
    gate = _gates(r)["guards.fix_silence"]
    assert gate.value == 0.0 and "t_raise" in gate.note


def test_a_dodge_of_a_seed_the_guard_misses_is_not_counted(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch)
    seeds.write_text(VARIANT_SEEDS.replace("          pass\n", "          return None\n"))  # this guard misses it
    r = _run(out, mirrors, seeds)
    assert r["guards"][0]["seeds"][0]["status"] == "missed"
    d = r["guards"][0]["dodges"][0]
    assert d["status"] == "invalid" and "nothing was dodged" in d["note"]
    assert _gates(r)["guards.dodge_recall"].value is None


def test_a_variant_whose_rule_cannot_run_is_invalid(tmp_path: Path, monkeypatch) -> None:
    out, mirrors, seeds = _setup(tmp_path, monkeypatch, rule={"tool": "ruff", "codes": ["S110"]})
    seeds.write_text(VARIANT_SEEDS)
    r = _run(out, mirrors, seeds, rule_runner=lambda *a: None)
    assert r["guards"][0]["fixes"][0]["status"] == "invalid"
    assert _gates(r)["guards.fix_silence"].value is None


def test_variants_share_the_seed_id_space_and_do_not_nest(tmp_path: Path) -> None:
    f = tmp_path / "s.yaml"
    f.write_text(VARIANT_SEEDS.replace("t_continue", "t_except_pass"))
    with pytest.raises(ValueError, match="duplicate"):
        gs.load_seeds(f)
    f.write_text("c:\n  - id: a\n    code: 'def _seeded_a(): pass'\n    dodges:\n      - id: b\n"
                 "        code: 'def _seeded_b(): pass'\n        fixes: [{id: c, code: 'def _seeded_c(): pass'}]\n")
    with pytest.raises(ValueError, match="variants of its own"):
        gs.load_seeds(f)
