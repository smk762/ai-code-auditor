"""Shared helpers (#771): is each repo on cortex's utilities, and does the rule that keeps it there reach it?

``config/shared_helpers.yaml`` lists the argus-ci suite rules that refuse a local copy of a helper argus-cortex ships
(``cortex-copy``, ``cortex-fs-copy``, ``cortex-util-copy``) and the helpers each points at. Their hits are convention
hits, not findings, so the class packs' definition of done doesn't reach them. This one does:

A rule is **done** in a repo when both hold:

1. **It reaches the repo.** The argus-ci ref the repo's suite-rules workflow runs (``suite-rules.yml@<ref>`` on its
   ``dev``) carries the rule in its catalogue. A repo pinned to an older release, or with no suite-rules workflow,
   isn't covered, however clean its code is today: nothing would stop the next copy.
2. **No copy is left.** The rule, as merged on argus-ci's ``dev``, finds nothing on the repo's ``dev``. A copy kept on
   purpose carries ``# nosemgrep: <rule> <reason>`` on its line; semgrep skips it, and the report counts it under
   ``exempt``. Semgrep skips a bare ``# nosemgrep: <rule>`` too, but that isn't an exemption: the report counts it
   as a copy. So is a ``# nosemgrep`` naming no rule, which silences every rule on its line. Only files the scan
   reads count (argus-ci's ``EXCLUDE`` dirs, such as ``tests``, are skipped).

The scan runs argus-ci's own ``check.py`` (``auditor.suite_rules``) on an export of each mirror's ``origin/dev``, so
what the report counts and what CI would find can't disagree. Mirrors are only read.

``judge`` is the evidence check for a pack made from a reported copy (``auditor.shared_helper_packs``):
``validate_patch`` runs the same rule on the files its patch changes, on dev and patched.
"""
from __future__ import annotations

import ast
import errno
import io
import json
import logging
import os
import re
import subprocess
import tarfile
import tempfile
import tokenize
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from auditor import suite_rules
from auditor.fsutil import atomic_write_text
from auditor.repo_paths import mirror_paths
from auditor.safe_paths import extract_tar

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "config" / "shared_helpers.yaml"
REPORT_NAME = "shared_helpers.json"
DEV = "origin/dev"
# `uses: smk762/argus-ci/.github/workflows/suite-rules.yml@<ref>`: a tag, a branch or a commit.
_PIN = re.compile(r"argus-ci/\.github/workflows/suite-rules\.yml@([A-Za-z0-9][A-Za-z0-9._/-]{0,99})")
# Semgrep's inline form: `nosem` or `nosemgrep`, then optionally `: rule[, rule...]`; with no rule list it silences
# every rule on the line.
_NOSEM = re.compile(r"(?<![\w-])nosem(?:grep)?(?![\w-])(?::\s*(?P<rules>[\w.-]+(?:\s*,\s*[\w.-]+)*))?(?P<reason>.*)$")
# The dirs argus-ci's check.py leaves out of every scan (`EXCLUDE` in suite-rules/check.py).
SCAN_EXCLUDE = frozenset({"tests", "test", "fixtures", ".venv", "venv", "node_modules", "build", "dist", ".git",
                          ".argus-ci"})


@dataclass
class RepoStatus:
    repo: str
    pin: str | None  # the argus-ci ref(s) its suite-rules workflows run, comma-separated; None when it has none
    reaches: bool  # one of those refs' catalogue carries the rule
    copies: list[str] = field(default_factory=list)  # "path:line" the rule finds on dev
    exempt: list[str] = field(default_factory=list)  # "path:line" kept on purpose: a nosemgrep comment naming the rule and a reason
    scanned: bool = True  # False when the scan couldn't run: nothing is known about copies
    dev_sha: str = ""  # the commit scanned, so a reader can tell whether a merged fix was in it (``contains``)

    @property
    def done(self) -> bool:
        return self.reaches and self.scanned and not self.copies


