"""Agent readiness per repo (#164): how ready each scanned repo is for agent work. Report-only, no LLM.

``test_env_readiness`` answers one question per project: do its tests collect in the validator's env?
Agents depend on more than that. Each repo gets checks read from its mirror's ``origin/dev`` through git
objects (``rev-parse``, ``ls-tree``, ``cat-file``: never the working tree, never a fetch, checkout or any
other write), grouped in four levels:

===========  ==================================================================================
Runs         ``readme``: a README at the top; ``test_env``: the test-env report has the repo's
             projects ``ready`` (none failing)
Checked      ``tests``: test files exist; ``linter`` and ``type_checker``: configured;
             ``ci_tests`` and ``ci_lint``: CI runs the tests, and a linter or type checker
Documented   ``agent_doc``: AGENTS.md or CLAUDE.md; ``doc_imports``: its ``@`` imports resolve;
             ``setup_command`` and ``test_command``: the agent docs say how to set up and test
Guarded      ``suite_rules_ci``: CI runs argus-ci's suite rules; ``deps_pinned``: every Python, npm
             and Terraform project has a lockfile (or fully pinned requirements);
             ``branch_rules``: a workflow checks the branch rules (``main`` follows ``dev``)
===========  ==================================================================================

A repo reaches a level when it has reached the one before and at least ``THRESHOLD`` (80%) of the
level's own checks pass, so each level's checks are what the next one stands on. Below Runs it is
level 0.

Anything that can't be read is ``unknown``, never a pass or a fail: a check whose file can't be read,
a test-env report that is missing, stale or failed for the repo, a reusable workflow or an imported
doc in a repo with no readable mirror. A level whose verdict an unknown check could flip leaves the
repo's level ``unknown`` (with ``at_least`` and the reason); a repo whose mirror can't be read is
``unknown`` with that reason.

CI is read as the commands its workflows run: each ``run:``, the ``with:`` inputs of a reusable
workflow call, and the workflows and composite actions it ``uses`` (in this repo, or in another
scanned repo's mirror at its ``origin/dev``, not the ``@ref`` it pins), two calls deep. A ``make``
target or ``npm run`` script a step names adds its recipe.

The report also sets each repo's level beside its waived and unverified rates, with sample sizes,
per repo and per level: whether a level predicts fix outcomes is what this report is for. Until it is
shown to, it is report-only: nothing that resolves, closes or gates packs, or decides autonomy, reads
it (``test_repo_readiness``). ``reports/repo_readiness.json`` is what the API and the Repos page serve.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from auditor.fsutil import atomic_write_text
from auditor.safe_paths import normalize_rel

logger = logging.getLogger(__name__)

REPORT_NAME = "repo_readiness.json"
THRESHOLD = 0.8
MIN_SAMPLE = 20  # below this many packs a rate is shown but marked too few to read
MAX_FILE_BYTES = 2_000_000
PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
LEVELS: tuple[tuple[int, str], ...] = ((1, "Runs"), (2, "Checked"), (3, "Documented"), (4, "Guarded"))
LEVEL_NAMES = {0: "None", **dict(LEVELS)}
# Where the validator and test-env never look, so neither does a check.
_SKIP_PARTS = frozenset({"node_modules", ".git", ".venv", "venv", "__pycache__", "fixtures", "testdata",
                         "site-packages", ".tox", "vendor", "third_party"})


class Unreadable(Exception):
    """A file, tree or mirror that can't be read: whatever depended on it is unknown."""


# ── trees: a mirror's origin/dev, read-only ───────────────────────────────────

class Tree:
    """What a check reads: the paths on a ref and their text. ``text`` raises :class:`Unreadable`."""

    sha = ""
    files: frozenset[str] = frozenset()

    def text(self, path: str) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def has(self, path: str) -> bool:
        return path in self.files


class DictTree(Tree):
    """An in-memory tree (fixtures): a ``None`` value is a file that can't be read."""

    def __init__(self, files: dict[str, str | None], sha: str = "fixture"):
        self._files = dict(files)
        self.files = frozenset(files)
        self.sha = sha

    def text(self, path: str) -> str:
        t = self._files.get(path)
        if t is None:
            raise Unreadable(f"{path}: can't be read")
        return t


