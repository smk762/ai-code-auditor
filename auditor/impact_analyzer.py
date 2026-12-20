"""Analyse which files are affected by a set of changed files via import graph walking."""
from __future__ import annotations

import ast
import logging
import subprocess
from pathlib import Path

from auditor.contracts import ImpactResult

logger = logging.getLogger(__name__)

# Cache: repo_path_str → (git_head_hash, import graph). One entry per repo, so a
# long-running process never accumulates graphs for old commits. Only a clean tree
# is cached: uncommitted .py edits don't move HEAD, so they would hit a stale graph.
_graph_cache: dict[str, tuple[str, dict[str, set[str]]]] = {}


def analyze_impact(
    repo_path: Path,
    changed_files: list[str],
    max_depth: int = 3,
) -> ImpactResult:
    """Find files that transitively import the changed files.

    Only Python files are traced.  Non-Python changed files are included in
    ``directly_changed`` but don't seed the import walk.

    Args:
        repo_path: absolute path to the repository root.
        changed_files: repo-relative paths of files in the diff.
        max_depth: maximum import hops to follow (default 3).
    """
    directly = frozenset(changed_files)
    py_changed = [f for f in changed_files if f.endswith(".py")]
    if not py_changed:
        return ImpactResult(directly_changed=directly, transitively_affected=frozenset())

    # import graph: file_rel → set of file_rel it imports from (within repo)
    import_graph = _get_import_graph(repo_path)

    # Reverse graph: file_rel → set of file_rel that import it
    reverse: dict[str, set[str]] = {}
    for src, deps in import_graph.items():
        for dep in deps:
            reverse.setdefault(dep, set()).add(src)

    # BFS outward from changed files
    affected: set[str] = set()
    frontier = set(py_changed)
    for _ in range(max_depth):
        next_frontier: set[str] = set()
        for f in frontier:
            for importer in reverse.get(f, ()):
                if importer not in affected and importer not in directly:
                    affected.add(importer)
                    next_frontier.add(importer)
        if not next_frontier:
            break
        frontier = next_frontier

    return ImpactResult(
        directly_changed=directly,
        transitively_affected=frozenset(affected),
    )


# ── Internal helpers ──────────────────────────────────────────────────────────

def _get_import_graph(repo_path: Path) -> dict[str, set[str]]:
    git_hash = _git_head_hash(repo_path)
    if git_hash and _py_tree_dirty(repo_path):
        git_hash = ""  # uncommitted .py changes: build fresh, don't cache
    key = str(repo_path)
    cached = _graph_cache.get(key)
    if git_hash and cached is not None and cached[0] == git_hash:
        return cached[1]
    graph = _build_import_graph(repo_path)
    if git_hash:
        _graph_cache[key] = (git_hash, graph)
    else:
        _graph_cache.pop(key, None)
    return graph


def _py_tree_dirty(repo_path: Path) -> bool:
    """True if any .py file is modified, added, deleted or untracked (or git can't tell)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "status", "--porcelain", "--", "*.py"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return result.returncode != 0 or bool(result.stdout.strip())


def _git_head_hash(repo_path: Path) -> str:
    if not (repo_path / ".git").exists():
        return ""
    # Not subprocess.run: its timeout kills the child, then wait()s with no timeout, so a child
    # that does not die (stalled FS, a lock) or a grandchild holding the pipe hangs the caller.
    proc = subprocess.Popen(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, _stderr = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return ""
    return stdout.strip() if proc.returncode == 0 else ""


_SKIP_DIRS = {
    ".git", ".venv", "venv", "env", "__pycache__",
    "node_modules", ".tox", ".mypy_cache", ".pytest_cache",
    "site-packages", "build", "dist", ".eggs",
}


def _build_import_graph(repo_path: Path) -> dict[str, set[str]]:
    """Walk all .py files and build {file_rel → set[file_rel]} import graph."""
    graph: dict[str, set[str]] = {}
    for py_file in repo_path.rglob("*.py"):
        rel_parts = py_file.relative_to(repo_path).parts
        if any(part in _SKIP_DIRS for part in rel_parts):
            continue
        file_rel = str(py_file.relative_to(repo_path))
        try:
            text = py_file.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(text, filename=str(py_file))
        except (SyntaxError, ValueError, RecursionError, MemoryError, OSError):
            # Unparsable (NUL bytes, absurd nesting, unreadable): no imports, keep going.
            graph[file_rel] = set()
            continue
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = _module_to_file(repo_path, alias.name)
                    if resolved:
                        imports.add(resolved)
            elif isinstance(node, ast.ImportFrom):
                imports.update(_resolve_import_from(repo_path, file_rel, node))
        graph[file_rel] = imports
    return graph


def _resolve_import_from(
    repo_path: Path,
    importer_rel: str,
    node: ast.ImportFrom,
) -> set[str]:
    """Resolve ``from X import a, b`` (absolute or relative) to repo-relative files.

    Covers three cases the previous implementation missed:
    - ``from pkg import submodule`` — ``submodule`` may be a file/package, not a symbol.
      We must try ``pkg.submodule`` for each alias, in addition to ``pkg``.
    - ``from . import foo`` / ``from .pkg import bar`` — relative imports
      (``node.level > 0``). Reconstruct the importer's package and prepend.
    """
    found: set[str] = set()
    importer_dir = importer_rel.replace("\\", "/").rsplit("/", 1)
    pkg_parts = importer_dir[0].split("/") if len(importer_dir) == 2 else []

    if node.level > 0:
        climb = node.level - 1
        if climb > len(pkg_parts):
            return found  # nonsense relative import
        base_parts = pkg_parts[: len(pkg_parts) - climb] if climb else list(pkg_parts)
    else:
        base_parts = []

    module_parts = list(node.module.split(".")) if node.module else []
    target_parts = base_parts + module_parts

    if target_parts:
        resolved = _module_to_file(repo_path, ".".join(target_parts))
        if resolved:
            found.add(resolved)

    # Each alias may be a submodule rather than a symbol.
    for alias in node.names:
        if alias.name == "*":
            continue
        sub = _module_to_file(repo_path, ".".join(target_parts + [alias.name]))
        if sub:
            found.add(sub)

    return found


def _module_to_file(repo_path: Path, module_name: str) -> str | None:
    """Map a dotted module name to a repo-relative file path, or None if not found."""
    if not module_name:
        return None
    parts = module_name.split(".")
    # Try foo/bar/baz.py
    candidate = repo_path.joinpath(*parts).with_suffix(".py")
    if candidate.is_file():
        return str(candidate.relative_to(repo_path))
    # Try foo/bar/baz/__init__.py (package)
    init = repo_path.joinpath(*parts, "__init__.py")
    if init.is_file():
        return str(init.relative_to(repo_path))
    return None
