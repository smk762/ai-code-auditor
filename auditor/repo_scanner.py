from __future__ import annotations

import logging
import posixpath
from pathlib import Path

from auditor.config import RepoConfig
from auditor.repo_resolver import resolve_scan_root

logger = logging.getLogger(__name__)


SOURCE_EXTENSIONS = {
    ".py",
    ".js",
    ".mjs",  # ES-module scripts: build, CSP and shared-asset tooling in the web repos and dragonhound-site
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".java",
    ".rb",
    ".rs",
}

IGNORE_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}


def _subpath(repo: RepoConfig) -> str:
    """``repo.subpath`` as a posix prefix with no './' parts or edge slashes; "" for the repo root."""
    sub = posixpath.normpath((repo.subpath or "").strip().replace("\\", "/"))
    return "" if sub == "." else sub.strip("/")


def scan_repo(repo: RepoConfig) -> list[Path]:
    root = resolve_scan_root(repo)
    if not root.exists():
        logger.warning("repo '%s': path not found, skipping (%s)", repo.name, root)
        return []

    from auditor import vendored
    from auditor.repo_paths import excluded

    real_root = root.resolve()
    # exclude globs are relative to the repo root, so a subpath scan prefixes it
    sub = _subpath(repo)
    vend = vendored.for_checkout(root, IGNORE_DIRS)
    read = vendored.disk_reader(root)
    skipped_vendored = skipped_excluded = 0
    results: list[Path] = []
    for path in root.rglob("*"):
        # Only components below the scan root count: a repo mirrored under e.g.
        # /srv/build/ must not have every file ignored.
        if any(part in IGNORE_DIRS for part in path.relative_to(root).parts):
            continue
        if not (path.suffix in SOURCE_EXTENSIONS and path.is_file()):
            continue
        if path.is_symlink() and not path.resolve().is_relative_to(real_root):
            # A symlink to a file outside the repo (~/.ssh/..., /etc/...) must never
            # be read and sent to the audit backend.
            logger.warning("repo '%s': skipping symlink outside the repo: %s", repo.name, path)
            continue
        # Not product code by the repo's own config (argus-ci's suite-rules fixtures must trigger the rules).
        rel = path.relative_to(root).as_posix()
        if repo.exclude and excluded(f"{sub}/{rel}" if sub else rel, repo.exclude):
            skipped_excluded += 1
            continue
        # A vendored copy is fixed at its source, which is scanned on its own (#303).
        if vend.why(path.relative_to(root).as_posix(), read):
            skipped_vendored += 1
            continue
        results.append(path)
    if skipped_vendored:
        logger.info("repo '%s': skipped %d vendored file(s)", repo.name, skipped_vendored)
    if skipped_excluded:
        logger.info("repo '%s': skipped %d excluded file(s)", repo.name, skipped_excluded)
    return results


def scanned_paths(repo: RepoConfig) -> set[str]:
    """The files :func:`scan_repo` reads, as posix paths relative to the repo root (``subpath`` included): the
    nightly scan's scope. A file the batch prefetch only defers while it churns is still in it."""
    root = resolve_scan_root(repo)
    sub = _subpath(repo)
    return {f"{sub}/{rel}" if sub else rel for rel in (p.relative_to(root).as_posix() for p in scan_repo(repo))}
