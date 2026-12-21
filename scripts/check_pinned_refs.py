#!/usr/bin/env python3
"""Fail when a workflow action or a container image is referenced by a moveable tag.

A tag such as ``actions/checkout@v4`` or ``python:3.11-slim`` can be repointed after the line naming it was
reviewed, which is how tag-rewrite supply-chain attacks land. So every reference must be immutable:

- a workflow or ``action.yml`` ``uses:`` names ``owner/repo[/path]@<40-hex commit sha>`` (local ``./`` actions
  and ``docker://…@sha256:<digest>`` are fine);
- a Dockerfile ``FROM`` or ``COPY --from=<image>``, and an ``image:`` in a compose file or workflow, ends in
  ``@sha256:<64 hex>``. A ``FROM`` naming an earlier build stage is fine. ``$VAR`` in a ``FROM`` is resolved from
  its ``ARG`` default only to recognise a stage name; the line itself still needs the digest.
- ``# pin-exempt: <reason>`` on the line before an image allows a locally built one (never an action).

Keep the readable tag in a trailing comment (``@<sha> # v4.4.0``) so Dependabot and reviewers can follow it.

Usage: ``python scripts/check_pinned_refs.py [repo root]`` (default: the current directory). Stdlib only: on a
PR, CI runs the base branch's copy of this file so a PR can't weaken it (.github/workflows/pinned-refs.yml).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

SHA_ACTION = re.compile(r"^[\w.-]+/[\w.-]+(/[^@\s]+)?@[0-9a-f]{40}$")
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*['\"]?([^\s'\"#]+)")
IMAGE = re.compile(r"^\s*(?:-\s+)?image:\s*['\"]?([^\s'\"#]+)")
# the same keys inside a flow mapping (``steps: [{uses: actions/checkout@v4}]``, ``{ image: python:3.12 }``)
FLOW = re.compile(r"[{,]\s*(uses|image):\s*['\"]?([^\s'\"#,}\]]+)")
EXEMPT = re.compile(r"^\s*#\s*pin-exempt:\s*\S")
VAR = re.compile(r"\$\{(\w+)(?::?[-+][^}]*)?\}|\$(\w+)")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__"}


def _exempt(lines: list[str], i: int) -> bool:
    """True when the nearest non-blank line above line ``i`` is a ``# pin-exempt: <reason>`` comment."""
    for prev in reversed(lines[:i]):
        if prev.strip():
            return bool(EXEMPT.match(prev))
    return False


def _image_problem(ref: str) -> str | None:
    return None if DIGEST.search(ref) else f"image {ref!r} is not pinned to @sha256:<digest>"


def check_yaml(path: Path, *, actions: bool) -> list[tuple[int, str]]:
    """``uses:`` (workflows and action.yml) and ``image:`` lines of one YAML file."""
    out = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        refs = [(k, m.group(1)) for k, rx in (("uses", USES), ("image", IMAGE)) if (m := rx.match(line))]
        refs += [(m.group(1), m.group(2)) for m in FLOW.finditer(line)]
        for key, ref in refs:
            if key == "uses" and actions:
                if (problem := _action_problem(ref)):
                    out.append((i + 1, problem))
            elif key == "image" and not _exempt(lines, i) and (problem := _image_problem(ref)):
                out.append((i + 1, problem))
    return out


def _action_problem(ref: str) -> str | None:
    if ref.startswith("./"):
        return None
    if ref.startswith("docker://"):
        return None if DIGEST.search(ref) else f"action {ref!r} is not pinned to @sha256:<digest>"
    return None if SHA_ACTION.match(ref) else f"action {ref!r} is not pinned to a 40-hex commit sha"


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """Dockerfile instructions with ``\\`` continuations joined, each with its first line number."""
    out, buf, start = [], "", 0
    for n, line in enumerate(text.splitlines(), 1):
        if not buf:
            start = n
        elif not line.strip() or line.lstrip().startswith("#"):
            continue  # as Docker does: a comment or blank line inside a continuation doesn't end the instruction
        # Docker does not treat a trailing \ on a comment as a continuation, so don't swallow the next instruction.
        if not buf and line.lstrip().startswith("#"):
            out.append((n, line))
            continue
        if line.rstrip().endswith("\\"):
            buf += line.rstrip()[:-1] + " "
            continue
        out.append((start, buf + line))
        buf = ""
    if buf:
        out.append((start, buf))
    return out


