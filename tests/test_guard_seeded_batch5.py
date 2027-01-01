"""guard_seeded: symlinked plant sites, leaked planted trees, bytes paths in the tracer and
malformed class packs (batch 5 packs b7ee8ec406, 7743857676, a0815ae033, 393dc28107)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import guard_seeded as gs
from auditor.agent_pack import packs_dir

SEED = gs.Seed(id="x", cls="c", code="def _seeded_x():\n    pass\n")
CLEAN_SRC = "import os\n\n\ndef f():\n    return os.sep\n"


def _runner(*, raise_after_base: bool = False):
    def run(clean: Path, base, tests):
        base()
        if raise_after_base:
            raise RuntimeError("the proof runner timed out")
        return SimpleNamespace(patched={"tests/t.py::t": "passed"}, repro=[])
    return run


def test_a_symlinked_plant_site_never_writes_through_the_link(tmp_path: Path) -> None:
    outside = tmp_path / "mirror_file.py"
    outside.write_text(CLEAN_SRC)
    clean = tmp_path / "clean"
    (clean / "pkg").mkdir(parents=True)
    (clean / "pkg" / "a.py").symlink_to(outside)
    work = tmp_path / "work"
    work.mkdir()
    r = gs._check_seed(SEED, clean, work, "pkg/a.py", ["tests/t.py"], None, _runner(), None)
    assert outside.read_text() == CLEAN_SRC
    assert r.status == "invalid" and "symlink" in r.note


def test_a_symlinked_plant_directory_never_writes_through_the_link(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "a.py").write_text(CLEAN_SRC)
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "pkg").symlink_to(outside, target_is_directory=True)
    work = tmp_path / "work"
    work.mkdir()
    r = gs._check_seed(SEED, clean, work, "pkg/a.py", ["tests/t.py"], None, _runner(), None)
    assert (outside / "a.py").read_text() == CLEAN_SRC
    assert r.status == "invalid"


def test_the_planted_tree_is_removed_when_the_runner_raises(tmp_path: Path) -> None:
    clean = tmp_path / "clean"
    (clean / "pkg").mkdir(parents=True)
    (clean / "pkg" / "a.py").write_text(CLEAN_SRC)
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(RuntimeError):
        gs._check_seed(SEED, clean, work, "pkg/a.py", ["tests/t.py"], None, _runner(raise_after_base=True), None)
    assert not (work / "planted-x").exists()


def test_the_tracer_survives_a_bytes_path(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "guard_scope_trace.py").write_text(gs._TRACER)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "data.txt").write_text("hi")
    (tree / "test_b.py").write_text(
        "import os\n\n\ndef test_reads_bytes_path():\n"
        "    p = os.fsencode(os.path.join(os.path.dirname(__file__), 'data.txt'))\n"
        "    with open(p) as fh:\n        assert fh.read() == 'hi'\n")
    out = tmp_path / "read.json"
    env = {**os.environ, "PYTHONPATH": str(plugin), "PYTHONDONTWRITEBYTECODE": "1",
           "GUARD_TRACE_ROOT": str(tree), "GUARD_TRACE_OUT": str(out)}
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "guard_scope_trace",
                           "test_b.py"], cwd=tree, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "data.txt" in json.loads(out.read_text())


def test_the_tracer_records_what_fixtures_read(tmp_path: Path) -> None:
    from auditor import validator

    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    for name in ("setup", "teardown", "called", "collected"):
        (tree / f"{name}.txt").write_text("hi")
    (tree / "tests" / "test_f.py").write_text(
        "from pathlib import Path\n\nimport pytest\n\nROOT = Path(__file__).resolve().parents[1]\n"
        "(ROOT / 'collected.txt').read_text()\n\n\n"
        "@pytest.fixture(scope='session')\ndef src():\n    yield (ROOT / 'setup.txt').read_text()\n"
        "    (ROOT / 'teardown.txt').read_text()\n\n\n"
        "def test_it(src):\n    assert src == (ROOT / 'called.txt').read_text()\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(validator, "ensure_test_venv", lambda *_a, **_k: (Path(sys.executable), ""))
        got = gs.trace_proof(tree, "tests/test_f.py", venv_cache=tmp_path / "venvs", timeout_s=60)
    assert set(got.outcomes.values()) == {"passed"}, got.note
    assert {f for f in got.files if f.endswith(".txt")} == {"setup.txt", "teardown.txt", "called.txt"}


def _class_pack(d: Path, name: str, data: dict) -> None:
    (d / f"{name}.yaml").write_text(json.dumps({"kind": "class_guard", **data}))


def test_one_malformed_class_pack_never_aborts_the_scan(tmp_path: Path) -> None:
    d = packs_dir(tmp_path)
    d.mkdir(parents=True)
    proven = {"commit": "a" * 40, "proof_test": "tests/t.py", "proof": {"status": "proven"}}
    _class_pack(d, "pack-class-a", {"governance": {"class_id": "a", "class_guard": {"r1": proven}}})  # no id
    _class_pack(d, "pack-class-b", {"work_item_id": "pack-class-b", "governance": "oops"})
    _class_pack(d, "pack-class-c", {"work_item_id": "pack-class-c",
                                    "governance": {"class_id": "c", "class_guard": {"r1": {**proven, "proof": "x"},
                                                                                    "r2": proven}}})
    got = [(p, c, r) for p, c, r, _ in gs.proven_guards(tmp_path)]
    assert got == [("pack-class-a", "a", "r1"), ("pack-class-c", "c", "r2")]


def _git_mirror(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "mirror"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.py").write_text(CLEAN_SRC, encoding="utf-8")
    (repo / "pkg" / "b.py").write_text(CLEAN_SRC, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "t.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    for args in (
        ["init", "-q", "-b", "dev"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
        ["add", "."],
        ["commit", "-qm", "init"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return repo, sha


def test_rule_skips_site_runs_both_site_and_neutral_paths(tmp_path: Path) -> None:
    """pack-ai-code-auditor-1a329b7257: path-skip detection must run the rule on the site's real path as well
    as the neutral probe path, never redrawing when the rule fails (returns None) or fires on the real path."""
    import random

    mirror, sha = _git_mirror(tmp_path)
    _, first, _ = gs.plant(CLEAN_SRC, SEED)
    hit = [SimpleNamespace(line=first, code="R1")]
    rec = {"commit": sha, "proof_test": "tests/t.py", "rule": {"tool": "ruff", "id": "r"},
           "proof": {"status": "proven"}}

    def ok_tracer(clean: Path, test: str) -> gs.Trace:
        return gs.Trace(outcomes={"tests/t.py::test_ok": "passed"}, files=["pkg/a.py", "pkg/b.py"])

    # 1. Rule fails (returns None) on the real site during the skip probe -> must not mark site skipped or redraw.
    real_calls: dict[str, int] = {}

    def real_none_on_probe(src: str, path: str, rule: dict):
        if path.startswith("pkg/"):
            real_calls[path] = real_calls.get(path, 0) + 1
            return [] if real_calls[path] == 1 else None
        return hit

    g_none = gs.eval_guard("pack-class-c", "c", "r", rec, mirror, [SEED],
                           runner=_runner(), tracer=ok_tracer, rng=random.Random(0),
                           rule_runner=real_none_on_probe)
    assert len(g_none.seeds) == 1
    assert g_none.seeds[0].status == "missed"
    assert g_none.seeds[0].skipped_sites == []
    assert "neutral path" in g_none.seeds[0].note

    # 2. Rule fires on the real site during the skip probe -> not a path skip, must not redraw.
    hit_calls: dict[str, int] = {}

    def real_hits_on_probe(src: str, path: str, rule: dict):
        if path.startswith("pkg/"):
            hit_calls[path] = hit_calls.get(path, 0) + 1
            return [] if hit_calls[path] == 1 else hit
        return hit

    g_hit = gs.eval_guard("pack-class-c", "c", "r", rec, mirror, [SEED],
                          runner=_runner(), tracer=ok_tracer, rng=random.Random(0),
                          rule_runner=real_hits_on_probe)
    assert len(g_hit.seeds) == 1
    assert g_hit.seeds[0].status == "missed"
    assert g_hit.seeds[0].skipped_sites == []

    # 3. Rule genuinely skips pkg/a.py (returns [] on pkg/a.py, hits on neutral and pkg/b.py) -> redraws to pkg/b.py.
    def skips_a(src: str, path: str, rule: dict):
        return [] if path == "pkg/a.py" else hit

    class _PickAFirst(random.Random):
        def choice(self, seq):
            return "pkg/a.py" if "pkg/a.py" in seq else seq[0]

    g_skip = gs.eval_guard("pack-class-c", "c", "r", rec, mirror, [SEED],
                           runner=_runner(), tracer=ok_tracer, rng=_PickAFirst(0),
                           rule_runner=skips_a)
    assert len(g_skip.seeds) == 1
    assert g_skip.seeds[0].skipped_sites == ["pkg/a.py"]
    assert g_skip.seeds[0].file == "pkg/b.py"
    assert g_skip.seeds[0].status == "caught"
