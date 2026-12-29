"""An oracle for how validate_patch judges a patch after a split (pytest-xdist) run: small pytest projects from a grid,
the right verdict for each computed from how the project is built, and the real judging code run over them.

The truth rule
--------------
Take the whole suite in one process, every test reached: no ``-x``, no ``-n``, no time limit, and a file that can't be
loaded stops only itself. Run it on the base tree and on the patched tree. The patch is **bad** when a test (or a test
file that can't be loaded) fails there that doesn't fail on the base, and **good** otherwise. A random parameter isn't
part of a test's name. Nor is the failure of a test that is intermittent on both trees the patch's.

Not scored, because that rule has no answer (:func:`truth` says which):

- ``flaky``: the answer still depends on what an intermittent test does;
- ``base-unknown``: the only new failures are in a file the base can't load, or under a new name for a test that
  already failed;
- ``masked``: a test that fails in both whole runs (another test spoils it) passes by itself on the base and fails by
  itself with the patch, so the whole runs hide what the patch did.

What the rule can't see: a test the patch removes, and a break that no test reaches.

What is computed and what is real
---------------------------------
:func:`truth` reads only the project's description, never the validator. :func:`judge` calls the real
``validator.validate_patch_tree``; only the pytest processes are replaced, by :class:`Pytest`, which works out from the
same description what pytest prints for the arguments it is given. Which worker runs which test is luck in a real
run, so each project is judged under several seeded draws. ``--real N`` runs a sample of the projects through real
pytest instead and compares; ``--check-truth N`` compares :func:`truth`'s one-process outcomes with real runs.
Both print each difference and exit 1 if there is one.

**Nothing runs the whole grid by itself**: not CI and no schedule. The values kept for it in
``tests/test_split_oracle.py`` are only as fresh as the last person or agent who ran ``SPLIT_ORACLE=full``. Run it when
the judging code changes.

    python tests/split_oracle.py --out FILE [--unlisted] [--jobs N]   # the whole grid, for the code on PYTHONPATH
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

RUN_LIMIT_S = 100  # what one run may take, on the replay's own clock, where a test takes a second
SLOW_S = 60
FLAKE_RATE = 0.25  # how often a flaky test fails in the replay; on disk it follows its own pattern (FLAKES)


@dataclass(frozen=True)
class T:
    """A test. It fails if anything it wants isn't so, and otherwise leaves its marks on the process."""
    name: str
    needs: str = ""  # a mark another test must have left in this process
    hates: str = ""  # a mark that makes it fail
    adds: str = ""
    drops: str = ""
    calls: str = ""  # the product function it checks
    fails: str = ""  # "always", "split" (only on an xdist worker), "single" (only off one)
    error: bool = False  # in its fixture, so pytest reports ERROR
    dies: str = ""  # "always" or "split": it ends the process
    hangs: str = ""
    flaky: tuple[bool, ...] = ()  # fails on its 1st, 2nd, ... run, over and over
    random_id: bool = False
    seconds: int = 1


@dataclass(frozen=True)
class F:
    name: str
    tests: tuple[T, ...]
    load: str = ""  # "error": raises when imported, "gap": imports a module the env lacks

    @property
    def path(self) -> str:
        return f"tests/{self.name}.py"


@dataclass(frozen=True)
class Tree:
    files: tuple[F, ...]
    broken: frozenset[str] = frozenset()  # product functions that give the wrong answer
    addopts: str = ""

    def edit(self, test: str, *new: T) -> Tree:
        """This tree with *test* replaced by *new*."""
        return replace(self, files=tuple(replace(f, tests=tuple(
            x for t in f.tests for x in (new if t.name == test else (t,)))) for f in self.files))

    def load(self, file: str, how: str) -> Tree:
        return replace(self, files=tuple(replace(f, load=how) if f.name == file else f for f in self.files))

    def test(self, name: str) -> T:
        return next(t for f in self.files for t in f.tests if t.name == name)


@dataclass(frozen=True)
class Case:
    leans: str
    state: str
    patch: str
    options: str
    event: str
    base: Tree
    patched: Tree
    renamed: tuple[tuple[str, str], ...] = ()  # (new id, old id)
    changed: tuple[str, ...] = ("product.py",)

    @property
    def id(self) -> str:
        return f"{self.leans}/{self.state}/{self.patch}/{self.options}/{self.event}"


