"""Deterministic blast-radius graph and open-PR conflict horizon for pack dispatch.

Computes a zero-LLM, read-only :class:`BlastRadius` for work packs and open unmerged ``dev`` pull
requests from each repo's git mirror (reading git objects at ``origin/dev`` or ``HEAD`` without ever
touching or writing the mirror's working tree).

Used by :mod:`auditor.pack_loop` (and :mod:`auditor.landing_queue`) to:

1. **Hold packs overlapping open unmerged PRs** (direct file, changed symbol caller/callee, covering
   test file, or non-hub 1-hop import edge) so parallel sessions don't brew 17h stale merge/semantic
   conflicts against changes already waiting to land.
2. **Hold in-flight parallel sessions** whose blast radii intersect across files.
3. **Co-assign coupled open packs** in the same repo and risk tier into a single session when they
   share a file, a caller/callee symbol reference, or a non-hub 1-hop import edge (modules imported
   by more than :data:`DEFAULT_HUB_IMPORTERS` internal files are dampened as utility hubs).

Imports only leaf modules so both ``pack_loop`` and ``landing_queue`` can import it with zero module
cycles (``tests/test_own_structure.py``).
"""
from __future__ import annotations

import ast
import json
import logging
import posixpath
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from auditor import callers, repo_paths
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

DEFAULT_HUB_IMPORTERS = 25
DEFAULT_MAX_COASSIGNED_PACKS = 3
DEFAULT_COASSIGN_EXTRA_PACK_USD_PCT = 35

GIT_TIMEOUT_S = 30
MAX_BLOB_BYTES = 512_000
MAX_GREP_SYMBOLS = 6
MAX_SYMBOL_CALL_FILES = 25
_PLAIN_BRANCH = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,199}\Z")
_HUNK_OLD_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+")
_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", "fixtures",
    "testdata", "build", "dist", "vendor", "third_party", "site-packages",
})
_TERMINAL_PR_STATES = frozenset({"merged", "closed"})


def _clean_rel(repo: str, path: str) -> str:
    """Normalized repo-relative posix path, or ``""`` if empty or escaping above root."""
    rel = repo_paths.rel_path(repo, str(path or "").strip()).replace("\\", "/")
    if not rel:
        return ""
    norm = posixpath.normpath(rel)
    if norm in ("", ".") or norm == ".." or norm.startswith(("../", "/")):
        return ""
    return norm


def _in_py_scope(path: str) -> bool:
    if "\n" in path or "\r" in path:
        return False
    p = PurePosixPath(path)
    return (
        p.suffix == ".py"
        and p.name != "conftest.py"
        and not callers.is_test_path(path)
        and not _SKIP_DIRS.intersection(p.parts[:-1])
    )


@dataclass(frozen=True)
class BlastRadius:
    """The deterministic neighborhood of one pack, session bundle, or open PR."""

    repo: str
    direct_files: frozenset[str] = frozenset()
    symbol_names: frozenset[str] = frozenset()
    symbol_call_files: frozenset[str] = frozenset()
    covering_tests: frozenset[str] = frozenset()
    non_hub_neighbors: frozenset[str] = frozenset()

    @classmethod
    def empty(cls, repo: str) -> BlastRadius:
        return cls(repo=repo)

    @classmethod
    def for_files(cls, repo: str, files: Iterable[str]) -> BlastRadius:
        """Minimal file-only blast radius when no git mirror is available."""
        direct = frozenset(p for raw in files if (p := _clean_rel(repo, raw)))
        tests = frozenset(p for p in direct if callers.is_test_path(p))
        return cls(repo=repo, direct_files=direct, covering_tests=tests)

    def union(self, other: BlastRadius) -> BlastRadius:
        """Combine two blast radii in the same repo (e.g. an anchor pack and a co-assigned passenger)."""
        if other.repo != self.repo:
            return self
        return BlastRadius(
            repo=self.repo,
            direct_files=self.direct_files | other.direct_files,
            symbol_names=self.symbol_names | other.symbol_names,
            symbol_call_files=self.symbol_call_files | other.symbol_call_files,
            covering_tests=self.covering_tests | other.covering_tests,
            non_hub_neighbors=self.non_hub_neighbors | other.non_hub_neighbors,
        )


