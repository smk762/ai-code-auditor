"""Open ``path_traversal`` packs closed by moving onto ``argus_cortex.fs`` (#771). Each test names its pack (short
id) and fails on the code before the move: a path or name from data (a finding, INDEX.json, a decision, a scanner's
reply, a patch, a queue file, a pack id) reached the filesystem outside its root."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import (agent_pack, callers, class_gold, extraction, finding_class_council, fix_loop, fixer_eval,
                     guard_seeded, pack_loop, suite_rules, validate_node, validator, workaround)

DEF = "def leaked():\n    return 1\n"


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path]:
    """(root, outside): a checkout and a directory beside it that nothing may read or write through root."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    return root, outside


def test_a_finding_path_never_reads_a_symbol_outside_the_checkout(trees) -> None:
    # e73547cbe0 1ade73c80e 6ef53114c7
    root, outside = trees
    (outside / "s.py").write_text(DEF)
    (root / "a.py").write_text(DEF)
    assert callers.enclosing_symbol(root, "a.py", 2) == "leaked"
    assert callers.enclosing_symbol(root, str(root / "a.py"), 2) == "leaked"
    for path in ("../outside/s.py", f"{root}/../outside/s.py", str(outside / "s.py")):
        assert callers.enclosing_symbol(root, path, 2) == "", path


def test_an_index_path_never_loads_a_pack_outside_the_output_dir(tmp_path: Path) -> None:  # f2f0cfff47
    out = tmp_path / "out"
    (out / "agent_packs").mkdir(parents=True)
    (tmp_path / "planted.yaml").write_text("work_item_id: x\n")
    agent_pack.index_path(out).write_text(json.dumps({"packs": [{"id": "pack/x", "path": "../planted.yaml"}]}))
    assert agent_pack.load_pack(out, "pack/x") is None


def test_a_decision_unit_path_is_read_only_under_its_repo(trees) -> None:  # 42c777af2b
    root, outside = trees
    (outside / "m.py").write_text(DEF)
    (root / "m.py").write_text(DEF)
    rows = extraction.progress({"units": [{"repo": "r", "path": "m.py", "symbol": "leaked"},
                                          {"repo": "r", "path": "../outside/m.py", "symbol": "leaked"}]},
                               {"r": root})
    assert [r["state"] for r in rows] == ["left", "unknown"]


def test_a_suite_rule_hit_outside_the_repo_is_dropped(trees, tmp_path: Path) -> None:  # d4813d96c1
    root, outside = trees
    (root / "app.py").write_text("x = 1\n")
    # the outside targets exist on disk, so only the containment check can drop them
    (outside / "x.py").write_text("x = 1\n")
    (outside / "y.py").write_text("y = 1\n")
    scan = {"rules": {"r": {"class": "secret_exposure", "kind": "guard", "severity": "LOW", "message": "m"}},
            "hits": [{"rule": "r", "path": p, "line": 1}
                     for p in ("app.py", "../outside/x.py", str(outside / "y.py"))]}
    cdir = tmp_path / "suite-rules"
    cdir.mkdir()
    (cdir / "catalogue.toml").write_text("version = 1\n")
    (cdir / "check.py").write_text(f"print({json.dumps(json.dumps(scan))})\n")
    assert [f.file_path for f in suite_rules.scan("r", root, cdir=cdir)] == [str(root / "app.py")]


def test_a_seed_is_never_planted_outside_the_tree(trees) -> None:  # b3f60ff0e3 e32e12dc9c
    root, outside = trees
    (outside / "m.py").write_text(DEF)
    (root / "lib").symlink_to(outside)
    (root / "ok.py").write_text(DEF)
    assert guard_seeded._plantable(root, "ok.py", set())
    assert not guard_seeded._plantable(root, str(outside / "m.py"), set())
    assert not guard_seeded._plantable(root, "lib/m.py", set())


def test_the_judge_never_writes_through_a_link_out_of_its_tree(tmp_path: Path, monkeypatch) -> None:  # f6b64b75cb
    # export() already refuses a committed link out; this keeps the judge's own writes contained if one gets in.
    outside = tmp_path / "outside"
    outside.mkdir()

    def export(mirror, sha, dest):
        dest.mkdir(parents=True)
        (dest / "lib").symlink_to(outside)

    monkeypatch.setattr(fixer_eval, "export", export)
    candidate = tmp_path / "cand"
    (candidate / "lib").mkdir(parents=True)
    (candidate / "lib" / "x.py").write_text(DEF)
    task = fixer_eval.Task("pack-r-1", "r", "sha", "lib/x.py", "LOW", [])
    with pytest.raises(ValueError):
        fixer_eval.judge(task, candidate, tmp_path, tmp_path / "w", tmp_path / "v", suite=lambda t: {})
    # Any name through the link (a report, a rename, a sidecar), not only the candidate's x.py.
    assert list(outside.iterdir()) == []


def test_a_test_path_never_reads_files_outside_the_root(trees) -> None:  # 9a3feaed7f
    root, outside = trees
    (outside / "test_x.py").write_text("import yaml\n")
    (root / "test_ok.py").write_text("import numpy\n")
    assert validator.loose_test_deps(root, ["test_ok.py"]) == ["numpy"]
    assert validator.loose_test_deps(root, [str(outside / "test_x.py"), "../outside/test_x.py"]) == []