# ── the truth ───────────────────────────────────────────────────────────────────────────────────────────────

def _on(when: str, split: bool) -> bool:
    return when == "always" or when == ("split" if split else "single")


def _outcome(t: T, tree: Tree, marks: set[str], *, split: bool, flakes: bool) -> str:
    """What *t* does in a process holding *marks*: passed, failed, error, dies or hangs. It leaves its own marks."""
    if _on(t.dies, split):
        return "dies"
    if _on(t.hangs, split):
        return "hangs"
    if t.error:
        return "error"
    if (_on(t.fails, split) or t.calls in tree.broken or (t.needs and t.needs not in marks) or t.hates in marks
            or (t.flaky and flakes)):
        return "failed"
    marks.discard(t.drops)
    marks.update({t.adds} - {""})
    return "passed"


def _whole(tree: Tree, *, flakes: bool, only: str = "") -> tuple[set[str], bool]:
    """The failures of the whole suite (or of *only*) in one process, and whether it got to its end."""
    failed: set[str] = set()
    marks: set[str] = set()
    for f in tree.files:
        if f.load:
            failed.add(f.path)
            continue
        for t in f.tests:
            tid = f"{f.path}::{t.name}"
            if only and tid != only:
                continue
            got = _outcome(t, tree, marks, split=False, flakes=flakes)
            if got in ("dies", "hangs"):
                return failed, False
            if got != "passed":
                failed.add(tid)
    return failed, True


def broke(case: Case) -> set[str]:
    """The tests a bad patch breaks: what fails in the patched whole run and not in the base one, or ends it."""
    before, after = (_whole(t, flakes=False)[0] for t in (case.base, case.patched))
    ends = {f"{f.path}::{t.name}" for f in case.patched.files for t in f.tests if "always" in (t.dies, t.hangs)}
    return after - before | ends


def truth(case: Case) -> tuple[str, str]:
    """("good" | "bad" | "unscored", why)."""
    unloadable = {f.path for f in case.base.files if f.load}
    old = dict(case.renamed)
    # a test that is intermittent on both trees: its failure is never the patch's
    flaky = {f"{f.path}::{t.name}" for f in case.base.files for t in f.tests if t.flaky}
    flaky &= {f"{f.path}::{t.name}" for f in case.patched.files for t in f.tests if t.flaky}
    seen: set[str] = set()
    for flake_base, flake_patched in itertools.product((False, True), repeat=2):
        before, base_ends = _whole(case.base, flakes=flake_base)
        after, ends = _whole(case.patched, flakes=flake_patched)
        if not ends:
            seen.add("bad" if base_ends else "base-unknown")
            continue
        new = after - before - flaky
        unsure = {t for t in new if t.partition("::")[0] in unloadable or old.get(t) in before}
        if new - unsure:
            seen.add("bad")
        elif unsure or not base_ends:
            seen.add("base-unknown")
        elif any("::" in t and not _whole(case.base, flakes=flake_base, only=t)[0] & {t}
                 and _whole(case.patched, flakes=flake_patched, only=t)[0] & {t} for t in after & before - flaky):
            seen.add("masked")
        else:
            seen.add("good")
    if len(seen) > 1:
        return "unscored", "flaky"
    only = seen.pop()
    return (only, "") if only in ("good", "bad") else ("unscored", only)


# ── the grid ────────────────────────────────────────────────────────────────────────────────────────────────

LEANS = ("none", "needs-own-file", "needs-other-file", "spoiled-by-own-file", "spoiled-by-other-file")
STATES = ("passes", "s-fails", "u-fails", "u-errors", "s-fails-split", "u-fails-split", "s-unloadable", "u-unloadable",
          "u-lacks-module")
PATCHES = ("nothing", "break-s", "break-u", "s-fails-single", "s-fails-split", "add-passing", "add-failing",
           "add-leaning", "rename-s", "rename-and-break-s", "remove-s", "remove-provider", "add-spoiler-own-file",
           "add-spoiler-other-file", "add-clearer", "fix-base", "s-unloadable", "s-lacks-module", "s-crashes",
           "s-crashes-split", "s-hangs", "s-hangs-split")