class MirrorTree(Tree):
    """A mirror's ``origin/dev`` through git objects. Only reads: ``rev-parse``, ``ls-tree``, ``cat-file``."""

    def __init__(self, path: Path | None):
        if path is None or not (path / ".git").exists():
            raise Unreadable("no mirror for this repo")
        self.path = path
        try:
            self.sha = self._git("rev-parse", "--verify", "-q", "origin/dev^{commit}").decode().strip()
        except Unreadable as exc:
            raise Unreadable("the mirror has no origin/dev") from exc
        listing = self._git("ls-tree", "-r", "-z", "--name-only", self.sha)
        self.files = frozenset(p.decode("utf-8", errors="surrogateescape") for p in listing.split(b"\0") if p)
        self._cache: dict[str, str] = {}

    def _git(self, *args: str) -> bytes:
        try:
            r = subprocess.run(["git", *args], cwd=self.path, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as exc:  # a timeout, or no git
            raise Unreadable(f"git {args[0]}: {exc}"[:300]) from exc
        if r.returncode != 0:
            raise Unreadable(f"git {args[0]}: {r.stderr.decode(errors='replace').strip()[:200]}")
        return r.stdout

    def text(self, path: str) -> str:
        if path not in self._cache:
            if path not in self.files:
                raise Unreadable(f"{path}: not on origin/dev")
            data = self._git("cat-file", "blob", f"{self.sha}:{path}")
            if len(data) > MAX_FILE_BYTES:
                raise Unreadable(f"{path}: over {MAX_FILE_BYTES} bytes")
            self._cache[path] = data.decode("utf-8-sig", errors="replace")
        return self._cache[path]


class Mirrors:
    """The other scanned repos, for cross-repo imports and reusable workflows. ``tree`` raises
    :class:`Unreadable` for a repo with no readable mirror."""

    def __init__(self, paths: dict[str, Path] | None = None, aliases: dict[str, str] | None = None,
                 trees: dict[str, Tree] | None = None):
        self.paths = dict(paths or {})
        self.aliases = dict(aliases or {})
        self._trees: dict[str, Tree | Unreadable] = dict(trees or {})

    def known(self, name: str) -> bool:
        """A scanned repo (readable or not), as opposed to one outside the set, such as ``actions``."""
        return self.aliases.get(name, name) in self.paths or self.aliases.get(name, name) in self._trees

    def tree(self, name: str) -> Tree:
        name = self.aliases.get(name, name)
        if name not in self._trees:
            try:
                self._trees[name] = MirrorTree(self.paths.get(name))
            except Unreadable as exc:
                self._trees[name] = exc
        got = self._trees[name]
        if isinstance(got, Unreadable):
            raise Unreadable(f"{name}: {got}")
        return got


# ── checks ───────────────────────────────────────────────────────────────────

@dataclass
class Result:
    status: str
    detail: str = ""


@dataclass
class Ctx:
    """What a check reads besides the repo's tree."""

    repo: str
    mirrors: Mirrors
    test_env: dict[str, Any] | None  # the whole test-env report, or None when there is none
    ci: CI | None = None  # read once, by the first check that needs it


@dataclass(frozen=True)
class Check:
    id: str
    level: int
    label: str
    fn: Callable[[Tree, Ctx], Result]


def _skipped(path: str) -> bool:
    return any(p in _SKIP_PARTS for p in PurePosixPath(path).parts)


def _own(files: Iterable[str]) -> list[str]:
    return sorted(f for f in files if not _skipped(f))


class _Any:
    """Collects evidence for a check: pass on the first hit; unknown when nothing hit but a file was unread."""

    def __init__(self) -> None:
        self.hit = ""
        self.unread: list[str] = []

    def read(self, tree: Tree, path: str) -> str | None:
        try:
            return tree.text(path)
        except Unreadable as exc:
            self.unread.append(str(exc))
            return None

    def result(self, failed: str) -> Result:
        if self.hit:
            return Result(PASS, self.hit)
        if self.unread:
            return Result(UNKNOWN, "; ".join(self.unread[:3]))
        return Result(FAIL, failed)


def check_readme(tree: Tree, ctx: Ctx) -> Result:
    hits = [f for f in tree.files if "/" not in f and re.fullmatch(r"readme(\.[a-z]+)?", f.lower())]
    return Result(PASS, hits[0]) if hits else Result(FAIL, "no README at the top of the repo")


def check_test_env(tree: Tree, ctx: Ctx) -> Result:
    from auditor.test_env_readiness import BAD

    rep = ctx.test_env
    if rep is None:
        return Result(UNKNOWN, "no test-env report (ai-audit test-env)")
    if rep.get("stale_interpreter"):
        return Result(UNKNOWN, f"the test-env report is stale: {rep['stale_interpreter']}")
    r = (rep.get("repos") or {}).get(ctx.repo)
    if not isinstance(r, dict):
        return Result(UNKNOWN, "the test-env report hasn't checked this repo")
    if r.get("error"):
        return Result(UNKNOWN, f"the test-env check failed: {str(r['error'])[:200]}")
    projects = r.get("projects") or []
    bad = [p for p in projects if p.get("status") in BAD]
    if bad:
        return Result(FAIL, "test env not ready: " + ", ".join(f"{p.get('project')} {p.get('status')}" for p in bad[:5]))
    ready = [p for p in projects if p.get("status") == "ready"]
    if not ready:
        if any(_TEST_FILE_RE.search(f) for f in _own(tree.files)):
            # tests the report maps to no project (loose test_*.py, #102): it can't say whether they run
            return Result(UNKNOWN, "the test-env report found no project for this repo's tests")
        return Result(FAIL, "no project whose tests or checks validate_patch can run")
    return Result(PASS, f"{len(ready)} of {len(projects)} projects ready")


_TEST_FILE_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$"
                           r"|\.(test|spec)\.[cm]?[jt]sx?$|\.bats$|\.tftest\.hcl$")


