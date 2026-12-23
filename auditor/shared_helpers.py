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
"""
from __future__ import annotations

import io
import json
import logging
import re
import subprocess
import tarfile
import tempfile
import tokenize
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
                elif len(quote) == 1 and line[i] == "\\":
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
        for lineno, comment in _comment_lines(blob.stdout):
            m = _NOSEM.search(comment)
            if not m:
                continue
            where = f"{rel}:{lineno}"
            if m.group("rules") is None:
                for rule in rules:
                    bare[rule].append(where)
                continue
            into = reasoned if m.group("reason").strip(" -—:#") else bare
            for rule in re.split(r"\s*,\s*", m.group("rules")):
                if rule in into:
                    into[rule].append(where)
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
        for rule in rules:
            per_rule[rule].append(RepoStatus(
                # any job that runs the rule refuses the next copy
                repo=name, pin=", ".join(pins) or None, reaches=bool(ci and any(rule_at(ci, p, rule) for p in pins)),
                copies=(found or {}).get(rule, []) + bare[rule], exempt=exempt[rule], scanned=found is not None))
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