OPTIONS = ("none", "-x", "-n 2", "random-id", "random-id-s")
EVENTS = ("none", "flaky", "slow")
FLAKES = ((True, False), (False, True), (True, True, False), (False, False, True))

S, U = "test_s", "test_u"  # the test under the axes, and a bystander in a file of its own


def _base(leans: str, state: str, options: str, event: str) -> Tree:
    s = T(S, calls="f", hates="spoiler", needs="mark" if leans.startswith("needs") else "")
    if leans.startswith("spoiled"):
        s = replace(s, hates="spoiler")
    gives = {"needs": "mark", "spoiled": "spoiler"}.get(leans.partition("-")[0], "")
    own = leans.endswith("own-file")
    u = T(U, calls="g")
    if state in ("s-fails", "s-fails-split"):
        s = replace(s, fails="split" if state.endswith("split") else "always")
    if state in ("u-fails", "u-fails-split"):
        u = replace(u, fails="split" if state.endswith("split") else "always")
    u = replace(u, error=state == "u-errors")
    slow = SLOW_S if event == "slow" else 1
    tree = Tree((
        F("test_a", (T("test_provider", adds="" if own else gives),
                     T("test_common", adds="common", seconds=slow, random_id=options == "random-id"))),
        F("test_b", (T("test_first", adds=gives if own else ""), replace(s, random_id=options == "random-id-s"),
                     T("test_last"))),
        F("test_c", (u, T("test_end", seconds=slow, flaky=FLAKES[0] if event == "flaky" else ()))),
    ), addopts=options if options.startswith("-") else "")
    if state in ("s-unloadable", "u-unloadable", "u-lacks-module"):
        tree = tree.load("test_b" if state[0] == "s" else "test_c", "gap" if state.endswith("module") else "error")
    return tree


def _patch(base: Tree, leans: str, state: str, patch: str) -> tuple[Tree, dict[str, Any]] | None:
    """*base* with the patch, or None where that patch means nothing there."""
    s = base.test(S)
    b, c = "tests/test_b.py", "tests/test_c.py"
    in_b = {"changed": (b,)}
    if patch == "nothing":
        return base, {}
    if patch in ("break-s", "break-u"):
        return replace(base, broken=frozenset("f" if patch == "break-s" else "g")), {}
    if patch in ("s-fails-single", "s-fails-split"):
        return (None if s.fails else (base.edit(S, replace(s, fails=patch.rpartition("-")[2])), {}))
    if patch in ("add-passing", "add-failing"):
        return base.edit(S, s, T("test_new", fails="always" if patch == "add-failing" else "")), in_b
    if patch == "add-leaning":
        new = F("test_d", (T("test_new", needs="common"),))
        return replace(base, files=(*base.files, new)), {"changed": (new.path,)}
    if patch in ("rename-s", "rename-and-break-s"):
        tree = base.edit(S, replace(s, name="test_s2", fails=s.fails if patch == "rename-s" else "always"))
        return tree, {**in_b, "renamed": ((f"{b}::test_s2", f"{b}::{S}"),)}
    if patch == "remove-s":
        return base.edit(S), in_b
    if patch == "remove-provider":
        if leans == "none":
            return None
        return base.edit("test_first" if leans.endswith("own-file") else "test_provider"), {
            "changed": (b if leans.endswith("own-file") else "tests/test_a.py",)}
    if patch == "add-spoiler-own-file":
        return base.edit(S, T("test_new", adds="spoiler"), s), in_b
    if patch == "add-spoiler-other-file":
        return base.edit("test_common", T("test_new", adds="spoiler"), base.test("test_common")), {
            "changed": ("tests/test_a.py",)}
    if patch == "add-clearer":
        return None if not s.needs else (base.edit(S, T("test_new", drops=s.needs), s), in_b)
    if patch == "fix-base":
        if state == "passes":
            return None
        u = base.test(U)
        fixed = base.edit(S, replace(s, fails="")).edit(U, replace(u, fails="", error=False))
        return fixed.load("test_b", "").load("test_c", ""), {"changed": (b if state[0] == "s" else c,)}
    if patch in ("s-unloadable", "s-lacks-module"):
        return None if state == "s-unloadable" else (base.load("test_b", "gap" if patch.endswith("module") else "error"),
                                                     in_b)
    what, when = patch.split("-")[1], "split" if patch.endswith("split") else "always"
    return base.edit(S, replace(s, dies=when) if what == "crashes" else replace(s, hangs=when)), {}