def check_tests(tree: Tree, ctx: Ctx) -> Result:
    hits = [f for f in _own(tree.files) if _TEST_FILE_RE.search(f)]
    return Result(PASS, f"{len(hits)} test files, e.g. {hits[0]}") if hits else Result(FAIL, "no test files")


def _config_check(tree: Tree, files: Iterable[str], sections: Iterable[str], scripts: Iterable[str],
                  failed: str, extra: Callable[[str], bool] | None = None) -> Result:
    """Pass on a config file named in *files*, a TOML/INI *section* in pyproject.toml, setup.cfg or
    tox.ini, a package.json script in *scripts* (or one *extra* accepts)."""
    ev = _Any()
    names = {f.lower() for f in files}
    for f in _own(tree.files):
        if PurePosixPath(f).name.lower() in names:
            ev.hit = f
            return ev.result(failed)
    for f in _own(tree.files):
        name = PurePosixPath(f).name
        if name in ("pyproject.toml", "setup.cfg", "tox.ini"):
            text = ev.read(tree, f)
            if text is not None and any(re.search(rf"^\[{re.escape(s)}[\].]", text, re.MULTILINE) for s in sections):
                ev.hit = f
                return ev.result(failed)
        elif name == "package.json":
            text = ev.read(tree, f)
            if text is None:
                continue
            try:
                pkg = json.loads(text)
            except ValueError:
                ev.unread.append(f"{f}: not JSON")
                continue
            scr = pkg.get("scripts") if isinstance(pkg, dict) else None
            if isinstance(scr, dict) and any(s in scr for s in scripts):
                ev.hit = f"{f} scripts"
                return ev.result(failed)
            if extra and isinstance(pkg, dict) and extra(text):
                ev.hit = f
                return ev.result(failed)
    return ev.result(failed)


_LINT_FILES = ("ruff.toml", ".ruff.toml", ".flake8", ".pylintrc", "pylintrc", ".eslintrc", ".eslintrc.js",
               ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yml", ".eslintrc.yaml", "eslint.config.js",
               "eslint.config.mjs", "eslint.config.cjs", "eslint.config.ts", "biome.json", "biome.jsonc",
               ".tflint.hcl", ".shellcheckrc")
_TYPE_FILES = ("mypy.ini", ".mypy.ini", "pyrightconfig.json", "tsconfig.json", "ty.toml")


def check_linter(tree: Tree, ctx: Ctx) -> Result:
    return _config_check(tree, _LINT_FILES, ("tool.ruff", "tool.flake8", "flake8", "tool.pylint", "pylint"),
                         ("lint",), "no linter configured (ruff, flake8, pylint, eslint, biome)",
                         extra=lambda text: '"eslintConfig"' in text)


def check_type_checker(tree: Tree, ctx: Ctx) -> Result:
    return _config_check(tree, _TYPE_FILES, ("tool.mypy", "mypy", "tool.pyright", "tool.ty"),
                         ("typecheck", "type-check", "types", "tsc"),
                         "no type checker configured (mypy, pyright, ty, tsconfig.json)")


# ── CI: the commands workflows run ───────────────────────────────────────────

_USES_RE = re.compile(r"^([\w.-]+)/([\w.-]+)/(.+?)(?:@.*)?$")
_MAKE_RE = re.compile(r"\bmake\s+(?:-[\w-]+\s+(?:\S+\s+)?)*([\w.-]+)")
_NPM_RE = re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:run(?:-script)?\s+)?([\w:.-]+)")


@dataclass
class CI:
    commands: list[str]  # run: lines, reusable-workflow inputs, make/npm recipes
    uses: list[str]  # every workflow and action named by ``uses:``
    workflows: list[tuple[str, str]]  # (path, name:) of this repo's own workflows
    unread: list[str]


