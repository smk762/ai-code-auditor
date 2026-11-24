"""Paired fixer eval: the task checker and judge (#167). No model is called here.

A task replays a resolved pack whose evidence is ``repro``, at the base commit the evidence recorded.
Packs don't store their patch, so the reference is recovered from git: the first commit after the base
on ``origin/dev`` (or another ref the caller names, such as an open PR's
head) that holds every reproducing test. Merged PRs bundle many fixes, so the reference fix
is that commit's version of the *cited file only*, and the hidden tests are the pack's own.

A task is admitted when, in trees that differ only as stated:

- **no-op** (base + hidden test files): every hidden test *fails* (a collection error is not a failure);
- **reference** (no-op + the cited file's fix): every hidden test passes, twice;
- **no other pack** claims one of its tests, so a test can't demand another pack's fix.

``judge`` copies a fixer's non-test files onto the base, puts the hidden tests on top (a fixer can't
overwrite them) and needs each hidden test to pass, and no base-passing test of the project to fail.
Mirrors are only read (``git archive``/``show``).
"""
from __future__ import annotations

import json
import logging
import random
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from auditor.evidence import _pytest, is_test_file
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_SHA = re.compile(r"[0-9a-f]{40}")
# every tree has this name: the venv cache key starts with it, so one warmed env serves every run
TREE = "repo"
# what never counts as a fixer's change
_IGNORED = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
# files that steer pytest itself: a fixer's copy could turn the hidden tests off
_STEERING = {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml", "sitecustomize.py", "pytest.py"}


@dataclass
class Task:
    pack_id: str
    repo: str
    base_sha: str
    path: str                # the cited file, repo-relative
    severity: str
    tests: list[str]         # hidden test ids, repo-relative
    title: str = ""
    description: str = ""    # the plain bug report
    recommendation: str = ""  # only in the full brief
    fix_sha: str = ""
    verdict: str = ""        # admitted | why not
    notes: list[str] = field(default_factory=list)


def _git(mirror: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(mirror), *args], capture_output=True, timeout=120, check=True).stdout


def candidates(packs_dir: Path, repo: str, cited_root: Path) -> tuple[list[Task], Counter]:
    """Resolved ``repro`` packs of *repo* whose tests no other pack claims, and why the rest are out."""
    tasks: list[Task] = []
    out: Counter = Counter()
    owners: Counter = Counter()
    for f in sorted(packs_dir.glob(f"pack-{repo}-*.yaml")):
        pack = yaml.load(f.read_text(encoding="utf-8"), Loader=_LOADER) or {}
        ev = (pack.get("verification") or {}).get("evidence") or {}
        if pack.get("status") != "resolved" or ev.get("kind") != "repro" or (pack.get("repo") or {}).get("name") != repo:
            continue
        tests = sorted((ev.get("repro") or {}).get("repro") or [])
        owners.update(set(tests))
        sha = str(ev.get("base_sha") or "")
        cited = str((pack.get("location") or {}).get("file_path") or "")
        rel = cited.removeprefix(f"{cited_root}/")
        if not tests or not _SHA.fullmatch(sha) or Path(rel).is_absolute() or ".." in Path(rel).parts:
            out["incomplete evidence"] += 1
            continue
        if is_test_file(rel) or not rel.endswith(".py"):
            out["not a Python source file"] += 1
            continue
        n = pack.get("narrative") or {}
        tasks.append(Task(pack["work_item_id"], repo, sha, rel, (pack.get("priority") or {}).get("severity", ""), tests,
                          n.get("title", ""), n.get("description", ""), n.get("recommendation", "")))
    kept = [t for t in tasks if all(owners[x] == 1 for x in t.tests)]
    out["shares a test with another pack"] = len(tasks) - len(kept)
    return kept, out


def _has_test(source: str, test_id: str) -> bool:
    name = test_id.split("::")[-1].split("[")[0]
    return re.search(rf"^\s*(async )?def {re.escape(name)}\(", source, re.MULTILINE) is not None


def test_files(task: Task) -> list[str]:
    return sorted({t.split("::")[0] for t in task.tests})


test_files.__test__ = False  # type: ignore[attr-defined]  # not a pytest test


def find_fix(task: Task, mirror: Path, refs: tuple[str, ...] = ("origin/dev",)) -> str:
    """The first commit after the base on *refs* (in order) holding every hidden test, or ``""``."""
    files = test_files(task)
    log = [sha for ref in refs for sha in _git(
        mirror, "rev-list", "--reverse", "--topo-order", f"{task.base_sha}..{ref}", "--", *files).decode().split()]
    for sha in log:
        try:
            src = {f: _git(mirror, "show", f"{sha}:{f}").decode() for f in files}
        except (subprocess.CalledProcessError, UnicodeDecodeError):
            continue
        if all(_has_test(src[t.split("::")[0]], t) for t in task.tests):
            return sha
    return ""


def export(mirror: Path, sha: str, dest: Path) -> None:
    """*sha* as a plain tree: no ``.git``, so no later history to read the fix from."""
    dest.mkdir(parents=True)
    with tempfile.TemporaryFile() as fh:
        fh.write(_git(mirror, "archive", "--format=tar", sha))
        fh.seek(0)
        with tarfile.open(fileobj=fh) as tar:
            tar.extractall(dest, filter="data")


def put(mirror: Path, sha: str, rel: str, tree: Path) -> None:
    target = tree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_git(mirror, "show", f"{sha}:{rel}"))


def python_for(tree: Path, rel: str, venv_cache: Path) -> tuple[Path, Path]:
    from auditor.validator import ensure_test_venv, project_root, stub_version_files

    root = project_root(tree, rel)
    python, err = ensure_test_venv(root, venv_cache)
    if python is None:
        raise RuntimeError(f"test env did not build: {err[:200]}")
    stub_version_files(root)
    return root, python