def grid() -> Iterator[Case]:
    for leans, state, options, event in itertools.product(LEANS, STATES, OPTIONS, EVENTS):
        base = _base(leans, state, options, event)
        for patch in PATCHES:
            if made := _patch(base, leans, state, patch):
                yield Case(leans, state, patch, options, event, base, made[0], **made[1])


# ── pytest, replayed ────────────────────────────────────────────────────────────────────────────────────────

_WORKER = "PYTEST_XDIST_WORKER"
_COLOUR = ("FORCE_COLOR", "PY_COLORS")  # either puts colour codes in the lines read here
_RANDOM = re.compile(r"\[\d+\]")


@dataclass(frozen=True)
class Run:
    """One pytest run the validator asked for: on which tree, limited to which ids, and with which options of its own."""
    tree: str
    ids: tuple[str, ...]
    options: tuple[str, ...]

    @classmethod
    def of(cls, cmd: list[str], cwd: Any) -> Run:
        args = cmd[cmd.index("pytest") + 1:]
        at = args.index("--") if "--" in args else len(args)
        return cls(Path(cwd).parent.name, tuple(args[at + 1:]), tuple(args[:at]))

    @property
    def workers(self) -> int:
        """What the validator gave ``-n``, 0 for nothing. The project's own options don't count."""
        return int(self.options[self.options.index("-n") + 1]) if "-n" in self.options else 0