def _first_sorted(items: Iterable[str]) -> str:
    return min(items)


def overlaps_open_pr(pack_br: BlastRadius, pr_br: BlastRadius) -> str:
    """Why *pack_br* conflicts with an open unmerged PR's *pr_br* (or in-flight session), or ``""``."""
    if pack_br.repo != pr_br.repo:
        return ""
    if hit := (pack_br.direct_files & pr_br.direct_files):
        return f"same_file:{_first_sorted(hit)}"
    if hit := (pack_br.symbol_names & pr_br.symbol_names):
        return f"same_symbol:{_first_sorted(hit)}"
    if hit := ((pack_br.direct_files & pr_br.symbol_call_files) | (pr_br.direct_files & pack_br.symbol_call_files)):
        return f"symbol_caller:{_first_sorted(hit)}"
    if hit := (
        (pack_br.covering_tests & pr_br.direct_files)
        | (pr_br.covering_tests & pack_br.direct_files)
        | (pack_br.covering_tests & pr_br.covering_tests)
    ):
        return f"covering_test:{_first_sorted(hit)}"
    if hit := ((pack_br.direct_files & pr_br.non_hub_neighbors) | (pr_br.direct_files & pack_br.non_hub_neighbors)):
        return f"hop1_import:{_first_sorted(hit)}"
    return ""


def couples_for_coassign(anchor_br: BlastRadius, candidate_br: BlastRadius) -> str:
    """Why *candidate_br* is coupled tightly enough with *anchor_br* to co-assign into one session, or ``""``.

    Couples on:
    - exact same file (``same_file:<path>``)
    - shared enclosing symbol or direct symbol caller/callee reference (``symbol_caller:<name_or_path>``)
    - non-hub 1-hop import edge where one pack's file directly imports the other's non-hub file (``hop1_import:<path>``)
    """
    if anchor_br.repo != candidate_br.repo:
        return ""
    if hit := (anchor_br.direct_files & candidate_br.direct_files):
        return f"same_file:{_first_sorted(hit)}"
    if hit := (anchor_br.symbol_names & candidate_br.symbol_names):
        return f"symbol_caller:{_first_sorted(hit)}"
    if hit := (
        (anchor_br.direct_files & candidate_br.symbol_call_files)
        | (candidate_br.direct_files & anchor_br.symbol_call_files)
    ):
        return f"symbol_caller:{_first_sorted(hit)}"
    if hit := (
        (anchor_br.direct_files & candidate_br.non_hub_neighbors)
        | (candidate_br.direct_files & anchor_br.non_hub_neighbors)
    ):
        return f"hop1_import:{_first_sorted(hit)}"
    return ""


# ── Read-only git mirror graph ───────────────────────────────────────────────


def _git_bytes(mirror: Path, *args: str, timeout: int = GIT_TIMEOUT_S) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(mirror), *args],
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None


