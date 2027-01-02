"""What a passing validate_patch has to show before a pack counts as resolved (#58).

A lint pass proves the code parses, not that the issue is gone. With ``pack_id`` set,
validate_patch only resolves the pack when the evidence fits it, and otherwise marks it
``unverified``. That status means passed but unproven: still open work, at lower priority.

=================  ==========================================================================
Evidence kind      Resolves when
=================  ==========================================================================
``repro``          Bug and security packs (and finding packs of unknown type) that change code:
                   the patch adds or changes a test that **fails on the dev tree and passes on
                   the patched tree**. The patch's test files are copied onto a clean dev tree
                   and run there (pytest; vitest or ``node --test`` for TS/JS projects whose test script
                   uses one).
                   A test that can't even be collected on dev (it imports something the patch
                   adds) doesn't count, because it shows a new API, not a fixed bug. Nor does one
                   that fails on dev only for a missing name (ImportError, AttributeError, NameError,
                   an unexpected keyword) that the patch's code adds and dev's code never mentions:
                   the same new API, reached from inside the test body (``new_api_failures``; vitest
                   failures read the same way through ``js_missing_name``).
                   The files are copied whole, so a helper defined inside a test file runs patched
                   on dev too and can't show the bug. Taking dev's helpers into the patched test file
                   would let a test-side change manufacture the dev failure, so that case needs a
                   waiver (a test-only patch resolves as ``test_only`` without this run, unless the pack
                   cites code).
                   A source file named ``test_*.py`` is code, not one of those test files, when dev's own copy
                   holds no test and other source imports it (``structure.sources_named_as_tests``, #1649).
``tests``          Other packs that change code: the project's tests (or npm checks) ran and
                   passed. Lint alone is not enough, and neither is a run where every
                   test was skipped (the same goes for ``test_only`` and ``structure``).
``test_only``      The patch changes only tests (the fix *is* the test): those tests ran. Not for a bug or
                   security pack that cites code: a test alone doesn't fix it (that stays unverified).
``non_code``       The patch changes only docs or config (no code, no tests), and the pack is not one
                   that needs a repro. A bug or security pack stays unverified: a docs or config edit
                   alone doesn't show the bug, even when the pack cites no file.
``structure``      Structural packs (``module_cycle``, ``private_import``, #154): the scan finds the
                   violation on the dev tree and not on the patched one (``structure.judge``), **and**
                   the tests ran. A waiver stands in for the tests, never for the structure.
                   A shared-helper copy (``cortex_dedupe``) is judged the same way: the rule that reported it
                   finds it on dev and not on the patched tree (``shared_helpers.judge``).
``waiver``         The caller gave ``evidence_waiver`` with a reason (≥ 20 characters), e.g.
                   the behaviour needs hardware or a live service, **and nothing above holds**: the
                   run is judged without the waiver first, and evidence it shows is what is recorded
                   (the waiver is kept as ``waiver_unused``). Recorded on the pack and counted in the
                   trust metrics, so a habit of waiving is visible.
=================  ==========================================================================

Before all of these: a patch that re-lands what a recent revert removed (``auditor/reland.py``) stays
``unverified``, waiver or not, until a person passes ``reland_reviewed``; agents must not set it.

``AI_AUDIT_EVIDENCE_BAR=0`` restores the old rule (any pass resolves), for emergencies.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from argus_cortex.fs import PathRefused, is_within, safe_join

from auditor import netns, validate_cache
from auditor.install_cause import public_cause, without_host_dirs
from auditor.proc import child_env, run as proc_run

# The path classes live in auditor.change_kinds: the validator reads them too, without importing this module.
from auditor.change_kinds import _JS_TEST_RE, _NON_CODE_RE, _PY_TEST_RE, classify_changes, is_test_file  # noqa: F401

logger = logging.getLogger(__name__)

REPRO_KINDS = frozenset({"bug", "security", ""})  # "" = a finding pack from before finding_type was stored
STRUCTURE_KINDS = frozenset({"module_cycle", "private_import"})  # judged by structure.judge (#154)
# Resolved only on a scan's verdict that what the pack cites is gone with the patch.
SCAN_JUDGED_KINDS = STRUCTURE_KINDS | {"cortex_dedupe"}  # cortex_dedupe: shared_helpers.judge
FINDING_PACK_EXCLUDE = frozenset({"world_model", "architecture", "extraction", "invariants", "verification"}) | SCAN_JUDGED_KINDS
MIN_WAIVER_CHARS = 20
_OUTPUT_LIMIT = 6000
# What a repro decision keeps of the tests it rested on (#261), so a reader later judges the test the bar ran.
SOURCE_FILES = 3            # test files, the repro tests' own first
SOURCE_FILE_BYTES = 8192    # of each file's source; its sha256 is of the whole file
CHANGED_PATHS = 50          # paths kept per class (tests, non_code, code); the counts stay whole
RESPONSE_OMITS = ("repro_sources",)  # kept on the pack, not echoed to the agent that wrote the test

# A test id: no spaces, except inside its closing [param id], which may hold any (pytest keeps "has space" as is).
# `\S+` dropped such a test outright: its line never matched, so a repro case with a spaced id was never seen.
TEST_ID = r"[^\s\[]+(?:\[[^\]\n]*\])?"
_PYTEST_OUTCOME_RE = re.compile(rf"^(PASSED|FAILED|ERROR|XFAIL|XPASS|SKIPPED)\s+({TEST_ID})(?:\s+-\s+.*)?$", re.MULTILINE)
# A failing subtest (pytest >= 9 built in, or pytest-subtests) gets its own summary line, with the
# subtest's message and params before the test id: ``SUBFAILED[msg] (i=1) tests/t.py::T::test_a - ...``.
# pytest 9 still lists a unittest-style test whose subtests failed as ``PASSED``, so this line is the
# only sign it failed.
_PYTEST_SUBFAIL_RE = re.compile(r"^SUBFAIL(?:ED)?\b.*?\s([^\s\[]+?\.py::" + TEST_ID + ")", re.MULTILINE)


def enabled() -> bool:
    return os.getenv("AI_AUDIT_EVIDENCE_BAR", "1").strip().lower() not in {"0", "false", "no", "off"}


# ── classifying a patch ──────────────────────────────────────────────────────





def pack_finding_type(pack: dict[str, Any]) -> str:
    return str((pack.get("narrative") or {}).get("finding_type") or "").strip().lower()


def needs_repro(pack: dict[str, Any]) -> bool:
    return pack.get("kind") not in FINDING_PACK_EXCLUDE and pack_finding_type(pack) in REPRO_KINDS


def proves_a_bug(ev: dict[str, Any] | None) -> bool:
    """A resolution's evidence is a bug or security finding a test proved: a repro for a pack that needed one.
    A repro also proves a contract or config fix (#1032), and that is not a bug the scan must re-find or a
    fixer task. Evidence from before ``needs_repro`` was recorded only ever held a bug pack's repro."""
    ev = ev or {}
    return ev.get("kind") == "repro" and ev.get("needs_repro", True) is not False


# ── running the patch's tests on both trees ──────────────────────────────────

@dataclass
class ReproResult:
    """Per-test outcomes of the patch's test files on the patched and the dev tree."""

    tool: str = ""
    patched: dict[str, str] = field(default_factory=dict)  # test id -> passed | failed | skipped | error
    base: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    output: str = ""
    # repro tests of a shared multi-pack run that belong to other packs, not this one (for_pack)
    scoped_out: list[str] = field(default_factory=list)
    # test id -> the name it uses that only the patch defines: it fails on dev for lack of that name,
    # which shows new code, not the bug (new_api_failures)
    new_api: dict[str, str] = field(default_factory=dict)

    @property
    def repro(self) -> list[str]:
        return sorted(t for t, s in self.patched.items()
                      if s == "passed" and self.base.get(t) == "failed" and t not in self.new_api)

    @property
    def ran(self) -> bool:
        return bool(self.patched)

    def merge(self, other: ReproResult) -> None:
        self.tool = "+".join(dict.fromkeys(t for t in (self.tool, other.tool) if t))
        self.patched.update(other.patched)
        self.base.update(other.base)
        self.new_api.update(other.new_api)
        self.notes += other.notes
        self.output = (self.output + "\n" + other.output).strip()[-_OUTPUT_LIMIT:]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["repro"] = self.repro
        d["output_sha256"] = hashlib.sha256(self.output.encode()).hexdigest()
        d.pop("output")
        return d


def _copy_into(src_tree: Path, dst_tree: Path, files: list[str]) -> None:
    """Copy *files* from one tree to the other. Paths come from an untrusted patch, so an absolute or
    ``..`` path, or a symlink resolving outside either tree, is skipped rather than followed."""
    src_root, dst_root = src_tree.resolve(), dst_tree.resolve()
    for f in files:
        if Path(f).is_absolute() or ".." in Path(f).parts:
            continue
        src, dst = src_tree / f, dst_tree / f
        if not src.resolve().is_relative_to(src_root) or not dst.resolve().is_relative_to(dst_root):
            continue
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)


def _test_file_of(test_id: str, changed_tests: list[str], tree: Path) -> str | None:
    """The repo-relative path of *test_id*'s file. A vitest id is relative to its project, so it is matched
    against the patch's changed test paths by suffix."""
    f = test_id.split("::", 1)[0].strip()
    if not f or Path(f).is_absolute() or ".." in Path(f).parts:
        return None
    if f in changed_tests:
        return f
    # A changed project file beats a same-named file at the root; two projects' matches are ambiguous.
    matches = [c for c in changed_tests if c.endswith("/" + f)]
    if matches:
        return matches[0] if len(matches) == 1 else None
    return f if (tree / f).is_file() else None


def repro_test_sources(tree: Path, repro_ids: list[str], changed_tests: list[str]) -> list[dict[str, Any]]:
    """The patched source of the test files a repro decision rested on (#261): the repro tests' files first,
    then the patch's other test files, at most ``SOURCE_FILES``, each cut to ``SOURCE_FILE_BYTES`` with the
    sha256 of the whole file. Paths come from an untrusted patch: anything outside *tree* is skipped."""
    root = tree.resolve()
    order: list[str] = []
    for f in [_test_file_of(t, changed_tests, tree) for t in repro_ids] + list(changed_tests):
        if f and f not in order:
            order.append(f)
    repro_files = {_test_file_of(t, changed_tests, tree) for t in repro_ids}
    out: list[dict[str, Any]] = []
    for f in order:
        if len(out) >= SOURCE_FILES:
            break
        if Path(f).is_absolute() or ".." in Path(f).parts:
            continue
        p = (tree / f)
        try:
            if not p.resolve().is_relative_to(root) or not p.is_file():
                continue
            with p.open("rb") as fh:  # in pieces: the patch chose the file's size
                head = fh.read(SOURCE_FILE_BYTES + 1)
                digest = hashlib.sha256(head)
                while chunk := fh.read(1 << 20):
                    digest.update(chunk)
        except (OSError, RuntimeError, ValueError):  # RuntimeError: a symlink loop (3.12-); ValueError: a NUL byte
            continue
        out.append({"path": f, "sha256": digest.hexdigest(), "repro": f in repro_files,
                    "source": head[:SOURCE_FILE_BYTES].decode("utf-8", errors="replace"),
                    "truncated": len(head) > SOURCE_FILE_BYTES})
    return out


TEST_KINDS = frozenset({"repro", "property", "tests", "test_only", "structure"})  # the kinds that rest on tests
NOT_RECORDED = "not_recorded"


def tests_from(ev: dict[str, Any] | None) -> str:
    """How the tests behind *ev* were tied to its pack (#1649): ``named`` by the caller in ``pack_tests``,
    ``matched`` by the validator because their file names the pack's module, or ``whole_run`` when neither picked
    any (the project's whole suite, or a pack that cites no file). :data:`NOT_RECORDED` for evidence from before
    this was kept, never a guess; "" for a kind that rests on no test."""
    ev = ev or {}
    return str(ev.get("tests_from") or NOT_RECORDED) if ev.get("kind") in TEST_KINDS else ""


def for_response(ev: dict[str, Any]) -> dict[str, Any]:
    """The evidence as the validate_patch response shows it: without the stored test source."""
    return {k: v for k, v in ev.items() if k not in RESPONSE_OMITS}


def _inside(path: Path, parent: Path) -> str | None:
    """*path* relative to *parent*, both resolved, or None when it isn't inside (a symlinked tree
    or an escaping path must become a note, not a ValueError that aborts the whole repro). The containment
    check is ``argus_cortex.fs.is_within`` (#771), which also answers no for a path it can't resolve."""
    if not is_within(parent, path):
        return None
    return str(Path(os.path.realpath(path)).relative_to(os.path.realpath(parent)))


_PYTEST_RANK = {"skipped": 0, "passed": 1, "failed": 2, "error": 3}


def parse_pytest_outcomes(output: str) -> dict[str, str]:
    """Test id -> outcome from ``pytest -rA`` short-summary lines. A collection error names a
    file, not a test, so it carries no test id and is reported separately.

    A test can be listed twice (a passing call whose teardown errors shows as ``ERROR`` and
    ``PASSED``): the worst outcome wins, whatever order the sections come in. A test with any
    failing subtest is failed, even when pytest lists the test itself as passed."""
    out: dict[str, str] = {}
    found = _PYTEST_OUTCOME_RE.findall(output) + [("FAILED", t) for t in _PYTEST_SUBFAIL_RE.findall(output)]
    for status, tid in found:
        if "::" not in tid:
            continue
        new = {"PASSED": "passed", "FAILED": "failed", "ERROR": "error", "XPASS": "passed"}.get(status, "skipped")
        if _PYTEST_RANK[new] > _PYTEST_RANK.get(out.get(tid, ""), -1):
            out[tid] = new
    return out


_PYTEST_FAIL_MSG_RE = re.compile(rf"^FAILED\s+({TEST_ID})\s+-\s+(.+)$", re.MULTILINE)
# A failure that only says a name is missing. On dev, that is what a test calling code the patch adds hits.
_MISSING_NAME_RES = tuple(re.compile(p) for p in (
    r"^ImportError: cannot import name '([^']+)'",
    r"^ModuleNotFoundError: No module named '([^']+)'",
    r"^AttributeError: .*has no attribute '([^']+)'",
    r"^NameError: name '([^']+)' is not defined",
    r"^TypeError: .*got an unexpected keyword argument '([^']+)'",
))
# The same in TS/JS, as vitest reports it. A named import of something the module doesn't export is undefined
# under vite, so it shows up as "not a function", the same as a missing property.
_JS_MISSING_NAME_RES = tuple(re.compile(p) for p in (
    r"^TypeError: .*?([A-Za-z_$][\w$]*)\)? is not a (?:function|constructor)\b",
    r"^ReferenceError: ([A-Za-z_$][\w$]*) is not defined",
    r"does not provide an export named '([^']+)'",
    r"Failed to (?:resolve|load url) (?:import )?\"?([^\"\s]+)",
    r"Cannot find module '([^']+)'",
))
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
_JS_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")
_JS_SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs", ".vue", ".svelte")
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "site-packages", "__pycache__", ".tox", "build",
                        "dist", "coverage"})