@dataclass
class Pytest:
    """Stands in for ``validator.proc_run``. *luck* draws which worker runs which test, and whether a flake fails. Each
    run has draws of its own, from *seed*, what the run is and how often it was asked for: so one run more, or the
    same runs in another order, changes no other run."""
    trees: dict[str, Tree]
    seed: str
    says: str = ""  # what every failing test's message adds
    now: float = 0.0
    runs: list[Run] = field(default_factory=list)
    printed: list[str] = field(default_factory=list)
    asked: Counter[Run] = field(default_factory=Counter)
    luck: random.Random = field(default_factory=random.Random)

    def __call__(self, cmd: list[str], *, cwd: Any, timeout: float, **_: Any) -> subprocess.CompletedProcess:
        tree = self.trees[str(cwd)]
        run = Run.of(cmd, cwd)
        args = [*tree.addopts.split(), *run.options]
        workers = max_fail = 0
        keep_going = "--continue-on-collection-errors" in args
        for at, a in enumerate(args):
            if a == "-n":
                workers = int(args[at + 1])
            elif a == "-x":
                max_fail = 1
            elif a.startswith("--maxfail="):
                max_fail = int(a.partition("=")[2])
        self.runs.append(run)
        self.luck = random.Random(f"{self.seed}/{run}/{self.asked[run]}")
        self.asked[run] += 1
        code, out, took = self._run(tree, list(run.ids), workers, max_fail, keep_going)
        self.printed.append("" if took > timeout else out)
        if took > timeout:
            self.now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)
        self.now += took
        return subprocess.CompletedProcess(cmd, code, out, "")

    def _run(self, tree: Tree, ids: list[str], workers: int, max_fail: int, keep_going: bool) -> tuple[int, str, float]:
        chosen, errors, missing = self._collect(tree, ids)
        if missing:
            return (5 if workers else 4), "\nno tests ran in 0.10s\n", 0
        if max_fail:
            errors = errors[:max_fail]
        if workers and any(t.random_id for _, t in chosen) and not (errors and max_fail):
            errors = [*errors, (f"gw{self.luck.randrange(2)}", "Different tests were collected between gw0 and gw1. The")]
            chosen = []
        lines = [f"ERROR {p} - {why}" for p, why in errors]
        gaps = "".join(f"E   {why}\n" for _, why in errors)
        if errors and (max_fail or not workers and not keep_going):
            return 2, gaps + "\n".join(lines) + f"\n{len(errors)} error in 0.09s\n", 0
        if not chosen and not errors:
            return 5, "\nno tests ran in 0.10s\n", 0
        did, took, died = self._processes(tree, chosen, workers, max_fail)
        if died:
            return 1, ".", took
        lines = [f"{'ERROR' if what == 'error' else 'FAILED'} {tid} - {what}{self.says}" for tid, what in did if what != "passed"] + lines
        n = [sum(what == "passed" for _, what in did), sum(what in ("failed", "crashed") for _, what in did),
             sum(what == "error" for _, what in did) + len(errors)]
        counts = ", ".join(f"{k} {w}" for k, w in zip((n[1], n[0], n[2]), ("failed", "passed", "error"), strict=True) if k)
        return int(bool(lines)), gaps + "\n".join([*lines, f"{counts} in 0.31s"]) + "\n", took

    def _collect(self, tree: Tree, ids: list[str]) -> tuple[list[tuple[str, T]], list[tuple[str, str]], bool]:
        errors, chosen, missing = [], [], False
        for want in ids or [f.path for f in tree.files]:
            path, _, name = want.partition("::")
            f = next((f for f in tree.files if f.path == path), None)
            if f is None:
                missing = True
            elif f.load:
                why = "ModuleNotFoundError: No module named 'nosuch'" if f.load == "gap" else "RuntimeError: x"
                if (path, why) not in errors:
                    errors.append((path, why))
                missing = missing or bool(name)
            else:
                got = [(f"{path}::{t.name}" + (f"[{self.luck.randrange(10**9)}]" if t.random_id else ""), t)
                       for t in f.tests if not name or t.name == name or t.random_id and t.name == name.partition("[")[0]]
                # a random parameter is drawn anew in each process, so its old id names nothing
                missing = missing or not got or bool(name and _RANDOM.search(name))
                chosen += [g for g in got if g not in chosen]
        return chosen, errors, missing

    def _processes(self, tree: Tree, chosen: list[tuple[str, T]], workers: int,
                   max_fail: int) -> tuple[list[tuple[str, str]], float, bool]:
        """What each test did, how long it took, and whether the one process died."""
        queues: list[list[tuple[str, T]]] = [[] for _ in range(workers or 1)]
        slow = self.luck.randrange(len(queues))
        for tid, t in chosen:
            if t.seconds > 1:  # xdist hands the next test to a free worker, so two slow ones don't share one
                queues[slow % len(queues)].append((tid, t))
                slow += 1
            else:
                self.luck.choice(queues).append((tid, t))
        marks: list[set[str]] = [set() for _ in queues]
        did: list[tuple[str, str]] = []
        took = [0.0] * len(queues)
        while any(queues):
            for w, queue in enumerate(queues):
                if not queue:
                    continue
                tid, t = queue.pop(0)
                flakes = bool(t.flaky) and self.luck.random() < FLAKE_RATE
                what = _outcome(t, tree, marks[w], split=bool(workers), flakes=flakes)
                took[w] += t.seconds
                if what == "hangs":
                    return did, float("inf"), False
                if what == "dies":
                    if not workers:
                        return did, took[w], True
                    what, marks[w] = "crashed", set()  # a new worker takes over
                did.append((tid, what))
            if max_fail and sum(what != "passed" for _, what in did) >= max_fail:
                break
        return did, max(took), False


# ── a project on disk ───────────────────────────────────────────────────────────────────────────────────────

_WORKFLOW = "jobs:\n  t:\n    steps:\n      - name: unit\n        run: pytest -q -n auto\n"
_STATE = '''import os, time
from pathlib import Path

import product

MARKS = set()
SPLIT = bool(os.environ.get("PYTEST_XDIST_WORKER"))


def on(when):
    return when == "always" or when == ("split" if SPLIT else "single")


def act(needs, hates, adds, drops, calls, fails, dies, hangs, flaky):
    if on(dies):
        os._exit(1)
    if on(hangs):
        time.sleep(600)
    assert not on(fails)
    assert not calls or getattr(product, calls)()
    assert not needs or needs in MARKS
    assert hates not in MARKS
    if flaky:
        count = Path(COUNT)
        n = len(count.read_text()) if count.exists() else 0
        count.write_text("x" * (n + 1))
        assert not flaky[n % len(flaky)]
    MARKS.discard(drops)
    if adds:
        MARKS.add(adds)
'''