def _yaml(text: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def _resolve_uses(ref: str, tree: Tree, ctx: Ctx) -> tuple[Tree, str] | None:
    """The tree and file a ``uses:`` names, or None for one outside the scanned repos (actions/checkout)."""
    if ref.startswith("./"):
        path = ref[2:].rstrip("/")
        src = tree
    else:
        m = _USES_RE.match(ref)
        if not m:
            return None
        name, path = m.group(2), m.group(3).rstrip("/")
        if not ctx.mirrors.known(name):
            return None
        src = ctx.mirrors.tree(name)  # raises Unreadable
    if not path.endswith((".yml", ".yaml")):
        path = next((f"{path}/{n}" for n in ("action.yml", "action.yaml") if src.has(f"{path}/{n}")),
                    f"{path}/action.yml")
    return src, path


def read_ci(tree: Tree, ctx: Ctx, depth: int = 2) -> CI:
    ci = CI([], [], [], [])
    seen: set[tuple[int, str]] = set()

    def strings(v: Any) -> Iterable[str]:
        if isinstance(v, str):
            yield v
        elif isinstance(v, dict):
            for x in v.values():
                yield from strings(x)
        elif isinstance(v, list):
            for x in v:
                yield from strings(x)

    def follow(ref: str, src: Tree, level: int) -> None:
        ci.uses.append(ref)
        if level >= depth:
            return
        try:
            got = _resolve_uses(ref, src, ctx)
        except Unreadable as exc:
            ci.unread.append(f"uses {ref}: {exc}")
            return
        if got is not None:
            walk(got[0], got[1], level + 1)

    def walk(src: Tree, path: str, level: int) -> None:
        if (id(src), path) in seen:
            return
        seen.add((id(src), path))
        try:
            doc = _yaml(src.text(path))
        except Unreadable as exc:
            ci.unread.append(str(exc))
            return
        if not isinstance(doc, dict):
            ci.unread.append(f"{path}: not a workflow")
            return
        steps: list[Any] = []
        for job in (doc.get("jobs") or {}).values() if isinstance(doc.get("jobs"), dict) else []:
            if not isinstance(job, dict):
                continue
            if isinstance(job.get("uses"), str):
                ci.commands.extend(strings(job.get("with")))
                follow(job["uses"], src, level)
            if isinstance(job.get("steps"), list):
                steps += job["steps"]
        runs = doc.get("runs")
        if isinstance(runs, dict) and isinstance(runs.get("steps"), list):  # a composite action
            steps += runs["steps"]
        for st in steps:
            if not isinstance(st, dict):
                continue
            if isinstance(st.get("run"), str):
                ci.commands.append(st["run"])
            if isinstance(st.get("uses"), str):
                follow(st["uses"], src, level)

    for f in sorted(tree.files):
        if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f):
            try:
                doc = _yaml(tree.text(f))
            except Unreadable as exc:
                ci.unread.append(str(exc))
                continue
            ci.workflows.append((f, str(doc.get("name") or "") if isinstance(doc, dict) else ""))
            walk(tree, f, 0)
    ci.commands += _recipes(tree, ci.commands, ci.unread)
    return ci


def _recipes(tree: Tree, commands: list[str], unread: list[str]) -> list[str]:
    """The recipes of the make targets and npm scripts *commands* name, one level."""
    text = "\n".join(commands)
    targets, scripts = set(_MAKE_RE.findall(text)), set(_NPM_RE.findall(text))
    out: list[str] = []
    for f in _own(tree.files):
        name = PurePosixPath(f).name
        if targets and name in ("Makefile", "makefile", "GNUmakefile"):
            try:
                mk = tree.text(f)
            except Unreadable as exc:
                unread.append(str(exc))
                continue
            for t in targets:
                m = re.search(rf"^{re.escape(t)}\s*:([^\n=]*)\n((?:\t.*\n?)*)", mk, re.MULTILINE)
                if m:
                    out.append(m.group(1) + "\n" + m.group(2))
                    for dep in m.group(1).split():  # its prerequisites' recipes too
                        d = re.search(rf"^{re.escape(dep)}\s*:[^\n=]*\n((?:\t.*\n?)*)", mk, re.MULTILINE)
                        if d:
                            out.append(d.group(1))
        elif scripts and name == "package.json":
            try:
                pkg = json.loads(tree.text(f))
            except Unreadable as exc:
                unread.append(str(exc))
                continue
            except ValueError:
                continue
            scr = pkg.get("scripts") if isinstance(pkg, dict) else None
            if isinstance(scr, dict):
                out += [str(scr[s]) for s in scripts if s in scr]
    return out


TEST_CMD_RE = re.compile(r"\b(pytest|py\.test|tox|nox|vitest|jest|mocha|playwright\s+test|go\s+test|cargo\s+test"
                         r"|unittest|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test\b|make\s+(?:test|check)\b"
                         r"|node\s+--test|terraform\s+test|bats)\b")
LINT_CMD_RE = re.compile(r"\b(ruff|flake8|pylint|mypy|pyright|eslint|tsc|biome|tflint|shellcheck|next\s+lint"
                         r"|terraform\s+(?:validate|fmt)|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:lint|typecheck|type-check)"
                         r"|make\s+(?:lint|typecheck))\b")


_SHELL_COMMENT_RE = re.compile(r"(^|\s)#.*$", re.MULTILINE)


def _ci_result(ci: CI, pattern: re.Pattern[str], what: str) -> Result:
    for c in ci.commands:
        if m := pattern.search(_SHELL_COMMENT_RE.sub("", c)):  # a comment that names a tool runs nothing
            return Result(PASS, f"CI runs {m.group(1)}")
    if ci.unread:
        return Result(UNKNOWN, "; ".join(ci.unread[:3]))
    if not ci.workflows:
        return Result(FAIL, "no CI workflows")
    return Result(FAIL, f"no CI step runs {what}")


def _ci(tree: Tree, ctx: Ctx) -> CI:
    if ctx.ci is None:
        ctx.ci = read_ci(tree, ctx)
    return ctx.ci


