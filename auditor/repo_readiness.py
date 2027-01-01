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
             ``setup_command`` and ``test_command``: the agent docs say how to set up and test;
             ``doc_refs``: the paths, symbols, commands and routes the agent docs name are on dev
             (``auditor/doc_refs.py``; not counted toward the level yet)
Guarded      ``suite_rules_ci``: CI runs argus-ci's suite rules; ``deps_pinned``: every Python, npm
             and Terraform project has a lockfile (or fully pinned requirements);
             ``branch_rules``: a workflow checks the branch rules (``main`` follows ``dev``);
             ``ci_green``: GitHub's check rollup on the commit read is success (#545);
             ``ci_type_check``: CI runs a type checker (mypy, pyright, ty, tsc); ``coverage_threshold``:
             CI fails under a coverage threshold (a flag, or a config threshold on a run that measures it)
===========  ==================================================================================

A repo reaches a level when it has reached the one before and at least ``THRESHOLD`` (80%) of the
level's own checks pass, so each level's checks are what the next one stands on. Below Runs it is
level 0. A check marked ``scored: false`` is reported and opens its pack, but no level counts it: a
new check starts that way, so adding it moves no repo's level.

A check with a cadence (``Check.every_days``, a ``config/limits.yaml`` key; 0 is every run) is not read
again while its last pass is younger than that: the run carries the result forward with its
``checked_at``. A fail or an unknown is read again on every run, so a fix shows the next night, and a
run for named repos (``ai-audit readiness --repo``) reads everything.

Anything that can't be read is ``unknown``, never a pass or a fail: a check whose file can't be read,
a test-env report that is missing, stale or failed for the repo, a reusable workflow or an imported
doc in a repo with no readable mirror. A level whose verdict an unknown check could flip leaves the
repo's level ``unknown`` (with ``at_least`` and the reason); a repo whose mirror can't be read is
``unknown`` with that reason.