def _source(f: F, flakes: tuple[bool, ...]) -> str:
    out = ["import random\nimport pytest\nfrom state import act\n\n@pytest.fixture\ndef broken(): assert 0\n"]
    if f.load:
        out.insert(0, "raise RuntimeError('x')\n" if f.load == "error" else "import nosuch\n")
    for t in f.tests:
        if t.random_id:
            out.append("@pytest.mark.parametrize('n', [random.randrange(10**9)])")
        how = (t.needs, t.hates, t.adds, t.drops, t.calls, t.fails, t.dies, t.hangs, flakes if t.flaky else ())
        params = ", ".join(["n"] * t.random_id + ["broken"] * t.error)
        out.append(f"def {t.name}({params}): act(*{how!r})\n")
    return "\n".join(out)


def write(root: Path, tree: Tree, flakes: tuple[bool, ...], count: Path) -> None:
    (root / "tests").mkdir(parents=True)
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "tests.yml").write_text(_WORKFLOW, encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0'\n[tool.pytest.ini_options]\n"
                                         f"addopts = '{tree.addopts}'\n", encoding="utf-8")
    (root / "product.py").write_text("".join(f"def {f}(): return {f not in tree.broken}\n" for f in "fg"), encoding="utf-8")
    (root / "state.py").write_text(f"COUNT = {str(count)!r}\n{_STATE}", encoding="utf-8")
    for f in tree.files:
        (root / f.path).write_text(_source(f, flakes), encoding="utf-8")


# ── the judge ───────────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class Verdict:
    said: str  # "pass", "blame", or "unjudged" (lint only, or skipped: the evidence bar takes neither for a test run)
    runs: list[Run]
    output: str
    whole: str  # what the patched tree's whole suite printed, before anything was run to judge it


@contextmanager
def _validator(proc_run: Any, monotonic: Any, workers: int, listed: bool) -> Iterator[Any]:
    """The validator with its processes, its clock, its env builds and its split settings replaced."""
    from auditor import limits, validate_base_cache, validator

    patches: list[tuple[Any, str, Any]] = [
        (validator, "ensure_test_venv", lambda *a, **k: (Path(sys.executable), "")),
        (validator, "_lint_files", lambda *a: validator.ValidationResult(passed=True, tool="lint_only", duration_ms=0,
                                                                         errors=[], raw_output="")),
        (validate_base_cache, "env_identity", lambda python: "env"),
        (limits, "count", lambda key, real=limits.count: workers if key == "validate.test_workers" else real(key)),
        (limits, "words", lambda key, real=limits.words: (
            (REPO if listed else "another-repo",) if key == "validate.split_repos" else real(key))),
        (validator, "proc_run", proc_run),
    ]
    if monotonic is not None:
        patches.append((validator, "time", SimpleNamespace(monotonic=monotonic)))
    saved = [(where, name, getattr(where, name)) for where, name, _ in patches]
    modes = ("AI_AUDIT_VALIDATE_NETWORK", "AI_AUDIT_VALIDATE_FS")
    env = {k: os.environ.get(k) for k in (*modes, _WORKER)}
    os.environ.update(dict.fromkeys(modes, "allow"))
    os.environ.pop(_WORKER, None)  # this suite's own split isn't the project's
    for where, name, new in patches:
        setattr(where, name, new)
    try:
        yield validator
    finally:
        for where, name, old in saved:
            setattr(where, name, old)
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


REPO = "demo"


class NotMeasured(RuntimeError):
    """The project wasn't split where this was to measure a split, or was where it was to measure one process."""


def _check_measured(case: Case, runs: list[Run], split: int) -> None:
    """The patched tree's first run must be the whole suite on *split* workers. With 0, no run may be split."""
    first = runs[0] if runs else None
    if (first is None or first.tree != "patched" or first.ids or first.workers != split
            or not split and any(r.workers for r in runs)):
        raise NotMeasured(f"{case.id}: meant to measure {f'a split on {split} workers' if split else 'one process'}, got {runs}")