_VOCAB_FILE_CAP = 5000


def parse_pytest_failure_messages(output: str) -> dict[str, str]:
    """Test id -> the first line of its failure, from ``pytest -rA``'s ``FAILED id - Exc: msg`` lines."""
    return {tid: msg.strip() for tid, msg in _PYTEST_FAIL_MSG_RE.findall(output) if "::" in tid}


_PYTEST_COLLECT_ERR_RE = re.compile(r"^ERROR\s+(\S+\.py)(?:\s+-\s+(.+))?$", re.MULTILINE)
_REASON_CHARS = 300


def _own_collection_error(file: str, output: str) -> str:
    """The exception line of *file*'s own ``ERROR collecting <file>`` section: a module whose import fails gets a bare
    ``ERROR <file>`` in the summary, with no reason."""
    m = re.search(rf"^_+ ERROR collecting {re.escape(file)} _+$(.*?)(?=^(?:_{{3,}} |={{3,}})|\Z)", output, re.M | re.S)
    lines = re.findall(r"^E {3}(\S.*)$", m.group(1), re.M) if m else []
    return next((x for x in lines if re.match(r"[\w.]+(?:: |$)", x)), lines[-1] if lines else "").strip()


# the last line of a run that got to the end: "1 skipped, 1 error in 0.06s" (-q), "=== 2 passed in 1.2s (0:00:01) ==="
_PYTEST_SUMMARY_RE = re.compile(r"^(?:=+ )?(?:no tests ran|\d+ \w+(?:, \d+ \w+)*) in [\d.]+s\b", re.MULTILINE)


def _collection_error(file: str, output: str, tail: str) -> str:
    """Why pytest gave no result for *file*, in its own words (#990): the file's own collection error; else, in a run
    that went to the end, its skip reason or that it ran no test; else the error that stopped the run, under the name
    of the file it is in, else the last error line of a run that stopped before collecting (a conftest that doesn't
    import, a usage error), else what ended the run (*tail*: a timeout). "" when it says nothing."""
    failed = {f: why.strip() or _own_collection_error(f, output) for f, why in _PYTEST_COLLECT_ERR_RE.findall(output)}
    if failed.get(file):
        return failed[file][:_REASON_CHARS]
    if file not in failed and _PYTEST_SUMMARY_RE.search(output) and "Interrupted:" not in output:
        # it ran to the end (--continue-on-collection-errors): another file's error is no reason for this one
        skip = re.search(rf"^SKIPPED \[\d+\] {re.escape(file)}(?::\d+)?: (.+)$", output, re.MULTILINE)
        return (f"skipped: {skip.group(1).strip()}" if skip else "none of its tests gave a result")[:_REASON_CHARS]
    if file not in failed:
        for f, why in failed.items():
            if why:
                return f"{f}: {why}"[:_REASON_CHARS]
    errors = [x.strip() for x in output.splitlines() if re.match(r"(?:E\s+|ERROR: |INTERNALERROR> |\w*Error: )\S", x)]
    if errors:
        return re.sub(r"^E\s+", "", errors[-1])[:_REASON_CHARS]
    return "" if output else tail.strip()[:_REASON_CHARS]


def missing_name(message: str) -> str | None:
    """The name a failure says is missing (the last part of a dotted module), or None for any other failure."""
    for rx in _MISSING_NAME_RES:
        m = rx.search(message)
        if m:
            return m.group(1).rsplit(".", 1)[-1]
    return None


def js_missing_name(message: str) -> str | None:
    """:func:`missing_name` for a vitest failure. A module path gives its file name without the extension."""
    for rx in _JS_MISSING_NAME_RES:
        m = rx.search(message)
        if m:
            name = m.group(1).rstrip("/").rsplit("/", 1)[-1]
            return name.split(".", 1)[0] or None
    return None


# What a Python failure names as the missing name's owner (#283): the function a keyword went to, the class an
# attribute was looked up on. "Client.__init__() got ..." is a qualified name, "make.<locals>.f() got ..." too; Python
# before 3.10 gives the last part only.
_KW_OWNER_RE = re.compile(r"^TypeError: ([\w.<>]+)\(\) got an unexpected keyword argument '([^']+)'")
_ATTR_OWNER_RE = re.compile(r"^AttributeError: '(\w+)' object has no attribute '([^']+)'")