def load_registry(path: str | Path = REGISTRY) -> dict[str, dict[str, Any]]:
    """``{rule: {"since": str, "helpers": [dotted names]}}``. Raises ValueError on a malformed file."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    rules = data.get("rules")
    if not isinstance(rules, dict) or not rules:
        raise ValueError(f"{path}: needs a non-empty `rules` mapping")
    out: dict[str, dict[str, Any]] = {}
    for rule, entry in rules.items():
        if entry is not None and not isinstance(entry, dict):
            raise ValueError(f"{path}: rule {rule} needs a mapping")
        helpers = (entry or {}).get("helpers")
        if not isinstance(helpers, list) or not helpers or not all(isinstance(h, str) for h in helpers):
            raise ValueError(f"{path}: rule {rule} needs a list of helpers")
        out[str(rule)] = {"since": str((entry or {}).get("since") or ""), "helpers": helpers}
    return out


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def contains(mirror: Path, dev_sha: str, commit: str) -> bool:
    """Whether *dev_sha* holds *commit* in *mirror*. False too when the mirror can't tell."""
    if not all(re.fullmatch(r"[0-9a-f]{40}", s) for s in (dev_sha, commit)):
        return False
    return _git(mirror, "merge-base", "--is-ancestor", commit, dev_sha).returncode == 0


def suite_rules_pins(mirror: Path) -> list[str]:
    """The argus-ci refs *mirror*'s ``dev`` runs the suite rules at (commented-out lines aren't), sorted."""
    r = _git(mirror, "grep", "-hE", _PIN.pattern, DEV, "--", ".github/workflows")
    lines = r.stdout.splitlines() if r.returncode == 0 else []
    return sorted({m.group(1) for line in lines if not line.lstrip().startswith("#")
                   for m in _PIN.finditer(line.split(" #", 1)[0])})


def rule_at(ci_mirror: Path, ref: str, rule: str) -> bool:
    """Whether argus-ci's catalogue at *ref* has *rule*. A ref the mirror can't resolve carries nothing."""
    if not _PIN.fullmatch(f"argus-ci/.github/workflows/suite-rules.yml@{ref}"):
        return False
    # a branch as the mirror's remote has it (the sync moves only the checked-out local branch), else a tag or commit
    for candidate in (f"origin/{ref}", ref):
        r = _git(ci_mirror, "show", f"{candidate}:suite-rules/catalogue.toml")
        if r.returncode == 0:
            return re.search(rf'^id = "{re.escape(rule)}"$', r.stdout, re.MULTILINE) is not None
    return False


def _comment_lines(text: str) -> list[tuple[int, str]]:
    """``(line_number, comment_text)`` for every ``#`` comment in Python *text* (docstrings and string literals
    are ignored so prose mentioning ``nosemgrep`` is never counted as a waiver)."""
    out: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                out.append((tok.start[0], tok.string))
    except (tokenize.TokenError, IndentationError) as exc:
        # Keep comments already yielded. Replacing them with a '#' scan of the whole file counts '#' inside
        # a string or docstring, so prose mentioning nosemgrep becomes a waiver. Only lines the tokenizer
        # never reached are guessed, and '#' inside quotes on those lines is still not a comment. An
        # unterminated string runs to EOF, so it contributes nothing.
        seen = {ln for ln, _ in out}
        out.extend((ln, c) for ln, c in _comments_from(text, _tokenize_fail_line(exc)) if ln not in seen)
    return out


def _tokenize_fail_line(exc: tokenize.TokenError | IndentationError) -> int:
    """First 1-based line to guess comments on, or 0 when a guess would read a string as a comment."""
    if isinstance(exc, tokenize.TokenError):
        # "EOF in multi-line string": args[1] is where the string started, and the rest of the file is inside it.
        if not exc.args or "string" in str(exc.args[0]):
            return 0
        pos = exc.args[1] if len(exc.args) > 1 else None
        line = pos[0] if isinstance(pos, tuple) and pos and isinstance(pos[0], int) else 0
        return line + 1 if line else 0  # that line was consumed; its comments were already yielded
    lineno = exc.lineno
    return lineno if isinstance(lineno, int) and lineno > 0 else 0


def _comments_from(text: str, start: int) -> list[tuple[int, str]]:
    """``#`` comments on lines *start*..end. Triple quotes span lines; a '#' inside quotes is not a comment."""
    if start <= 0:
        return []
    out: list[tuple[int, str]] = []
    quote = ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for lineno, line in enumerate(lines[start - 1:], start):
        i = 0
        while i < len(line):
            if quote:
                if line.startswith(quote, i):
                    i += len(quote)
                    quote = ""
                elif line[i] == "\\":  # in a raw string too, a quote after a backslash does not close it
                    i += 2
                else:
                    i += 1
                continue
            if line[i] == "#":
                out.append((lineno, line[i:]))
                break
            if line.startswith(("'''", '"""'), i):
                quote = line[i:i + 3]
                i += 3
            elif line[i] in "\"'":
                quote = line[i]
                i += 1
            else:
                i += 1
        if len(quote) == 1:  # a newline ends a non-triple string; don't swallow the next line
            quote = ""
    return out