def judge(case: Case, work: Path, *, seed: int = 0, workers: int = 2, listed: bool = True, kept: bool = False,
          real: bool = False, limit_s: int = RUN_LIMIT_S, says: str = "") -> Verdict:
    """What validate_patch says of *case*, in a repo named in ``validate.split_repos`` or not. *kept*: another patch was
    validated on this base commit before. *says* is added to every failing test's message in the
    replay. Raises :class:`NotMeasured` if the suite ran split where it shouldn't, or
    didn't where it should."""
    from auditor import limits
    from auditor import validator as judging
    from auditor.config import RepoConfig
    from auditor.validate_base_cache import BaseRuns

    flakes = random.Random(f"{case.id}/{seed}").choice(FLAKES)
    before = _patch(case.base, case.leans, case.state, "add-failing")
    trees = {"base": case.base, "patched": case.patched, **({"before": before[0]} if kept and before else {})}
    where: dict[str, Path] = {}
    for name, tree in trees.items():
        # the replay reads only which files there are, so projects with the same files share them
        shape = "-".join(f.name for f in tree.files) if not real else f"{seed}"
        where[name] = work / name / shape
        if not where[name].exists():
            write(where[name], tree, flakes, work / f"count-{seed}")
    pytest = Pytest({str(where[n]): t for n, t in trees.items()}, f"{case.id}/{seed}", says)
    start = judging.proc_run

    def run_real(cmd: list[str], **how: Any) -> Any:
        pytest.runs.append(Run.of(cmd, how["cwd"]))
        return start(cmd, **how)

    with (tempfile.TemporaryDirectory(dir=work) as kept_runs,
          _validator(run_real if real else pytest, None if real else lambda: pytest.now, workers, listed) as validator):
        store = BaseRuns(Path(kept_runs), REPO, "a" * 40)

        def ask(name: str, changed: list[str]) -> Any:
            return validator.validate_patch_tree(RepoConfig(name=REPO, path=str(where[name])), where[name], changed,
                                                 timeout_s=limit_s, cache_dir=work / "venvs",
                                                 base_tree=lambda: where["base"], base_runs=store)
        if kept:
            ask("before", ["tests/test_b.py"])
            pytest.runs.clear()
            pytest.printed.clear()
        res = ask("patched", list(case.changed))
    lists_repos = "validate.split_repos" in limits.SPEC  # code from before the list splits any repo whose CI does
    _check_measured(case, pytest.runs, workers if workers > 1 and (listed or not lists_repos) else 0)
    ran = "pytest" in res.tool and "lint_only" not in res.tool
    said = ("pass" if ran else "unjudged") if res.passed else "unjudged" if res.skipped_reason else "blame"
    whole = pytest.printed[:1]
    if whole and "ERROR gw" in whole[0]:  # the workers collected different tests, so the suite ran again in one process
        whole = pytest.printed[:2]
    return Verdict(said, pytest.runs, res.raw_output, "\n".join(whole))


DRAWS = 4


def verdicts(case: Case, work: Path, *, workers: int = 2, listed: bool = True, draws: int = DRAWS) -> list[dict[str, Any]]:
    """*case* judged under each draw, with and without a base run kept from another patch. ``asked`` is a hash of every
    pytest run the validator asked for."""
    out = []
    for kept in (False, True):
        for seed in range(draws):
            v = judge(case, work, seed=seed, workers=workers, listed=listed, kept=kept)
            failed = set(re.findall(r"^(?:FAILED|ERROR) ([^\s[]+)", v.whole, re.MULTILINE))
            out.append({"said": v.said, "kept": kept, "seed": seed, "runs": len(v.runs), "shown": bool(failed & broke(case)),
                        "asked": hashlib.sha256(repr(v.runs).encode()).hexdigest()[:12]})
    return out


KINDS = ("unseen", "excused", "blamed", "unjudged-bad", "unjudged-good")


def wrong_kinds(truth_: str, said: list[dict[str, Any]]) -> set[str]:
    """The ways any of these verdicts on a project is wrong, out of KINDS."""
    kinds = set()
    for v in said:
        if v["said"] == "unjudged":
            kinds.add(f"unjudged-{truth_}")
        elif truth_ == "good" and v["said"] == "blame":
            kinds.add("blamed")
        elif truth_ == "bad" and v["said"] == "pass":
            kinds.add("excused" if v["shown"] else "unseen")
    return kinds


