"""``auditor.eval_seeded``: which modules a seeded mutant may be written into."""
from __future__ import annotations

from pathlib import Path

from auditor import eval_seeded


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