def test_a_patch_link_out_of_the_tree_is_never_linted(trees, monkeypatch) -> None:
    # d4a72220e4 6a042e7516 a7c963124b
    root, outside = trees
    (outside / "x.py").write_text("x = 1\n")
    (root / "ok.py").write_text("x = 1\n")
    (root / "link.py").symlink_to(outside / "x.py")
    linted: list[list[str]] = []

    def lint(tree, files, timeout_s):
        linted.append(files)
        return validator.ValidationResult(passed=False, tool="lint_only", duration_ms=0, errors=["stop"], raw_output="")

    monkeypatch.setattr(validator, "_lint_files", lint)
    validator.validate_patch_tree(SimpleNamespace(name="r", path=str(root)), root, ["ok.py", "link.py"],
                                  cache_dir=root.parent / "c")
    assert linted == [["ok.py"]]


def test_a_patch_link_out_of_the_tree_is_never_run_by_node(trees, monkeypatch) -> None:  # f6ace4eb0d
    root, outside = trees
    (outside / "x.js").write_text("1\n")
    (root / "ok.js").write_text("1\n")
    (root / "link.js").symlink_to(outside / "x.js")
    checked: list[list[str]] = []
    monkeypatch.setattr(validate_node.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(validate_node, "_syntax_check",
                        lambda tree, files, timeout_s: checked.append(files) or validator.ValidationResult(
                            passed=True, tool="node --check", duration_ms=0, errors=[], raw_output=""))
    validate_node.validate_node_projects(root, ["ok.js", "link.js"], cache_dir=root.parent / "c")
    assert checked == [["ok.js"]]


def test_the_project_of_a_linked_path_is_found_from_where_it_really_is(trees) -> None:  # 63ee8e03ff
    root, _ = trees
    (root / "web" / "src").mkdir(parents=True)
    (root / "web" / "package.json").write_text("{}")
    (root / "web" / "src" / "a.js").write_text("1\n")
    (root / "alias").symlink_to(root / "web" / "src")
    assert validate_node.node_root(root, "alias/a.js") == (root / "web").resolve()
    assert validate_node.node_root(root, "../outside/a.js") is None


def test_workaround_scan_reads_nothing_outside_the_repo(trees) -> None:  # 4d26175ce2 665a40dbf9
    root, outside = trees
    hack = "x = 1  # HACK: the SDK drops the header\n"
    (outside / "x.py").write_text(hack)
    (root / "link.py").symlink_to(outside / "x.py")
    (root / "ok.py").write_text(hack)
    assert [Path(f.file_path).name for f in workaround.scan("r", root)] == ["ok.py"]
    assert workaround.scan("r", root, [str(outside / "x.py"), "link.py"]) == []


def test_a_gold_set_name_is_one_file_name(tmp_path: Path) -> None:  # b163e895b7
    assert class_gold.labels_path(tmp_path, "test3") == tmp_path / "finding_classes_test3.jsonl"
    class_gold.queue_path(tmp_path).write_text(json.dumps({"set": "../../x"}))
    for name in ("../x", None):
        with pytest.raises(ValueError):
            class_gold.labels_path(tmp_path, name)


def test_a_pack_id_never_reads_a_file_outside_the_packs_dir(tmp_path: Path) -> None:  # 070d587864
    packs = tmp_path / "packs"
    packs.mkdir()
    (tmp_path / "planted.yaml").write_text("narrative: {description: leaked}\n")
    (packs / "pack-r-1.yaml").write_text("narrative: {description: ok}\n")
    assert finding_class_council.pack_context("pack-r-1", packs)["description"] == "ok"
    assert finding_class_council.pack_context("../planted", packs) == {}


def test_a_pack_id_never_names_a_worktree_outside_the_checkouts_dir(tmp_path: Path, monkeypatch) -> None:
    # badcf44ace
    calls: list[tuple] = []
    monkeypatch.setattr(pack_loop, "_git", lambda *a: calls.append(a) or "")
    with pytest.raises(ValueError):
        pack_loop.make_worktree(tmp_path / "repo", "pack-../../x")
    assert calls == []
    path, branch = pack_loop.make_worktree(tmp_path / "repo", "pack-r-1")
    assert path == tmp_path / "repo-pl-r-1" and branch.endswith("r-1")


def test_a_session_id_never_writes_a_trace_outside_its_dir(tmp_path: Path) -> None:  # b73a4a9dad
    chat = SimpleNamespace(model="m", agent="a", turns=0, spent=0.0, effort="", trace=[], tools=[], prompt_sha="", served=[],
                           archived="", messages=[{"role": "user", "content": "x"}])
    out = tmp_path / "a" / "b" / "out"
    fix_loop._write_trace(out, "../x", chat)
    fix_loop._write_trace(out, "fl-1", chat)
    escaped = (out / "../x.json").resolve()
    assert escaped.is_relative_to(tmp_path) and not escaped.exists()
    assert sorted(p.name for p in tmp_path.rglob("*.json")) == ["fl-1.json"]
    assert sorted(p.name for p in tmp_path.rglob("*.gz")) == ["fl-1.json.gz"]