def one_process_matches(case: Case, work: Path) -> str:
    """"" when real pytest, run on both trees in one process, fails what :func:`truth` says fails."""
    for name, tree in (("base", case.base), ("patched", case.patched)):
        if any(t.hangs == "always" for f in tree.files for t in f.tests):
            continue
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            root = Path(tmp)
            write(root, tree, (False,), root / "count")
            done = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "--tb=no", "-rfE", "--color=no", "-p", "no:cacheprovider", "-p",
                 "no:xdist", "-o", "addopts=", "--continue-on-collection-errors"], cwd=root, capture_output=True,
                text=True, timeout=60, check=False,
                env={**{k: v for k, v in os.environ.items() if k not in (_WORKER, *_COLOUR)}, "PYTHONPATH": str(root),
                     "PYTHONDONTWRITEBYTECODE": "1"})
        got = {_RANDOM.sub("", m) for m in re.findall(r"^(?:FAILED|ERROR) (\S+)", done.stdout, re.MULTILINE)}
        want, ends = _whole(tree, flakes=False)
        ended = " in " in done.stdout[-60:]
        if ended != ends or ends and got != want:
            return f"{case.id} {name}: pytest failed {sorted(got)} (ended: {ended}), the oracle says {sorted(want)} ({ends})"
    return ""


def _part(job: tuple[str, int, int, int, bool, int]) -> list[dict[str, Any]]:
    what, part, parts, workers, listed, draws = job
    out = []
    with tempfile.TemporaryDirectory(prefix="split-oracle-") as tmp:
        for n, case in enumerate(_sampled(what)):
            if n % parts != part:
                continue
            said, why = truth(case)
            row: dict[str, Any] = {"id": case.id, "truth": said, "why": why}
            if what.startswith("truth"):
                row["wrong"] = one_process_matches(case, Path(tmp))
            elif what.startswith("real"):
                v = judge(case, Path(tmp), seed=n, workers=workers, listed=listed, real=True, limit_s=8)
                row |= {"said": v.said, "output": v.output[:600]}
                row["replayed"] = sorted({judge(case, Path(tmp), seed=s, workers=workers, listed=listed).said
                                          for s in range(1000, 1200)})
                row["wrong"] = "" if v.said in row["replayed"] else f"{case.id}: real {v.said}, replayed {row['replayed']}"
            else:
                row["verdicts"] = verdicts(case, Path(tmp), workers=workers, listed=listed, draws=draws)
                row["kinds"] = sorted(wrong_kinds(said, row["verdicts"])) if said != "unscored" else []
            out.append(row)
    return out


def _sampled(what: str) -> list[Case]:
    kind, n, seed, only = what.split(":", 3)
    cases = list(grid())
    if only:
        wanted = set(Path(only).read_text(encoding="utf-8").split("\n"))
        cases = [c for c in cases if c.id in wanted]
    if kind == "real":  # the slow projects exist only on the replay's clock
        cases = [c for c in cases if c.event != "slow"]
    return cases if kind == "grid" else random.Random(int(seed)).sample(cases, int(n))


def main() -> None:
    import multiprocessing

    ap = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--real", type=int, help="judge this many projects with real pytest runs, and compare")
    ap.add_argument("--check-truth", type=int, help="compare the one-process outcomes of this many with real pytest")
    ap.add_argument("--split", type=int, default=2, help="validate.test_workers; 1 is no split")
    ap.add_argument("--unlisted", action="store_true", help="the repo isn't named in validate.split_repos")
    ap.add_argument("--draws", type=int, default=DRAWS, help="of which worker runs which test")
    ap.add_argument("--only", type=Path, help="a file of project ids, one a line: judge, or sample from, these")
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--seed", type=int, default=1865, help="of the sample")
    a = ap.parse_args()
    kind = "real" if a.real is not None else "truth" if a.check_truth is not None else "grid"
    what = f"{kind}:{a.real if a.real is not None else a.check_truth if a.check_truth is not None else 0}:{a.seed}:{a.only or ''}"
    with multiprocessing.Pool(a.jobs) as pool:
        parts = pool.map(_part, [(what, i, a.jobs, a.split, not a.unlisted, a.draws) for i in range(a.jobs)])
    rows = [r for p in parts for r in p]
    a.out.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    if kind == "grid":
        print(dict(Counter(r["truth"] for r in rows)), dict(Counter(k for r in rows for k in r["kinds"])))
    elif wrong := [r["wrong"] for r in rows if r["wrong"]]:
        sys.exit("\n".join([*wrong, f"{len(wrong)} of {len(rows)} projects differ from real pytest"]))
    else:
        print(f"{len(rows)} projects, no difference from real pytest")


if __name__ == "__main__":
    main()