def check_dockerfile(path: Path) -> list[tuple[int, str]]:
    out = []
    raw = path.read_text(encoding="utf-8").splitlines()
    args: dict[str, str] = {}
    stages: set[str] = set()
    for n, line in _logical_lines("\n".join(raw)):
        words = line.split()
        if not words:
            continue
        op = words[0].upper()
        if op == "ARG" and len(words) > 1:
            name, _, default = words[1].partition("=")
            if default or name not in args:
                args[name] = default.strip("'\"")
            continue
        if op == "FROM":
            rest = [w for w in words[1:] if not w.startswith("--")]
            if not rest:
                continue
            ref = rest[0]
            resolved = VAR.sub(lambda m: args.get(m.group(1) or m.group(2), ""), ref).lower()
            earlier_stage = resolved == "scratch" or resolved in stages
            if len(rest) >= 3 and rest[1].upper() == "AS":
                stages.add(rest[2].lower())
            if earlier_stage:
                continue
        elif op == "COPY":
            froms = [w.split("=", 1)[1] for w in words[1:] if w.lower().startswith("--from=")]
            if not froms:
                continue
            ref = froms[0]
            if ref.lower() in stages or ref.isdigit():
                continue
        else:
            continue
        if _exempt(raw, n - 1):
            continue
        if problem := _image_problem(ref):
            out.append((n, problem))
    return out


def _kind(rel: Path) -> str | None:
    name = rel.name
    if len(rel.parts) == 3 and rel.parts[:2] == (".github", "workflows") and rel.suffix in (".yml", ".yaml"):
        return "workflow"
    if name in ("action.yml", "action.yaml"):
        return "workflow"
    if name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile"):
        return "dockerfile"
    if re.fullmatch(r"(docker-)?compose[\w.-]*\.ya?ml", name):
        return "compose"
    return None


def _files(root: Path) -> list[Path]:
    """The files git tracks under ``root`` (so ignored scratch trees such as other repos' exports under
    ``reports/`` are never read), else every file outside hidden and vendored directories."""
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                             capture_output=True, check=True, timeout=60).stdout
        names = {Path(os.fsdecode(p)) for p in out.split(b"\0") if p}  # a non-UTF-8 name survives
        # the index also lists unstaged deletions and submodule links: read only what is a file on disk
        return sorted(p for p in names if (root / p).is_file())
    except (OSError, subprocess.SubprocessError):
        pass  # not a git checkout (or no git): walk the tree instead
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in SKIP_DIRS and (not d.startswith(".") or d == ".github"))
        found += [(Path(dirpath) / name).relative_to(root) for name in filenames]
    return sorted(found)


def check(root: Path) -> list[str]:
    """Every problem under ``root`` as ``path:line: what's wrong``."""
    problems = []
    for rel in _files(root):
        path = root / rel
        kind = _kind(rel)
        if kind == "dockerfile":
            found = check_dockerfile(path)
        elif kind:
            found = check_yaml(path, actions=kind == "workflow")
        else:
            continue
        problems += [f"{rel}:{n}: {msg}" for n, msg in found]
    return problems


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".").resolve()
    problems = check(root)
    for p in problems:
        print(p)
    if problems:
        print(f"\n{len(problems)} moveable reference(s): pin actions to a commit sha and images to a digest, "
              "keeping the tag in a comment.", file=sys.stderr)
        return 1
    print("pinned refs: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