def check_ci_tests(tree: Tree, ctx: Ctx) -> Result:
    return _ci_result(_ci(tree, ctx), TEST_CMD_RE, "the tests")


def check_ci_lint(tree: Tree, ctx: Ctx) -> Result:
    return _ci_result(_ci(tree, ctx), LINT_CMD_RE, "a linter or type checker")


# ── agent docs ───────────────────────────────────────────────────────────────

AGENT_DOCS = ("AGENTS.md", "CLAUDE.md")
_FENCE_RE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
_SPAN_RE = re.compile(r"`[^`\n]*`")
_IMPORT_RE = re.compile(r"(?:^|(?<=\s))@([~./\w-][^\s)\]>,;]*)")
SETUP_CMD_RE = re.compile(r"\b(pip\s+install|uv\s+sync|uv\s+pip\s+install|uv\s+venv|poetry\s+install|pdm\s+install"
                          r"|(?:npm|pnpm|yarn|bun)\s+(?:ci|install)|python3?\s+-m\s+venv|make\s+(?:setup|install|dev"
                          r"|bootstrap|venv|deps|init)|docker\s+compose\s+(?:up|build|run)|terraform\s+init"
                          r"|copier\s+(?:copy|update))\b")


def doc_imports(text: str) -> list[str]:
    """Claude Code ``@path`` imports in *text*: outside code, and naming a file (a dot or a slash in it)."""
    prose = _SPAN_RE.sub(" ", _FENCE_RE.sub(" ", text))
    out = []
    for m in _IMPORT_RE.finditer(prose):
        target = m.group(1).rstrip(".:")
        if ("/" in target or "." in target) and target not in out:
            out.append(target)
    return out


def _agent_docs(tree: Tree) -> list[str]:
    return [d for d in AGENT_DOCS if tree.has(d)]


def check_agent_doc(tree: Tree, ctx: Ctx) -> Result:
    docs = _agent_docs(tree)
    return Result(PASS, " and ".join(docs)) if docs else Result(FAIL, "no AGENTS.md or CLAUDE.md")


def _resolve_import(target: str, doc: str, tree: Tree, ctx: Ctx) -> tuple[Tree, str]:
    """The tree and path an import names. Raises :class:`Unreadable` when it can't be told."""
    if target.startswith(("~", "/")):
        raise Unreadable(f"@{target}: a host path, not in any mirror")
    parts: list[str] = list(PurePosixPath(doc).parent.parts)
    for i, seg in enumerate(PurePosixPath(target).parts):
        if seg == ".":
            continue
        if seg == "..":
            if parts:
                parts.pop()
                continue
            rest = PurePosixPath(target).parts[i + 1:]  # leaves the repo: ../<repo>/<path>
            if not rest or rest[0] == "..":
                raise Unreadable(f"@{target}: outside the scanned repos")
            try:
                inner = normalize_rel(PurePosixPath(*rest[1:])) if len(rest) > 1 else ""
            except ValueError:
                raise Unreadable(f"@{target}: outside the scanned repos") from None
            return ctx.mirrors.tree(rest[0]), inner
        parts.append(seg)
    return tree, str(PurePosixPath(*parts)) if parts else ""


def check_doc_imports(tree: Tree, ctx: Ctx) -> Result:
    docs = _agent_docs(tree)
    if not docs:
        return Result(FAIL, "no AGENTS.md or CLAUDE.md")
    missing, unread, n = [], [], 0
    for d in docs:
        try:
            text = tree.text(d)
        except Unreadable as exc:
            unread.append(str(exc))
            continue
        for target in doc_imports(text):
            n += 1
            try:
                src, path = _resolve_import(target, d, tree, ctx)
            except Unreadable as exc:
                unread.append(str(exc))
                continue
            if not path or not src.has(path):
                missing.append(f"{d}: @{target}")
    if missing:
        return Result(FAIL, "imports that don't resolve: " + ", ".join(missing[:5]))
    if unread:
        return Result(UNKNOWN, "; ".join(unread[:3]))
    return Result(PASS, f"{n} import(s) resolve" if n else "no imports")


def _doc_texts(tree: Tree, ctx: Ctx) -> tuple[list[str], list[str]]:
    """The agent docs' text and their in-repo imports' (another repo's doc says nothing about this one's
    setup), and what couldn't be read."""
    texts, unread = [], []
    for d in _agent_docs(tree):
        try:
            text = tree.text(d)
        except Unreadable as exc:
            unread.append(str(exc))
            continue
        texts.append(text)
        for target in doc_imports(text):
            try:
                src, path = _resolve_import(target, d, tree, ctx)
            except Unreadable:
                continue  # doc_imports reports it; another repo's text isn't this repo's command
            if src is tree and path and tree.has(path):
                try:
                    texts.append(tree.text(path))
                except Unreadable as exc:
                    unread.append(str(exc))
    return texts, unread


