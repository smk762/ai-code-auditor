"""Paired fixer eval: the task checker, the fixer interface and the judge (#167). No model is called here.

A fixer is anything that takes a task's prompt and a source tree and returns a :class:`FixerResult`:
the patch it made, how long it took, its usage as it reports it and why it stopped. :func:`attempt`
runs one fixer on one task: base tree in, patch out, the patch applied to a fresh base and judged.
Results are a report (``auditor/fixer_eval_stats.py``): nothing that resolves, closes or measures
packs reads them, and a fixer never sees the pack API, git history or the hidden tests.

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
It also records the patch's ``quality`` block (``auditor/fixer_quality.py``): size, scope, workarounds and
structure, a separate axis that never decides ``correct``. Mirrors are only read (``git archive``/``show``).
"""
from __future__ import annotations

import json
import logging
import random
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from argus_cortex.fs import safe_join, safe_name

from auditor import fixer_quality, yamlio
from auditor.evidence import _pytest, is_test_file, proves_a_bug
from auditor.fsutil import atomic_write_text
from auditor.safe_paths import extract_tar

logger = logging.getLogger(__name__)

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
    project: str = ""        # the cited file's project dir, repo-relative ("" = the top)
    venv: str = ""           # its test env's interpreter, relative to the venv cache


@dataclass
class FixerResult:
    """What a fixer hands back: the only interface the eval has with it."""
    patch: str               # a unified diff (``git diff --no-index`` form) against the base tree
    seconds: float
    usage: dict[str, Any]    # as the fixer reports it: tokens, usd, turns; free-form
    exit_reason: str         # done | timeout | error: ... | refused: ...


class Fixer(Protocol):
    name: str

    def fix(self, task: Task, prompt: str, tree: Path) -> FixerResult:
        """Change *tree* (a plain export of the task's base, no ``.git``) to fix the bug *prompt* describes."""
        ...


def _git(mirror: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(mirror), *args], capture_output=True, timeout=120, check=True).stdout


def repo_relative(cited: str, repo: str, cited_root: Path | None = None) -> str:
    """*cited* relative to its repo: the pack may cite the mirror or a working checkout of it."""
    if cited_root is not None and cited.startswith(f"{cited_root}/"):
        return cited.removeprefix(f"{cited_root}/")
    if not cited.startswith("/"):
        return cited
    for marker in (f"/mirrors/{repo}/", f"/{repo}/"):
        if marker in cited:
            return cited.split(marker, 1)[1]
    return cited


