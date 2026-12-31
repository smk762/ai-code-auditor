"""``auditor.eval_seeded``: which modules a seeded mutant may be written into."""
from __future__ import annotations

from pathlib import Path

from auditor import eval_seeded


def test_new_api_probe_tests_are_written_into_the_base_tree(tmp_path: Path, monkeypatch) -> None:
    """The control is dropped when the probe test is missing on dev, so both trees must contain it."""
    from auditor import evidence

    clean = tmp_path / "clean"
    (clean / "pkg").mkdir(parents=True)
    (clean / "pkg" / "__init__.py").write_text("")
    mod = clean / "pkg" / "mod.py"
    mod.write_text("def compute(value):\n    return value + 1\n")
    test = clean / "tests" / "test_mod.py"
    test.parent.mkdir()
    test.write_text("def test_compute():\n    assert True\n")
    seen: dict[str, dict[str, bool]] = {}

    def fake_repro(patched, base_tree, tests, **kw):
        base = base_tree()
        for rel in tests:
            if "test_seeded" not in rel:
                continue
            seen[rel] = {"base": (base / rel).is_file(), "patched": (patched / rel).is_file()}
        return evidence.ReproResult(tool="pytest", patched={}, base={})

    monkeypatch.setattr(evidence, "python_repro", fake_repro)
    work = tmp_path / "work"
    work.mkdir()
    eval_seeded._judge_pair("r", clean, clean, test, mod, "flip", mod.read_text(),
                            ["tests/test_mod.py::test_compute"], work, tmp_path, 30)
    assert seen["tests/test_seeded_probe.py"] == {"base": True, "patched": True}
    assert seen["tests/test_seeded_kw_probe.py"] == {"base": True, "patched": True}


def test_a_module_symlinked_out_of_the_tree_is_never_a_target(tmp_path: Path) -> None:
    # pack-ai-code-auditor-b89e761bb7: the mutant is written to the module's path, and a symlink there (kept by the
    # export and by copytree(symlinks=True)) took the write onto whatever it pointed at, outside the tree.
    outside = tmp_path / "outside.py"
    outside.write_text("def f(x):\n    return x < 1\n")
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg/linked.py").symlink_to(outside)
    (root / "pkg/real.py").write_text("def g(x):\n    return x < 1\n")
    (root / "tests").mkdir()
    t = root / "tests/test_x.py"
    t.write_text("from pkg.linked import f\nfrom pkg.real import g\n")
    assert [(m.name, fn) for m, fn in eval_seeded.targets(root, t)] == [("real.py", "g")]


def test_a_module_behind_an_absolute_link_that_stays_in_the_tree_is_never_a_target(tmp_path: Path) -> None:
    # pack-ai-code-auditor-96d27cdaa9: such a link passed the "resolves inside the tree" check, and is copied as it
    # is into each mutant tree, where the mutant written to it landed in the clean tree instead
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "real").mkdir()
    (root / "real/impl.py").write_text("def f(x):\n    return x < 1\n")
    (root / "pkg/linked.py").symlink_to(root / "real/impl.py")
    (root / "linkdir").symlink_to(root / "real", target_is_directory=True)
    (root / "pkg/real.py").write_text("def g(x):\n    return x < 1\n")
    (root / "tests").mkdir()
    t = root / "tests/test_x.py"
    t.write_text("from pkg.linked import f\nfrom linkdir.impl import f\nfrom pkg.real import g\n")
    assert [(m.name, fn) for m, fn in eval_seeded.targets(root, t)] == [("real.py", "g")]


def test_a_test_helper_is_never_a_target(tmp_path: Path) -> None:
    # 2026-W51: a mutant seeded into argus-mask's tests/helpers.py made a "fix" that changes only test files. The bar
    # copies those onto dev, so no test fails there, and it refused the fix: seeded recall read 5/6 and suspended all
    # autonomy (sus-d0d739270a) over a case no fix could prove.
    root = tmp_path / "repo"
    (root / "src/pkg").mkdir(parents=True)
    (root / "src/pkg/geometry.py").write_text("def area(x):\n    return x * 2\n")
    (root / "tests").mkdir()
    (root / "tests/helpers.py").write_text("def make_face(x):\n    return x is None\n")
    (root / "test_support.py").write_text("def probe(x):\n    return x < 1\n")
    t = root / "tests/test_x.py"
    t.write_text("from tests.helpers import make_face\nfrom test_support import probe\nfrom pkg.geometry import area\n")
    assert [(m.name, fn) for m, fn in eval_seeded.targets(root, t)] == [("geometry.py", "area")]


def test_a_mirror_whose_export_times_out_has_no_scenarios_and_the_run_goes_on(tmp_path: Path, monkeypatch) -> None:
    import random
    import subprocess

    asked: list[str] = []

    def slow(cmd: list[str], **kw):
        asked.append(cmd[-1])
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    monkeypatch.setattr(eval_seeded.subprocess, "run", slow)
    got = eval_seeded.scenarios_for_repo("r", tmp_path, tmp_path / "work", rng=random.Random(0), want=1,
                                         venv_cache=tmp_path / "v", timeout_s=1, budget_s=1)
    assert got == [] and asked == ["origin/dev", "HEAD"]