def _py_sources(root: Path, sources: frozenset[str] = frozenset()) -> list[tuple[str, str]]:
    """``(relative path, source)`` of *root*'s non-test Python (*sources* as in ``is_test_file``), as
    :func:`code_vocabulary` walks it but with no file cap: an owner defined in a file left out would read as not defined, or as lacking the name."""
    out: list[tuple[str, str]] = []
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        rel_dir = Path(dirpath).relative_to(root)
        for name in filenames:
            rel = (rel_dir / name).as_posix()
            if not name.endswith(".py") or is_test_file(rel, sources):
                continue
            try:
                out.append((rel, (Path(dirpath) / name).read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
    return out


def _kw_accepted(sources: list[tuple[str, str]], owner: str, name: str) -> dict[tuple[str, str], bool]:
    """``(file, qualified name)`` of each function *owner* can be -> whether it takes the keyword *name*. *owner* is a
    qualified name, or a last part alone, which any function of that name matches. A class with no ``__init__``
    (``__new__``) of its own has a generated one (a dataclass, a NamedTuple): it takes the class's fields and those of
    the bases defined here."""
    import ast

    last = owner.rsplit(".", 1)[-1]
    generated = last in ("__init__", "__new__")
    out: dict[tuple[str, str], bool] = {}
    classes: dict[str, list[tuple[str, ast.ClassDef]]] = {}
    candidates: list[tuple[str, str, ast.ClassDef]] = []

    def visit(rel: str, node: ast.AST, prefix: str) -> None:
        for sub in ast.iter_child_nodes(node):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = prefix + sub.name
                if qual == owner or (owner == last and sub.name == last):
                    a = sub.args
                    takes = a.kwarg is not None or name in {p.arg for p in [*a.args, *a.kwonlyargs]}
                    out[rel, qual] = out.get((rel, qual), False) or takes
                visit(rel, sub, f"{qual}.<locals>.")
            elif isinstance(sub, ast.ClassDef):
                classes.setdefault(sub.name, []).append((rel, sub))
                if generated and owner in (last, f"{prefix}{sub.name}.{last}"):
                    candidates.append((rel, f"{prefix}{sub.name}.{last}", sub))
                visit(rel, sub, f"{prefix}{sub.name}.")
            else:
                visit(rel, sub, prefix)

    def deco_name(d: ast.expr) -> str:
        if isinstance(d, ast.Call):
            d = d.func
        if isinstance(d, ast.Name):
            return d.id
        if isinstance(d, ast.Attribute):
            return d.attr
        return ""

    def uses_fields(rel: str, node: ast.ClassDef, seen: frozenset[str]) -> bool:
        """A dataclass, NamedTuple or attrs class, or a subclass of one: its generated constructor takes fields."""
        if {deco_name(d) for d in node.decorator_list} & {"dataclass", "define", "frozen", "attrs", "s"}:
            return True
        bases = {b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "" for b in node.bases}
        if "NamedTuple" in bases:
            return True
        for base in bases - seen:
            found = classes.get(base, [])
            chosen = [x for x in found if x[0] == rel] or found
            if any(uses_fields(r, c, seen | {base}) for r, c in chosen):
                return True
        return False

    def is_field(sub: ast.stmt) -> bool:
        """An annotated name, or attrs' ``x = attr.ib()``; not a ``ClassVar``, a plain attribute or ``init=False``."""
        value = sub.value if isinstance(sub, (ast.Assign, ast.AnnAssign)) else None
        call = value if isinstance(value, ast.Call) else None
        if call and any(k.arg == "init" and isinstance(k.value, ast.Constant) and k.value.value is False
                        for k in call.keywords):
            return False
        if isinstance(sub, ast.AnnAssign):
            return (isinstance(sub.target, ast.Name) and sub.target.id == name
                    and "ClassVar" not in ast.unparse(sub.annotation))
        if not isinstance(sub, ast.Assign) or call is None:
            return False
        made_by = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        return made_by in ("ib", "attrib", "field") and any(isinstance(t, ast.Name) and t.id == name for t in sub.targets)

    def has_field(rel: str, node: ast.ClassDef, seen: frozenset[str]) -> bool:
        if uses_fields(rel, node, frozenset({node.name})) and any(is_field(sub) for sub in node.body):
            return True
        bases = {b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "" for b in node.bases}
        for base in bases - seen:
            found = classes.get(base, [])
            # a base defined in the class's own file is that one, not another file's class of the same name
            chosen = [x for x in found if x[0] == rel] or found
            if any(has_field(r, c, seen | {base}) for r, c in chosen):
                return True
        return False

    for rel, src in sources:
        try:
            visit(rel, ast.parse(src), "")
        except (SyntaxError, ValueError, RecursionError, MemoryError):  # a pathological file is skipped
            continue
    for rel, qual, node in candidates:
        if (rel, qual) not in out:
            out[rel, qual] = has_field(rel, node, frozenset({node.name}))
    return out


def _called_with(sources: list[tuple[str, str]], owner: str, name: str) -> bool:
    """Whether the code itself passes the keyword *name* to *owner*, a class (its constructor) or a plain function. A
    method is never decided: ``x.get(timeout=1)`` doesn't say whose ``get`` it is. Nor is a name the file imports from
    outside these sources (``subprocess.run``)."""
    import ast

    path, _, last = owner.rpartition(".")
    constructor = last in ("__init__", "__new__") and path != ""
    target = path.rsplit(".", 1)[-1] if constructor else owner
    if not target.isidentifier():
        return False
    # Only a top-level module or package is importable as that name: vendor/subprocess/ does not make
    # ``import subprocess`` local.
    ours = {Path(rel).parts[0].removesuffix(".py") for rel, _src in sources if Path(rel).parts}
    for _rel, src in sources:
        if target not in src or name not in src:
            continue
        try:
            nodes = list(ast.walk(ast.parse(src)))
        except (SyntaxError, ValueError, RecursionError, MemoryError):  # a pathological file is skipped
            continue
        outside: set[str] = set()
        for n in nodes:
            if isinstance(n, ast.Import):
                outside |= {a.asname or a.name.split(".")[0] for a in n.names if a.name.split(".")[0] not in ours}
            elif isinstance(n, ast.ImportFrom) and not n.level and (n.module or "").split(".")[0] not in ours:
                outside |= {a.asname or a.name for a in n.names}
        for n in nodes:
            if not isinstance(n, ast.Call) or name not in {k.arg for k in n.keywords}:
                continue
            root: ast.expr = n.func
            while isinstance(root, ast.Attribute):
                root = root.value
            called = n.func.id if isinstance(n.func, ast.Name) else (
                n.func.attr if constructor and isinstance(n.func, ast.Attribute) else "")
            if called == target and isinstance(root, ast.Name) and root.id not in outside:
                return True
    return False


def _new_keyword(dev: list[tuple[str, str]], patched: list[tuple[str, str]], owner: str, name: str) -> bool | None:
    """Whether the patch adds the keyword *name* to *owner*, each definition compared with the same one on dev: another
    class's ``__init__`` or another file's ``f`` says nothing about this one. One the patch moves to another file has no
    match there: it is new when a definition that lacks the name is gone, or none on dev takes it. A keyword dev's
    own code already passes to an owner that nowhere takes it is a broken call, not new. None when the sources don't
    show it."""
    on_dev, after = _kw_accepted(dev, owner, name), _kw_accepted(patched, owner, name)
    # A call to the same last name is the broken owner only when that owner is the one definition.
    if len(on_dev) == 1 and not any(on_dev.values()) and _called_with(dev, owner, name):
        return False
    if any(takes and on_dev.get(key) is False for key, takes in after.items()):
        return True
    lacking = {key for key, takes in on_dev.items() if not takes}
    if any(takes and key not in on_dev for key, takes in after.items()) and lacking and (
            lacking - after.keys() or len(lacking) == len(on_dev)):
        return True
    return False if on_dev and after and all(on_dev.values()) else None


def _owner_has(sources: list[tuple[str, str]], owner: str, name: str) -> bool | None:
    """Whether the code defines *name* on *owner*: as a method, class attribute or ``self.<name>`` of a class called
    *owner*, its own or one its bases define. None when no such class is defined there (a builtin, a third-party
    class), or when a base (or a metaclass) isn't: then the owner can't decide it, because the name may come from
    there."""
    import ast

    trees: dict[int, ast.Module | None] = {}

    def classes(cls: str) -> list[ast.ClassDef]:
        out: list[ast.ClassDef] = []
        for i, (_rel, src) in enumerate(sources):
            if cls not in src:
                continue
            if i not in trees:
                try:
                    trees[i] = ast.parse(src)
                except (SyntaxError, ValueError, RecursionError, MemoryError):
                    trees[i] = None
            if (tree := trees[i]) is not None:
                out += [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls]
        return out

    # A comprehension is its own scope too: its target (``[i for i in ...]``) is no class attribute.
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
              ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)

    def class_level(node: ast.ClassDef):
        """The class body's own nodes: a nested def or class is yielded, its body is not entered."""
        stack: list[ast.AST] = list(reversed(node.body))
        while stack:
            sub = stack.pop()
            yield sub
            if not isinstance(sub, scopes):
                stack.extend(reversed(list(ast.iter_child_nodes(sub))))

    def defines(node: ast.ClassDef) -> bool:
        # Only the class's own scope counts (a method's local variable or nested def is not an attribute),
        # plus ``self.<name> = ...`` stores on a method's first parameter.
        for sub in class_level(node):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and sub.name == name:
                return True
            if isinstance(sub, ast.Name) and sub.id == name and isinstance(sub.ctx, ast.Store):
                return True
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if sub.name in ("__getattr__", "__getattribute__"):
                    return True  # anything can be there
                params = [*sub.args.posonlyargs, *sub.args.args]
                if not params:
                    continue
                me = params[0].arg
                for inner in ast.walk(sub):
                    if (isinstance(inner, ast.Attribute) and inner.attr == name and isinstance(inner.ctx, ast.Store)
                            and isinstance(inner.value, ast.Name) and inner.value.id == me):
                        return True
        return False

    def has(cls: str, seen: frozenset[str]) -> bool | None:
        nodes = classes(cls)
        if not nodes:
            return None
        undecided = False
        for node in nodes:
            if defines(node):
                return True
            for base in [*node.bases, *(k.value for k in node.keywords if k.arg == "metaclass")]:
                bname = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else ""
                if bname == "object":
                    continue
                verdict = has(bname, seen | {cls}) if bname and bname not in seen | {cls} else None
                if verdict:
                    return True
                undecided = undecided or verdict is None
        return None if undecided else False

    return has(owner, frozenset())


def _names_only(src: str) -> set[str]:
    """Identifiers in Python *src* as code uses them: names, not words in comments or strings (#283)."""
    import io
    import tokenize

    words: set[str] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.NAME:
                words.add(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        words.update(_IDENT_RE.findall(src))  # unreadable: fall back to every word, as before
    return words


class VocabularyIncomplete(Exception):
    """``code_vocabulary`` stopped at ``_VOCAB_FILE_CAP`` before it had read the tree.

    The set it would have returned is missing identifiers from files it never opened. Callers that treat
    "not in the set" as "not in the tree" must not use a partial result: a name in an unread file would look new.
    """


def code_vocabulary(root: Path, *, js: bool = False, only: set[str] | None = None,
                    sources: frozenset[str] = frozenset()) -> set[str]:
    """Every identifier in *root*'s non-test Python (TS/JS with *js*), plus its module and directory names.
    Test files are left out: the patch's tests are copied onto the dev tree, so they would make any name they
    use look old. Python counts names only, so a word in a comment or a string isn't "already used" (#283).

    Raises :class:`VocabularyIncomplete` once more than :data:`_VOCAB_FILE_CAP` eligible files are seen, instead
    of returning the identifiers collected so far. A partial set would make a name defined only in a later file
    look unused.

    With *only*, the answer is which of those names the tree uses. That reads every file, with no cap: a file that
    holds none of the names as text is not tokenized, and the walk ends once all of them are found."""
    words: set[str] = set()
    root = root.resolve()
    suffixes, ident = (_JS_SOURCE_SUFFIXES, _JS_IDENT_RE) if js else ((".py",), _IDENT_RE)
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        rel_dir = Path(dirpath).relative_to(root)
        for name in filenames:
            rel = (rel_dir / name).as_posix()
            if not name.endswith(suffixes) or is_test_file(rel, sources):
                continue
            n += 1
            if only is None and n > _VOCAB_FILE_CAP:
                raise VocabularyIncomplete(str(root))
            words.update(PurePosixPath(rel).parts[:-1])
            words.add(name.split(".", 1)[0])
            try:
                text = (Path(dirpath) / name).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if only is None or any(w in text for w in only - words):
                words.update(ident.findall(text) if js else _names_only(text))
            if only is not None and only <= words:
                return set(only)
    return words if only is None else words & only


def new_api_failures(messages: dict[str, str], patched_root: Path, dev_root: Path, *,
                     js: bool = False, sources: frozenset[str] = frozenset()) -> dict[str, str]:
    """Tests whose dev failure only says a name is missing, where the name is in the patched code and nowhere
    in dev's: test id -> that name. Such a test fails on dev because it calls something the patch adds, the
    same as one that can't be collected there, so it shows a new API, not a fixed bug. A missing name that dev's
    code already uses (a fix that adds a function its callers already call, or ``None`` lacking an attribute)
    is a real failure and stays. *sources* (relative to the roots) as in ``is_test_file``: without them a name
    the patch adds to such a file would read as nowhere in the code, and its missing on dev as a bug."""
    namer = js_missing_name if js else missing_name
    wanted = {tid: name for tid, msg in messages.items() if (name := namer(msg))}
    if not wanted:
        return {}
    out: dict[str, str] = {}
    rest = dict(wanted)
    if not js:
        # A keyword or attribute whose owner the message names is judged on that owner, not on the whole
        # codebase: "timeout" used anywhere in dev made a keyword the patch adds to f() look old (#283).
        dev_src = patched_src = None
        judged: dict[tuple[str, str], bool | None] = {}  # one new keyword fails many tests: read the code for it once
        for tid, name in wanted.items():
            msg = messages[tid].strip()
            m = _KW_OWNER_RE.match(msg) or _ATTR_OWNER_RE.match(msg)
            if not m:
                continue
            if dev_src is None or patched_src is None:
                dev_src, patched_src = _py_sources(dev_root, sources), _py_sources(patched_root, sources)
            if m.re is _KW_OWNER_RE:
                key = (m.group(1), name)
                if key not in judged:
                    judged[key] = _new_keyword(dev_src, patched_src, *key)
                new = judged[key]
            else:
                on_dev, patched_has = _owner_has(dev_src, m.group(1), name), _owner_has(patched_src, m.group(1), name)
                new = None if on_dev is None or patched_has is None or not (on_dev or patched_has) else not on_dev
            if new is None:
                continue  # the owner isn't in the code, or has the name on neither side: judged on the vocabulary below
            rest.pop(tid)
            if new:
                out[tid] = name
    if rest:
        try:
            dev_words = code_vocabulary(dev_root, js=js, sources=sources)
            patched_words = code_vocabulary(patched_root, js=js, sources=sources)
        except VocabularyIncomplete:
            # A capped walk proves nothing either way: calling the names new would excuse one dev uses in an unread
            # file, and calling the failures real would count a test of the patch's own API as a repro. Look the
            # names themselves up in the whole tree.
            names = set(rest.values())
            dev_words = code_vocabulary(dev_root, js=js, only=names, sources=sources)
            patched_words = code_vocabulary(patched_root, js=js, only=names, sources=sources)
        out.update({tid: name for tid, name in rest.items() if name in patched_words and name not in dev_words})
    return out


def _record_new_api(res: ReproResult, label: str, prefix: str, new_api: dict[str, str]) -> None:
    res.new_api.update({prefix + k: v for k, v in new_api.items()})
    if new_api:
        names = ", ".join(sorted(set(new_api.values()))[:5])
        res.notes.append(f"{label}: {len(new_api)} test(s) fail on dev only because they use {names}, "
                         "which the patch adds, so they prove nothing there")


def _pytest_run(root: Path, python: Path, files: list[str], timeout_s: int,
                keep_going: bool = False) -> tuple[dict[str, str], str, str]:
    """``_pytest`` plus the whole output, whose failure lines a long run would push out of the kept tail.
    *keep_going*: a file that doesn't import doesn't stop the rest (the repro runs, #990). A whole-suite judge leaves
    it off, so one broken module still means the suite didn't run."""
    paths = [str(root / "src")] if (root / "src").is_dir() else []
    # a wide terminal, or the summary cuts a failure message (and the missing name in it) at 80 columns
    env = child_env(PYTHONPATH=os.pathsep.join([*paths, str(root)]), PYTHONDONTWRITEBYTECODE="1", COLUMNS="4000")
    net = netns.plan_for(root)
    if net.skip:  # the patch's tests never run with a way out (#274): no outcomes, so no repro
        return {}, net.skip, ""
    if not validate_cache.touch_venv(python):  # in use again: eviction must not take it mid-run
        return {}, validate_cache.ENV_GONE, ""  # no outcomes: nothing here can read as a repro (#291)
    try:
        proc = proc_run(net.wrap([str(python), "-m", "pytest", "-q", "-rA", "--tb=line", "-p", "no:cacheprovider",
                                  *(["--continue-on-collection-errors"] if keep_going else []),
                                  "--", *files]),  # a file name from the patch is never read as an option
                        cwd=root, env=env, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return {}, f"timed out after {timeout_s}s", ""
    except OSError as exc:
        return {}, str(exc), ""
    if why := netns.setup_failed(proc.returncode, proc.stderr):
        return {}, f"network isolation failed, so the tests didn't run: {why}", ""
    out = proc.stdout + proc.stderr
    return parse_pytest_outcomes(out), out[-_OUTPUT_LIMIT:], out


def _pytest(root: Path, python: Path, files: list[str], timeout_s: int) -> tuple[dict[str, str], str]:
    outcomes, tail, _ = _pytest_run(root, python, files, timeout_s)
    return outcomes, tail


def _inside_tree(tree: Path, tests: list[str]) -> tuple[list[str], dict[str, str]]:
    """The patch's *tests* that are files under *tree*, and those ``safe_join`` refuses with its reason (an absolute
    or ``..`` path, a link the patch adds that leads out, a name with a backslash): never copied or run."""
    files: list[str] = []
    refused: dict[str, str] = {}
    for t in tests:
        try:
            path = safe_join(tree, t, label="test path")
        except PathRefused as exc:
            refused[t] = str(exc)
            continue
        if path.is_file():
            files.append(t)
    return files, refused


def python_repro(tree: Path, fresh_base: Callable[[], Path | None], tests: list[str], *, cache_dir: Path,
                 timeout_s: int = 120, changed: list[str] | None = None,
                 sources: frozenset[str] = frozenset()) -> ReproResult:
    """Run the patch's Python test files on the patched tree, then on dev with those files copied in."""
    from auditor.validator import (
        _has_project,
        ensure_test_venv,
        ephemeral_venv_cache,
        has_untrusted_deps,
        loose_test_deps,
        project_root,
        stub_version_files,
        tests_only_project,
    )

    res = ReproResult(tool="pytest")
    material, refused = _inside_tree(tree, tests)
    res.notes += [f"{t}: {why}, not run" for t, why in refused.items() if t.endswith(".py")]
    py_tests = [t for t in material if t.endswith(".py")]
    if not py_tests:
        return ReproResult(notes=res.notes)  # no tool: pytest never ran
    tree_r = tree.resolve()
    by_root: dict[Path, list[str]] = {}
    for t in py_tests:
        root = project_root(tree, t).resolve()
        if _inside(root, tree_r) is None:
            res.notes.append(f"{t}: its project root is outside the tree, not run")
            continue
        by_root.setdefault(root, []).append(t)
    groups: list[tuple[Path, list[str], bool]] = []
    for root, files in sorted(by_root.items()):
        if _has_project(root) and not tests_only_project(root):
            groups.append((root, files, False))
        else:  # loose tests (#102), or a project only by its tests/ (#839): one run per directory, so one
            # collection error doesn't sink the rest, and two directories' same-named modules don't meet
            per_dir: dict[str, list[str]] = {}
            for f in files:
                per_dir.setdefault(str(Path(f).parent), []).append(f)
            groups += [(root, fs, True) for _, fs in sorted(per_dir.items())]
    prepared: list[tuple[Path, str, str, list[str], bool, list[str] | None]] = []
    for root, files, loose in groups:
        root_label = _inside(root, tree_r) if root != tree_r else "."
        assert root_label is not None, root  # by_root holds only roots inside the tree
        label = root_label
        runnable = []
        for f in files:
            if f.endswith("conftest.py") or not re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", f):
                continue
            rel = _inside(tree / f, root)
            if rel is None:
                res.notes.append(f"{f}: resolves outside its project {label}, not run")
                continue
            runnable.append(rel)
        if not runnable:
            continue
        if loose:
            label = str(Path(runnable[0]).parent) if label == "." else f"{label}/{Path(runnable[0]).parent}"
        extra = loose_test_deps(root, runnable) if loose else None
        prepared.append((root, root_label, label, runnable, loose, extra))
    base: Path | None = None
    base_fetched = False

    def get_base() -> Path | None:
        nonlocal base, base_fetched
        if not base_fetched:
            base = fresh_base()
            base_fetched = True
        return base

    # Decide cache isolation before _copy_into mutates base with patched test files.
    untrusted_flags = [
        has_untrusted_deps(root, tree, changed, get_base, extra=extra, loose_files=runnable if loose else None)
        for root, _rl, _lbl, runnable, loose, extra in prepared
    ]
    copied = False
    for (root, root_label, label, runnable, _loose, extra), isolate_cache in zip(prepared, untrusted_flags, strict=True):
        with ephemeral_venv_cache() if isolate_cache else contextlib.nullcontext(cache_dir) as env_cache:
            python, err = ensure_test_venv(root, env_cache, extra)
            if python is None:
                # Notes reach pack reasons, so public PR comments: an installer's words can name a private index.
                logger.warning("repro: %s: test env did not build: %s", label, err[:300])
                res.notes.append(f"{label}: test env did not build{public_cause(err)}")
                continue
            stub_version_files(root)
            # keep_going: one file that doesn't import (on dev: it uses what the patch adds) doesn't stop the rest (#990)
            patched, out_p, full_p = _pytest_run(root, python, runnable, timeout_s, keep_going=True)
            if not patched:
                res.notes.append(f"{label}: the patch's tests produced no results on the patched tree")
                res.output += f"\n== patched {label}\n{out_p}"
                continue
            for f in [f for f in runnable if f not in _files_of(patched)]:  # broken with the fix too: not dev's doing
                why = _collection_error(f, full_p, out_p)
                res.notes.append(f"{label}: {f} gave no result on the patched tree either, so it proves nothing"
                                 + (f". pytest said: {without_host_dirs(why)}" if why else ""))
            runnable = [f for f in runnable if f in _files_of(patched)]
            base = get_base()
            if base is None:
                res.notes.append("no dev tree to compare against")
                break
            base_root = base.resolve() / root_label
            if not copied:
                _copy_into(tree, base, material)
                copied = True
            stub_version_files(base_root)
            base_out, out_b, full_b = _pytest_run(base_root, python, runnable, timeout_s, keep_going=True)
            if _dev_never_ran(out_b, full_b):
                res.notes.append(f"{label}: {out_b}")  # the dev side never ran: no repro, and no "uncollected" note
                continue
            res.output += f"\n== patched {label}\n{out_p}\n== dev {label}\n{out_b}"
            uncollected = [f for f in runnable if f not in _files_of(base_out)]
            for f in uncollected:
                why = _collection_error(f, full_b, out_b)
                guess = " (it likely imports something the patch adds)" if not why or missing_name(why) else ""
                res.notes.append(f"{label}: {f} couldn't be collected on dev{guess}, so it proves nothing there"
                                 + (f". pytest said: {without_host_dirs(why)}" if why else ""))
            compared, cmp_full_b = patched, full_b
            collected = [f for f in runnable if f in _files_of(base_out)]
            if uncollected and collected:
                # both trees again with only the files dev imports: whatever the others did at import time on one tree
                # and not the other must not decide a dev result
                compared, out_p2, _ = _pytest_run(root, python, collected, timeout_s, keep_going=True)
                base_out, out_b2, cmp_full_b = _pytest_run(base_root, python, collected, timeout_s, keep_going=True)
                res.output += f"\n== patched {label}, files dev imports\n{out_p2}\n== dev {label}, same files\n{out_b2}"
                if _dev_never_ran(out_b2, cmp_full_b):
                    res.notes.append(f"{label}: {out_b2}")
                    base_out = {}
            prefix = "" if root_label == "." else f"{root_label}/"
            res.patched.update({prefix + k: v for k, v in patched.items() if k.split("::")[0] in uncollected})
            res.patched.update({prefix + k: v for k, v in compared.items()})
            res.base.update({prefix + k: v for k, v in base_out.items()})
            dev_failures = {k: m for k, m in parse_pytest_failure_messages(cmp_full_b).items()
                            if base_out.get(k) == "failed" and compared.get(k) == "passed"}
            own = frozenset(s.removeprefix(prefix) for s in sources if s.startswith(prefix))
            _record_new_api(res, label, prefix, new_api_failures(dev_failures, root, base_root, sources=own))
    return res


def _files_of(outcomes: dict[str, str]) -> set[str]:
    return {k.split("::")[0] for k in outcomes}


def _dev_never_ran(tail: str, full: str) -> bool:
    return tail == validate_cache.ENV_GONE or (not full and tail.startswith("network isolation"))


_VITEST_RANK = {"passed": 0, "skipped": 1, "failed": 2}


def _vitest_key(f: dict[str, Any], a: dict[str, Any], i: int, root: Path) -> str:
    name = str(f.get("name") or "")
    try:
        rel = str(Path(name).resolve().relative_to(root.resolve()))
    except ValueError:
        rel = name
    return f"{rel}::{a.get('fullName') or a.get('title') or f'#{i}'}"


def parse_vitest_failure_messages(data: dict[str, Any], root: Path) -> dict[str, str]:
    """Test id -> the first line of its first failure message, keyed as :func:`parse_vitest_json` keys it."""
    out: dict[str, str] = {}
    for f in data.get("testResults") or []:
        for i, a in enumerate(f.get("assertionResults") or []):
            msgs = [str(m) for m in a.get("failureMessages") or [] if str(m).strip()]
            if str(a.get("status") or "") == "failed" and msgs:
                out.setdefault(_vitest_key(f, a, i, root), msgs[0].strip().splitlines()[0])
    return out


def parse_vitest_json(data: dict[str, Any], root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for f in data.get("testResults") or []:
        for i, a in enumerate(f.get("assertionResults") or []):
            st = str(a.get("status") or "")
            status = "passed" if st == "passed" else "failed" if st == "failed" else "skipped"
            key = _vitest_key(f, a, i, root)
            # vitest allows duplicate names (repeated it() titles, test.each): keep the worst outcome
            if _VITEST_RANK[status] > _VITEST_RANK.get(out.get(key, ""), -1):
                out[key] = status
    return out


VITEST_REPORT_MAX_BYTES = 16 * 1024 * 1024


def _read_report(path: Path, made: os.stat_result) -> str:
    """The JSON report the sandboxed run wrote at *path*, or "" when it isn't the file this process made there
    (*made*: same device and inode), is too big, or opening, stating or reading it raises ``OSError``. The run may
    write anywhere in the tree, so it can put a symlink (to a host file, or ``/dev/zero``), a FIFO or a huge file
    in the report's place, and this read is outside the sandbox and past the run's timeout: no link is followed,
    nothing but a regular file is read, and never more than :data:`VITEST_REPORT_MAX_BYTES`. An I/O error is no
    report, as ``read_text`` failing was before this check."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if (not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (made.st_dev, made.st_ino)
                    or st.st_size > VITEST_REPORT_MAX_BYTES):
                return ""
            data = fh.read(VITEST_REPORT_MAX_BYTES + 1)
    except OSError:
        return ""
    if len(data) > VITEST_REPORT_MAX_BYTES:
        return ""
    return data.decode("utf-8", "replace")


def _vitest(root: Path, files: list[str], timeout_s: int) -> tuple[dict[str, str], str, dict[str, str]]:
    """Outcomes, the run's output, and each failing test's message (:func:`parse_vitest_failure_messages`)."""
    from auditor.validate_node import _run

    # Inside the project: under validate_patch the run may write only to the tree under test, its own TMPDIR and a
    # decoy HOME (netns Landlock, #356). A report in the auditor's /tmp was never written, so every vitest repro
    # came back with no results on the patched tree (#398).
    with tempfile.NamedTemporaryFile(suffix=".json", prefix=".ai_audit_vitest.", dir=root, delete=False) as fh:
        report = Path(fh.name)
        made = os.fstat(fh.fileno())
    try:
        # Absolute paths: a file name from the repo ("--outputFile=...") is never read as an option.
        targets = [str((root / f).resolve()) for f in files]
        res = _run([str(root / "node_modules" / ".bin" / "vitest"), "run", "--reporter=json",
                    f"--outputFile={report}", *targets], root, timeout_s, tool="vitest")
        try:
            data = json.loads(_read_report(report, made) or "{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        return parse_vitest_json(data, root), res.raw_output, parse_vitest_failure_messages(data, root)
    finally:
        report.unlink(missing_ok=True)


# ── node:test (`node --test`) ────────────────────────────────────────────────

# Options of the project's own `node --test` command that decide whether its test files load at all: kept for
# the repro run. Everything else (reporters, name patterns, watch, the script's own globs) is dropped: the repro
# runs the patch's test files, through the reporter below.
_NODE_VALUE_FLAGS = frozenset({"--import", "--require", "-r", "--loader", "--experimental-loader", "--conditions",
                               "-C", "--env-file"})
_NODE_BOOL_FLAGS = frozenset({"--experimental-strip-types", "--experimental-transform-types",
                              "--experimental-vm-modules", "--experimental-test-module-mocks", "--no-warnings",
                              "--enable-source-maps", "--test-force-exit"})
# Options of node and node:test that take a separate value, dropped with it: read as the script's name, the value
# hid `--test` (`node --disable-warning ExperimentalWarning --test`).
_NODE_DROPPED_VALUE_OPTS = frozenset({
    "--test-reporter", "--test-reporter-destination", "--test-name-pattern", "--test-skip-pattern",
    "--test-concurrency", "--test-timeout", "--test-shard", "--test-coverage-include", "--test-coverage-exclude",
    "--test-isolation", "--test-global-setup", "--input-type", "--env-file-if-exists", "--watch-path",
    "--disable-warning", "--unhandled-rejections", "--experimental-default-type", "--max-old-space-size",
    "--stack-size", "--stack-trace-limit", "--title", "--redirect-warnings", "--dns-result-order",
    "--localstorage-file"})
# Variables a test script sets for its tests (``NODE_ENV=test node --test``) that the repro sets too. Only these:
# the run is sandboxed by a wrapper process, and a variable such as LD_PRELOAD or PATH would reach it first.
# NODE_OPTIONS is read as options instead, and only the ones kept above pass.
_NODE_ENV_KEEP = frozenset({"NODE_ENV", "TZ", "LANG", "LC_ALL"})
# Commands that only set variables for the one they run: `env NODE_ENV=test node --test`, `cross-env ...`.
_ENV_SETTERS = frozenset({"env", "cross-env"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_]\w*=")

# One JSON line per test event. Names can hold anything, so nothing but JSON is written; the error's own name
# goes in front of its message ("TypeError: x is not a function"), the shape :func:`js_missing_name` reads.
# ``ft`` is node's failureType: it tells a failure of the test's own from one it only inherits (below).
_NODE_REPORTER = """\
export default async function* (source) {
  for await (const e of source) {
    if (e.type !== 'test:start' && e.type !== 'test:pass' && e.type !== 'test:fail') continue;
    const d = e.data || {}, det = d.details || {}, err = det.error || null;
    const c = err && err.cause && typeof err.cause === 'object' ? err.cause : null;
    const msg = err ? (c && c.message ? `${c.name || 'Error'}: ${c.message}` : String(err.message || '')) : '';
    yield JSON.stringify({t: e.type.slice(5), name: String(d.name), nesting: d.nesting | 0, file: d.file || '',
      skip: d.skip !== undefined, todo: d.todo !== undefined, suite: det.type === 'suite', msg,
      ft: err ? String(err.failureType || '') : ''}) + '\\n';
  }
}
"""

# Failures a test doesn't cause itself: a parent fails because a subtest did, and a test is cancelled because
# its suite's ``before`` hook failed. Their own messages ("1 subtest failed") say nothing of why, so each is
# read with the message of the failure behind it. Without that a subtest or a hook calling what the patch adds
# hid the missing name, and the parent or the cancelled tests counted as a repro.
_NODE_FAILED_BY_SUBTEST = "subtestsFailed"
_NODE_FAILED_BY_PARENT = "cancelledByParent"


@dataclass
class NodeTestCommand:
    """What the repro keeps from a project's ``node --test`` command: loader options, and variables it sets."""
    flags: list[str]
    env: dict[str, str]


def _script_tokens(script: str) -> list[str] | None:
    """*script*'s words, with shell operators split off even when stuck to a word (``node --test;``)."""
    try:
        lex = shlex.shlex(script, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""  # as shlex.split: a `#` inside a word (`v#1`, `./a#b.mjs`) must not end the script
        return list(lex)
    except ValueError:
        return None


def _node_test_args(args: list[str]) -> list[str] | None:
    """The options to keep from node's arguments *args*, or None when they don't run node's test runner. An
    argument that isn't an option, before ``--test``, is the script node runs (``node scripts/run.mjs --test``):
    what follows it is that script's, not node's."""
    flags: list[str] = []
    test = False
    it = iter(args)
    for a in it:
        if a == "--test":
            test = True
            continue
        if not a.startswith("-"):
            if not test:
                return None
            continue  # test files or globs
        name = a.split("=", 1)[0]
        if name in _NODE_VALUE_FLAGS:
            flags.append(a)
            if "=" not in a and (value := next(it, None)) is not None:
                flags.append(value)
        elif a in _NODE_BOOL_FLAGS:
            flags.append(a)
        elif name in _NODE_DROPPED_VALUE_OPTS and "=" not in a:
            next(it, None)
    return flags if test else None


def node_test_command(script: str) -> NodeTestCommand | None:
    """The first ``node --test`` command in an npm test *script*, or None when the script runs no such command
    (another runner, or one hidden behind a wrapper script)."""
    tokens = _script_tokens(script)
    if tokens is None:
        return None
    command: list[str] = []
    for tok in [*tokens, ";"]:
        if not (tok and set(tok) <= set("();&|")):
            command.append(tok)
            continue
        assigns: list[str] = []
        while command and (_ENV_ASSIGN_RE.match(command[0]) or command[0] in _ENV_SETTERS):
            word = command.pop(0)
            if word not in _ENV_SETTERS:
                assigns.append(word)
        if command[:1] == ["node"] and (flags := _node_test_args(command[1:])) is not None:
            env: dict[str, str] = {}
            for a in assigns:
                key, value = a.split("=", 1)
                if key == "NODE_OPTIONS":
                    try:
                        flags = [*(_node_test_args(["--test", *shlex.split(value)]) or []), *flags]
                    except ValueError:
                        pass
                elif key in _NODE_ENV_KEEP and "\x00" not in value:
                    env[key] = value
            return NodeTestCommand(flags, env)
        command = []
    return None


def node_test_flags(script: str) -> list[str] | None:
    """The options :func:`node_test_command` keeps, or None when *script* runs no ``node --test``."""
    cmd = node_test_command(script)
    return cmd.flags if cmd else None


def js_test_runner(script: str) -> str:
    """``"vitest"``, ``"node:test"`` or ``""``: the runner whose per-test results the repro can read."""
    if "vitest" in script:
        return "vitest"
    return "node:test" if node_test_flags(script) is not None else ""


def parse_node_test_events(text: str, root: Path, *, one_file: bool = False,
                           ) -> tuple[dict[str, str], dict[str, str]]:
    """Outcomes and first failure lines from the reporter's JSON lines, keyed ``<file>::<suite> > <test>``.

    *one_file*: the run was of one test file, so every event nests in one tree whatever file node names: a test a
    shared helper defines inside the test file's ``describe`` sits under that suite, not under a name of its own.

    A suite's own pass or fail is left out: it only repeats its tests'. So is the entry node reports for a file
    that never loaded (named for the file, with no tests under it): such a file gives no results, which is what
    the caller reports. A skipped or todo test is ``skipped`` whatever it did. A failure the test only inherits
    (its subtest failed, or its suite's ``before`` hook did and it was cancelled) carries the message of the
    failure behind it, so a missing name there is still read as one. A line that isn't one of the reporter's is
    ignored: the run's tests can write to the same file."""
    root_r = root.resolve()
    out: dict[str, str] = {}
    msgs: dict[str, str] = {}
    stacks: dict[str, tuple[list[str], list[int]]] = {}  # per file: the open tests' names, and their nodes
    rels: dict[str, str] = {}
    # Every test and suite seen, by the order it opened: what failed it and where it sits, to trace a failure
    # it only inherits. Suites and file entries are kept here though they give no outcome.
    nodes: list[dict[str, Any]] = []
    failures: list[tuple[str, int]] = []
    behind: dict[int, str] = {}

    def is_file(name: str, file: str) -> bool:
        try:
            return (root_r / name).resolve() == Path(file).resolve()
        except (OSError, ValueError, RuntimeError):  # RuntimeError: a symlink loop, before Python 3.13
            return False

    def node(parent: int | None) -> int:
        nodes.append({"parent": parent, "kids": [], "failed": False, "msg": "", "ft": ""})
        if parent is not None:
            nodes[parent]["kids"].append(len(nodes) - 1)
        return len(nodes) - 1

    def why(i: int) -> str:
        """The first line of what failed node *i*: its own message, or the one behind an inherited failure.
        A parent is traced down to a subtest that failed for itself, a cancelled test up to the parent that
        failed for itself, so neither walk can turn round (nesting bounds both)."""
        if i not in behind:
            n = nodes[i]
            via: list[int] = []
            if n["ft"] == _NODE_FAILED_BY_SUBTEST:
                via = [k for k in n["kids"] if nodes[k]["failed"] and nodes[k]["ft"] != _NODE_FAILED_BY_PARENT]
            elif n["ft"] == _NODE_FAILED_BY_PARENT and n["parent"] is not None:
                up = nodes[n["parent"]]
                via = [n["parent"]] if up["failed"] and up["ft"] != _NODE_FAILED_BY_SUBTEST else []
            behind[i] = next((m for k in via if (m := why(k))), "") or n["msg"]
        return behind[i]

    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("t") not in ("start", "pass", "fail"):
            continue
        file, name = e.get("file"), e.get("name")
        nesting = e.get("nesting")
        if not (isinstance(file, str) and file and isinstance(name, str) and isinstance(nesting, int)
                and 0 <= nesting < 64):
            continue
        stack, opened = stacks.setdefault("" if one_file else file, ([], []))
        own = opened[nesting] if len(opened) > nesting and stack[nesting] == name else None
        del stack[nesting:], opened[nesting:]
        parent = opened[-1] if nesting and len(opened) == nesting else None
        if e["t"] == "start":
            stack.append(name)
            opened.append(node(parent))
            continue
        if own is None:  # an end with no start before it: it still has a place under its parent
            own = node(parent)
        status = "skipped" if e.get("skip") or e.get("todo") else "passed" if e["t"] == "pass" else "failed"
        msg, ft = str(e.get("msg") or "").strip(), e.get("ft")
        nodes[own].update(failed=status == "failed", msg=msg.splitlines()[0] if msg else "",
                          ft=ft if isinstance(ft, str) else "")
        if e.get("suite") is True or is_file(name, file):
            continue
        if file not in rels:
            try:
                rels[file] = str(Path(file).resolve().relative_to(root_r))
            except (OSError, ValueError, RuntimeError):
                rels[file] = file
        parts = [p for p in stack if not is_file(p, file)]
        key = f"{rels[file]}::{' > '.join([*parts, name])}"
        # node:test allows repeated names: keep the worst outcome, as for vitest
        if _VITEST_RANK[status] > _VITEST_RANK.get(out.get(key, ""), -1):
            out[key] = status
        if status == "failed":
            failures.append((key, own))
    for key, i in failures:  # after the last line: a cancelled test's parent reports its failure after it
        if m := why(i):
            msgs.setdefault(key, m)
    return out, {k: m for k, m in msgs.items() if out.get(k) == "failed"}


def _node_targets(root: Path, files: list[str]) -> list[str]:
    """Absolute paths of *files* under *root*, for ``node --test``.

    The names come from the patch. An absolute path, a ``..`` segment, or a symlink that resolves
    outside *root* is refused: ``root / abs`` is ``abs``, and node would run that file on the host."""
    root_r = root.resolve()
    out: list[str] = []
    for f in files:
        raw = str(f)
        if not raw or Path(raw).is_absolute() or ".." in Path(raw).parts or "\x00" in raw:
            raise ValueError(f"test path escapes the repo: {raw[:200]}")
        target = (root / raw).resolve()
        if not is_within(root_r, target) or target == root_r:
            raise ValueError(f"test path escapes the repo: {raw[:200]}")
        out.append(str(target))
    return out


def _node_test(root: Path, files: list[str], timeout_s: int, flags: list[str] | None = None,
               env: dict[str, str] | None = None) -> tuple[dict[str, str], str, dict[str, str]]:
    """:func:`_vitest` for a project whose tests run with ``node --test``: the patch's test files, run with the
    project's own loader options and variables (:func:`node_test_command`) and a reporter that writes one JSON
    line per test. The reporter and its output sit inside the project, the one place the sandboxed run may write.

    One run per file, and every result keyed to the file run: node names a test by the file that called
    ``test()``, so a test defined through a shared helper was filed under the helper and matched no
    ``pack_tests`` entry naming the test file."""
    from auditor.validate_node import _run

    # Absolute paths: a file name from the repo is never read as an option. Each one is
    # confined to root first: the names come from the patch, and ``root / abs`` is ``abs``.
    targets = _node_targets(root, files)
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", prefix=".ai_audit_node_reporter.", dir=root,
                                     delete=False, encoding="utf-8") as fh:
        fh.write(_NODE_REPORTER)
        reporter = Path(fh.name)
    outcomes: dict[str, str] = {}
    msgs: dict[str, str] = {}
    outputs: list[str] = []
    try:
        # One time budget for all the files, as the single run of all of them had: a patch of ten hanging test
        # files must not cost ten time limits on each tree. A file the budget doesn't reach gives no results.
        deadline = time.monotonic() + timeout_s
        for target in targets:
            if (left := int(deadline - time.monotonic())) < 1:
                outputs.append(f"node:test: time limit reached, {Path(target).name} not run")
                continue
            with tempfile.NamedTemporaryFile(suffix=".jsonl", prefix=".ai_audit_node_test.", dir=root,
                                             delete=False) as fh:
                report = Path(fh.name)
                made = os.fstat(fh.fileno())
            try:
                res = _run(["node", *(flags or []), "--test", f"--test-reporter={reporter.resolve().as_uri()}",
                            f"--test-reporter-destination={report}", target], root, left, tool="node:test",
                           env=env)
                got, why = parse_node_test_events(_read_report(report, made), root, one_file=True)
            finally:
                report.unlink(missing_ok=True)
            outputs.append(res.raw_output)
            ran = str(Path(target).relative_to(root.resolve()))
            for key, status in got.items():
                mine = f"{ran}::{key.split('::', 1)[1]}"
                if _VITEST_RANK[status] > _VITEST_RANK.get(outcomes.get(mine, ""), -1):
                    outcomes[mine] = status
                if key in why:
                    msgs.setdefault(mine, why[key])
        return outcomes, "\n".join(outputs), {k: m for k, m in msgs.items() if outcomes.get(k) == "failed"}
    finally:
        reporter.unlink(missing_ok=True)


_VITEST_FILE_RE = re.compile(r"\.(test|spec)\.")
_JS_SRC_RE = re.compile(r"\.(ts|tsx|js|jsx|mts|mjs|cts|cjs)$")
# A JS/TS file under a test directory: node --test runs it as named, whatever its name.
_TEST_DIR_JS_RE = re.compile(r"(^|/)(tests?|__tests__)/(.*/)?[^/]+\.(ts|tsx|js|jsx|mts|mjs|cts|cjs)$")
# Runners whose tests need a browser: a test script naming one, or a wrapper script in the project that does,
# gets a note saying so, not "isn't vitest" (herald's, iris's and mask's Bombadil `./run.sh`, #839).
_BROWSER_RUNNERS = ("bombadil", "playwright", "cypress", "puppeteer", "webdriverio", "wdio", "nightwatch", "testcafe")
_WRAPPER_READ_LIMIT = 256 * 1024


def _browser_runner(root: Path, script: str) -> str:
    """The browser test runner *script* runs, read from the script and from the files in *root* it names
    (``./run.sh``, ``bash scripts/e2e.sh``), or ""."""
    from auditor.safe_paths import tree_file

    texts = [script]
    for tok in (_script_tokens(script) or [])[:4]:
        if tok.startswith("-") or not (path := tree_file(root, tok)):
            continue
        try:
            with path.open("rb") as fh:
                body = fh.read(_WRAPPER_READ_LIMIT).decode("utf-8", "replace")
        except OSError:
            continue
        # a comment ("# TODO: playwright") names no runner the script runs
        texts.append("\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith(("#", "//"))))
    text = "\n".join(texts)
    return next((r for r in _BROWSER_RUNNERS if re.search(rf"\b{r}\b", text, re.IGNORECASE)), "")


def node_repro(tree: Path, fresh_base: Callable[[], Path | None], tests: list[str], *, cache_dir: Path,
               timeout_s: int = 120) -> ReproResult:
    """Same as :func:`python_repro` for TS/JS test files in npm projects whose test script runs vitest or
    ``node --test``."""
    from auditor.validate_node import _link_modules, ensure_node_modules, node_root

    # _JS_TEST_RE alone takes anything under __tests__/ (snapshots, JSON fixtures): only JS/TS files are run
    def runs(t: str) -> bool:
        return bool((_JS_TEST_RE.search(t) or _TEST_DIR_JS_RE.search(t)) and _JS_SRC_RE.search(t))

    res = ReproResult(tool="vitest")
    material, refused = _inside_tree(tree, tests)
    res.notes += [f"{t}: {why}, not run" for t, why in refused.items() if runs(t)]
    js_tests = [t for t in material if runs(t)]
    if not js_tests:
        return ReproResult(notes=res.notes)  # no tool: no runner ran
    if shutil.which("node") is None:
        res.notes.append("node not installed: TS/JS tests not run")
        return res
    tree_r = tree.resolve()
    by_root: dict[Path, list[str]] = {}
    for t in js_tests:
        root = node_root(tree, t)
        if root is None:
            res.notes.append(f"{t}: no package.json above it")
            continue
        root = root.resolve()
        if _inside(root, tree_r) is None:
            res.notes.append(f"{t}: its package root is outside the tree, not run")
            continue
        by_root.setdefault(root, []).append(t)
    base = None
    runners: set[str] = set()
    for root, files in sorted(by_root.items()):
        label = _inside(root, tree_r) if root != tree_r else "."
        assert label is not None, root  # by_root holds only roots inside the tree
        try:
            script = str((json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts") or {}).get("test") or "")
        except (OSError, ValueError):
            script = ""
        runner = js_test_runner(script)
        if not runner:
            if browser := _browser_runner(root, script):
                res.notes.append(f"{label}: its test script runs {browser} browser tests, which the repro can't run "
                                 "(needs a waiver)")
            else:
                res.notes.append(f"{label}: its test script isn't vitest or node --test, so per-test results aren't "
                                 "read (needs a waiver)")
            continue
        # vitest runs only *.test.* and *.spec.* by default; node --test runs any file it is given, and its own
        # default names (test/slug.mjs, slug-test.js, test-slug.js) aren't those (#839).
        if runner == "vitest" and (other := [f for f in files if not _VITEST_FILE_RE.search(f)]):
            res.notes.append(f"{label}: {', '.join(other)} isn't a file vitest runs (*.test.* or *.spec.*), not run")
            files = [f for f in files if f not in other]
            if not files:
                continue
        runners.add(runner)  # named even when its run never starts (a failed install): not left as "vitest"
        node_cmd = node_test_command(script)

        def run_tests(where: Path, targets: list[str], runner: str = runner,
                      node_cmd: NodeTestCommand | None = node_cmd) -> tuple[dict[str, str], str, dict[str, str]]:
            if runner == "vitest":
                return _vitest(where, targets, timeout_s)
            return _node_test(where, targets, timeout_s, node_cmd.flags if node_cmd else None,
                              node_cmd.env if node_cmd else None)
        modules, err = ensure_node_modules(root, cache_dir)
        if modules is None:
            logger.warning("repro: %s: npm ci failed: %s", label, err[:300])  # not in the note: see python_repro
            res.notes.append(f"{label}: npm ci failed{public_cause(err)}")
            continue
        _link_modules(root, modules)
        runnable = []
        for f in files:
            rel = _inside(tree / f, root)
            if rel is None:
                res.notes.append(f"{f}: resolves outside its project {label}, not run")
            else:
                runnable.append(rel)
        if not runnable:
            continue
        patched, out_p, _ = run_tests(root, runnable)
        if not patched:
            res.notes.append(f"{label}: the patch's tests produced no results on the patched tree")
            res.output += f"\n== patched {label}\n{out_p}"
            continue
        base = base or fresh_base()
        if base is None:
            res.notes.append("no dev tree to compare against")
            break
        base_root = base.resolve() / label
        _copy_into(tree, base, material)
        base_modules, _ = ensure_node_modules(base_root, cache_dir)
        if base_modules is None:
            res.notes.append(f"{label}: npm ci failed on the dev tree")
            continue
        _link_modules(base_root, base_modules)
        # A path that is a symlink on dev can leave the project there though the patched file doesn't: it gives no
        # dev result, and is neither run nor allowed to abort the other tests' repro. No files left means no run:
        # a runner given none runs the whole project.
        on_dev = [f for f in runnable if _inside(base_root / f, base_root) is not None]
        if escaping := sorted(set(runnable) - set(on_dev)):
            res.notes.append(f"{label}: {', '.join(escaping)} resolves outside its project on dev, not run there")
        base_out, out_b, msgs_b = run_tests(base_root, on_dev) if on_dev else ({}, "", {})
        prefix = "" if label == "." else f"{label}/"
        loaded = {k.split("::")[0] for k in base_out}
        if unloaded := sorted(f for f in on_dev if f not in loaded and any(k.startswith(f + "::") for k in patched)):
            res.notes.append(f"{label}: {', '.join(unloaded)} gave no results on dev (it likely imports something the "
                             "patch adds), so it proves nothing there")
        res.patched.update({prefix + k: v for k, v in patched.items()})
        res.base.update({prefix + k: v for k, v in base_out.items()})
        dev_failures = {k: m for k, m in msgs_b.items() if base_out.get(k) == "failed" and patched.get(k) == "passed"}
        _record_new_api(res, label, prefix, new_api_failures(dev_failures, root, base_root, js=True))
        res.output += f"\n== patched {label}\n{out_p}\n== dev {label}\n{out_b}"
    if runners:
        res.tool = "+".join(sorted(runners))
    return res


def run_repro(tree: Path, fresh_base: Callable[[], Path | None], tests: list[str], *, venv_cache: Path,
              node_cache: Path, timeout_s: int = 120, changed: list[str] | None = None,
              sources: frozenset[str] = frozenset()) -> ReproResult:
    t0 = time.monotonic()
    res = python_repro(tree, fresh_base, tests, cache_dir=venv_cache, timeout_s=timeout_s, changed=changed,
                       sources=sources)
    res.merge(node_repro(tree, fresh_base, tests, cache_dir=node_cache, timeout_s=timeout_s))
    logger.info("repro run: %d test(s), %d repro, %.1fs", len(res.patched), len(res.repro), time.monotonic() - t0)
    return res


# ── the decision ─────────────────────────────────────────────────────────────

@dataclass
class Decision:
    status: str  # "resolved" | "unverified"
    kind: str    # repro | tests | test_only | non_code | structure | waiver | none
    reason: str
    evidence: dict[str, Any]


# What a waived resolution still owes (house rules §2). In the validate_patch answer for every pack resolved on a
# waiver: the agent that wrote the waiver knows whether a test could be added, and the server can't tell from
# its free text.
WAIVER_FOLLOW_UP = (
    "Resolved on a waiver. If a test could show this fix once something missing were added (a DOM or browser "
    "harness, a test for a script that has none, a dependency or service the validator's env lacks, a test "
    "runner validate_patch can't read), open an issue for the missing piece, or add these packs to the open one: "
    "in this repo when the repo lacks it, in the auditor's repo when the validator does. Give pack ids and what "
    "is missing, no finding detail, and link the issue from the PR body. Open nothing when no test could ever "
    "show it (docs, a decision record, real hardware)."
)


def tests_ran(tool: str, tests: dict[str, Any] | None = None) -> bool:
    """Something that can fail ran. A pytest run whose known counts (*tests*) show nothing passed is not
    that: every test was skipped or expected to fail. Unknown or partial counts don't say so."""
    if "lint_only" in tool.split("+"):  # a project the patch touches got lint alone: its tests never ran
        return False
    parts = set(tool.split("+")) & {"pytest", "npm_checks", "npm_test", "go_test", "cargo_test"}
    if tests and not tests.get("partial") and not tests.get("passed") and not tests.get("xpassed"):
        parts.discard("pytest")
    return bool(parts)


def _nothing_passed(tests: dict[str, Any] | None) -> str:
    """Why a pytest run doesn't count, or "" when it isn't the reason."""
    if not tests or tests.get("partial") or tests.get("passed") or tests.get("xpassed"):
        return ""
    reasons = "; ".join(list(tests.get("skip_reasons") or {})[:3])
    return f"no test passed ({tests.get('skipped', 0)} skipped{': ' + reasons if reasons else ''})"


def _no_tests(tests: dict[str, Any] | None, lint_only_why: list[str] | None) -> str:
    """Why no test counted: nothing passed, or lint alone ran, with the cause the validator recorded."""
    return _nothing_passed(tests) or "no tests ran (lint only)" + _lint_cause(lint_only_why)


def _lint_cause(lint_only_why: list[str] | None) -> str:
    if not lint_only_why:
        return ""
    more = f"; and {len(lint_only_why) - 3} more" if len(lint_only_why) > 3 else ""
    return ": " + "; ".join(lint_only_why[:3]) + more


# File stems too common to tie a test to a pack on their own: ``tests`` importing ``main`` could be
# any project's main. For these the parent directory has to come with it (``repair.models``).
GENERIC_STEMS = frozenset({"main", "app", "server", "utils", "util", "core", "models", "model", "config", "cli",
                           "api", "base", "common", "helpers", "types", "routes", "views", "index", "settings"})


def _module_pattern(pack: dict[str, Any]) -> re.Pattern[str] | None:
    """How a test file names the module the pack cites, or None when the pack cites no file."""
    fp = str((pack.get("location") or {}).get("file_path") or "").replace("\\", "/")
    if not fp:
        return None
    p = PurePosixPath(fp)
    stem, parent = p.stem, p.parent.name
    if stem == "__init__":
        stem, parent = parent, p.parent.parent.name
    if not stem:
        return None
    if stem.lower() in GENERIC_STEMS or len(stem) < 4:
        if not parent:
            return None
        # repair.models, repair/models, from x.repair import models, and the wrapped
        # from x.repair import (\n    models,\n) a formatter writes for a long import list
        par, st = re.escape(parent), re.escape(stem)
        return re.compile(rf"\b{par}[./]{st}\b|^\s*from\s+[\w.]*\b{par}\s+import\s+"
                          rf"(?:[^\n#(]*\b{st}\b|\((?:[^)#]|#[^\n]*\n)*?\b{st}\b)", re.M)
    return re.compile(rf"\b{re.escape(stem)}\b")


def cites_a_file(pack: dict[str, Any]) -> bool:
    return _module_pattern(pack) is not None


def cited_path(pack: dict[str, Any]) -> str:
    return str((pack.get("location") or {}).get("file_path") or "").replace("\\", "/")


def cited_in_patch(pack: dict[str, Any], changed: list[str]) -> str:
    """The pack's cited path as the patch spells it, or as the scan did when the patch doesn't change it."""
    cited = cited_path(pack)
    return max((c for c in changed if cited == c or cited.endswith("/" + c.lstrip("/"))), key=len, default=cited)


TEST_SEGMENTS = frozenset({"test", "tests", "__tests__"})


def suffix_match_non_test_parent(cited: str, candidate: str) -> bool:
    rel = candidate.removeprefix("./").lstrip("/")
    if not rel:
        return False
    if cited == rel:
        return True
    if not cited.endswith("/" + rel):
        return False
    prefix_segs = cited[: -(len(rel) + 1)].split("/")
    return not (TEST_SEGMENTS & set(prefix_segs))


def cited_rel(
    pack: dict[str, Any],
    changed: list[str] | tuple[str, ...] = (),
    sources: frozenset[str] = frozenset(),
) -> str:
    """The pack's cited path relative to its repo root when known, else matched against *changed* or *sources*."""
    from auditor import repo_paths

    cited = cited_path(pack)
    while cited.startswith("./"):
        cited = cited[2:]
    if not cited:
        return ""
    if not cited.startswith("/"):
        return cited
    repo_root = str((pack.get("repo") or {}).get("path") or "").replace("\\", "/").rstrip("/")
    if repo_root and cited.startswith(repo_root + "/"):
        return cited[len(repo_root) + 1 :].lstrip("/")
    repo_name = str((pack.get("repo") or {}).get("name") or "").strip()
    if repo_name and repo_paths.anchored(repo_name, cited):
        return repo_paths.rel_path(repo_name, cited)
    candidates = [*changed, *sources]
    return max((c for c in candidates if suffix_match_non_test_parent(cited, c)), key=len, default=cited)


def _changes_cited(pack: dict[str, Any], changed: list[str], sources: frozenset[str] = frozenset()) -> bool:
    """Whether the patch changes the file the pack cites (its path is absolute in the scan, relative in the patch)."""
    rel = cited_rel(pack, changed, sources)
    if not rel:
        return False
    norm_changed = [c.removeprefix("./").lstrip("/") for c in changed]
    if not rel.startswith("/"):
        return rel in norm_changed
    return any(suffix_match_non_test_parent(rel, c) for c in norm_changed)


def names_test(wanted: set[str], test_id: str) -> bool:
    """Whether a ``pack_tests`` entry names *test_id*: the exact id, its file, or an id it extends.
    ``t.py::test_y`` names each parametrized case ``t.py::test_y[case1]``, and ``t.py::TestC`` each
    of the class's tests; the match is on whole id parts, so ``t.py::test_y`` never names ``t.py::test_y2``."""
    if test_id in wanted or test_id.split("::", 1)[0] in wanted:
        return True
    base = test_id.split("[", 1)[0]
    parts = base.split("::")
    return any("::".join(parts[:i]) in wanted for i in range(2, len(parts) + 1))


def for_pack(repro: ReproResult, pack: dict[str, Any], tree: Path, *, named: list[str] | None = None) -> ReproResult:
    """The part of one multi-pack repro run that is *pack*'s own evidence (#127).

    A test belongs to the pack when the caller named it for that pack (``pack_tests``: a test id, a
    prefix of one such as a parametrized test without its ``[case]``, or its file), or, with nothing named, when its test file names the module the pack cites. A test
    that fails on dev and passes patched but belongs to another pack is listed in ``scoped_out`` and
    never resolves this one: one patch fixing two things must not let either fix vouch for the other."""
    root = tree.resolve()
    sources: dict[str, str] = {}

    def source(test_id: str) -> str:
        f = test_id.split("::", 1)[0]
        if f not in sources:
            path = (tree / f).resolve()
            try:
                sources[f] = path.read_text(encoding="utf-8", errors="replace") if path.is_relative_to(root) else ""
            except OSError:
                sources[f] = ""
        return sources[f]

    if named:
        wanted = {str(n).strip() for n in named if str(n).strip()}
        keep = {t for t in repro.patched if names_test(wanted, t)}
    else:
        pat = _module_pattern(pack)
        keep = {t for t in repro.patched if pat is not None and pat.search(source(t))}
    return ReproResult(tool=repro.tool, patched={t: s for t, s in repro.patched.items() if t in keep},
                       base={t: s for t, s in repro.base.items() if t in keep}, notes=list(repro.notes),
                       output=repro.output, scoped_out=sorted(set(repro.repro) - keep),
                       new_api={t: n for t, n in repro.new_api.items() if t in keep})


def reland_hold(relands: list[dict[str, Any]] | None, reland_reviewed: str = "") -> str:
    """Why a patch re-landing *relands* must stay unverified, or ``""`` when it may go on: none, or a person's
    *reland_reviewed* note (``reland.MIN_REVIEW_CHARS``+). Every path that resolves a pack asks this first."""
    from auditor.reland import MIN_REVIEW_CHARS

    if not relands or len(reland_reviewed.strip()) >= MIN_REVIEW_CHARS:
        return ""
    r = relands[0]
    more = f" and {len(relands) - 1} more revert(s)" if len(relands) > 1 else ""
    return (f"re-lands {str(r['sha'])[:7]} (\"{r['subject']}\", {r['lines']} of its removed lines){more}: a revert "
            "stands until a person reviews the change against the revert's reason")


def _repro_not_counted(repro: ReproResult | None) -> str:
    """Why a repro run whose tests ran shows nothing for this pack, or "" when no such reason applies."""
    if repro is None:
        return ""
    # A test is in ``patched`` only once the dev side ran for its project, so one of the pack's own that passed
    # but has no dev result couldn't load there: a test of a module the patch adds (argus-handbook's servedPath).
    if no_dev := sorted(t for t, s in repro.patched.items() if s == "passed" and t not in repro.base):
        return (f"{len(no_dev)} of this pack's own test(s) pass with the fix but give no result on dev "
                f"({', '.join(no_dev[:3])}): they couldn't load there, often because they import a module the patch "
                "adds, so they can't show the bug. Make a test fail on dev through code that is already there, or "
                "pass evidence_waiver")
    if repro.scoped_out and not repro.patched:
        return (f"{len(repro.scoped_out)} test(s) fail on dev and pass with the fix, but none is this pack's own: "
                "their test files don't name the pack's module, or they aren't among the tests pack_tests names for "
                "it. Name this pack's tests in pack_tests")
    if repro.new_api:
        names = ", ".join(sorted(set(repro.new_api.values()))[:5])
        return (f"{len(repro.new_api)} test(s) fail on dev only because they use {names}, which the patch adds: "
                "that shows new code, not the bug. Make a test fail on dev through code that is already there, or "
                "pass evidence_waiver")
    return ""


def _repro_done(done: Callable[[str, str, str], Decision], repro: ReproResult) -> Decision:
    return done("resolved", "repro", f"{len(repro.repro)} test(s) fail on dev and pass with the fix: "
                + ", ".join(repro.repro[:5]))


_TRIVIAL_HYPOTHESIS_STRATEGIES = frozenset({"just", "none", "nothing"})
_JS_COMMENT_STR_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"
)
_RS_COMMENT_STR_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|r(#*)\"[\s\S]*?\"\1|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\\n])'"
)
_GO_COMMENT_STR_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|`[\s\S]*?`|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\\n])+'"
)


def _attr_tail(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_nontrivial_strategy(node: ast.AST) -> bool:
    """True when *node* is a Hypothesis strategy expression beyond a single constant (``st.just``/``st.none``)."""
    if isinstance(node, ast.Constant):
        return False
    if isinstance(node, ast.Call):
        fn_name = _attr_tail(node.func)
        if fn_name in _TRIVIAL_HYPOTHESIS_STRATEGIES:
            return False
        if fn_name == "one_of":
            candidates = [
                el
                for a in node.args
                for el in (a.elts if isinstance(a, (ast.List, ast.Tuple, ast.Set)) else [a])
            ]
            return any(_is_nontrivial_strategy(c) for c in candidates)
        if fn_name == "sampled_from" and node.args and isinstance(node.args[0], (ast.Tuple, ast.List, ast.Set)):
            return len(node.args[0].elts) >= 2
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_nontrivial_strategy(node.left) or _is_nontrivial_strategy(node.right)
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        return True
    return False


def _body_has_assertion(node: ast.AST, helper_funcs: Mapping[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Assert):
            return True
        if isinstance(sub, ast.Call):
            tail = _attr_tail(sub.func)
            if tail == "raises" or tail.startswith("assert"):
                return True
            if isinstance(sub.func, ast.Name) and sub.func.id in helper_funcs and sub.func.id != getattr(node, "name", ""):
                target_fn = helper_funcs[sub.func.id]
                if any(isinstance(x, ast.Assert) for x in ast.walk(target_fn)):
                    return True
    return False


def _settings_call_low_max_examples(call: ast.AST) -> int | None:
    if isinstance(call, ast.Call) and _attr_tail(call.func) == "settings":
        for kw in call.keywords:
            if kw.arg == "max_examples" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
                if not isinstance(kw.value.value, bool) and kw.value.value < 5:
                    return kw.value.value
    return None


def _low_max_examples(decorators: list[ast.expr]) -> int | None:
    """Return ``max_examples`` if an explicit ``@settings(max_examples=N)`` sets ``N < 5``, else ``None``."""
    for dec in decorators:
        low = _settings_call_low_max_examples(dec)
        if low is not None:
            return low
    return None


def _has_unconditional_skip(decorators: list[ast.expr]) -> bool:
    """True when *decorators* carry ``@pytest.mark.skip``, ``@unittest.skip``, or ``@skipif(True, ...)``."""
    for dec in decorators:
        target = dec.func if isinstance(dec, ast.Call) else dec
        tail = _attr_tail(target)
        if tail == "skip":
            return True
        if tail in ("skipif", "skipIf") and isinstance(dec, ast.Call):
            cond = dec.args[0] if dec.args else next((kw.value for kw in dec.keywords if kw.arg == "condition"), None)
            if cond is None or (isinstance(cond, ast.Constant) and bool(cond.value) is True):
                return True
    return False


def _is_collected_test_class(cls_node: ast.ClassDef) -> bool:
    if _has_unconditional_skip(cls_node.decorator_list):
        return False
    if cls_node.name.startswith("Test"):
        return True
    return any(_attr_tail(b).endswith("TestCase") for b in cls_node.bases)


def _state_machine_runners(tree_root: ast.Module, cls_name: str) -> tuple[tuple[str, ...], int | None]:
    """Return ``(runner_symbols, low_max_examples)`` specifically wired to *cls_name*."""
    runners: list[str] = []
    aliases: set[str] = set()
    low_n: int | None = None

    for stmt in tree_root.body:
        # TestMachine = MyMachine.TestCase
        val = stmt.value if isinstance(stmt, ast.Assign) else (stmt.value if isinstance(stmt, ast.AnnAssign) else None)
        targets = stmt.targets if isinstance(stmt, ast.Assign) else ([stmt.target] if isinstance(stmt, ast.AnnAssign) else [])
        if (
            isinstance(val, ast.Attribute)
            and val.attr == "TestCase"
            and isinstance(val.value, ast.Name)
            and val.value.id == cls_name
        ):
            for tgt in targets:
                if isinstance(tgt, ast.Name) and tgt.id.startswith("Test"):
                    aliases.add(tgt.id)
                    for cand_sym in (tgt.id, f"{tgt.id}::runTest"):
                        if cand_sym not in runners:
                            runners.append(cand_sym)

    # Check <Alias>.settings = settings(max_examples=...) or <cls_name>.TestCase.settings = settings(...)
    for sub in ast.walk(tree_root):
        if isinstance(sub, ast.Assign) and (low := _settings_call_low_max_examples(sub.value)) is not None:
            for tgt in sub.targets:
                if isinstance(tgt, ast.Attribute) and tgt.attr == "settings":
                    owner = tgt.value
                    if (isinstance(owner, ast.Name) and owner.id in aliases) or (
                        isinstance(owner, ast.Attribute)
                        and owner.attr == "TestCase"
                        and isinstance(owner.value, ast.Name)
                        and owner.value.id == cls_name
                    ):
                        low_n = low
        if (
            isinstance(sub, ast.Call)
            and _attr_tail(sub.func) == "run_state_machine_as_test"
            and sub.args
            and isinstance(sub.args[0], ast.Name)
            and sub.args[0].id == cls_name
        ):
            for kw in sub.keywords:
                if kw.arg == "settings" and (low := _settings_call_low_max_examples(kw.value)) is not None:
                    low_n = low

    # Locate active (non-skipped) test functions or methods calling run_state_machine_as_test(cls_name, ...)
    def _calls_runner(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return any(
            isinstance(sub, ast.Call)
            and _attr_tail(sub.func) == "run_state_machine_as_test"
            and sub.args
            and isinstance(sub.args[0], ast.Name)
            and sub.args[0].id == cls_name
            for sub in ast.walk(fn)
        )

    for stmt in tree_root.body:
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name.startswith("test")
            and not _has_unconditional_skip(stmt.decorator_list)
            and _calls_runner(stmt)
        ):
            if stmt.name not in runners:
                runners.append(stmt.name)
            if (fn_low := _low_max_examples(stmt.decorator_list)) is not None:
                low_n = fn_low
        elif isinstance(stmt, ast.ClassDef) and _is_collected_test_class(stmt):
            for m in stmt.body:
                if (
                    isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and m.name.startswith("test")
                    and not _has_unconditional_skip(m.decorator_list)
                    and _calls_runner(m)
                ):
                    sym = f"{stmt.name}::{m.name}"
                    if sym not in runners:
                        runners.append(sym)
                    if (m_low := _low_max_examples(m.decorator_list)) is not None:
                        low_n = m_low

    return tuple(runners), low_n


def _python_property_units(source: str) -> tuple[dict[str, tuple[str, tuple[str, ...]]], list[str]]:
    """Extract ``({unit_name: (ast_dump, pytest_symbols)}, rejections)`` of valid, collected Hypothesis tests."""
    import ast as _ast

    try:
        tree_root = _ast.parse(source)
    except SyntaxError as exc:
        return {}, [f"syntax error in test file: {exc.msg}"]

    helpers: dict[str, _ast.FunctionDef | _ast.AsyncFunctionDef] = {
        n.name: n
        for n in tree_root.body
        if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))
    }
    # Collect active pytest-discovered test functions/methods and the helper names they invoke
    active_test_callers: dict[str, list[tuple[str, ...]]] = {}
    for stmt in tree_root.body:
        if (
            isinstance(stmt, (_ast.FunctionDef, _ast.AsyncFunctionDef))
            and stmt.name.startswith("test")
            and not _has_unconditional_skip(stmt.decorator_list)
        ):
            for sub in _ast.walk(stmt):
                if isinstance(sub, _ast.Call) and isinstance(sub.func, _ast.Name):
                    active_test_callers.setdefault(sub.func.id, []).append((stmt.name,))
        elif isinstance(stmt, _ast.ClassDef) and _is_collected_test_class(stmt):
            for m in stmt.body:
                if (
                    isinstance(m, (_ast.FunctionDef, _ast.AsyncFunctionDef))
                    and m.name.startswith("test")
                    and not _has_unconditional_skip(m.decorator_list)
                ):
                    for sub in _ast.walk(m):
                        if isinstance(sub, _ast.Call) and _attr_tail(sub.func):
                            active_test_callers.setdefault(_attr_tail(sub.func), []).append(
                                (f"{stmt.name}::{m.name}", stmt.name)
                            )

    valid: dict[str, tuple[str, tuple[str, ...]]] = {}
    reasons: list[str] = []

    def _check_given_fn(
        node: _ast.FunctionDef | _ast.AsyncFunctionDef,
        *,
        qual: str,
        pytest_syms: tuple[str, ...],
        extra_decorators: list[_ast.expr] = [],
    ) -> None:
        given_calls = [
            d for d in node.decorator_list
            if isinstance(d, _ast.Call) and _attr_tail(d.func) == "given"
        ]
        if not given_calls:
            return
        if _has_unconditional_skip([*node.decorator_list, *extra_decorators]):
            reasons.append(f"{qual} is decorated with skip")
            return
        if not pytest_syms:
            reasons.append(f"{qual} has @given but is not named test* or invoked by an active test* function")
            return
        low_n = _low_max_examples([*node.decorator_list, *extra_decorators])
        if low_n is not None:
            reasons.append(f"{qual} sets max_examples={low_n} (< 5)")
            return
        strat_exprs = [
            *(arg for gc in given_calls for arg in gc.args),
            *(kw.value for gc in given_calls for kw in gc.keywords if kw.arg is not None),
        ]
        if not strat_exprs or not any(_is_nontrivial_strategy(s) for s in strat_exprs):
            reasons.append(f"{qual} uses only trivial constant strategy arguments in @given")
            return
        if not _body_has_assertion(node, helpers):
            reasons.append(f"{qual} has @given but no assertion or pytest.raises check")
            return
        valid[f"given:{qual}"] = (_ast.dump(node), pytest_syms)

    def _check_nested_given(
        outer: _ast.FunctionDef | _ast.AsyncFunctionDef,
        *,
        outer_qual: str,
        outer_syms: tuple[str, ...],
        extra_decorators: list[_ast.expr] = [],
    ) -> None:
        called_names = {
            sub.func.id
            for sub in _ast.walk(outer)
            if isinstance(sub, _ast.Call) and isinstance(sub.func, _ast.Name)
        }
        for inner in outer.body:
            if isinstance(inner, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                syms = outer_syms if inner.name in called_names else ()
                _check_given_fn(
                    inner,
                    qual=f"{outer_qual}.{inner.name}",
                    pytest_syms=syms,
                    extra_decorators=[*outer.decorator_list, *extra_decorators],
                )

    for stmt in tree_root.body:
        if isinstance(stmt, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
            if stmt.name.startswith("test"):
                syms: tuple[str, ...] = (stmt.name,)
            else:
                caller_syms = [s for tup in active_test_callers.get(stmt.name, ()) for s in tup]
                syms = tuple(dict.fromkeys(caller_syms))
            _check_given_fn(stmt, qual=stmt.name, pytest_syms=syms)
            if stmt.name.startswith("test") and not _has_unconditional_skip(stmt.decorator_list):
                _check_nested_given(stmt, outer_qual=stmt.name, outer_syms=(stmt.name,))
        elif isinstance(stmt, _ast.ClassDef):
            collected_cls = _is_collected_test_class(stmt)
            for m in stmt.body:
                if isinstance(m, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                    m_syms = (f"{stmt.name}::{m.name}", stmt.name) if (collected_cls and m.name.startswith("test")) else ()
                    _check_given_fn(
                        m,
                        qual=f"{stmt.name}.{m.name}",
                        pytest_syms=m_syms,
                        extra_decorators=stmt.decorator_list,
                    )
                    if m_syms and not _has_unconditional_skip(m.decorator_list):
                        _check_nested_given(
                            m,
                            outer_qual=f"{stmt.name}.{m.name}",
                            outer_syms=m_syms,
                            extra_decorators=stmt.decorator_list,
                        )
            if not any(_attr_tail(b) == "RuleBasedStateMachine" for b in stmt.bases):
                continue
            if _has_unconditional_skip(stmt.decorator_list):
                reasons.append(f"{stmt.name} is decorated with skip")
                continue
            methods = [m for m in stmt.body if isinstance(m, (_ast.FunctionDef, _ast.AsyncFunctionDef))]
            rule_methods = [
                m for m in methods
                if any(
                    _attr_tail(d.func if isinstance(d, _ast.Call) else d) == "rule"
                    for d in m.decorator_list
                )
            ]
            inv_methods = [
                m for m in methods
                if any(
                    _attr_tail(d.func if isinstance(d, _ast.Call) else d) == "invariant"
                    for d in m.decorator_list
                )
            ]
            if not rule_methods:
                reasons.append(f"{stmt.name} inherits RuleBasedStateMachine without @rule transitions")
                continue
            if inv_methods:
                if not all(_body_has_assertion(m, helpers) for m in inv_methods):
                    reasons.append(f"{stmt.name} has an @invariant method without assertions")
                    continue
            elif not any(_body_has_assertion(m, helpers) for m in rule_methods):
                reasons.append(f"{stmt.name} inherits RuleBasedStateMachine without @invariant or rule assertions")
                continue
            runners, sm_low = _state_machine_runners(tree_root, stmt.name)
            cls_low = _low_max_examples(stmt.decorator_list)
            low_val = cls_low if cls_low is not None else sm_low
            if low_val is not None:
                reasons.append(f"{stmt.name} sets max_examples={low_val} (< 5)")
                continue
            if not runners:
                reasons.append(
                    f"{stmt.name} defines RuleBasedStateMachine without {stmt.name}.TestCase or "
                    f"run_state_machine_as_test({stmt.name})"
                )
                continue
            valid[f"stateful:{stmt.name}"] = (_ast.dump(stmt), (stmt.name, *runners))

    return valid, reasons


def _extract_balanced_block_spans(
    text: str,
    header_re: re.Pattern[str],
    *,
    open_ch: str = "{",
    close_ch: str = "}",
) -> list[tuple[int, int, str]]:
    """Extract ``(start_idx, end_idx, block_str)`` for balanced ``open_ch..close_ch`` blocks matching *header_re*."""
    blocks: list[tuple[int, int, str]] = []
    pos = 0
    while (m := header_re.search(text, pos)) is not None:
        open_idx = text.find(open_ch, m.start(), m.end())
        if open_idx == -1:
            pos = m.end()
            continue
        depth = 0
        end_idx = -1
        for idx in range(open_idx, len(text)):
            ch = text[idx]
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    end_idx = idx + 1
                    break
        if end_idx == -1:
            break
        blocks.append((m.start(), end_idx, text[m.start():end_idx]))
        pos = end_idx
    return blocks


def _extract_balanced_blocks(
    text: str,
    header_re: re.Pattern[str],
    *,
    open_ch: str = "{",
    close_ch: str = "}",
) -> list[str]:
    return [blk for _s, _e, blk in _extract_balanced_block_spans(text, header_re, open_ch=open_ch, close_ch=close_ch)]


_JS_FC_ASSERT_HDR_RE = re.compile(r"\bfc\s*\.\s*assert\s*\(")
_JS_FC_PROP_CALL_RE = re.compile(r"\bfc\s*\.\s*(?:asyncProperty|property|modelRun|asyncModelRun|commands)\s*\(")
_JS_FC_BOUND_PROP_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?=\bfc\s*\.\s*(?:asyncProperty|property|commands)\s*\()"
)
_RS_PROPTEST_HDR_RE = re.compile(r"\bproptest!\s*\{")
_RS_KANI_HDR_RE = re.compile(r"#\[\s*kani\s*::\s*proof\s*\][^{;]*\{")
_RS_ASSERT_RE = re.compile(r"\bprop_assert(?:_eq|_ne)?!|\bassert(?:_eq|_ne)?!")
_GO_RAPID_HDR_RE = re.compile(r"\brapid\s*\.\s*(?:Check|MakeCheck)\s*\(")
_GO_ASSERT_RE = re.compile(
    r"\bt\s*\.\s*(?:Fatal|Fatalf|Error|Errorf|Fail|FailNow)\b"
    r"|\b(?:require|assert)\s*\.\s*\w+\s*\("
    r"|\bpanic\s*\("
)


def _non_py_property_units(rel_path: str, source: str) -> tuple[str, Counter[str]]:
    """Return ``(framework, Counter(normalized_asserting_blocks))`` for TS/JS, Rust, or Go property tests."""
    suffix = PurePosixPath(rel_path).suffix.lower()
    if suffix in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
        stripped = _JS_COMMENT_STR_RE.sub(" ", source)
        bound_list: list[tuple[int, str, str]] = []
        for bm in _JS_FC_BOUND_PROP_RE.finditer(stripped):
            ident = bm.group(1)
            prop_blks = _extract_balanced_blocks(
                stripped[bm.end():], _JS_FC_PROP_CALL_RE, open_ch="(", close_ch=")"
            )
            if prop_blks:
                bound_list.append((bm.start(), ident, " ".join(prop_blks[0].split())))
        units: Counter[str] = Counter()
        for a_start, _a_end, blk in _extract_balanced_block_spans(
            stripped, _JS_FC_ASSERT_HDR_RE, open_ch="(", close_ch=")"
        ):
            norm_blk = " ".join(blk.split())
            if _JS_FC_PROP_CALL_RE.search(blk):
                units[norm_blk] += 1
                continue
            nearest_preceding: dict[str, str] = {}
            for b_pos, ident, defn in bound_list:
                if b_pos < a_start:
                    nearest_preceding[ident] = defn
            referenced = sorted(
                f"{ident}={defn}"
                for ident, defn in nearest_preceding.items()
                if re.search(rf"\b{re.escape(ident)}\b", blk)
            )
            if referenced:
                units[norm_blk + " || " + " ; ".join(referenced)] += 1
        return ("fast-check", units)
    if suffix == ".rs":
        stripped = _RS_COMMENT_STR_RE.sub(" ", source)
        blocks = [
            *_extract_balanced_blocks(stripped, _RS_PROPTEST_HDR_RE, open_ch="{", close_ch="}"),
            *_extract_balanced_blocks(stripped, _RS_KANI_HDR_RE, open_ch="{", close_ch="}"),
        ]
        units = Counter(
            " ".join(blk.split())
            for blk in blocks
            if _RS_ASSERT_RE.search(blk)
        )
        return ("proptest", units)
    if rel_path.endswith("_test.go"):
        stripped = _GO_COMMENT_STR_RE.sub(" ", source)
        blocks = _extract_balanced_blocks(stripped, _GO_RAPID_HDR_RE, open_ch="(", close_ch=")")
        units = Counter(
            " ".join(blk.split())
            for blk in blocks
            if _GO_ASSERT_RE.search(blk)
        )
        return ("rapid", units)
    return ("", Counter())


def _test_path_matches_cited(clean_rel: str, pack: dict[str, Any]) -> bool:
    """True when *clean_rel*'s filename tokens contain *pack*'s cited module stem tokens as a contiguous subsequence."""
    fp = cited_path(pack)
    if not fp:
        return False
    p = PurePosixPath(fp)
    stem, parent = p.stem, p.parent.name
    if stem == "__init__":
        stem, parent = parent, p.parent.parent.name
    if not stem:
        return False
    stem_words = [w for w in re.split(r"[._-]+", stem.lower()) if w]
    if not stem_words:
        return False
    cand_p = PurePosixPath(clean_rel)
    cand_words = [w for w in re.split(r"[._-]+", cand_p.stem.lower()) if w]
    n_st = len(stem_words)
    if not any(cand_words[i:i + n_st] == stem_words for i in range(len(cand_words) - n_st + 1)):
        return False
    if stem.lower() in GENERIC_STEMS or len(stem) < 4:
        if not parent:
            return False
        parent_parts = {seg.lower() for seg in cand_p.parent.parts}
        return parent.lower() in parent_parts
    return True


def property_test_candidates(changed: list[str], sources: frozenset[str] = frozenset()) -> list[str]:
    """Paths in *changed* that may hold executable property/stateful tests, including idiomatic Go ``*_test.go`` and
    Rust ``*.rs`` modules (where ``proptest!`` / ``#[kani::proof]`` live alongside or inside ``src/``)."""
    out: list[str] = []
    for p in changed:
        norm = str(p or "").replace("\\", "/")
        if is_test_file(p, sources) or norm.endswith(("_test.go", ".rs")):
            out.append(p)
    return out


def _file_selectors_for(clean_rel: str, raw_wanted: list[str]) -> set[str]:
    """Normalize ``pack_tests`` entries targeting *clean_rel* while keeping any ``::symbol`` selectors intact."""
    sels: set[str] = set()
    for entry in raw_wanted:
        fpart, sep, rest = entry.partition("::")
        fpart = fpart.lstrip("/")
        if clean_rel == fpart or clean_rel.endswith("/" + fpart):
            sels.add(f"{clean_rel}::{rest}" if sep else clean_rel)
    return sels


def judge_property_tests(
    tree: Path,
    changed_tests: list[str],
    pack: dict[str, Any],
    *,
    named: list[str] | None = None,
    base_tree: Path | None = None,
) -> dict[str, Any]:
    """Verify that *changed_tests* in *tree* add or modify a non-trivial property/stateful test for *pack*."""
    if not changed_tests:
        return {
            "verified": False,
            "framework": "",
            "targets": [],
            "reason": "no test file added or changed: add a property or stateful test (hypothesis, fast-check, proptest, rapid)",
        }

    try:
        root = tree.resolve()
    except (OSError, RuntimeError, ValueError):
        return {
            "verified": False,
            "framework": "",
            "targets": [],
            "reason": "couldn't check property tests: patched tree path is unreadable",
        }

    base_root: Path | None = None
    if base_tree is not None:
        try:
            if base_tree.is_dir():
                base_root = base_tree.resolve()
        except (OSError, RuntimeError, ValueError):
            base_root = None

    raw_wanted = [
        str(n).strip().replace("\\", "/").removeprefix("./")
        for n in (named or ())
        if str(n).strip()
    ]
    pat = None if raw_wanted else _module_pattern(pack)

    scoped_files: list[tuple[str, str, set[str]]] = []
    unscoped_files: list[str] = []
    for rel in changed_tests:
        raw_rel = str(rel or "").strip().replace("\\", "/").removeprefix("./")
        if not raw_rel or raw_rel.startswith("/") or Path(raw_rel).is_absolute() or ".." in Path(raw_rel).parts:
            continue
        clean_rel = raw_rel
        try:
            cand = (tree / clean_rel).resolve()
            if not cand.is_relative_to(root) or not cand.is_file():
                continue
            src = cand.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError, ValueError):
            continue
        if raw_wanted:
            sels = _file_selectors_for(clean_rel, raw_wanted)
            if sels:
                scoped_files.append((clean_rel, src, sels))
            else:
                unscoped_files.append(clean_rel)
        elif pat is not None:
            if pat.search(src) or pat.search(clean_rel) or _test_path_matches_cited(clean_rel, pack):
                scoped_files.append((clean_rel, src, set()))
            else:
                unscoped_files.append(clean_rel)
        else:
            scoped_files.append((clean_rel, src, set()))

    if not scoped_files:
        cited_mod = PurePosixPath(cited_path(pack)).name or "the cited module"
        return {
            "verified": False,
            "framework": "",
            "targets": [],
            "reason": (
                f"changed test file(s) ({', '.join(unscoped_files[:3])}) do not reference {cited_mod} "
                "or appear in pack_tests"
            ),
        }

    matched_targets: list[str] = []
    frameworks: list[str] = []
    rejections: list[str] = []

    for clean_rel, src, sels in scoped_files:
        base_src = ""
        if base_root is not None:
            try:
                base_cand = (base_root / clean_rel).resolve()
                if base_cand.is_relative_to(base_root) and base_cand.is_file():
                    base_src = base_cand.read_text(encoding="utf-8", errors="replace")
            except (OSError, RuntimeError, ValueError):
                base_src = ""

        if clean_rel.endswith(".py"):
            all_new_units, py_reasons = _python_property_units(src)
            old_units, _ = _python_property_units(base_src) if base_src else ({}, [])
            if sels:
                new_units = {
                    uname: val
                    for uname, val in all_new_units.items()
                    if any(names_test(sels, f"{clean_rel}::{sym}") for sym in val[1])
                }
            else:
                new_units = all_new_units
            added_or_changed = [
                f"{clean_rel}::{uname}"
                for uname, (dump, _syms) in sorted(new_units.items())
                if (old_units.get(uname) or ("", ()))[0] != dump
            ]
            if added_or_changed:
                if "hypothesis" not in frameworks:
                    frameworks.append("hypothesis")
                matched_targets.extend(added_or_changed)
            elif sels and all_new_units and not new_units:
                rejections.append(
                    f"{clean_rel}: named pack_tests selector(s) do not reference a Hypothesis property or stateful test"
                )
            elif new_units and old_units:
                rejections.append(f"{clean_rel} leaves existing Hypothesis property tests unchanged")
            else:
                rejections.extend(f"{clean_rel}: {r}" for r in py_reasons)
        else:
            fw, new_counts = _non_py_property_units(clean_rel, src)
            _, old_counts = _non_py_property_units(clean_rel, base_src) if base_src else ("", Counter())
            added_counts = new_counts - old_counts
            if fw and added_counts:
                if fw not in frameworks:
                    frameworks.append(fw)
                matched_targets.append(clean_rel)
            elif fw and new_counts and old_counts:
                rejections.append(f"{clean_rel} leaves existing {fw} property tests unchanged")

    if matched_targets:
        fw_str = "+".join(frameworks) or "property"
        return {
            "verified": True,
            "framework": fw_str,
            "targets": matched_targets[:10],
            "reason": f"{len(matched_targets)} {fw_str} property/stateful test(s) verified ({', '.join(matched_targets[:3])})",
        }

    detail = "; ".join(rejections[:3]) if rejections else (
        "no non-trivial property or stateful test (@given, RuleBasedStateMachine, fc.property, proptest!, rapid.Check) added"
    )
    return {
        "verified": False,
        "framework": "",
        "targets": [],
        "reason": detail,
    }


def decide(pack: dict[str, Any], *, tool: str, changed: list[str], repro: ReproResult | None,
           waiver: str = "", base_sha: str = "", structure: dict[str, Any] | None = None,
           property_check: dict[str, Any] | None = None,
           tests: dict[str, Any] | None = None, relands: list[dict[str, Any]] | None = None,
           relands_check: str = "", reland_reviewed: str = "",
           lint_only_why: list[str] | None = None, sources: frozenset[str] = frozenset()) -> Decision:
    """Resolved or unverified, for a validate_patch run that passed. *structure* is
    ``structure.judge``'s verdict (``shared_helpers.judge``'s for a shared-helper copy); a pack of
    ``SCAN_JUDGED_KINDS`` without one is never resolved.
    *tests* (``validator.pytest_counts``) is recorded, skips included; a run where nothing passed counts as no run.
    *relands* (``reland.check``) are recent reverts the patch puts back: the patch stays unverified, whatever
    the waiver, unless a person passes *reland_reviewed* (``reland.MIN_REVIEW_CHARS``+). *relands_check* is
    why that check was skipped, if it was. *lint_only_why* (``ValidationResult.lint_only_why``) only words the reason.
    *sources* are the files that only look like a test, read from the base (``is_test_file``)."""
    ch = classify_changes(changed, sources)
    ev: dict[str, Any] = {
        "tool": tool, "base_sha": base_sha, "changed": {k: len(v) for k, v in ch.items()},
        "changed_paths": {k: v[:CHANGED_PATHS] for k, v in ch.items()},
        "needs_repro": needs_repro(pack), "finding_type": pack_finding_type(pack),
    }
    if repro is not None:
        ev["repro"] = repro.to_dict()
    if tests:
        ev["tests"] = tests

    def done(status: str, kind: str, reason: str) -> Decision:
        return Decision(status, kind, reason, {**ev, "kind": kind, "reason": reason})

    if relands_check:
        ev["relands_check"] = relands_check
    if relands:
        # First, before the waiver: a person's revert has a reason an agent's waiver doesn't answer.
        ev["relands"] = relands
        if hold := reland_hold(relands, reland_reviewed):
            return done("unverified", "none", hold)
        ev["reland_reviewed"] = reland_reviewed.strip()[:1000]
    if pack.get("kind") in SCAN_JUDGED_KINDS:
        # Before the waiver and the docs/test-only shortcuts: none of them says the structure changed.
        verdict = structure or {"gone": False, "reason": "the scan for what the pack cites didn't run"}
        ev["structure"] = verdict
        if verdict.get("gone") is not True:
            return done("unverified", "none", str(verdict.get("reason") or "the violation is still there"))
        if tests_ran(tool, tests):
            return done("resolved", "structure", f"{verdict.get('reason')}; tests ran and passed")
        if not waiver:  # only a waiver stands in for the tests: not the docs/config or test-only shortcuts
            return done("unverified", "none", f"{verdict.get('reason')}, but "
                        + _no_tests(tests, lint_only_why))
    if pack.get("kind") == "verification":
        # Before any waiver or unit-test shortcut: a verification pack's deliverable IS an executable
        # non-trivial property or stateful test that actually ran (resolving as Evidence: property, or
        # Evidence: repro when that property test also uncovers and fixes a latent defect on dev).
        p_verdict = property_check or {
            "verified": False,
            "reason": "no property or stateful test check ran for this verification pack",
        }
        ev["property"] = p_verdict
        if not property_test_candidates(changed, sources):
            return done(
                "unverified",
                "none",
                "verification pack requires an executable property or stateful test "
                "(hypothesis, fast-check, proptest, rapid), not code or docs alone",
            )
        if p_verdict.get("verified") is not True:
            return done(
                "unverified",
                "none",
                str(p_verdict.get("reason") or "no non-trivial property or stateful test found"),
            )
        if ch["code"] and repro is not None and repro.repro:
            return _repro_done(done, repro)
        if tests_ran(tool, tests):
            return done("resolved", "property", f"{p_verdict.get('reason')}; tests ran and passed")
        return done("unverified", "none", f"{p_verdict.get('reason')}, but " + _no_tests(tests, lint_only_why))
    if waiver:
        # A waiver is the last resort: what the run itself shows is stronger and is what gets recorded. A
        # waiver passed "to be safe", or one waiver over a multi-pack patch, used to label every pack waived,
        # the test-only and docs-only ones included (about four in ten of the waivers counted on 2026-12-12).
        shown = decide(pack, tool=tool, changed=changed, repro=repro, base_sha=base_sha, structure=structure,
                       property_check=property_check,
                       tests=tests, relands=relands, relands_check=relands_check, reland_reviewed=reland_reviewed,
                       lint_only_why=lint_only_why, sources=sources)
        if shown.status == "resolved":
            shown.evidence["waiver_unused"] = waiver.strip()[:1000]
            return shown
        if len(waiver.strip()) < MIN_WAIVER_CHARS:
            return done("unverified", "none", f"evidence_waiver needs a reason of at least {MIN_WAIVER_CHARS} characters")
        ev["waiver"] = waiver.strip()[:1000]
        return done("resolved", "waiver", "evidence waived: " + waiver.strip()[:200])
    if not ch["code"] and not ch["tests"]:
        # Only for a pack that cites docs or config (or nothing): a README edit doesn't fix the code or the test
        # a pack cites, and must not slip past the test-file check and the repro bar below.
        cited = cited_rel(pack, changed, sources)
        what = next((k for k, v in classify_changes([cited], sources).items() if v), "non_code") if cited else "non_code"
        if what == "non_code":
            if ev["needs_repro"]:
                # Citing nothing (or only docs or config) used to resolve here and skip the repro bar.
                return done("unverified", "none", "a bug or security pack isn't fixed by a docs or config "
                            "change alone, even when it cites no code: add a test that fails on dev and passes "
                            "with the fix, or pass evidence_waiver")
            return done("resolved", "non_code", "docs/config-only change")
        return done("unverified", "none", f"the pack cites {cited.rsplit('/', 1)[-1]}, "
                    f"{'a test' if what == 'tests' else 'code'}, but the patch changes only docs or config: change "
                    "what it cites, or pass evidence_waiver")
    if is_test_file(cited_rel(pack, changed, sources), sources):
        # A finding about a test is fixed by changing that test, and is proven by it running. Another pack's
        # repro in the same diff says nothing about it (argus-puppet's eight test packs were each credited
        # with three code fixes' tests).
        if not _changes_cited(pack, changed, sources):
            return done("unverified", "none", f"the pack cites {cited_path(pack).rsplit('/', 1)[-1]}, which the "
                        "patch doesn't change")
        if tests_ran(tool, tests):
            return done("resolved", "test_only", "the test the pack cites is changed, and the tests ran and passed")
        return done("unverified", "none", "the cited test is changed, but " + _no_tests(tests, lint_only_why))
    if not ch["code"]:
        cited = cited_rel(pack, changed, sources)
        cites_code = bool(cited and classify_changes([cited], sources)["code"])
        if ev["needs_repro"] and cites_code:
            # A bug or security pack citing code isn't fixed by a new test alone: a passing test shows the code
            # is right now, not that it was wrong on dev. Already fixed there? Prove it with the fixing commit.
            return done("unverified", "none", f"the pack cites {cited.rsplit('/', 1)[-1]}, code, but the "
                        "patch changes only tests: fix the code with a test that fails on dev, prove an earlier "
                        "fix with its commit's diff and base_ref, or pass evidence_waiver")
        if ch["non_code"] and not cites_code and repro is not None and repro.repro:
            # Config or docs changed as well, and a test fails on dev and passes with that change: evidence for any
            # pack, not only a bug (#1032). A test file alone cannot show that: it is copied onto dev, so both
            # trees run it. A pack citing code needs a code change: a docs edit plus a test that reads it would
            # otherwise "repro" a fix to code the patch never touched.
            return _repro_done(done, repro)
        if ev["needs_repro"]:
            # Citing nothing (or only docs) used to skip the repro bar and resolve as test-only.
            return done("unverified", "none", "a bug or security pack isn't fixed by a test alone, even when it "
                        "cites no code: add a test that fails on dev and passes with the fix, or pass evidence_waiver")
        if tests_ran(tool, tests):
            return done("resolved", "test_only", "test-only change; the tests ran and passed")
        return done("unverified", "none", "test-only change, but " + _no_tests(tests, lint_only_why))
    if ev["needs_repro"]:
        if repro is not None and repro.repro:
            return _repro_done(done, repro)
        if not ch["tests"]:
            return done("unverified", "none", "no test added or changed: add one that fails on dev and passes "
                        "with the fix, or pass evidence_waiver")
        if why := _repro_not_counted(repro):
            return done("unverified", "none", why)
        if repro is None or not repro.ran:
            why = "; ".join(repro.notes) if repro and repro.notes else "the patch's tests didn't run"
            return done("unverified", "none", f"couldn't run the patch's tests on both trees: {why}"
                        + _lint_cause(lint_only_why))
        return done("unverified", "none", "none of the patch's tests fails on dev, so they don't show the bug: "
                    "make a test fail without the fix")
    if repro is not None and repro.repro:
        # Stronger than a passing run, and it stands where one doesn't: a project left to lint beside another
        # project's tests (#1032: argus-halo's compose and Caddyfile fixes, proven by tests at the root).
        return _repro_done(done, repro)
    if tests_ran(tool, tests):
        return done("resolved", "tests", "tests ran and passed")
    # The repro ran because the patched run didn't count (a project left to lint): say why it didn't count
    # either, or the agent reads "only lint ran" and waives a pack its own test could prove (#1032).
    return done("unverified", "none", _repro_not_counted(repro) or _nothing_passed(tests)
                or "only lint ran: no tests or npm checks cover this change" + _lint_cause(lint_only_why))