def candidates(packs_dir: Path, repo: str, cited_root: Path | None = None) -> tuple[list[Task], Counter]:
    """Resolved ``repro`` packs of *repo* whose tests no other pack claims, and why the rest are out."""
    tasks: list[Task] = []
    out: Counter = Counter()
    owners: Counter = Counter()
    for f in sorted(packs_dir.glob(f"pack-{repo}-*.yaml")):
        pack = yamlio.safe_load(f.read_text(encoding="utf-8")) or {}
        ev = (pack.get("verification") or {}).get("evidence") or {}
        if pack.get("status") != "resolved" or not proves_a_bug(ev) or (pack.get("repo") or {}).get("name") != repo:
            continue
        tests = sorted((ev.get("repro") or {}).get("repro") or [])
        owners.update(set(tests))
        sha = str(ev.get("base_sha") or "")
        cited = str((pack.get("location") or {}).get("file_path") or "")
        rel = repo_relative(cited, repo, cited_root)
        if not tests or not _SHA.fullmatch(sha) or Path(rel).is_absolute() or ".." in Path(rel).parts:
            out["incomplete evidence"] += 1
            continue
        if is_test_file(rel) or not rel.endswith(".py"):
            out["not a Python source file"] += 1
            continue
        if not all(".py::" in t for t in tests):
            out["a hidden test isn't a pytest test"] += 1
            continue
        n = pack.get("narrative") or {}
        # a pack file is named for its id: one missing the field (hand-edited, torn) still has a name
        tasks.append(Task(str(pack.get("work_item_id") or f.stem), repo, sha, rel, (pack.get("priority") or {}).get("severity", ""), tests,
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
    if not task.tests:
        return ""
    files = test_files(task)
    if not files:
        return ""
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
            extract_tar(tar, dest)


def put(mirror: Path, sha: str, rel: str, tree: Path) -> None:
    """Write *rel* as of *sha* into *tree*. *rel* comes from a pack (model output and patch paths), so a
    path that is absolute or leads out of *tree*, through ``..`` or a symlink, raises ``ValueError``
    before anything is created. ``cat-file blob`` reads a file only: a directory at *rel* fails instead of
    being written out as its tree listing, and it takes no diff options such as ``--output``."""
    target = safe_join(tree, rel, label="pack path")
    data = _git(mirror, "cat-file", "blob", f"{sha}:{rel}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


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
    tree = tree.resolve()
    by_root: dict[Path, list[str]] = {}
    for f in test_files(task):
        by_root.setdefault(project_root(tree, f), []).append(f)
    for root, files in by_root.items():
        _, python = python_for(tree, files[0], venv_cache)
        prefix = "" if root == tree else f"{root.relative_to(tree)}/"
        out, _ = _pytest(root, python, [str((tree / f).relative_to(root)) for f in files], timeout_s)
        got.update({prefix + k: v for k, v in out.items()})
    return {t: got.get(t, "missing") for t in task.tests}


def _record_env(task: Task, tree: Path, venv_cache: Path) -> None:
    """Build (or find) the cited file's test env and note where it is, for the fixer's prompt."""
    root, python = python_for(tree, task.path, venv_cache)
    rel = root.relative_to(tree.resolve())
    task.project = "" if str(rel) == "." else str(rel)
    try:
        task.venv = str(Path(python).relative_to(venv_cache.resolve()))
    except ValueError:  # an interpreter outside the cache (tests): name it as is
        task.venv = str(python)


def admit(task: Task, mirror: Path, work: Path, venv_cache: Path, *, timeout_s: int = 300,
          refs: tuple[str, ...] = ("origin/dev",), warm_only: bool = False) -> Task:
    """Set ``task.verdict``: ``admitted``, or the first control it failed.

    *warm_only* builds the test envs and stops (``warmed``): installs need the package index, so that
    step runs with a network and the controls run after it in a container that has none."""
    pack_dir: Path | None = None
    try:
        task.fix_sha = find_fix(task, mirror, refs)
        if not task.fix_sha:
            task.verdict = "no commit holds its tests"
            return task
        pack_dir = safe_join(work, safe_name(task.pack_id, label="pack id"), label="pack work")
        tree = pack_dir / TREE
        shutil.rmtree(pack_dir, ignore_errors=True)
        export(mirror, task.base_sha, tree)
        for f in test_files(task):
            put(mirror, task.fix_sha, f, tree)
        _record_env(task, tree, venv_cache)
        if warm_only:
            for f in test_files(task):
                python_for(tree, f, venv_cache)
            task.verdict = "warmed"
            return task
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
        if pack_dir is not None:
            shutil.rmtree(pack_dir, ignore_errors=True)
    return task


def _snapshot(tree: Path) -> dict[str, bytes]:
    return {str(p.relative_to(tree)): p.read_bytes() for p in sorted(tree.rglob("*"))
            if p.is_file() and not p.is_symlink() and not _IGNORED & set(p.relative_to(tree).parts)}


def drop_stubs(before: dict[str, bytes], after: dict[str, bytes]) -> dict[str, bytes]:
    """*after* without the version module and ``.dist-info`` the test-env helper writes into a tree:
    they are the checker's, not the fixer's change."""
    from auditor.validator import _VERSION_STUB

    stub = _VERSION_STUB.encode()
    return {k: v for k, v in after.items() if k in before
            or not (v == stub or any(part.endswith(".dist-info") for part in Path(k).parts))}


def _changed(before: dict[str, bytes], after: dict[str, bytes]) -> list[str]:
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def changed_files(base: Path, tree: Path) -> list[str]:
    before = _snapshot(base)
    return _changed(before, drop_stubs(before, _snapshot(tree)))


_C_ESCAPES = {"\"": "\\\"", "\\": "\\\\", "\a": "\\a", "\b": "\\b", "\t": "\\t", "\n": "\\n",
              "\v": "\\v", "\f": "\\f", "\r": "\\r"}


def _c_quoted(path: str) -> str:
    """*path* as git writes it inside a quoted header name with core.quotePath off (without the quotes)."""
    return "".join(_C_ESCAPES.get(ch) or (f"\\{ord(ch):03o}" if ord(ch) < 0x20 or ord(ch) == 0x7F else ch)
                   for ch in path)


def diff_trees(base: Path, tree: Path) -> str:
    """The fixer's change as one patch: what differs, ignoring caches, envs and checker stubs. A file either tree
    reaches only through a symlink (the file, or a directory above it) is absent from that tree, never read."""
    out = []
    before = _snapshot(base)
    after = drop_stubs(before, _snapshot(tree))
    for rel in _changed(before, after):
        a, b = base / rel, tree / rel
        # core.quotePath off: a non-ASCII path stays as it is in the header, not C-quoted ("caf\303\251.py"),
        # so the rewrite below finds it. The rest pins what a user's git config can change: the a/ and b/ prefixes
        # the rewrite looks for, and an external diff or textconv, whose output is no patch (or none at all)
        r = subprocess.run(["git", "-c", "core.quotePath=false", "diff", "--no-index", "--binary", "--no-color",
                            "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--",
                            str(a) if rel in before else "/dev/null", str(b) if rel in after else "/dev/null"],
                           capture_output=True, timeout=60, check=False)
        if r.returncode not in (0, 1):  # negative: a signal killed it, and what it wrote is cut short
            raise RuntimeError(f"git diff failed on {rel}: {r.stderr[:200]!r}")
        # bytes, no newline translation: CRLF and non-UTF-8 lines round-trip through apply_patch
        text = r.stdout.decode("utf-8", "surrogateescape")
        # Name the file by its repo path, not where it sat on disk: in the header only (everything
        # before the first hunk or binary patch), so file content that quotes those paths is kept.
        lines = text.splitlines(keepends=True)
        for i, line in enumerate(lines):
            if line.startswith(("@@", "GIT binary patch")):
                break
            for side in ("a", "b"):
                for path in (a, b):
                    line = line.replace(f"{side}{path}", f"{side}/{rel}")
                    # git still C-quotes a path holding a quote, backslash or control character
                    line = line.replace(f'"{side}{_c_quoted(str(path))}"', f'"{side}/{_c_quoted(rel)}"')
            lines[i] = line
        out.append("".join(lines))
    return "".join(out)


def apply_patch(tree: Path, patch: str) -> None:
    """Apply *patch* to the plain tree *tree* (no ``.git``); raises when it doesn't apply cleanly."""
    if not patch.strip():
        return
    r = subprocess.run(["git", "apply", "--binary", "--whitespace=nowarn", "-"],
                       input=patch.encode("utf-8", "surrogateescape"), cwd=tree,
                       capture_output=True, timeout=120, check=False)
    if r.returncode:
        raise RuntimeError(f"the patch does not apply: {r.stderr.decode(errors='replace')[:300]}")


def judge(task: Task, candidate: Path, mirror: Path, work: Path, venv_cache: Path, *,
          timeout_s: int = 600, suite: Callable[[Path], dict[str, str]] | None = None,
          scan: fixer_quality.Scan | None = None) -> dict[str, Any]:
    """Did *candidate* (the tree a fixer left) fix the bug without breaking anything the base passes? Beside
    that, and apart from it, the patch's ``quality`` block (*scan* stands in for the structure scan in tests)."""
    base, tree = work / "judge-base" / TREE, work / "judge-tree" / TREE
    for d in (base, tree):
        shutil.rmtree(d, ignore_errors=True)
        export(mirror, task.base_sha, d)
    before = _snapshot(base)
    after = drop_stubs(before, _snapshot(candidate))
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    refused = [c for c in changed if Path(c).name in _STEERING]
    applied = [c for c in changed if c not in refused and not is_test_file(c)]
    for c in applied:  # a fixer's file names, and the links a repo commits, never lead a write out of the tree
        if c in after:
            target = safe_join(tree, c, label="fixer path")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(after[c])
        else:
            safe_join(tree, c, label="fixer path").unlink(missing_ok=True)
    run_suite = suite or (lambda t: _pytest(*python_for(t, task.path, venv_cache), [], timeout_s)[0])
    base_out, tree_out = run_suite(base), run_suite(tree)  # before the hidden tests go in: their bundle fails on base
    broke = sorted(k for k, v in base_out.items() if v == "passed" and tree_out.get(k) != "passed")
    for f in test_files(task):
        put(mirror, task.fix_sha, f, tree)
    hidden = _hidden(tree, task, venv_cache, timeout_s)
    ref = fixer_quality.read_reference(mirror, task.fix_sha, task.path, _git)
    # the quality block describes the tree the judge ran: the base plus only the changes applied to it
    judged = dict(before)
    for c in applied:
        if c in after:
            judged[c] = after[c]
        else:
            judged.pop(c, None)
    quality = fixer_quality.measure(before, judged, cited=task.path, reference=ref, **({"scan": scan} if scan else {}))
    return {"pack_id": task.pack_id, "fixed": set(hidden.values()) == {"passed"}, "hidden": hidden,
            "broke": broke, "suite_ran": bool(base_out), "changed": changed, "refused": refused,
            "wrote_test": any(is_test_file(c) for c in changed),
            "correct": set(hidden.values()) == {"passed"} and bool(base_out) and not broke,
            "quality": quality}  # a separate axis, never read into ``correct`` (auditor/fixer_quality.py)


ARMS = ("A0", "A1")


def prompt(task: Task, arm: str, *, python: str, checker: str = "") -> str:
    """A0: the plain bug report. A1: the full brief plus the evidence bar, with *checker* to run it offline.

    The project (a directory name from the scanned repo) and the interpreter are quoted for the shell the fixer runs
    them in; *checker* is already a command line, the caller's own."""
    where = f"cd {shlex.quote(task.project)} && " if task.project else ""
    p = (f"Fix this bug in the repository in the current directory.\n\nFile: {task.path}\nTitle: {task.title}\n\n"
         f"{task.description}\n\nAdd or update a test that shows the bug, and keep the change scoped to it. There is "
         f"no internet access and nothing can be installed. Run tests with:\n  {where}PYTHONPATH=src:. {shlex.quote(python)} -m pytest "
         "-q <files>\nWhen you are done, say whether the bug is fixed.")
    if arm == "A1":
        p += (f"\n\nRecommendation from the audit: {task.recommendation}\n\nAcceptance: a test from your change must "
              f"fail on the original code and pass with it. Check that with:\n  {checker}\nIf the status is not "
              "`resolved`, improve the fix or the test and check again (at most 3 checks).")
    return p


def attempt(task: Task, arm: str, fixer: Fixer, mirror: Path, work: Path, *, python: str, checker: str = "",
            judge_fn: Callable[[Task, Path], dict[str, Any]]) -> dict[str, Any]:
    """One fixer on one task: base in, patch out, the patch applied to a fresh base and judged.

    The candidate tree is rebuilt from the patch alone, so what is judged is exactly what the fixer
    returned. A patch that doesn't apply is incorrect, never retried."""
    tree, cand = work / "fixer" / TREE, work / "candidate" / TREE
    for d in (tree, cand):
        shutil.rmtree(d.parent, ignore_errors=True)
        export(mirror, task.base_sha, d)
    res = fixer.fix(task, prompt(task, arm, python=python, checker=checker), tree)
    (work / "patch.diff").write_text(res.patch, encoding="utf-8")  # kept beside the run, never in the results row
    row: dict[str, Any] = {"pack_id": task.pack_id, "repo": task.repo, "arm": arm, "fixer": fixer.name,
                           "exit": res.exit_reason, "seconds": round(res.seconds), "usage": res.usage,
                           "patch_bytes": len(res.patch.encode())}
    try:
        apply_patch(cand, res.patch)
    except RuntimeError as exc:
        return {**row, "correct": False, "fixed": False, "judge_note": str(exc)[:300]}
    return {**row, **judge_fn(task, cand)}


def sample(tasks: list[Task], n: int, seed: str) -> list[Task]:
    """Up to *n* admitted tasks, spread over repos and then files: each repo's first file before any
    repo's second, and one per cited file before any second."""
    rng = random.Random(seed)
    pool = [t for t in tasks if t.verdict == "admitted"]
    rng.shuffle(pool)
    seen: Counter = Counter()
    rank = {}
    for t in pool:
        rank[t.pack_id] = seen[(t.repo, t.path)]
        seen[(t.repo, t.path)] += 1
    by_file = sorted(pool, key=lambda t: rank[t.pack_id])
    per_repo: Counter = Counter()
    order = {}
    for t in by_file:
        order[t.pack_id] = (rank[t.pack_id], per_repo[t.repo])
        per_repo[t.repo] += 1
    return sorted(by_file, key=lambda t: order[t.pack_id])[:n]


def build(packs_dir: Path, repo: str, mirror: Path, out: Path, venv_cache: Path, *,
          cited_root: Path | None = None, refs: tuple[str, ...] = ("origin/dev",),
          warm_only: bool = False) -> dict[str, Any]:
    tasks, excluded = candidates(packs_dir, repo, cited_root)
    with tempfile.TemporaryDirectory(prefix="fixer-eval-") as tmp:
        for t in tasks:
            admit(t, mirror, Path(tmp), venv_cache, refs=refs, warm_only=warm_only)
            logger.warning("%s %s", t.pack_id, t.verdict)
    report = {"repo": repo, "excluded": dict(excluded), "verdicts": dict(Counter(t.verdict for t in tasks)),
              "tasks": [asdict(t) for t in tasks]}
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, json.dumps(report, indent=1))
    return report


def main(argv: list[str] | None = None) -> None:
    """Task admission for one repo, as the admission script runs it inside the eval's container."""
    import argparse

    ap = argparse.ArgumentParser(prog="python -m auditor.fixer_eval")
    ap.add_argument("--repo", required=True)
    for k in ("--packs", "--mirror", "--venvs", "--out"):
        ap.add_argument(k, type=Path, required=True)
    ap.add_argument("--warm-only", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    report = build(args.packs, args.repo, args.mirror, args.out, args.venvs, warm_only=args.warm_only)
    print(json.dumps({"repo": args.repo, "excluded": report["excluded"], "verdicts": report["verdicts"]}))


if __name__ == "__main__":
    main()