CI is read as the commands its workflows run: each ``run:``, the ``with:`` inputs of a reusable
workflow call, and the workflows and composite actions it ``uses`` (in this repo, or in another
scanned repo's mirror at its ``origin/dev``, not the ``@ref`` it pins), two calls deep. A ``make``
target or ``npm run`` script a step names adds its recipe.

``ci_green`` is the one check read off the mirror: GitHub's ``statusCheckRollup`` on that same commit,
with the API's token (``auditor.github_auth``). No token, no GitHub remote, an error, no CI on the commit
or CI still running is unknown, never green. A repo with no Python or TypeScript passes ``ci_type_check``,
and one with no code passes ``coverage_threshold``: there is nothing for them to guard.

The report also sets each repo's level beside its waived and unverified rates, with sample sizes,
per repo and per level: whether a level predicts fix outcomes is what this report is for. Until it is
shown to, no gate and no autonomy decision reads it, and nothing that resolves or closes finding packs
does (``test_repo_readiness``). What reads it: ``auditor.readiness_packs`` turns its failed checks into
readiness packs and resolves them when the check passes (#545), and :func:`ci_merge_signal` says whether a
repo's CI counts as a merge signal: the merge route (``auditor/server_merge.py``, #546 task 5) refuses to merge in a
repo where it doesn't, and reads a PR head's rollup with :func:`rollup_result`.
``reports/repo_readiness.json`` is what the API and the Repos page serve.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier

from auditor import check_runs, doc_refs
from auditor.fsutil import atomic_write_text
from auditor.repo_tree import DictTree, Mirrors, MirrorTree, Tree, Unreadable
from auditor.repo_tree import skipped as _skipped
from auditor.safe_paths import normalize_rel

logger = logging.getLogger(__name__)
# The trees a check reads moved to auditor/repo_tree.py; these names are still read from here.
__all__ = ["DictTree", "MirrorTree", "Mirrors", "Tree", "Unreadable"]

REPORT_NAME = "repo_readiness.json"
THRESHOLD = 0.8
MIN_SAMPLE = 20  # below this many packs a rate is shown but marked too few to read
PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
LEVELS: tuple[tuple[int, str], ...] = ((1, "Runs"), (2, "Checked"), (3, "Documented"), (4, "Guarded"))
LEVEL_NAMES = {0: "None", **dict(LEVELS)}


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
    ci_status: CiStatus | None = None  # CI's state on a commit (GitHub); None: never read, so unknown
    carried: dict[str, dict[str, Any]] = field(default_factory=dict)  # check id → a last result still in its cadence


@dataclass(frozen=True)
class Check:
    id: str
    level: int
    label: str
    fn: Callable[[Tree, Ctx], Result]
    every_days: str = ""  # the limits key holding its cadence in days; "": every run
    scored: bool = True  # whether its level counts it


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


_LINTER_RUN_RE = re.compile(r"\b(ruff\s+check|flake8|pylint|eslint|biome\s+(?:check|lint|ci)|next\s+lint"
                            r"|tflint|shellcheck)\b")


def check_linter(tree: Tree, ctx: Ctx) -> Result:
    """A linter config, or CI running a linter on its defaults (``ruff check .`` with no config file is a linter
    the repo has chosen and runs)."""
    r = _config_check(tree, _LINT_FILES, ("tool.ruff", "tool.flake8", "flake8", "tool.pylint", "pylint"),
                      ("lint",), "no linter configured (ruff, flake8, pylint, eslint, biome)",
                      extra=lambda text: '"eslintConfig"' in text)
    if r.status == PASS:
        return r
    ci = _ci(tree, ctx)
    for seg in _run_segments(ci):
        if m := _LINTER_RUN_RE.search(seg):
            return Result(PASS, f"CI runs {m.group(1).split()[0]} (its defaults)")
    if r.status == FAIL and ci.unread:
        return Result(UNKNOWN, "; ".join(ci.unread[:3]))
    return r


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
    invalid: list[str] = field(default_factory=list)  # own workflows that aren't valid YAML: GitHub runs none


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
        # ``uses: ./`` (and ``.///``) is the action at the repo root. An empty path must not
        # become ``/action.yml``: tree paths have no leading slash, so the probe would miss.
        base = f"{path}/" if path else ""
        path = next((f"{base}{n}" for n in ("action.yml", "action.yaml") if src.has(f"{base}{n}")),
                    f"{base}action.yml")
    return src, path


# What a called workflow or action is given (#932). read_ci follows a job's or step's ``uses:`` with the caller's
# ``with:``, so a step gated on an input that is off isn't counted, and a value the caller (or the input's default)
# sets is read into the step's shell. argus-ci's python-ci.yml names --cov-fail-under in a step every caller runs,
# gated in shell on cov-fail-under != 0 (the default), and runs mypy only when typecheck is on.
_UNKNOWN = object()  # an input whose value isn't known here: an expression, or one the workflow doesn't declare
_EXPR_RE = re.compile(r"^\s*\$\{\{(.*)\}\}\s*$", re.DOTALL)
_INPUT_RE = re.compile(r"^inputs\.([\w-]+)$")
_INPUT_REF_RE = re.compile(r"\$\{\{\s*inputs\.([\w-]+)\s*\}\}")
_LITERAL_RE = re.compile(r"^(?:'((?:[^']|'')*)'|(-?\d+(?:\.\d+)?)|(true|false|null))$")


def _declared_inputs(doc: dict[str, Any]) -> dict[str, Any]:
    """A reusable workflow's ``on.workflow_call.inputs``, or a composite action's ``inputs``."""
    on = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare ``on:`` key as True
    call = on.get("workflow_call") if isinstance(on, dict) else None
    got = call.get("inputs") if isinstance(call, dict) else doc.get("inputs") if "runs" in doc else None
    return got if isinstance(got, dict) else {}


def _called_only(doc: dict[str, Any]) -> bool:
    """Whether a workflow's only trigger is ``workflow_call``."""
    on = doc.get("on", doc.get(True))
    keys = [on] if isinstance(on, str) else list(on) if isinstance(on, (list, dict)) else []
    return keys == ["workflow_call"]


def _input_values(doc: dict[str, Any], given: Any) -> dict[str, Any]:
    """Each declared input's value: the caller's, else its default. An expression the caller passes is unknown.
    A value takes its input's type, as GitHub gives it: a composite action's inputs (no type) and a string input
    are strings, so ``lint: false`` reads as the truthy ``'false'``."""
    given = given if isinstance(given, dict) else {}
    out: dict[str, Any] = {}
    for name, spec in _declared_inputs(doc).items():
        spec = spec if isinstance(spec, dict) else {}
        v = given[name] if name in given else spec.get("default")
        kind = spec.get("type")
        if isinstance(v, str) and "${{" in v:
            v = _UNKNOWN
        elif kind == "boolean" and isinstance(v, str) and v.lower() in ("true", "false"):
            v = v.lower() == "true"
        elif kind == "number" and isinstance(v, str):
            try:
                v = float(v) if v.strip() else 0.0
            except ValueError:
                pass
        elif kind in (None, "string") and v is not None and not isinstance(v, str):
            v = _shell_value(v)
        out[str(name)] = v
    return out


def _gh_number(v: Any) -> float:
    if isinstance(v, bool):
        return float(v)
    if v is None or v == "":
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return float("nan")


def _gh_equal(a: Any, b: Any) -> bool:
    """GitHub's ``==``: strings compare ignoring case, anything else as numbers."""
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    return _gh_number(a) == _gh_number(b)


def _gate_off(cond: Any, inputs: dict[str, Any] | None) -> bool:
    """Whether an ``if:`` is surely false for these *inputs*: one of its ``&&`` terms reads ``inputs.X``,
    ``!inputs.X`` or ``inputs.X ==/!= <literal>`` and is false. Anything else may be true, so it counts."""
    if inputs is None or not isinstance(cond, str):
        return False
    m = _EXPR_RE.match(cond)
    expr = (m.group(1) if m else cond).strip()
    if "||" in expr:
        return False
    for term in (t.strip() for t in expr.split("&&")):
        bangs = len(term) - len(term.lstrip("!"))
        neg = bangs % 2 == 1  # ``!!inputs.X`` is ``inputs.X``
        name, op, lit = term.lstrip("!").strip(), "", None
        if not bangs and (cmp := re.match(r"^(inputs\.[\w-]+)\s*(==|!=)\s*(.+)$", term)):
            name, op = cmp.group(1), cmp.group(2)
            lm = _LITERAL_RE.match(cmp.group(3).strip())
            if not lm:
                continue
            lit = (lm.group(1).replace("''", "'") if lm.group(1) is not None
                   else float(lm.group(2)) if lm.group(2) is not None
                   else {"true": True, "false": False, "null": None}[lm.group(3)])
        im = _INPUT_RE.match(name)
        if not im or inputs.get(im.group(1), _UNKNOWN) is _UNKNOWN:
            continue
        v = inputs[im.group(1)]
        if op:
            true = _gh_equal(v, lit) == (op == "==")
        else:
            true = v not in (False, 0, "", None) if not isinstance(v, float) else v != 0.0
            true = not true if neg else true
        if not true:
            return True
    return False


def _shell_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return "" if v is None else str(v)


def _with_inputs(text: str, env: dict[str, Any], inputs: dict[str, Any] | None) -> str:
    """*text* with each known ``${{ inputs.X }}``, and each ``$NAME`` an env var maps straight from one, as its value."""
    if not inputs:
        return text

    def known(name: str) -> str | None:
        v = inputs.get(name, _UNKNOWN)
        return None if v is _UNKNOWN else _shell_value(v)

    env_vals: dict[str, str] = {}
    for var, val in env.items():
        m = _INPUT_REF_RE.fullmatch(val.strip()) if isinstance(val, str) else None
        if m and (got := known(m.group(1))) is not None and re.fullmatch(r"[A-Za-z_]\w*", str(var)):
            env_vals[str(var)] = got
    parts = [f"(?P<inp>{_INPUT_REF_RE.pattern})"]
    if env_vals:
        names = "|".join(re.escape(v) for v in sorted(env_vals, key=len, reverse=True))
        parts.append(rf"\$\{{(?P<eb>{names})\}}|\$(?P<eu>{names})\b")
    pattern = re.compile("|".join(parts))

    def repl(m: re.Match[str]) -> str:
        if m.group("inp") is not None:
            inner = _INPUT_REF_RE.fullmatch(m.group("inp"))
            got = known(inner.group(1)) if inner else None
            return got if got is not None else m.group(0)
        var = m.group("eb") or m.group("eu")
        return env_vals[var]

    return pattern.sub(repl, text)


_KNOWN_IF_RE = re.compile(r"""^\s*if\s+\[\[?\s+(["']?)([\w.-]*)\1\s+(==?|!=)\s+(["']?)([\w.-]*)\4\s+\]\]?\s*;\s*then\s*$""")
_IF_RE = re.compile(r"^\s*if\b")
_FI_RE = re.compile(r"^\s*fi\b")  # anchored like _IF_RE; applied with .match, never .search
_ELSE_RE, _ELIF_RE = re.compile(r"^\s*else\b(.*)$"), re.compile(r"^\s*elif\b")
# Semicolons inside quotes are not command separators, and ``#`` starts a comment only outside quotes.
_SHELL_QUOTED_RE = re.compile(r"'(?:[^']*)'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`")
_SHELL_COMMENT_RE = re.compile(r"(^|\s)#.*")


def _shell_commands(line: str) -> list[str]:
    """*line* split on ``;`` that are not inside quotes, with comments removed."""
    text = _SHELL_COMMENT_RE.sub(r"\1", _SHELL_QUOTED_RE.sub(" ", line))
    return text.split(";")


def _has_fi(line: str) -> bool:
    """A closing ``fi`` keyword, anchored the same way as ``if``: ``_FI_RE.match`` on a command, not a search
    through the raw line. ``echo "... fi"`` and ``x=$(fi_name)`` do not close the block."""
    return any(_FI_RE.match(part) for part in _shell_commands(line))


def _is_bare_fi(line: str) -> bool:
    """Closing-line check, same match as the depth count: a ``fi`` keyword and nothing after it."""
    m = _FI_RE.match(line)
    return m is not None and line[m.end():].strip() == ""


def _live_branches(script: str) -> str:
    """*script* with each ``if [ <value> =/!= <value> ]; then`` both of whose sides are plain text cut to the branch
    that runs (#951): argus-ci's test step reads ``if [ "0" != 0 ]`` once its caller's input is in it, and its dead
    branch is the one that measures coverage. One this can't read for sure (an ``elif``, code on the ``else`` line,
    no ``fi``, a heredoc in the script) is left whole."""
    if "<<" in script:
        return script
    out, rest = [], script.split("\n")
    while rest:
        line = rest.pop(0)
        m = _KNOWN_IF_RE.match(line)
        if not m:
            out.append(line)
            continue
        depth, split, end = 1, None, None
        for i, x in enumerate(rest):
            if depth == 1 and (_ELIF_RE.match(x) or ((e := _ELSE_RE.match(x)) and (split is not None or e.group(1).strip()))):
                break
            if depth == 1 and _ELSE_RE.match(x):
                split = i
            depth += bool(_IF_RE.match(x)) - bool(_has_fi(x))
            if depth == 0:
                end = i
                break
        if end is None or not _is_bare_fi(rest[end]):
            out.append(line)
            continue
        cut = end if split is None else split
        runs = (m.group(2) == m.group(5)) == (m.group(3) != "!=")
        rest = (rest[:cut] if runs else rest[cut + 1:end]) + rest[end + 1:]
    return "\n".join(out)


def read_ci(tree: Tree, ctx: Ctx, depth: int = 2) -> CI:
    ci = CI([], [], [], [])
    seen: set[tuple[int, str, str]] = set()
    own_workflow_limit = 32

    def strings(v: Any) -> Iterable[str]:
        if isinstance(v, str):
            yield v
        elif isinstance(v, dict):
            for x in v.values():
                yield from strings(x)
        elif isinstance(v, list):
            for x in v:
                yield from strings(x)

    def given(with_: Any, inputs: dict[str, Any] | None) -> dict[str, Any]:
        """A caller's ``with:``, its own ``${{ inputs.X }}`` read from the caller's inputs."""
        if not isinstance(with_, dict):
            return {}
        return {k: _with_inputs(v, {}, inputs) if isinstance(v, str) else v for k, v in with_.items()}

    def follow(ref: str, src: Tree, level: int, with_: dict[str, Any], own_depth: int) -> None:
        ci.uses.append(ref)
        if level >= depth:
            return
        try:
            got = _resolve_uses(ref, src, ctx)
        except Unreadable as exc:
            ci.unread.append(f"uses {ref}: {exc}")
            return
        if got is not None:
            # The repo's own reusable workflow is read in place of its caller, as it was before callers' inputs
            # were read (#932), so it costs no level: an action it uses is still read. It still needs a separate
            # bound because its inputs can change on every hop and defeat ``seen``.
            own = ref.startswith("./") and re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", got[1])
            if own and own_depth >= own_workflow_limit:
                ci.unread.append(f"uses {ref}: own workflow call depth exceeds {own_workflow_limit}")
                return
            walk(got[0], got[1], level if own else level + 1, with_, own_depth + 1 if own else own_depth)

    def walk(src: Tree, path: str, level: int, with_: dict[str, Any] | None = None, own_depth: int = 0) -> None:
        # The same workflow called with other inputs runs other steps.
        key = (id(src), path, repr(sorted((str(k), repr(v)) for k, v in (with_ or {}).items())) if with_ is not None else "")
        if key in seen:
            return
        seen.add(key)
        try:
            doc = _yaml(src.text(path))
        except Unreadable as exc:
            ci.unread.append(str(exc))
            return
        if not isinstance(doc, dict):
            ci.unread.append(f"{path}: not a workflow")
            return
        # A repo's own workflow (level 0) gets its inputs from a dispatch or a call this can't see: none is known.
        inputs = _input_values(doc, with_) if with_ is not None else None
        top_env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
        steps: list[tuple[Any, dict[str, Any]]] = []
        for job in (doc.get("jobs") or {}).values() if isinstance(doc.get("jobs"), dict) else []:
            if not isinstance(job, dict) or _gate_off(job.get("if"), inputs):
                continue
            if isinstance(job.get("uses"), str):
                w = given(job.get("with"), inputs)
                ci.commands.extend(strings(w))
                follow(job["uses"], src, level, w, own_depth)
            env = {**top_env, **(job.get("env") if isinstance(job.get("env"), dict) else {})}
            if isinstance(job.get("steps"), list):
                steps += [(st, env) for st in job["steps"]]
        runs = doc.get("runs")
        if isinstance(runs, dict) and isinstance(runs.get("steps"), list):  # a composite action
            steps += [(st, top_env) for st in runs["steps"]]
        for st, env in steps:
            if not isinstance(st, dict) or _gate_off(st.get("if"), inputs):
                continue
            if isinstance(st.get("run"), str):
                step_env = {**env, **(st.get("env") if isinstance(st.get("env"), dict) else {})}
                ci.commands.append(_live_branches(_with_inputs(st["run"], step_env, inputs)))
            if isinstance(st.get("uses"), str):
                follow(st["uses"], src, level, given(st.get("with"), inputs), own_depth)

    called: list[str] = []
    for f in sorted(tree.files):
        if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f):
            try:
                text = tree.text(f)
            except Unreadable as exc:
                ci.unread.append(str(exc))
                continue
            try:
                doc = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                # GitHub can't parse it either, so it runs nothing: CI is broken, not unknowable (ci_green).
                ci.invalid.append(f"{f}: invalid YAML ({str(exc).splitlines()[0][:80]})")
                doc = None
            ci.workflows.append((f, str(doc.get("name") or "") if isinstance(doc, dict) else ""))
            if isinstance(doc, dict) and _called_only(doc):
                called.append(f)
            else:
                walk(tree, f, 0)
    # A workflow that runs only when called: read it as its own workflows call it, with their inputs. Only one
    # nothing here calls (another repo's call, which this can't see) is read with no inputs known.
    for f in called:
        if not any(k[:2] == (id(tree), f) for k in seen):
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


# ── CI as a guard: a type checker, a coverage threshold, green on dev (#545) ──

# typecheck/check.py is argus-ci's mypy runner (python-ci.yml's Type check step runs it as "$check", never as mypy).
TYPE_CMD_RE = re.compile(r"\b(mypy|basedpyright|pyright|ty\s+check|pytype|pyre\s+check|vue-tsc|svelte-check|tsc"
                         r"|typecheck/check\.py"
                         r"|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:typecheck|type-check|check-types|tsc)"
                         r"|make\s+(?:typecheck|type-check))\b")
# A step that installs a tool names it without running it (``pip install mypy``).
_INSTALL_RE = re.compile(r"^\s*(?:sudo\s+)?(?:python3?\s+-m\s+)?(?:pip3?|uv\s+pip|uv\s+tool|uv|pipx|poetry|npm|pnpm"
                         r"|yarn|bun)\s+(?:install|add|sync|i|ci)\b")
_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n")
_PY_RE = re.compile(r"\.pyi?$")
_TS_RE = re.compile(r"\.(?:ts|tsx|mts|cts)$")
_CODE_RE = re.compile(r"\.(?:pyi?|[cm]?[jt]sx?|go|rs)$")


def _run_segments(ci: CI) -> list[str]:
    """CI commands cut at ``&&``, ``;`` and newlines, comments and install steps left out."""
    out = []
    for c in ci.commands:
        for seg in _SEGMENT_SPLIT.split(_SHELL_COMMENT_RE.sub("", c)):
            if seg.strip() and not _INSTALL_RE.match(seg):
                out.append(seg)
    return out


def check_ci_type_check(tree: Tree, ctx: Ctx) -> Result:
    own = _own(tree.files)
    if not any(_PY_RE.search(f) or _TS_RE.search(f) for f in own):
        return Result(PASS, "no Python or TypeScript to type-check")
    ci = _ci(tree, ctx)
    segs = _run_segments(ci)
    for seg in segs:
        if m := TYPE_CMD_RE.search(seg):
            return Result(PASS, f"CI runs {m.group(1)}")
    if ci.unread:
        return Result(UNKNOWN, "; ".join(ci.unread[:3]))
    if not ci.workflows:
        return Result(FAIL, "no CI workflows")
    if any(_PYTEST_RE.search(s) for s in segs):
        # A type checker run from inside the test suite (this repo's tests/test_typecheck.py calls mypy.api).
        ev = _Any()
        for f in _own(tree.files):
            if f.endswith(".py") and _TEST_FILE_RE.search(f) and _TYPECHECK_TEST_NAME.search(PurePosixPath(f).name):
                text = ev.read(tree, f)
                if text is not None and (m := _TYPECHECK_CALL_RE.search(text)):
                    return Result(PASS, f"CI's pytest runs {f}, which calls {m.group(1) or m.group(2)}")
        if ev.unread:
            return Result(UNKNOWN, "; ".join(ev.unread[:3]))
        # Configured and the suite runs in CI: a test elsewhere may run it, which this can't rule out.
        if _config_check(tree, _TYPE_FILES, ("tool.mypy", "mypy", "tool.pyright", "tool.ty"), (), "").status != FAIL:
            return Result(UNKNOWN, "a type checker is configured and CI runs pytest, but no CI step or "
                                   "type-check test was found to run it")
    return Result(FAIL, "no CI step runs a type checker (mypy, pyright, ty, tsc)")


_PYTEST_RE = re.compile(r"\b(pytest|py\.test|tox|nox)\b")
_TYPECHECK_TEST_NAME = re.compile(
    r"(?<![A-Za-z])(type[-_]?check(?:s|ers?|ing)?|typing|mypy|pyright)(?![A-Za-z])",
    re.IGNORECASE,
)
_TYPECHECK_CALL_RE = re.compile(r"\b(mypy\.api|from\s+mypy\b|import\s+mypy\b|pyright)\b|[\"'](mypy|pyright)[\"']")


# A threshold on the command line: the run fails under it.
COV_FLAG_RE = re.compile(r"(--cov-fail-under|--fail-under(?:-lines|-regions|-functions)?|--check-coverage"
                         r"|--coverage\.thresholds)\b")
# A run that measures coverage, so a threshold in config applies to it.
COV_RUN_RE = re.compile(r"(--cov\b|\bcoverage\s+(?:run|report|xml|json|lcov)\b|--coverage\b|\bc8\b|\bnyc\b"
                        r"|\btarpaulin\b|\bllvm-cov\b|-coverprofile\b)")
# The value a command-line threshold names: 0 fails nothing, so it is no threshold.
# vitest names a metric after the flag: --coverage.thresholds.lines=0.
_COV_VALUE_RE = re.compile(r"(?:\.\w+)*(?:=|\s+)['\"]?(\d+(?:\.\d+)?)['\"]?(?!\S)")
_FAIL_UNDER_RE = re.compile(r"^\s*fail_under\s*=\s*['\"]?(\d+(?:\.\d+)?)", re.MULTILINE)
_ADDOPTS_COV_RE = re.compile(r"--cov-fail-under[= ]\s*['\"]?(\d+)")
_JS_THRESHOLD_RE = re.compile(r"\b(coverageThreshold|thresholds|check-coverage|checkCoverage)\b")
_JS_COLLECT_RE = re.compile(r"\b(collectCoverage\s*[:=]\s*true|\"collectCoverage\"\s*:\s*true"
                            r"|coverage\s*:\s*\{(?:[^{}]|\{[^{}]*\})*?\benabled\s*:\s*true)")
_JS_COV_CONFIGS = re.compile(r"(^|/)(jest|vitest|vite)\.config\.[cm]?[jt]s$|(^|/)\.(nycrc|c8rc)(\.json|\.ya?ml)?$")


def _coverage_config(tree: Tree, ev: _Any) -> tuple[str, bool, bool]:
    """A threshold set in config: (where, whether its run measures coverage by itself, whether pytest runs it)."""
    for f in _own(tree.files):
        name = PurePosixPath(f).name
        if name in ("pyproject.toml", "setup.cfg", "tox.ini", ".coveragerc", "pytest.ini"):
            text = ev.read(tree, f)
            if text is None:
                continue
            if (m := _ADDOPTS_COV_RE.search(text)) and int(m.group(1)) > 0:
                return f"{f} (pytest --cov-fail-under={m.group(1)})", True, True
            if (m := _FAIL_UNDER_RE.search(text)) and float(m.group(1)) > 0:
                return f"{f} (fail_under = {m.group(1)})", False, False
        elif name == "package.json" or _JS_COV_CONFIGS.search(f):
            text = ev.read(tree, f)
            if text is None:
                continue
            if name == "package.json":
                try:
                    pkg = json.loads(text)
                except ValueError:
                    ev.unread.append(f"{f}: not JSON")
                    continue
                jest = pkg.get("jest") if isinstance(pkg, dict) else None
                if isinstance(jest, dict) and jest.get("coverageThreshold"):
                    return f"{f} (jest coverageThreshold)", bool(jest.get("collectCoverage")), False
                continue
            if _JS_THRESHOLD_RE.search(text):
                return f"{f} (coverage threshold)", bool(_JS_COLLECT_RE.search(text)), False
    return "", False, False


def check_coverage_threshold(tree: Tree, ctx: Ctx) -> Result:
    if not any(_CODE_RE.search(f) for f in _own(tree.files)):
        return Result(PASS, "no code a coverage tool measures")
    ci = _ci(tree, ctx)
    segs = _run_segments(ci)
    for seg in segs:
        for m in COV_FLAG_RE.finditer(seg):
            if (v := _COV_VALUE_RE.match(seg, m.end())) and float(v.group(1)) == 0:
                continue
            return Result(PASS, f"CI runs with {m.group(1).split()[0]}")
    if any("go-test-coverage" in u for u in ci.uses):
        return Result(PASS, "CI uses go-test-coverage")
    ev = _Any()
    where, by_itself, via_pytest = _coverage_config(tree, ev)
    if where:
        runs_cov = any(COV_RUN_RE.search(s) for s in segs)
        runs_pytest = any(re.search(r"\b(pytest|py\.test|tox|nox)\b", s) for s in segs)
        if runs_cov or (via_pytest and runs_pytest) or (by_itself and any(TEST_CMD_RE.search(s) for s in segs)):
            return Result(PASS, f"threshold in {where}, and CI measures coverage")
    if ci.unread or ev.unread:
        return Result(UNKNOWN, "; ".join((ci.unread + ev.unread)[:3]))
    if not ci.workflows:
        return Result(FAIL, "no CI workflows")
    if where:
        return Result(FAIL, f"a threshold in {where}, but no CI step measures coverage")
    return Result(FAIL, "no coverage threshold that fails CI (pytest --cov-fail-under, fail_under, "
                        "coverageThreshold, vitest thresholds)")


CiStatus = Callable[[str, str], Result]


def check_ci_green(tree: Tree, ctx: Ctx) -> Result:
    """GitHub's check rollup on the commit the other checks read (the mirror's ``origin/dev``). Anything but
    a rollup that reads success or failure is unknown, never green."""
    ci = _ci(tree, ctx)
    if not ci.workflows:
        return Result(UNKNOWN, "; ".join(ci.unread[:3])) if ci.unread else Result(FAIL, "no CI workflows")
    if ci.invalid:  # GitHub runs nothing from it, and a rollup of the workflows that did run can read green
        return Result(FAIL, "a workflow on dev isn't valid YAML, so it doesn't run: " + "; ".join(ci.invalid[:3]))
    if ctx.ci_status is None:
        return Result(UNKNOWN, "CI state on dev not read (no GitHub access configured)")
    try:
        r = ctx.ci_status(ctx.repo, tree.sha)
    except Exception as exc:  # noqa: BLE001 — anything that stops the read leaves CI unknown, never green
        return Result(UNKNOWN, f"CI state on dev not read: {type(exc).__name__}: {exc}"[:300])
    if not isinstance(r, Result) or r.status not in (PASS, FAIL, UNKNOWN):
        return Result(UNKNOWN, "CI state on dev not read: an unexpected answer")
    return r


def github_ci_status(mirrors_path: str | Path | None = None, *, token: str | None = None,
                     graphql: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None) -> CiStatus:
    """A :data:`CiStatus` reading GitHub's ``statusCheckRollup`` with the API's token (``auditor.github_auth``).
    No token, no GitHub remote, an error or a rollup still pending is unknown."""
    from auditor.github_auth import github_token

    tok = github_token() if token is None else token
    try:
        from auditor.merge_poll import list_poll_targets

        slugs = dict(list_poll_targets(mirrors_path))
    except Exception as exc:  # noqa: BLE001 — no slugs: every repo's CI state is unknown, with the reason
        logger.info("readiness: no GitHub slugs: %s", exc)
        slugs = {}
    call = graphql
    if call is None and tok:
        from auditor.pr_intel import github_graphql

        call = github_graphql(tok)

    def status(repo: str, sha: str) -> Result:
        slug = slugs.get(repo, "")
        if not slug:
            return Result(UNKNOWN, "no GitHub remote for this repo in the mirror config")
        if call is None:
            return Result(UNKNOWN, "no GitHub token (GITHUB_TOKEN / GH_TOKEN): CI state on dev not read")
        if len(errors) >= _GITHUB_MAX_ERRORS:  # GitHub is down or refusing: don't wait out a timeout per repo
            return Result(UNKNOWN, f"CI state on dev not read: GitHub failed {len(errors)} times this run "
                                   f"({errors[-1]})")
        owner, name = slug.split("/", 1)
        try:
            data = call(_ROLLUP_QUERY, {"owner": owner, "name": name, "sha": sha})
            return rollup_result(((data or {}).get("repository") or {}).get("object"), sha)
        except Exception as exc:  # noqa: BLE001 — any failure leaves CI unknown, never green; counted for the breaker
            errors.append(f"{type(exc).__name__}: {exc}"[:200])
            return Result(UNKNOWN, f"CI state on dev not read: {errors[-1]}")

    errors: list[str] = []
    return status


_GITHUB_MAX_ERRORS = 3  # failed GitHub calls in one run before the rest of the run stops asking


_ROLLUP_QUERY = """
query($owner: String!, $name: String!, $sha: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    object(oid: $sha) { ... on Commit { statusCheckRollup { state
      contexts(first: 100) { pageInfo { hasNextPage } nodes {
        __typename
        ... on CheckRun { name conclusion status """ + check_runs.RUN_FIELDS + """ }
        ... on StatusContext { context state }
      } }
    } } }
  }
}
"""
ROLLUP_QUERY = _ROLLUP_QUERY  # the merge route (auditor/server_merge.py) reads a PR head's rollup with it


def rollup_result(obj: Any, sha: str, where: str = "dev") -> Result:
    """Green only on a rollup that reads SUCCESS; red on FAILURE or ERROR, naming the failed checks. A
    cancelled run a later one replaced doesn't count (``check_runs``). *where* names the commit in the detail: dev's
    tip for readiness, a PR's head for the merge route."""
    short = sha[:12]
    if not isinstance(obj, dict):
        return Result(UNKNOWN, f"GitHub doesn't have {where}'s commit {short}")
    rollup = obj.get("statusCheckRollup")
    if not isinstance(rollup, dict):
        return Result(UNKNOWN, f"no CI ran on {where}'s commit {short}")
    state = check_runs.rollup_state(rollup)
    if state == "SUCCESS":
        return Result(PASS, f"CI green on {where} ({short})")
    if state in ("FAILURE", "ERROR"):
        nodes = ((rollup.get("contexts") or {}).get("nodes") or [])
        red = sorted({check_runs.label(n) or "?" for n in check_runs.current(nodes) if check_runs.is_red(n)})
        return Result(FAIL, f"CI red on {where} ({short}): " + (", ".join(red[:8]) or state.lower()))
    return Result(UNKNOWN, f"CI on {where} ({short}) is {state.lower() or 'not reported'}")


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


def check_doc_refs(tree: Tree, ctx: Ctx) -> Result:
    """What the agent docs name that isn't on dev (``auditor/doc_refs.py``)."""
    got = doc_refs.assess(tree, ctx.repo, ctx.mirrors)
    if not got["docs"]:
        return Result(FAIL, "no AGENTS.md or CLAUDE.md")
    if got["dead"]:
        shown = ", ".join(f"{r['doc']}:{r['line']} `{r['text']}`" for r in got["dead"][:4])
        return Result(FAIL, f"{len(got['dead'])} of {got['judged']} references name nothing on dev: {shown}")
    if got["unread"]:
        return Result(UNKNOWN, "; ".join(got["unread"][:3]))
    return Result(PASS, f"{got['judged']} reference(s) resolve")


def check_setup_command(tree: Tree, ctx: Ctx) -> Result:
    return _doc_command(tree, ctx, SETUP_CMD_RE, "setup")


def check_test_command(tree: Tree, ctx: Ctx) -> Result:
    return _doc_command(tree, ctx, TEST_CMD_RE, "test")


# ── guards ───────────────────────────────────────────────────────────────────

_PYTHON_EXE_RE = re.compile(r"^(?:.*/)?python(?:3(?:\.\d+)?)?$")
_SHELL_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_SEP = frozenset({"&&", "||", ";", "|", "&"})
# `uv|poetry|pdm run` options that take the next word as their value
_RUN_VALUE_OPTS = frozenset({
    "--python", "-p", "--directory", "-C", "--project", "-P", "--with", "--with-requirements", "--with-editable", "--extra",
    "--group", "--only-group", "--no-group", "--package", "--env-file", "--index", "--default-index", "--index-url",
    "-i", "--extra-index-url", "--find-links", "-f", "--cache-dir", "--config-file"})
_SHELL_PREFIX = frozenset({"env", "exec", "then", "else", "do", "elif", "!", "time", "command"})


def _is_suite_rules_script(arg: str) -> bool:
    cleaned = arg.strip().strip("\"'")
    return cleaned == "suite-rules/check.py" or cleaned.endswith("/suite-rules/check.py")


def _runs_suite_rules_check(cmd: str) -> bool:
    """True when shell *cmd* actually invokes ``suite-rules/check.py`` (ignoring comments and echo)."""
    import shlex

    joined = cmd.replace("\\\n", " ")
    for raw_line in joined.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            continue
        segments: list[list[str]] = [[]]
        for tok in tokens:
            if tok in _SHELL_SEP:
                if segments[-1]:
                    segments.append([])
            else:
                segments[-1].append(tok)
        for seg in segments:
            i = 0
            while i < len(seg) and (_SHELL_ASSIGN_RE.match(seg[i]) or seg[i] in _SHELL_PREFIX):
                i += 1
            if i >= len(seg):
                continue
            exe = seg[i]
            rest = seg[i + 1:]
            if _is_suite_rules_script(exe):
                return True
            if exe in {"uv", "poetry", "pdm"} and len(rest) >= 2 and rest[0] == "run":
                j = 1
                while j < len(rest) and rest[j].startswith("-"):
                    j += 2 if rest[j] in _RUN_VALUE_OPTS else 1
                if j < len(rest):
                    exe, rest = rest[j], rest[j + 1:]
                    if _is_suite_rules_script(exe):
                        return True
            if _PYTHON_EXE_RE.match(exe):
                j = 0
                while j < len(rest) and rest[j].startswith("-"):
                    if rest[j] == "-" or rest[j].startswith(("-c", "-m")):
                        j = len(rest)
                        break
                    if rest[j] in {"-W", "-X"}:
                        j += 2
                    else:
                        j += 1
                if j < len(rest) and _is_suite_rules_script(rest[j]):
                    return True
    return False


def check_suite_rules_ci(tree: Tree, ctx: Ctx) -> Result:
    ci = _ci(tree, ctx)
    for u in ci.uses:
        if "suite-rules" in u.split("@")[0]:
            return Result(PASS, f"CI uses {u}")
    for c in ci.commands:
        if _runs_suite_rules_check(c):
            return Result(PASS, "CI runs suite-rules/check.py")
    if ci.unread:
        return Result(UNKNOWN, "; ".join(ci.unread[:3]))
    return Result(FAIL, "CI doesn't run argus-ci's suite rules")


_PY_LOCKS = ("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock", "pylock.toml")
_NODE_LOCKS = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock")
_REQ_RE = re.compile(r"(^|/)requirements[\w.-]*\.txt$")
_DIRECT_REF = re.compile(r"[A-Za-z0-9][\w.-]*(\[[^\]]*\])?\s*@\s*\S")  # PEP 508: name[extras] @ url


_INCLUDE = re.compile(r"^(?:-r|--requirement)(?:\s*=\s*|\s*)(\S+)")  # -r f, -rf, --requirement=f


def _requirement_line_pinned(line: str) -> bool:
    """A direct URL, or exactly one ``==``/``===`` whose version has no wildcard.

    ``pkg==1.*`` and ``pkg>=1.0,==1.*`` contain ``==`` but are ranges. Parse the requirement
    (``packaging.requirements.Requirement``) instead of searching the line."""
    if _DIRECT_REF.match(line):
        return True
    # a trailing continuation and pip options (``--hash``) are not part of the specifier
    spec = re.split(r"\s--", line.rstrip("\\").strip(), maxsplit=1)[0].strip()
    try:
        parsed = Requirement(spec)
    except (InvalidRequirement, InvalidSpecifier):
        return False
    if parsed.url:
        return True
    specs = list(parsed.specifier)
    if len(specs) != 1:
        return False
    one = specs[0]
    return one.operator in ("==", "===") and "*" not in one.version and "*" not in spec


def _requirements_pinned(text: str, include: Callable[[str], bool] | None = None) -> bool:
    """Every requirement is one ``==`` or ``===`` of a version with no wildcard, or ``@`` a URL (options such
    as ``--hash`` aside). A ``-r`` include pulls requirements in: it counts only when *include* says that file
    is pinned, so without one it is not."""
    reqs = [ln.split(" #")[0].strip() for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    reqs = [r.split(";", 1)[0].strip() for r in reqs if r]  # an environment marker aside
    included = [m.group(1) for r in reqs if (m := _INCLUDE.match(r))]
    reqs = [r for r in reqs if not r.startswith("-")]
    if not all(include is not None and include(f) for f in included):
        return False
    return bool(reqs or included) and all(_requirement_line_pinned(r) for r in reqs)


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


# How a lock says "this package is the directory …": uv's source keys, poetry's ``url``, pdm's and Pipfile's ``path``.
_LOCK_PATH_KEY = r"""(?<![\w-])(?:editable|virtual|directory|path|url)["']?\s*[:=]\s*"""


def check_deps_pinned(tree: Tree, ctx: Ctx) -> Result:
    files = _own(tree.files)
    dirs_with = lambda names: {str(PurePosixPath(f).parent) for f in files if PurePosixPath(f).name in names}

    def locked(d: str, locks: set[str]) -> bool:
        p = PurePosixPath(d)
        return any(str(q) in locks for q in (p, *p.parents))

    def py_locked(d: str) -> bool:
        """A Python lock beside *d*'s manifest, or one above it that has *d* as a path: a workspace member or a path
        dependency. Any other lock above holds what another project installs, even one that uses *d*'s name for a
        package, an extra or a group. Raises :class:`Unreadable` when only an unread lock might name it."""
        p, unread = PurePosixPath(d), None
        for q in (p, *p.parents):
            for f in (str(q / name) for name in _PY_LOCKS if tree.has(str(q / name))):
                if q == p:
                    return True
                try:
                    if re.search(_LOCK_PATH_KEY + rf"""["'](?:\./)?{re.escape(str(p.relative_to(q)))}/?["']""", tree.text(f)):
                        return True
                except Unreadable as exc:
                    unread = unread or exc
        if unread:
            raise unread
        return False

    node_locks = dirs_with(_NODE_LOCKS)
    py_projects = dirs_with({"pyproject.toml", "setup.py", "setup.cfg"}) | {str(PurePosixPath(f).parent)
                                                                             for f in files if _REQ_RE.search(f)}
    node_projects = dirs_with({"package.json"})
    unpinned, unread, n = [], [], 0
    for d in sorted(py_projects):
        n += 1
        reqs = [f for f in files if _REQ_RE.search(f) and str(PurePosixPath(f).parent) == d]
        try:
            pinned = bool(reqs) and all(_requirements_file_pinned(tree, r) for r in reqs) or py_locked(d)
        except Unreadable as exc:
            unread.append(str(exc))
            continue
        if not pinned:
            unpinned.append(f"{d}/ (python)" if d != "." else "./ (python)")
    for d in sorted(node_projects):
        n += 1
        if not locked(d, node_locks):
            unpinned.append(f"{d}/ (npm)" if d != "." else "./ (npm)")
    # each Terraform root needs its own lock (or one above it); a module (under a modules/ dir) is locked by its root
    tf_locks = dirs_with({".terraform.lock.hcl"})
    for d in sorted({str(PurePosixPath(f).parent) for f in files if f.endswith(".tf")}):
        if "modules" in PurePosixPath(d).parts:
            continue
        n += 1
        if not locked(d, tf_locks):
            unpinned.append(f"{d}/ (terraform)" if d != "." else "./ (terraform)")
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
    for u in ci.uses:  # argus-ci's reusable workflow, called from a job in any workflow
        if _BRANCH_RULE_RE.search(PurePosixPath(u.partition("@")[0]).name):
            return Result(PASS, f"CI uses {u}")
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
    Check("doc_refs", 3, "agent docs name what is on dev", check_doc_refs,
          every_days="readiness.doc_refs_interval_days", scored=False),
    Check("suite_rules_ci", 4, "suite rules in CI", check_suite_rules_ci),
    Check("deps_pinned", 4, "dependencies pinned", check_deps_pinned),
    Check("branch_rules", 4, "branch rules checked", check_branch_rules),
    Check("ci_green", 4, "CI green on dev", check_ci_green),
    Check("ci_type_check", 4, "CI runs a type checker", check_ci_type_check),
    Check("coverage_threshold", 4, "CI enforces a coverage threshold", check_coverage_threshold),
)


# ── levels ───────────────────────────────────────────────────────────────────

def run_check(c: Check, tree: Tree, ctx: Ctx) -> Result:
    """One check on *tree*: unknown when something it reads can't be read, or it crashes."""
    try:
        return c.fn(tree, ctx)
    except Unreadable as exc:
        return Result(UNKNOWN, str(exc)[:300])
    except Exception as exc:
        logger.warning("readiness check %s crashed on %s", c.id, ctx.repo, exc_info=True)
        return Result(UNKNOWN, f"check crashed: {type(exc).__name__}: {exc}"[:300])


def run_checks(tree: Tree, ctx: Ctx) -> list[dict[str, Any]]:
    out = []
    for c in CHECKS:
        if c.id in ctx.carried:
            # status, detail and checked_at stay as read; id, level, label and whether a level counts it
            # are today's check, not the old report's (a cadence can be days, and CHECKS may have moved)
            old = ctx.carried[c.id]
            kept = {**{k: v for k, v in old.items() if k not in ("scored", "level", "label")},
                    "id": c.id, "level": c.level, "label": c.label}
            out.append(kept if c.scored else {**kept, "scored": False})
            continue
        r = run_check(c, tree, ctx)
        got = {"id": c.id, "level": c.level, "label": c.label, "status": r.status, "detail": r.detail[:300]}
        if not c.scored:
            got["scored"] = False
        if c.every_days:
            got["checked_at"] = datetime.now(UTC).isoformat()
        out.append(got)
    return out


def carried_checks(prev: dict[str, Any] | None, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """The checks of a repo's last result (*prev*) that passed within their cadence: not read again yet."""
    from auditor import limits

    now = now or datetime.now(UTC)
    last = {c.get("id"): c for c in (prev or {}).get("checks") or [] if isinstance(c, dict)}
    out = {}
    for c in CHECKS:
        old = last.get(c.id)
        if not c.every_days or not old or old.get("status") != PASS:
            continue
        try:
            age = (now - datetime.fromisoformat(str(old.get("checked_at")))).total_seconds() / 86400
        except (TypeError, ValueError):
            continue
        if 0 <= age < limits.number(c.every_days):
            out[c.id] = old
    return out


def level_of(checks: list[dict[str, Any]], threshold: float = THRESHOLD) -> dict[str, Any]:
    """The highest level whose own checks pass at *threshold*, with every level below it reached. An unknown
    check counts both ways: when it could flip a level's verdict, the repo's level is unknown."""
    level = 0
    by_level = []
    for n, name in LEVELS:
        mine = [c for c in checks if c["level"] == n and c.get("scored", True)]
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
            "next_level": [c for c in checks if c["level"] == nxt and c["status"] != PASS and c.get("scored", True)],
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


def _comparison_level(level: Any) -> str:
    """``'0'``..``'4'``, or ``'unknown'`` when missing, not an integral level, or outside 0–4.

    ``compare`` only emits those keys. Keying on ``str(level)`` dropped a 5, a -1, a float ``2.0``
    (key ``'2.0'``) and a non-numeric string, and their resolved/waived/unverified counts with them.
    ``2`` and ``2.0`` are the same level; anything else that isn't 0–4 counts as unknown, not as gone.
    """
    if isinstance(level, bool) or level is None:
        return "unknown"
    try:
        n = int(level)
    except (TypeError, ValueError, OverflowError):  # OverflowError: json.loads accepts Infinity/-Infinity
        return "unknown"
    if isinstance(level, float) and not level.is_integer():
        return "unknown"
    if n not in LEVEL_NAMES:
        return "unknown"
    return str(n)


def compare(repos: dict[str, dict[str, Any]], outcomes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Level beside waived and unverified rates, per level (repos pooled), with sample sizes."""
    groups: dict[str, dict[str, Any]] = {}
    for name, r in repos.items():
        key = _comparison_level(r.get("level"))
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
        repos: list[str] | None = None, write: bool = True, ci_status: CiStatus | None = None) -> dict[str, Any]:
    """Assess every scanned repo's mirror (or *repos*; the others keep their last result) and write the report.
    *ci_status* reads CI's state on dev (default: GitHub, :func:`github_ci_status`)."""
    from auditor.test_env_readiness import load_report as load_test_env
    from auditor.trust_metrics import load_packs

    out = _output_dir(output_dir)
    paths, aliases = _mirrors_config(mirrors_path)
    if unknown := sorted(set(repos or ()) - set(paths)):
        raise ValueError(f"no mirror configured for: {', '.join(unknown)}")
    mirrors = Mirrors(paths, aliases)
    if ci_status is None:
        ci_status = github_ci_status(mirrors_path)
    test_env = load_test_env(out)
    last = (load_report(out) or {}).get("repos") or {}
    prev = last if repos else {}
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
        carried = {} if repos else carried_checks(last.get(name))
        results[name] = assess(name, tree, Ctx(name, mirrors, test_env, ci_status=ci_status, carried=carried))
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
        "report_only": ("not read by autonomy or any gate (#164); its failed checks open readiness packs, "
                        "and a passing check resolves its own (auditor/readiness_packs.py, #545)"),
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
        level = r.get("level")
        k = str(level) if level is not None else "unknown"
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


# ── CI as a merge signal ─────────────────────────────────────────────────────

MERGE_SIGNAL_CHECKS = ("ci_tests", "ci_green")
# Hours generated_at may sit ahead of now and still count as fresh. Further ahead is unreadable: a future
# timestamp makes age negative, so the max-age check never fires and the report never goes stale.
MERGE_SIGNAL_FUTURE_SKEW_H = 1.0


@dataclass(frozen=True)
class MergeSignal:
    """Whether a repo's CI counts as a merge signal, and why not when it doesn't. Truthy only when it does."""

    ok: bool
    reason: str
    dev_sha: str = ""

    def __bool__(self) -> bool:
        return self.ok


def merge_signal(result: dict[str, Any] | None) -> MergeSignal:
    """:func:`ci_merge_signal` on one repo's readiness result: every check in :data:`MERGE_SIGNAL_CHECKS`
    passed (CI exists, runs the tests, and is green on dev). An unknown or missing check is a no."""
    if not isinstance(result, dict) or not result.get("checks"):
        reason = result.get("reason") if isinstance(result, dict) else None
        return MergeSignal(False, str(reason or "no readiness result for this repo"))
    by_id = {c.get("id"): c for c in result["checks"] if isinstance(c, dict)}
    sha = str(result.get("dev_sha") or "")
    for cid in MERGE_SIGNAL_CHECKS:
        c = by_id.get(cid)
        if c is None:
            return MergeSignal(False, f"{cid}: not in the readiness result", sha)
        if c.get("status") != PASS:
            return MergeSignal(False, f"{cid}: {c.get('status')}: {str(c.get('detail') or '')[:200]}", sha)
    return MergeSignal(True, "CI runs the tests and is green on dev", sha)


def ci_merge_signal(repo: str, output_dir: str | Path | None = None, *,
                    now: datetime | None = None) -> MergeSignal:
    """Does *repo*'s CI count as a merge signal? Yes only when the latest readiness report, no older than
    ``readiness.merge_signal_max_age_hours`` and not more than :data:`MERGE_SIGNAL_FUTURE_SKEW_H` ahead of now,
    has CI running the tests and green on dev. A missing, stale, future-dated or unreadable report, or an
    unknown check, is a no with the reason. Reads the report; never raises."""
    from auditor import limits

    rep = load_report(_output_dir(output_dir))
    if rep is None:
        return MergeSignal(False, "no readiness report (ai-audit readiness)")
    try:
        at = datetime.fromisoformat(str(rep.get("generated_at") or ""))
        at = at if at.tzinfo else at.replace(tzinfo=UTC)
    except ValueError:
        return MergeSignal(False, "the readiness report has no readable generated_at")
    now = now or datetime.now(UTC)
    now = now if now.tzinfo else now.replace(tzinfo=UTC)
    age_h = (now - at).total_seconds() / 3600
    if age_h < -MERGE_SIGNAL_FUTURE_SKEW_H:
        return MergeSignal(False, f"the readiness report is {-age_h:.1f}h ahead of now "
                                   f"(over {MERGE_SIGNAL_FUTURE_SKEW_H:g}h of clock skew)")
    max_age = limits.number("readiness.merge_signal_max_age_hours")
    if age_h > max_age:
        return MergeSignal(False, f"the readiness report is {age_h:.0f}h old (over {max_age:g}h)")
    return merge_signal((rep.get("repos") or {}).get(repo))