def _exempt_lines(text: str, rules: list[str]) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """``({rule: [line]}, {rule: [line]})`` for *text*'s ``nosemgrep`` comments: see :func:`_exemptions`."""
    reasoned: dict[str, list[int]] = {r: [] for r in rules}
    bare: dict[str, list[int]] = {r: [] for r in rules}
    for lineno, comment in _comment_lines(text):
        m = _NOSEM.search(comment)
        if not m:
            continue
        if m.group("rules") is None:
            for rule in rules:
                bare[rule].append(lineno)
            continue
        into = reasoned if m.group("reason").strip(" -—:#") else bare
        for rule in re.split(r"\s*,\s*", m.group("rules")):
            if rule in into:
                into[rule].append(lineno)
    return reasoned, bare


def _exemptions(mirror: Path, rules: list[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """``nosemgrep`` comment lines the scan reads on ``dev`` as ``({rule: ["path:line"]}, {rule: ["path:line"]})``:
    those that name the rule and give a reason, and those that don't (a ``nosemgrep`` naming no rule counts for every
    rule). Only real Python ``#`` comments count; mentions in docstrings or string literals do not."""
    reasoned: dict[str, list[str]] = {r: [] for r in rules}
    bare: dict[str, list[str]] = {r: [] for r in rules}
    res = _git(mirror, "-c", "core.quotePath=false", "grep", "-lE", "nosem", DEV, "--", "*.py")
    for raw_path in res.stdout.splitlines() if res.returncode == 0 else []:
        rel = raw_path.split(":", 1)[1] if ":" in raw_path else raw_path
        if SCAN_EXCLUDE.intersection(Path(rel).parts[:-1]):
            continue
        blob = _git(mirror, "show", f"{DEV}:{rel}")
        if blob.returncode != 0:
            logger.warning("shared helpers: could not read %s:%s for exemptions", mirror.name, rel)
            continue
        for into, found in zip((reasoned, bare), _exempt_lines(blob.stdout, rules), strict=True):
            for rule, lines in found.items():
                into[rule] += [f"{rel}:{n}" for n in lines]
    return reasoned, bare


def _export_dev(mirror: Path, dest: Path) -> bool:
    """*mirror*'s ``origin/dev`` as plain files under *dest* (the scan reads files, not git)."""
    try:
        tar = dest / "dev.tar"
        arch = subprocess.run(["git", "-C", str(mirror), "archive", "--format=tar", "-o", str(tar), DEV],
                              capture_output=True, timeout=300, check=False)
        if arch.returncode != 0:
            return False
        with tarfile.open(tar) as tf:
            extract_tar(tf, dest / "tree", drop_escaping_links=True)
        tar.unlink()
    except (OSError, subprocess.TimeoutExpired, tarfile.TarError) as exc:
        logger.warning("shared helpers: could not export %s: %s", mirror.name, exc)
        return False
    return True


def _copies(mirror: Path, rules: list[str], cdir: Path) -> dict[str, list[str]] | None:
    """``{rule: ["path:line", ...]}`` the catalogue at *cdir* finds on *mirror*'s ``dev``; None if it couldn't run."""
    with tempfile.TemporaryDirectory(prefix="shared-helpers-") as tmp:
        if not _export_dev(mirror, Path(tmp)):
            return None
        hits = suite_rules.raw_hits(mirror.name, Path(tmp) / "tree", cdir=cdir)
    if hits is None:
        return None
    out: dict[str, list[str]] = {r: [] for r in rules}
    for h in hits:
        if isinstance(h, dict) and h.get("rule") in out and isinstance(h.get("path"), str):
            out[h["rule"]].append(f"{h['path']}:{h.get('line') or 0}")
    return out


def report(repos: list[str] | None = None, *, mirrors: dict[str, Path] | None = None, cdir: Path | None = None,
           registry: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Every registry rule's status in every Python mirror (or *repos*), plus a per-rule summary."""
    registry = registry or load_registry()
    mirrors = mirrors if mirrors is not None else mirror_paths()
    rules = list(registry)
    ci = mirrors.get("argus-ci")
    cdir = cdir or suite_rules.catalogue_dir()
    names = sorted(n for n in mirrors if (repos is None or n in repos) and n != "argus-ci")
    per_rule: dict[str, list[RepoStatus]] = {r: [] for r in rules}
    for name in names:
        mirror = mirrors[name]
        tree = _git(mirror, "ls-tree", "-r", "--name-only", DEV)
        if tree.returncode != 0:  # no dev to read: unknown, not "no Python"
            logger.warning("shared helpers: %s has no readable %s", name, DEV)
            for rule in rules:
                per_rule[rule].append(RepoStatus(repo=name, pin=None, reaches=False, scanned=False))
            continue
        if not any(f.endswith(".py") for f in tree.stdout.splitlines()):
            continue  # no Python on dev: a TypeScript repo needs another home (#771 task 3)
        pins = suite_rules_pins(mirror)
        found = _copies(mirror, rules, cdir) if cdir else None
        exempt, bare = _exemptions(mirror, rules)
        dev_sha = _git(mirror, "rev-parse", "--verify", "-q", DEV).stdout.strip()
        for rule in rules:
            per_rule[rule].append(RepoStatus(
                # any job that runs the rule refuses the next copy
                repo=name, pin=", ".join(pins) or None, reaches=bool(ci and any(rule_at(ci, p, rule) for p in pins)),
                copies=(found or {}).get(rule, []) + bare[rule], exempt=exempt[rule], scanned=found is not None,
                dev_sha=dev_sha))
    out: dict[str, Any] = {"rules": {}}
    for rule, rows in per_rule.items():
        out["rules"][rule] = {
            **registry[rule],
            "summary": {
                "repos": len(rows),
                "done": sum(r.done for r in rows),
                "not_reached": sorted(r.repo for r in rows if not r.reaches),
                "copies": sum(len(r.copies) for r in rows),
                "exempt": sum(len(r.exempt) for r in rows),
                "not_scanned": sorted(r.repo for r in rows if not r.scanned),
            },
            "repos": [{**asdict(r), "done": r.done} for r in rows],
        }
    return out


def write_report(data: dict[str, Any], output_dir: str | Path) -> Path:
    path = Path(output_dir) / REPORT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=1, sort_keys=True))
    return path


# ── did a patch replace the copy? ────────────────────────────────────────────

_Def = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Assign | ast.AnnAssign


class _Unknown(Exception):
    """Something the verdict needs couldn't be read or scanned."""


@dataclass
class _Side:
    """One tree's changed files as the rule sees them, by path."""
    sources: dict[str, str]
    copies: dict[str, list[int]]  # what the report counts: hits with no reasoned exemption, and bare nosemgreps
    exempt: dict[str, list[int]]  # hits kept on purpose
    hits: dict[str, list[int]]  # the copies that are hits


def _python_files(tree: Path) -> dict[str, Path]:
    """The Python files under *tree* that the scan reads."""
    def unlistable(exc: OSError) -> None:
        raise exc

    out: dict[str, Path] = {}
    for d, dirs, files in os.walk(tree, onerror=unlistable):
        dirs[:] = [x for x in dirs if x not in SCAN_EXCLUDE]
        out |= {(p := Path(d) / f).relative_to(tree).as_posix(): p for f in files if f.endswith(".py")}
    return out


def _content(p: Path | None) -> tuple[bool, bytes] | None:
    """``(is a link, its target or the file's bytes)``: links are never followed."""
    if p is None:
        return None
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        return True, os.fsencode(os.readlink(p))
    with os.fdopen(fd, "rb") as fh:
        return False, fh.read()


def _changed_sources(base: Path, patched: Path) -> tuple[dict[str, str], dict[str, str]]:
    """The files the scan reads that differ between the two trees, as each has them."""
    trees = (_python_files(base), _python_files(patched))
    out: tuple[dict[str, str], dict[str, str]] = ({}, {})
    for rel in sorted(trees[0].keys() | trees[1].keys()):
        was, now = (_content(t.get(rel)) for t in trees)
        if was == now:
            continue
        for into, content in zip(out, (was, now), strict=True):
            if content is None:
                continue
            if content[0]:
                raise _Unknown(f"{rel} is a symlink")
            into[rel] = content[1].decode("utf-8")
    return out


def _side(name: str, sources: dict[str, str], rule: str) -> _Side:
    found = suite_rules.sources_hits(sources, [rule]) if sources else {}
    if found is None:
        raise _Unknown(f"{rule} could not check every changed file on the {name} tree")
    side = _Side(sources, {}, {}, {})
    for rel, text in sources.items():
        reasoned, bare = _exempt_lines(text, [rule])
        kept = {n + d for n in reasoned[rule] for d in (0, 1)}  # semgrep reads the comment on the line above too
        lines = {n for _, n in found[rel]}
        side.hits[rel] = sorted(lines - kept)
        side.exempt[rel] = sorted(lines & kept)
        side.copies[rel] = sorted((lines - kept) | set(bare[rule]))
    return side


def _body(node: _Def) -> str:
    """What *node* defines, whatever it is called and wherever it stands: no name, decorator, docstring or line."""
    if isinstance(node, ast.Assign | ast.AnnAssign):
        return "value " + (ast.dump(node.value) if node.value else "")
    body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
    if isinstance(node, ast.ClassDef):  # keywords such as metaclass=... or total=False change what a class is
        head = [ast.dump(b) for b in node.bases] + [ast.dump(k) for k in node.keywords]
    else:
        head = [ast.dump(node.args)]
    return " ".join([*head, *map(ast.dump, body)])


def _definitions(text: str) -> list[_Def]:
    return [n for n in ast.walk(ast.parse(text.removeprefix("\ufeff"))) if isinstance(n, _Def)]


def _body_at(text: str, line: int) -> str:
    """The body of the smallest definition holding *line*, its decorators included."""
    def start(n: _Def) -> int:
        return min([n.lineno, *(d.lineno for d in getattr(n, "decorator_list", []))])

    holding = [n for n in _definitions(text) if start(n) <= line <= (n.end_lineno or n.lineno)]
    if not holding:
        raise _Unknown(f"no definition at line {line}")
    return _body(min(holding, key=lambda n: (n.end_lineno or n.lineno) - start(n)))


def judge(pack: dict[str, Any], base: Path, patched: Path) -> dict[str, Any]:
    """``{"gone", "reason"}``: whether the copies a ``cortex_dedupe`` pack cites are gone from the *patched* tree.

    Gone means: the pack's rule finds a copy in the cited file on *base* and none on *patched*, no other file gained
    one, none was exempted instead, and no definition with a removed copy's body stands under another name (the rules
    go by name as well as body, so a rename silences them). Only files that differ can change the answer, so only
    those are scanned. Whatever couldn't be read or scanned means unknown, and unknown is not gone."""
    def no(reason: str) -> dict[str, Any]:
        return {"gone": False, "reason": reason}

    want = (pack.get("governance") or {}).get("shared_helper") or {}
    rule, path = str(want.get("rule") or ""), str(want.get("file_path") or "")
    if not rule or not path:
        return no("the pack names no rule and file")
    try:
        before, after = _changed_sources(base, patched)
        if path not in before:
            return no(f"the patch doesn't change {path}, where the {rule} copy is" if path in _python_files(base)
                      else f"dev has no {path}, so the patch can't be what fixed it")
        was, now = _side("dev", before, rule), _side("patched", after, rule)
        if not was.copies[path]:
            return no(f"{rule} finds no copy in {path} on dev, so the patch can't be what fixed it")
        for rel in now.copies:
            if len(now.exempt[rel]) > len(was.exempt.get(rel, [])):
                return no(f"the patch exempts a {rule} copy ({rel}:{now.exempt[rel][-1]}) instead of replacing it; if "
                          "the copy has to stay, close the pack as wontfix with the reason")
        if left := now.copies.get(path):
            return no(f"{rule} still finds a copy: {', '.join(f'{path}:{n}' for n in left[:5])}")
        for rel, lines in now.copies.items():
            if len(lines) > len(was.copies.get(rel, [])):
                return no(f"the patch adds or moves a {rule} copy: {rel}:{lines[-1]}")
        removed = Counter(_body_at(before[path], n) for n in was.hits[path])
        had = Counter(_body(n) for text in before.values() for n in _definitions(text))
        for rel, text in after.items():
            for n in _definitions(text):
                body = _body(n)
                had[body] -= 1
                if body in removed and had[body] < removed[body]:
                    return no(f"the copy is only renamed or moved: {rel}:{n.lineno} has the same body")
    except _Unknown as exc:
        return no(f"couldn't check for the copy: {exc}")
    except (OSError, ValueError, SyntaxError, RecursionError, MemoryError) as exc:
        logger.warning("shared helpers: could not judge %s: %s", pack.get("work_item_id"), exc)
        return no(f"couldn't check for the copy: {type(exc).__name__}")
    return {"gone": True, "reason": f"{rule} finds the copy in {path} on dev and not with the patch, and none was "
                                    "added, moved or renamed"}