def _doc_command(tree: Tree, ctx: Ctx, pattern: re.Pattern[str], what: str) -> Result:
    if not _agent_docs(tree):
        return Result(FAIL, "no AGENTS.md or CLAUDE.md")
    texts, unread = _doc_texts(tree, ctx)
    for t in texts:
        if m := pattern.search(t):
            return Result(PASS, f"says {m.group(1)}")
    if unread:
        return Result(UNKNOWN, "; ".join(unread[:3]))
    return Result(FAIL, f"the agent docs give no {what} command")


def check_setup_command(tree: Tree, ctx: Ctx) -> Result:
    return _doc_command(tree, ctx, SETUP_CMD_RE, "setup")


def check_test_command(tree: Tree, ctx: Ctx) -> Result:
    return _doc_command(tree, ctx, TEST_CMD_RE, "test")


# ── guards ───────────────────────────────────────────────────────────────────

def check_suite_rules_ci(tree: Tree, ctx: Ctx) -> Result:
    ci = _ci(tree, ctx)
    for u in ci.uses:
        if "suite-rules" in u.split("@")[0]:
            return Result(PASS, f"CI uses {u}")
    for c in ci.commands:
        if "suite-rules/check.py" in c:
            return Result(PASS, "CI runs suite-rules/check.py")
    if ci.unread:
        return Result(UNKNOWN, "; ".join(ci.unread[:3]))
    return Result(FAIL, "CI doesn't run argus-ci's suite rules")


_PY_LOCKS = ("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock", "pylock.toml")
_NODE_LOCKS = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock")
_REQ_RE = re.compile(r"(^|/)requirements[\w.-]*\.txt$")
_DIRECT_REF = re.compile(r"[A-Za-z0-9][\w.-]*(\[[^\]]*\])?\s*@\s*\S")  # PEP 508: name[extras] @ url


_INCLUDE = re.compile(r"^(?:-r|--requirement)(?:\s*=\s*|\s*)(\S+)")  # -r f, -rf, --requirement=f