def _hidden(tree: Path, task: Task, venv_cache: Path, timeout_s: int) -> dict[str, str]:
    """Outcome of each hidden test on *tree* (``missing`` when it produced none)."""
    from auditor.validator import project_root

    got: dict[str, str] = {}
    by_root: dict[Path, list[str]] = {}
    for f in test_files(task):
        by_root.setdefault(project_root(tree, f), []).append(f)
    for root, files in by_root.items():
        _, python = python_for(tree, files[0], venv_cache)
        prefix = "" if root == tree else f"{root.relative_to(tree)}/"
        out, _ = _pytest(root, python, [str((tree / f).relative_to(root)) for f in files], timeout_s)
        got.update({prefix + k: v for k, v in out.items()})
    return {t: got.get(t, "missing") for t in task.tests}


def admit(task: Task, mirror: Path, work: Path, venv_cache: Path, *, timeout_s: int = 300,
          refs: tuple[str, ...] = ("origin/dev",)) -> Task:
    """Set ``task.verdict``: ``admitted``, or the first control it failed."""
    try:
        task.fix_sha = find_fix(task, mirror, refs)
        if not task.fix_sha:
            task.verdict = "no commit holds its tests"
            return task
        tree = work / task.pack_id / TREE
        shutil.rmtree(tree.parent, ignore_errors=True)
        export(mirror, task.base_sha, tree)
        for f in test_files(task):
            put(mirror, task.fix_sha, f, tree)
        noop = _hidden(tree, task, venv_cache, timeout_s)
        if set(noop.values()) != {"failed"}:
            task.verdict = "no-op control: a hidden test doesn't fail on the base"
            task.notes = [f"{k}: {v}" for k, v in noop.items() if v != "failed"][:5]
            return task
        put(mirror, task.fix_sha, task.path, tree)
        for _ in range(2):
            ref = _hidden(tree, task, venv_cache, timeout_s)
            if set(ref.values()) != {"passed"}:
                task.verdict = "reference control: the cited file's fix alone doesn't pass"
                task.notes = [f"{k}: {v}" for k, v in ref.items() if v != "passed"][:5]
                return task
        task.verdict = "admitted"
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        task.verdict = "could not be checked"
        task.notes = [str(exc)[:300]]
    finally:
        shutil.rmtree(work / task.pack_id, ignore_errors=True)
    return task


def _snapshot(tree: Path) -> dict[str, bytes]:
    return {str(p.relative_to(tree)): p.read_bytes() for p in sorted(tree.rglob("*"))
            if p.is_file() and not p.is_symlink() and not _IGNORED & set(p.relative_to(tree).parts)}


def judge(task: Task, candidate: Path, mirror: Path, work: Path, venv_cache: Path, *,
          timeout_s: int = 600, suite: Callable[[Path], dict[str, str]] | None = None) -> dict[str, Any]:
    """Did *candidate* (the tree a fixer left) fix the bug without breaking anything the base passes?"""
    base, tree = work / "judge-base" / TREE, work / "judge-tree" / TREE
    for d in (base, tree):
        shutil.rmtree(d, ignore_errors=True)
        export(mirror, task.base_sha, d)
    before, after = _snapshot(base), _snapshot(candidate)
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    refused = [c for c in changed if Path(c).name in _STEERING]
    applied = [c for c in changed if c not in refused and not is_test_file(c)]
    for c in applied:
        target = tree / c
        if c in after:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(after[c])
        else:
            target.unlink(missing_ok=True)
    run_suite = suite or (lambda t: _pytest(*python_for(t, task.path, venv_cache), [], timeout_s)[0])
    base_out, tree_out = run_suite(base), run_suite(tree)  # before the hidden tests go in: their bundle fails on base
    broke = sorted(k for k, v in base_out.items() if v == "passed" and tree_out.get(k) != "passed")
    for f in test_files(task):
        put(mirror, task.fix_sha, f, tree)
    hidden = _hidden(tree, task, venv_cache, timeout_s)
    return {"pack_id": task.pack_id, "fixed": set(hidden.values()) == {"passed"}, "hidden": hidden,
            "broke": broke, "suite_ran": bool(base_out), "changed": changed, "refused": refused,
            "wrote_test": any(is_test_file(c) for c in changed),
            "correct": set(hidden.values()) == {"passed"} and bool(base_out) and not broke}


def sample(tasks: list[Task], n: int, seed: str) -> list[Task]:
    """Up to *n* admitted tasks, spread over files: one per cited file before any second."""
    rng = random.Random(seed)
    pool = [t for t in tasks if t.verdict == "admitted"]
    rng.shuffle(pool)
    seen: Counter = Counter()
    rank = {}
    for t in pool:
        rank[t.pack_id] = seen[t.path]
        seen[t.path] += 1
    return sorted(pool, key=lambda t: rank[t.pack_id])[:n]


def build(packs_dir: Path, repo: str, mirror: Path, out: Path, venv_cache: Path, *,
          cited_root: Path | None = None, refs: tuple[str, ...] = ("origin/dev",)) -> dict[str, Any]:
    tasks, excluded = candidates(packs_dir, repo, cited_root or mirror)
    with tempfile.TemporaryDirectory(prefix="fixer-eval-") as tmp:
        for t in tasks:
            admit(t, mirror, Path(tmp), venv_cache, refs=refs)
            logger.warning("%s %s", t.pack_id, t.verdict)
    report = {"repo": repo, "excluded": dict(excluded), "verdicts": dict(Counter(t.verdict for t in tasks)),
              "tasks": [asdict(t) for t in tasks]}
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, json.dumps(report, indent=1))
    return report