def _resolve_ref(mirror: Path, preferred: str = "origin/dev") -> tuple[str, str]:
    """``(ref, commit_sha)`` on *mirror*, falling back to ``dev`` or ``HEAD``; ``("", "")`` if unreadable."""
    if not mirror.is_dir():
        return "", ""
    for ref in (preferred, "refs/remotes/origin/dev", "dev", "HEAD"):
        res = _git_bytes(mirror, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if res is not None and res.returncode == 0:
            sha = res.stdout.decode("utf-8", "replace").strip()
            if sha:
                return ref, sha
    return "", ""


def _enclosing_symbol_from_text(suffix: str, text: str, line: int) -> str:
    if line <= 0 or not text:
        return ""
    if suffix == ".py":
        return callers._py_enclosing(text, line)
    if suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
        return callers._ts_enclosing(text, line)
    return ""


def _usable_symbol(sym: str) -> bool:
    return (
        bool(sym)
        and len(sym) >= 3
        and not (sym.startswith("__") and sym.endswith("__"))
        and sym not in callers._GENERIC
        and bool(callers._IDENT.match(sym))
    )


@dataclass
class _RepoGraph:
    """Cached import graph and tree metadata for one ``(mirror, dev_sha, hub_importers)``."""

    mirror: Path
    ref: str
    sha: str
    hub_importers: int
    all_files: frozenset[str]
    test_by_stem: dict[str, frozenset[str]]
    imports_of: dict[str, frozenset[str]]      # file -> non-test py files it imports
    importers_of: dict[str, frozenset[str]]    # file -> non-test py files importing it
    hubs: frozenset[str]                       # files with > hub_importers reverse importers
    _blob_cache: dict[str, str] = field(default_factory=dict)
    _grep_cache: dict[str, tuple[frozenset[str], frozenset[str]]] = field(default_factory=dict)

    def read_blob(self, rel_path: str) -> str:
        if rel_path in self._blob_cache:
            return self._blob_cache[rel_path]
        if rel_path not in self.all_files:
            return ""
        res = _git_bytes(self.mirror, "cat-file", "-s", f"{self.sha}:{rel_path}")
        if res is None or res.returncode != 0:
            return ""
        try:
            size = int(res.stdout.decode("utf-8", "replace").strip())
        except ValueError:
            return ""
        if size > MAX_BLOB_BYTES:
            return ""
        blob = _git_bytes(self.mirror, "cat-file", "blob", f"{self.sha}:{rel_path}")
        if blob is None or blob.returncode != 0:
            return ""
        text = blob.stdout.decode("utf-8", "replace")
        if len(self._blob_cache) < 512:
            self._blob_cache[rel_path] = text
        return text

    def grep_symbol(self, symbol: str) -> tuple[frozenset[str], frozenset[str]]:
        """``(source_call_files, test_files)`` mentioning *symbol* as a whole word at ``self.sha``."""
        if not _usable_symbol(symbol):
            return frozenset(), frozenset()
        if cached := self._grep_cache.get(symbol):
            return cached
        res = _git_bytes(
            self.mirror,
            "grep", "-I", "-w", "-l", "-z", symbol, self.sha,
            "--", *callers._SOURCE_GLOBS, *callers._EXCLUDES,
            timeout=callers.GREP_TIMEOUT_S,
        )
        if res is None or res.returncode not in (0, 1):
            return frozenset(), frozenset()
        prefix = f"{self.sha}:"
        raw_paths: list[str] = []
        for entry in res.stdout.decode("utf-8", "replace").split("\0"):
            if not entry:
                continue
            p = entry.removeprefix(prefix)
            if p:
                raw_paths.append(p)
        if len(raw_paths) > callers.MAX_RAW_HITS:
            ans: tuple[frozenset[str], frozenset[str]] = (frozenset(), frozenset())
            self._grep_cache[symbol] = ans
            return ans
        src_files: set[str] = set()
        test_files: set[str] = set()
        for p in raw_paths:
            if callers.is_test_path(p):
                if len(test_files) < callers.TESTS_SHOWN:
                    test_files.add(p)
            elif len(src_files) < MAX_SYMBOL_CALL_FILES:
                src_files.add(p)
        ans = (frozenset(src_files), frozenset(test_files))
        self._grep_cache[symbol] = ans
        return ans

    def non_hub_hop1(self, files: Iterable[str]) -> frozenset[str]:
        """1-hop imports and reverse importers of *files*, dampened when either end is in ``self.hubs``."""
        direct = set(files)
        neighbors: set[str] = set()
        for f in direct:
            if f in self.hubs:
                # Editing a high-fan-in utility hub does not lock every caller via import graph alone;
                # symbol_call_files still captures callers of the specific edited function/class.
                neighbors.update(dep for dep in self.imports_of.get(f, ()) if dep not in self.hubs)
                continue
            for dep in self.imports_of.get(f, ()):
                if dep not in self.hubs:
                    neighbors.add(dep)
            for imp in self.importers_of.get(f, ()):
                if imp not in self.hubs:
                    neighbors.add(imp)
        return frozenset(neighbors - direct)

    def tests_for_files(self, files: Iterable[str]) -> frozenset[str]:
        out: set[str] = set()
        for f in files:
            if callers.is_test_path(f):
                out.add(f)
                continue
            stem = PurePosixPath(f).stem
            if stem and stem != "__init__":
                out.update(self.test_by_stem.get(stem, ()))
        return frozenset(out)


def _module_map(py_files: Iterable[str]) -> dict[str, str]:
    """Dotted module name -> repo-relative ``.py`` path."""
    mod_to_file: dict[str, str] = {}
    src_fallbacks: dict[str, str] = {}
    for rel in sorted(py_files):
        no_ext = rel[:-3]
        dotted = no_ext.replace("/", ".")
        mod_to_file[dotted] = rel
        if dotted.endswith(".__init__"):
            pkg = dotted[: -len(".__init__")]
            if pkg:
                mod_to_file[pkg] = rel
        # Support common src/<pkg>/... layout too; a real top-level module always wins
        if dotted.startswith("src."):
            stripped = dotted[4:]
            src_fallbacks.setdefault(stripped, rel)
            if stripped.endswith(".__init__"):
                pkg = stripped[: -len(".__init__")]
                if pkg:
                    src_fallbacks.setdefault(pkg, rel)
    for name, rel in src_fallbacks.items():
        mod_to_file.setdefault(name, rel)
    return mod_to_file


def _resolve_ast_imports(rel: str, source: str, mod_to_file: Mapping[str, str]) -> frozenset[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return frozenset()
    parts = PurePosixPath(rel).parts
    pkg_parts = list(parts[:-1])
    deps: set[str] = set()

    def add_mod(dotted: str) -> None:
        target = mod_to_file.get(dotted)
        if target and target != rel:
            deps.add(target)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add_mod(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base_parts: list[str]
            if node.level > 0:
                up = node.level - 1
                if up > len(pkg_parts):
                    continue
                base_parts = pkg_parts[: len(pkg_parts) - up]
                if node.module:
                    base_parts.extend(node.module.split("."))
            else:
                base_parts = node.module.split(".") if node.module else []
            base_mod = ".".join(p for p in base_parts if p)
            if base_mod:
                add_mod(base_mod)
            for alias in node.names:
                if alias.name != "*":
                    cand = f"{base_mod}.{alias.name}" if base_mod else alias.name
                    add_mod(cand)
    return frozenset(deps)


def _load_blobs_batch(mirror: Path, sha: str, paths: Sequence[str]) -> dict[str, str] | None:
    """Read many blobs in one ``git cat-file --batch`` process (read-only, fast across large repos).

    ``None`` means the blobs could not be read at all (timeout, ``OSError`` or a non-zero exit) — a
    distinct outcome from an empty/missing blob, so callers never mistake unread content for a repo
    with no imports.
    """
    if not paths:
        return {}
    stdin = "".join(f"{sha}:{p}\n" for p in paths).encode("utf-8")
    try:
        proc = subprocess.run(
            ["git", "-C", str(mirror), "cat-file", "--batch"],
            input=stdin,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning("blast_radius: git cat-file --batch failed for %s@%s: %s", mirror, sha[:12], exc)
        return None
    if proc.returncode != 0:
        logger.warning(
            "blast_radius: git cat-file --batch exited %s for %s@%s: %s",
            proc.returncode, mirror, sha[:12], proc.stderr.decode("utf-8", "replace").strip()[:200],
        )
        return None
    buf = proc.stdout
    pos = 0
    out: dict[str, str] = {}
    for p in paths:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        header = buf[pos:nl].decode("utf-8", "replace").split()
        pos = nl + 1
        if len(header) < 3 or header[-1] == "missing":
            continue
        try:
            size = int(header[2])
        except ValueError:
            break
        body = buf[pos : pos + size]
        pos += size + 1  # trailing LF after blob payload
        if header[1] == "blob" and size <= MAX_BLOB_BYTES:
            out[p] = body.decode("utf-8", "replace")
    return out


def _build_repo_graph(mirror: Path, *, hub_importers: int = DEFAULT_HUB_IMPORTERS) -> _RepoGraph | None:
    ref, sha = _resolve_ref(mirror)
    if not sha:
        return None
    ls = _git_bytes(mirror, "ls-tree", "-r", "-z", "--name-only", sha)
    if ls is None or ls.returncode != 0:
        return None
    all_files = frozenset(p for p in ls.stdout.decode("utf-8", "replace").split("\0") if p)
    test_map: dict[str, set[str]] = {}
    py_scoped: list[str] = []
    for f in all_files:
        if callers.is_test_path(f):
            name = PurePosixPath(f).stem
            # Match test_<stem>.py or <stem>_test.py or <stem>.test.ts
            for prefix in ("test_",):
                if name.startswith(prefix) and len(name) > len(prefix):
                    test_map.setdefault(name[len(prefix):], set()).add(f)
            for suffix in ("_test", ".test", ".spec"):
                if name.endswith(suffix) and len(name) > len(suffix):
                    test_map.setdefault(name[: -len(suffix)], set()).add(f)
        elif _in_py_scope(f):
            py_scoped.append(f)

    mod_to_file = _module_map(py_scoped)
    blobs = _load_blobs_batch(mirror, sha, py_scoped)
    if blobs is None:
        # Without the blob bodies the import graph would be silently empty; report "no usable graph"
        # instead so callers fall back to a file-only blast radius rather than a false clean result.
        return None
    imports_of: dict[str, frozenset[str]] = {}
    rev: dict[str, set[str]] = {}
    for rel in py_scoped:
        src = blobs.get(rel, "")
        deps = _resolve_ast_imports(rel, src, mod_to_file) if src else frozenset()
        imports_of[rel] = deps
        for d in deps:
            rev.setdefault(d, set()).add(rel)
    importers_of = {k: frozenset(v) for k, v in rev.items()}
    hubs = frozenset(k for k, v in importers_of.items() if len(v) > hub_importers)
    return _RepoGraph(
        mirror=mirror,
        ref=ref,
        sha=sha,
        hub_importers=hub_importers,
        all_files=all_files,
        test_by_stem={k: frozenset(v) for k, v in test_map.items()},
        imports_of=imports_of,
        importers_of=importers_of,
        hubs=hubs,
        _blob_cache=dict(list(blobs.items())[:256]),
    )


@dataclass(frozen=True)
class OpenPrEntry:
    """One open unmerged PR on ``dev`` with its derived :class:`BlastRadius`."""

    key: str          # PR URL or repo#number or branch ref
    repo: str
    pack_ids: frozenset[str]
    blast_radius: BlastRadius


class BlastRadiusTracker:
    """Per-run cache of repo import graphs, pack blast radii, and open unmerged ``dev`` PR horizons."""

    def __init__(
        self,
        output_dir: str | Path,
        *,
        mirror_dirs: Mapping[str, Path] | None = None,
        hub_importers: int = DEFAULT_HUB_IMPORTERS,
    ) -> None:
        self.output_dir = Path(output_dir)
        self._mirror_dirs: dict[str, Path] | None = (
            {str(k): Path(v) for k, v in mirror_dirs.items()} if mirror_dirs is not None else None
        )
        self.hub_importers = max(1, int(hub_importers))
        self._graphs: dict[str, _RepoGraph | None] = {}
        self._pack_cache: dict[tuple[str, str, int], BlastRadius] = {}
        self._open_prs: dict[str, list[OpenPrEntry]] | None = None
        self._open_pr_meta: dict[str, list[dict[str, Any]]] | None = None

    def _mirror_for(self, repo: str) -> Path | None:
        if self._mirror_dirs is None:
            self._mirror_dirs = repo_paths.mirror_paths()
        return self._mirror_dirs.get(repo)

    def register_mirror(self, repo: str, path: str | Path) -> None:
        """Bind or override *repo*'s git mirror directory and invalidate stale cached empty graphs."""
        if self._mirror_dirs is None:
            self._mirror_dirs = repo_paths.mirror_paths()
        resolved = Path(path)
        if self._mirror_dirs.get(repo) != resolved:
            self._mirror_dirs[repo] = resolved
            self._graphs.pop(repo, None)
            self._pack_cache = {k: v for k, v in self._pack_cache.items() if k[0] != repo}
            if self._open_prs is not None:
                self._open_prs.pop(repo, None)

    def _graph(self, repo: str) -> _RepoGraph | None:
        if repo in self._graphs:
            return self._graphs[repo]
        mirror = self._mirror_for(repo)
        g = _build_repo_graph(mirror, hub_importers=self.hub_importers) if mirror is not None else None
        self._graphs[repo] = g
        return g

    def has_mirror(self, repo: str) -> bool:
        """True when *repo* has a readable git mirror at ``origin/dev`` (or ``HEAD``)."""
        return self._graph(repo) is not None

    def for_file_lines(self, repo: str, file_lines: Mapping[str, Iterable[int]]) -> BlastRadius:
        """Compute :class:`BlastRadius` for ``{file_path: [line_numbers]}`` in *repo*."""
        cleaned: dict[str, list[int]] = {}
        for raw_path, lines in file_lines.items():
            rel = _clean_rel(repo, raw_path)
            if rel:
                cleaned.setdefault(rel, []).extend(int(ln) for ln in lines if int(ln or 0) > 0)
        if not cleaned:
            return BlastRadius.empty(repo)
        g = self._graph(repo)
        if g is None:
            return BlastRadius.for_files(repo, cleaned)

        direct = frozenset(cleaned)
        symbols: set[str] = set()
        for rel, lines in cleaned.items():
            if not lines:
                continue
            suffix = PurePosixPath(rel).suffix
            if suffix not in {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
                continue
            text = g.read_blob(rel)
            if not text:
                continue
            for ln in lines[:12]:
                sym = _enclosing_symbol_from_text(suffix, text, ln)
                if _usable_symbol(sym):
                    symbols.add(sym)
                if len(symbols) >= MAX_GREP_SYMBOLS:
                    break
            if len(symbols) >= MAX_GREP_SYMBOLS:
                break

        call_files: set[str] = set()
        grep_tests: set[str] = set()
        for sym in sorted(symbols)[:MAX_GREP_SYMBOLS]:
            srcs, tsts = g.grep_symbol(sym)
            call_files.update(srcs - direct)
            grep_tests.update(tsts)

        covering = g.tests_for_files(direct) | frozenset(grep_tests)
        hop1 = g.non_hub_hop1(direct)
        return BlastRadius(
            repo=repo,
            direct_files=direct,
            symbol_names=frozenset(symbols),
            symbol_call_files=frozenset(call_files),
            covering_tests=covering,
            non_hub_neighbors=hop1,
        )

    def for_pack(self, repo: str, file_path: str, line: int = 0) -> BlastRadius:
        rel = _clean_rel(repo, file_path)
        key = (repo, rel, int(line or 0))
        if cached := self._pack_cache.get(key):
            return cached
        br = self.for_file_lines(repo, {rel: [line] if line > 0 else []} if rel else {})
        self._pack_cache[key] = br
        return br

    def _collect_open_pr_metadata(self) -> dict[str, list[dict[str, Any]]]:
        """Gather known open unmerged PR metadata per repo from local reports (zero GitHub calls)."""
        if self._open_pr_meta is not None:
            return self._open_pr_meta
        by_repo: dict[str, dict[str, dict[str, Any]]] = {}
        pack_files: dict[str, tuple[str, str, int]] = {}
        terminal_urls: set[str] = set()

        # 0. Read pack_escalations.json for PRs closed by Option A tier-up (before pr_intel refreshes)
        esc_path = self.output_dir / "pack_escalations.json"
        try:
            esc_data = json.loads(read_text_lenient(esc_path)) if esc_path.is_file() else {}
        except (OSError, ValueError):
            esc_data = {}
        if isinstance(esc_data, dict):
            esc_packs = esc_data.get("packs")
            if isinstance(esc_packs, dict):
                for esc_entry in esc_packs.values():
                    if isinstance(esc_entry, dict):
                        closed_url = str(esc_entry.get("closed_pr_url") or "").strip()
                        if closed_url:
                            terminal_urls.add(closed_url)

        # 1. Read INDEX.json for pack -> (repo, file_path, line) and draft_pr_url on active claims
        idx_path = self.output_dir / "agent_packs" / "INDEX.json"
        try:
            idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            idx_data = {}
        for e in (idx_data.get("packs") or []) if isinstance(idx_data, dict) else []:
            if not isinstance(e, dict):
                continue
            pid = str(e.get("id") or "")
            repo = str(e.get("repo") or "")
            fp = _clean_rel(repo, str(e.get("file_path") or "")) if repo else ""
            ln = int(e.get("line") or 0)
            if pid and repo:
                pack_files[pid] = (repo, fp, ln)
            status = str(e.get("status") or "")
            url = str(e.get("draft_pr_url") or "").strip()
            if repo and url and url not in terminal_urls and status in ("claimed", "in_progress"):
                rec = by_repo.setdefault(repo, {}).setdefault(
                    url, {"key": url, "branch": "", "pack_ids": set(), "files": set(), "lines": {}}
                )
                if pid:
                    rec["pack_ids"].add(pid)
                if fp:
                    rec["files"].add(fp)
                    if ln > 0:
                        rec["lines"].setdefault(fp, []).append(ln)

        # 2. Read pack_loop/prs.json for PRs the loop follows whose state isn't merged/closed
        prs_path = self.output_dir / "pack_loop" / "prs.json"
        try:
            prs_data = json.loads(read_text_lenient(prs_path)) if prs_path.is_file() else {}
        except (OSError, ValueError):
            prs_data = {}
        if isinstance(prs_data, dict):
            for url, info in prs_data.items():
                if not isinstance(info, dict):
                    continue
                url_s = str(url).strip()
                state = str(info.get("state") or "").lower()
                if state in _TERMINAL_PR_STATES:
                    if url_s:
                        terminal_urls.add(url_s)
                    for repo_entries in by_repo.values():
                        repo_entries.pop(url_s, None)
                    continue
                if not url_s or url_s in terminal_urls:
                    continue
                repo = str(info.get("repo") or "")
                if not repo:
                    continue
                rec = by_repo.setdefault(repo, {}).setdefault(
                    url_s, {"key": url_s, "branch": "", "pack_ids": set(), "files": set(), "lines": {}}
                )
                branch = str(info.get("branch") or "").strip()
                if branch and _PLAIN_BRANCH.match(branch) and ".." not in branch:
                    rec["branch"] = branch
                for raw_pid in [info.get("pack_id"), *(info.get("pack_ids") or [])]:
                    pid_s = str(raw_pid or "").strip()
                    if pid_s:
                        rec["pack_ids"].add(pid_s)
                        if pid_s in pack_files and pack_files[pid_s][0] == repo and pack_files[pid_s][1]:
                            fp, ln = pack_files[pid_s][1], pack_files[pid_s][2]
                            rec["files"].add(fp)
                            if ln > 0:
                                rec["lines"].setdefault(fp, []).append(ln)
                for f in info.get("files") or []:
                    if fp := _clean_rel(repo, str(f)):
                        rec["files"].add(fp)

        # 3. Read pr_intel.json (if present) for open dev PRs across the ecosystem
        intel_path = self.output_dir / "pr_intel.json"
        try:
            intel_data = json.loads(intel_path.read_text(encoding="utf-8")) if intel_path.is_file() else {}
        except (OSError, ValueError):
            intel_data = {}
        if isinstance(intel_data, dict):
            prs_list = intel_data.get("prs") or []
            for item in prs_list if isinstance(prs_list, list) else []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("base") or item.get("baseRefName") or "dev") != "dev":
                    continue
                state = str(item.get("state") or "open").lower()
                if state in _TERMINAL_PR_STATES:
                    continue
                raw_repo = str(item.get("repo") or "")
                repo = raw_repo.rsplit("/", 1)[-1] if "/" in raw_repo else raw_repo
                url = str(item.get("url") or "").strip()
                if not (repo and url) or url in terminal_urls:
                    continue
                rec = by_repo.setdefault(repo, {}).setdefault(
                    url, {"key": url, "branch": "", "pack_ids": set(), "files": set(), "lines": {}}
                )
                if not item.get("cross_repo"):
                    branch = str(
                        item.get("head") or item.get("head_ref") or item.get("headRefName") or item.get("branch") or ""
                    ).strip()
                    if branch and _PLAIN_BRANCH.match(branch) and ".." not in branch and not rec["branch"]:
                        rec["branch"] = branch
                for f in item.get("files") or []:
                    if fp := _clean_rel(repo, str(f)):
                        rec["files"].add(fp)

        self._open_pr_meta = {r: list(entries.values()) for r, entries in by_repo.items()}
        return self._open_pr_meta

    def _branch_diff_file_lines(self, g: _RepoGraph, branch: str) -> dict[str, list[int]] | None:
        """Changed ``{file: [base_lines]}`` for ``origin/<branch>`` vs ``g.sha``; ``None`` if branch already merged,
        ``{}`` if ref isn't in the mirror."""
        if not branch or not _PLAIN_BRANCH.match(branch) or ".." in branch:
            return {}
        remote_ref = f"refs/remotes/origin/{branch}"
        ver = _git_bytes(g.mirror, "rev-parse", "--verify", "--quiet", f"{remote_ref}^{{commit}}")
        if ver is None or ver.returncode != 0:
            return {}
        # If origin/<branch> is already an ancestor of origin/dev, the PR has merged: skip it!
        anc = _git_bytes(g.mirror, "merge-base", "--is-ancestor", remote_ref, g.sha)
        if anc is not None and anc.returncode == 0:
            return None
        diff = _git_bytes(
            g.mirror,
            "diff", "--no-color", "--no-ext-diff", "--unified=0",
            f"{g.sha}...{remote_ref}",
        )
        if diff is None or diff.returncode != 0:
            return {}
        file_lines: dict[str, list[int]] = {}
        cur_file = ""
        for line in diff.stdout.decode("utf-8", "replace").splitlines():
            if line.startswith("diff --git "):
                parts = line.split(" b/", 1)
                cur_file = parts[1].strip().strip('"') if len(parts) == 2 else ""
                if cur_file:
                    file_lines.setdefault(cur_file, [])
            elif line.startswith("rename from "):
                old_file = line[len("rename from ") :].strip().strip('"')
                if old_file:
                    file_lines.setdefault(old_file, [])
            elif line.startswith("--- a/"):
                old_file = line[len("--- a/") :].split("\t", 1)[0].strip().strip('"')
                if old_file:
                    file_lines.setdefault(old_file, [])
                    cur_file = old_file
            elif cur_file and line.startswith("@@ "):
                # Extract old-side line number on dev so enclosing_symbol resolves against dev's AST
                m_old = _HUNK_OLD_RE.match(line)
                if m_old:
                    ln = int(m_old.group(1))
                    if ln > 0 and len(file_lines[cur_file]) < 12:
                        file_lines[cur_file].append(ln)
        return file_lines

    def open_prs_for_repo(self, repo: str) -> list[OpenPrEntry]:
        """Open unmerged ``dev`` PRs for *repo* verified against *repo*'s git mirror."""
        if self._open_prs is None:
            self._open_prs = {}
        if repo in self._open_prs:
            return self._open_prs[repo]
        g = self._graph(repo)
        if g is None:
            self._open_prs[repo] = []
            return []
        meta = self._collect_open_pr_metadata().get(repo) or []
        if not meta:
            self._open_prs[repo] = []
            return []
        entries: list[OpenPrEntry] = []
        for rec in meta:
            file_lines: dict[str, list[int]] = {}
            branch = str(rec.get("branch") or "")
            if branch:
                got = self._branch_diff_file_lines(g, branch)
                if not got:
                    # None (already merged into origin/dev) or {} (pruned / nonexistent remote branch on mirror)
                    continue
                file_lines = got
            else:
                for fp in rec.get("files") or ():
                    file_lines[fp] = list((rec.get("lines") or {}).get(fp) or [])
            if not file_lines:
                continue
            br = self.for_file_lines(repo, file_lines)
            if br.direct_files:
                entries.append(
                    OpenPrEntry(
                        key=str(rec["key"]),
                        repo=repo,
                        pack_ids=frozenset(rec.get("pack_ids") or ()),
                        blast_radius=br,
                    )
                )
        self._open_prs[repo] = entries
        return entries

    def record_opened_pr(
        self,
        repo: str,
        pr_url: str,
        pack_ids: Iterable[str],
        br: BlastRadius | None,
    ) -> None:
        """Register a PR opened during the current run so subsequent picks in the same run see its blast radius."""
        if not pr_url or br is None or not br.direct_files:
            return
        cur = self.open_prs_for_repo(repo)
        if any(e.key == pr_url for e in cur):
            return
        cur.append(
            OpenPrEntry(
                key=pr_url,
                repo=repo,
                pack_ids=frozenset(str(p) for p in pack_ids if p),
                blast_radius=br,
            )
        )

    def open_pr_overlap(self, repo: str, pack_id: str, pack_br: BlastRadius) -> str:
        """Why *pack_id*'s *pack_br* overlaps an open unmerged PR on *repo*, or ``""``."""
        if not pack_br.direct_files:
            return ""
        for entry in self.open_prs_for_repo(repo):
            if pack_id in entry.pack_ids:
                return f"already_in_open_pr:{entry.key}"
            if why := overlaps_open_pr(pack_br, entry.blast_radius):
                return f"{why} (open PR {entry.key})"
        return ""