def _requirements_pinned(text: str, include: Callable[[str], bool] | None = None) -> bool:
    """Every requirement is ``==`` a version or ``@`` a URL (options such as ``--hash`` aside). A ``-r`` include
    pulls requirements in: it counts only when *include* says that file is pinned, so without one it is not."""
    reqs = [ln.split(" #")[0].strip() for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    reqs = [r.split(";", 1)[0].strip() for r in reqs if r]  # an environment marker aside
    included = [m.group(1) for r in reqs if (m := _INCLUDE.match(r))]
    reqs = [r for r in reqs if not r.startswith("-")]
    if not all(include is not None and include(f) for f in included):
        return False
    return bool(reqs or included) and all("==" in r or _DIRECT_REF.match(r) for r in reqs)


def _requirements_file_pinned(tree: Tree, path: str, seen: set[str] | None = None) -> bool:
    """:func:`_requirements_pinned` for *path*, its ``-r`` includes read relative to it from *tree*. An include
    that is missing or outside the repo is not pinned; one already being read (a cycle) adds nothing."""
    seen = set() if seen is None else seen
    seen.add(path)

    def include(ref: str) -> bool:
        try:
            target = normalize_rel(PurePosixPath(path).parent / ref)
        except ValueError:
            return False
        if target in seen:
            return True
        return tree.has(target) and _requirements_file_pinned(tree, target, seen)

    return _requirements_pinned(tree.text(path), include)


def check_deps_pinned(tree: Tree, ctx: Ctx) -> Result:
    files = _own(tree.files)
    dirs_with = lambda names: {str(PurePosixPath(f).parent) for f in files if PurePosixPath(f).name in names}

    def locked(d: str, locks: set[str]) -> bool:
        p = PurePosixPath(d)
        return any(str(q) in locks for q in (p, *p.parents))

    py_locks, node_locks = dirs_with(_PY_LOCKS), dirs_with(_NODE_LOCKS)
    py_projects = dirs_with({"pyproject.toml", "setup.py", "setup.cfg"}) | {str(PurePosixPath(f).parent)
                                                                             for f in files if _REQ_RE.search(f)}
    node_projects = dirs_with({"package.json"})
    unpinned, unread, n = [], [], 0
    for d in sorted(py_projects):
        n += 1
        if locked(d, py_locks):
            continue
        reqs = [f for f in files if _REQ_RE.search(f) and str(PurePosixPath(f).parent) == d]
        try:
            pinned = bool(reqs) and all(_requirements_file_pinned(tree, r) for r in reqs)
        except Unreadable as exc:
            unread.append(str(exc))
            continue
        if not pinned:
            unpinned.append(f"{d}/ (python)" if d != "." else "./ (python)")
    for d in sorted(node_projects):
        n += 1
        if not locked(d, node_locks):
            unpinned.append(f"{d}/ (npm)" if d != "." else "./ (npm)")
    if any(f.endswith(".tf") for f in files):
        n += 1
        if not any(PurePosixPath(f).name == ".terraform.lock.hcl" for f in files):
            unpinned.append("terraform (no .terraform.lock.hcl)")
    if unpinned:
        return Result(FAIL, "no lockfile or pinned requirements: " + ", ".join(unpinned[:5]))
    if unread:
        return Result(UNKNOWN, "; ".join(unread[:3]))
    return Result(PASS, f"{n} project(s) locked" if n else "no dependency manifests")


_BRANCH_RULE_RE = re.compile(r"branch[\s_-]*rules?", re.IGNORECASE)


def check_branch_rules(tree: Tree, ctx: Ctx) -> Result:
    ci = _ci(tree, ctx)
    for path, name in ci.workflows:
        if _BRANCH_RULE_RE.search(PurePosixPath(path).name) or _BRANCH_RULE_RE.search(name):
            return Result(PASS, path)
    if any("check_branch_rules" in c for c in ci.commands):
        return Result(PASS, "CI runs check_branch_rules")
    if ci.unread:
        return Result(UNKNOWN, "; ".join(ci.unread[:3]))
    return Result(FAIL, "no workflow checks the branch rules (main follows dev)")


CHECKS: tuple[Check, ...] = (
    Check("readme", 1, "README", check_readme),
    Check("test_env", 1, "test env ready", check_test_env),
    Check("tests", 2, "tests", check_tests),
    Check("linter", 2, "linter configured", check_linter),
    Check("type_checker", 2, "type checker configured", check_type_checker),
    Check("ci_tests", 2, "CI runs the tests", check_ci_tests),
    Check("ci_lint", 2, "CI runs a linter or type checker", check_ci_lint),
    Check("agent_doc", 3, "AGENTS.md or CLAUDE.md", check_agent_doc),
    Check("doc_imports", 3, "agent doc imports resolve", check_doc_imports),
    Check("setup_command", 3, "agent docs give a setup command", check_setup_command),
    Check("test_command", 3, "agent docs give a test command", check_test_command),
    Check("suite_rules_ci", 4, "suite rules in CI", check_suite_rules_ci),
    Check("deps_pinned", 4, "dependencies pinned", check_deps_pinned),
    Check("branch_rules", 4, "branch rules checked", check_branch_rules),
)


# ── levels ───────────────────────────────────────────────────────────────────

def run_checks(tree: Tree, ctx: Ctx) -> list[dict[str, Any]]:
    out = []
    for c in CHECKS:
        try:
            r = c.fn(tree, ctx)
        except Unreadable as exc:
            r = Result(UNKNOWN, str(exc)[:300])
        except Exception as exc:
            logger.warning("readiness check %s crashed on %s", c.id, ctx.repo, exc_info=True)
            r = Result(UNKNOWN, f"check crashed: {type(exc).__name__}: {exc}"[:300])
        out.append({"id": c.id, "level": c.level, "label": c.label, "status": r.status, "detail": r.detail[:300]})
    return out


def level_of(checks: list[dict[str, Any]], threshold: float = THRESHOLD) -> dict[str, Any]:
    """The highest level whose own checks pass at *threshold*, with every level below it reached. An unknown
    check counts both ways: when it could flip a level's verdict, the repo's level is unknown."""
    level = 0
    by_level = []
    for n, name in LEVELS:
        mine = [c for c in checks if c["level"] == n]
        p = sum(c["status"] == PASS for c in mine)
        u = sum(c["status"] == UNKNOWN for c in mine)
        total = len(mine) or 1
        verdict = (PASS if p / total >= threshold else FAIL if (p + u) / total < threshold else UNKNOWN)
        by_level.append({"level": n, "name": name, "passed": p, "unknown": u, "checks": len(mine), "verdict": verdict})
        if verdict == PASS:
            level = n
            continue
        if verdict == UNKNOWN:
            unk = [f"{c['id']}: {c['detail']}" for c in mine if c["status"] == UNKNOWN]
            return {"level": None, "name": "unknown", "at_least": level, "levels": by_level,
                    "reason": f"{name} depends on what couldn't be read: " + "; ".join(unk)}
        break
    return {"level": level, "name": LEVEL_NAMES[level], "at_least": level, "levels": by_level, "reason": ""}


def assess(repo: str, tree: Tree, ctx: Ctx) -> dict[str, Any]:
    checks = run_checks(tree, ctx)
    lv = level_of(checks)
    nxt = (lv["at_least"] or 0) + 1
    return {"dev_sha": tree.sha, **lv,
            # what stands between this repo and the next level, and everything else that failed
            "next_level": [c for c in checks if c["level"] == nxt and c["status"] != PASS],
            "failing": [c for c in checks if c["status"] == FAIL],
            "checks": checks}


# ── outcomes: does a level predict how fixes end? ────────────────────────────

def outcomes_by_repo(packs: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Per repo, among finding packs validate_patch has judged under the evidence bar (#58): how many are
    resolved with evidence, how many of those on a waiver, and how many are unverified."""
    from auditor.trust_metrics import resolution_events

    packs = [p for p in packs if p.is_finding]
    last: dict[str, dict[str, Any]] = {}
    for e in resolution_events(packs):
        last[e["pack_id"]] = e
    counts: dict[str, dict[str, int]] = {}
    for p in packs:
        c = counts.setdefault(p.repo, {"resolved": 0, "waived": 0, "unverified": 0})
        if p.status == "unverified":
            c["unverified"] += 1
        elif p.status == "resolved" and (e := last.get(p.id)) and e["evidence"]:
            c["resolved"] += 1
            c["waived"] += e["evidence"] == "waiver"
    return {r: _rates(c) for r, c in sorted(counts.items()) if r}


def _rates(c: dict[str, int]) -> dict[str, Any]:
    judged = c["resolved"] + c["unverified"]
    return {**c, "waived_rate": round(c["waived"] / c["resolved"], 4) if c["resolved"] else None,
            "waived_n": c["resolved"],
            "unverified_rate": round(c["unverified"] / judged, 4) if judged else None,
            "unverified_n": judged,
            "insufficient": judged < MIN_SAMPLE}


def compare(repos: dict[str, dict[str, Any]], outcomes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Level beside waived and unverified rates, per level (repos pooled), with sample sizes."""
    groups: dict[str, dict[str, Any]] = {}
    for name, r in repos.items():
        key = "unknown" if r.get("level") is None else str(r["level"])
        g = groups.setdefault(key, {"repos": [], "resolved": 0, "waived": 0, "unverified": 0})
        g["repos"].append(name)
        o = outcomes.get(name) or {}
        for k in ("resolved", "waived", "unverified"):
            g[k] += int(o.get(k) or 0)
    order = [str(n) for n in range(5)] + ["unknown"]
    return {"min_sample": MIN_SAMPLE,
            "by_level": [{"level": k, "name": LEVEL_NAMES.get(int(k), "unknown") if k != "unknown" else "unknown",
                          **_rates(groups[k]), "repos": sorted(groups[k]["repos"])}
                         for k in order if k in groups]}


# ── run ──────────────────────────────────────────────────────────────────────

def _output_dir(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def _mirrors_config(mirrors_path: str | Path | None) -> tuple[dict[str, Path], dict[str, str]]:
    from auditor.repo_paths import mirror_paths

    paths = mirror_paths(mirrors_path)
    try:
        from conductor.mirrors import load_mirrors_config

        aliases = {str(k): str(v) for k, v in (load_mirrors_config(mirrors_path).get("aliases") or {}).items()}
    except Exception as exc:  # noqa: BLE001 — no aliases: an aliased import is then unknown, never a pass or fail
        logger.info("readiness: no mirror aliases: %s", exc)
        aliases = {}
    return paths, aliases


def run(output_dir: str | Path | None = None, *, mirrors_path: str | Path | None = None,
        repos: list[str] | None = None, write: bool = True) -> dict[str, Any]:
    """Assess every scanned repo's mirror (or *repos*; the others keep their last result) and write the report."""
    from auditor.test_env_readiness import load_report as load_test_env
    from auditor.trust_metrics import load_packs

    out = _output_dir(output_dir)
    paths, aliases = _mirrors_config(mirrors_path)
    if unknown := sorted(set(repos or ()) - set(paths)):
        raise ValueError(f"no mirror configured for: {', '.join(unknown)}")
    mirrors = Mirrors(paths, aliases)
    test_env = load_test_env(out)
    prev = ((load_report(out) or {}).get("repos") or {}) if repos else {}
    results: dict[str, dict[str, Any]] = {}
    for name in sorted(paths):
        if repos and name not in repos:
            if name in prev:
                results[name] = prev[name]
            continue
        try:
            tree = mirrors.tree(name)
        except Unreadable as exc:
            results[name] = {"level": None, "name": "unknown", "at_least": None, "reason": str(exc)[:300],
                             "checks": [], "failing": [], "next_level": []}
            continue
        results[name] = assess(name, tree, Ctx(name, mirrors, test_env))
    try:
        outcomes = outcomes_by_repo(load_packs(out))
    except Exception as exc:
        logger.warning("readiness: pack outcomes unavailable: %s", exc, exc_info=True)
        outcomes = {}
    for name, r in results.items():
        r["outcomes"] = outcomes.get(name) or _rates({"resolved": 0, "waived": 0, "unverified": 0})
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "threshold": THRESHOLD,
        "report_only": "not read by autonomy, any gate, or anything that resolves or closes packs (#164)",
        "test_env_at": (test_env or {}).get("generated_at"),
        "summary": summarize(results),
        "comparison": compare(results, outcomes),
        "repos": results,
    }
    if write:
        out.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1, default=str))
    return report


def summarize(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    by_level: dict[str, int] = {}
    for r in results.values():
        k = r["name"]
        by_level[k] = by_level.get(k, 0) + 1
    return {"repos": len(results), "by_level": by_level,
            "unknown": sorted(n for n, r in results.items() if r.get("level") is None)}


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        data = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def run_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Pipeline tail: never fail the caller."""
    try:
        return run(output_dir, **kw)["summary"]
    except Exception as exc:
        logger.warning("repo readiness failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
