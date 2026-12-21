from __future__ import annotations

import logging
from pathlib import Path

from auditor.config import RepoConfig
from auditor.contracts import BranchDiff, ScanContext
from auditor.repo_resolver import (
    BRANCH_PREFERENCE,
    branch_exists,
    detect_checked_out_branch,
    diff_files,
    resolve_repo_path,
    resolve_scan_root,
    select_branch,
)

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


def scan_repo_with_context(repo: RepoConfig) -> ScanContext:
    """Scan *repo* and build branch-diff context for early PR warnings.

    Two diff pairs are computed for local git repos:

    1. ``checked_out → dev``  — if the working tree is on a feature branch,
       surface files heading toward a PR against dev.
    2. ``dev → main/master``  — files on dev that aren't yet in production,
       useful for release-readiness checks.

    Either pair is omitted when the branches involved don't exist or are
    identical to the checked-out branch.
    """
    files = scan_repo(repo)
    repo_path = resolve_repo_path(repo)
    checked_out = detect_checked_out_branch(repo_path)
    diffs: list[BranchDiff] = []

    if not (repo_path / ".git").exists():
        return ScanContext(files=files, checked_out_branch=checked_out, diffs=diffs)

    # Resolve the canonical integration branch (dev → main → master).
    integration = select_branch(repo, repo_path)

    # 1. feature branch → dev (only on a feature branch: never when the tree is on the
    #    integration branch or a production branch such as main/master)
    if checked_out and checked_out not in {integration, *BRANCH_PREFERENCE}:
        changed = diff_files(repo_path, base=integration, head=checked_out)
        diffs.append(BranchDiff(base=integration, head=checked_out, changed_files=changed))
        logger.debug(
            "repo '%s': %d file(s) differ between '%s' and '%s'",
            repo.name, len(changed), integration, checked_out,
        )

    # 2. dev → main/master (only when integration branch is not already main/master)
    production = next(
        (b for b in BRANCH_PREFERENCE[1:] if branch_exists(repo_path, b)),
        None,
    )
    if production and integration != production:
        changed = diff_files(repo_path, base=production, head=integration)
        diffs.append(BranchDiff(base=production, head=integration, changed_files=changed))
        logger.debug(
            "repo '%s': %d file(s) differ between '%s' and '%s'",
            repo.name, len(changed), production, integration,
        )

    return ScanContext(files=files, checked_out_branch=checked_out, diffs=diffs)


def scan_repo(repo: RepoConfig) -> list[Path]:
    root = resolve_scan_root(repo)
    if not root.exists():
        logger.warning("repo '%s': path not found, skipping (%s)", repo.name, root)
        return []

    from auditor import vendored
    from auditor.repo_paths import excluded

    real_root = root.resolve()
    # exclude globs are relative to the repo root, so a subpath scan prefixes it
    sub = (repo.subpath or "").strip().replace("\\", "/").strip("/")
    sub = "" if sub == "." else sub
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
    sub = (repo.subpath or "").strip().replace("\\", "/").strip("/")
    sub = "" if sub == "." else sub
    return {f"{sub}/{rel}" if sub else rel for rel in (p.relative_to(root).as_posix() for p in scan_repo(repo))}
