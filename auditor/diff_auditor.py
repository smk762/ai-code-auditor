"""Orchestrate a diff-targeted audit: parse diff → impact analysis → LLM + static checks."""
from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path

from auditor import repo_resolver, vendored
from auditor.chunker import extract_code_units
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit, DiffAuditResult, FileDiff, Finding, ImpactResult
from auditor.diff_parser import changed_files as diff_changed_files, hunk_new_range, parse_diff
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.impact_analyzer import analyze_impact
from auditor.llm_client import LLMClient
from auditor.repo_paths import excluded
from auditor.repo_scanner import IGNORE_DIRS
from auditor.static_tools import recording_failures, run_static_checks_on_files

logger = logging.getLogger(__name__)


_BAD_REF = re.compile(r"^-|[\x00-\x20\x7f]|\.\.")


def git_ref_arg(ref: str) -> str:
    """*ref* if it is safe to splice into a git argument, else RuntimeError.

    A ref from a request must never become a git option: ``--output=/some/path`` given as a
    branch writes a file. Also refused: whitespace, control characters and ``..`` (the caller
    builds the range itself)."""
    if not ref or _BAD_REF.search(ref):
        raise RuntimeError(f"invalid git ref {ref!r}")
    return ref


def get_diff_from_branch(repo_path: Path, compare_branch: str) -> str:
    """Generate a unified diff using three-dot semantics: ``git diff <branch>...HEAD``.

    Three-dot finds the merge base between the branch and HEAD, then diffs from
    there — showing only what this branch added, ignoring unrelated upstream changes.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "diff", f"{git_ref_arg(compare_branch)}...HEAD"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"git diff {compare_branch!r}...HEAD timed out after 30s "
            f"(stuck SSHFS, broken smudge filter, or hanging credential helper?)"
        ) from exc
    if result.returncode != 0:
        raise RuntimeError(
            f"git diff {compare_branch!r}...HEAD failed: {result.stderr.strip()[:400]}"
        )
    return result.stdout


def get_diff_between_refs(repo_path: Path, before: str, after: str = "HEAD", *, relative: str = "") -> str:
    """Unified diff between two commits/refs (``git diff before..after``).

    Null / zero SHAs (GitHub ``before`` on a new branch) fall back to empty-tree
    vs *after*. *repo_path* may be a git directory (a bare cache repo). *relative* limits the
    diff to that subdirectory, with paths relative to it. It is passed with a trailing slash: git
    matches ``--relative`` as a plain string prefix, so ``sub`` would also take ``subway/b`` as ``way/b``.
    """
    relative = relative.strip("/")
    zero = "0" * 40
    before_ref = (before or "").strip()
    after_ref = (after or "HEAD").strip() or "HEAD"
    if not before_ref or before_ref == zero:
        # Empty tree object — all files in *after* appear as added.
        before_ref = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "diff",
             *([f"--relative={relative}/"] if relative else []),
             f"{git_ref_arg(before_ref)}..{git_ref_arg(after_ref)}"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"git diff {before_ref!r}..{after_ref!r} timed out after 60s"
        ) from exc
    if result.returncode != 0:
        raise RuntimeError(
            f"git diff {before_ref!r}..{after_ref!r} failed: "
            f"{result.stderr.strip()[:400]}"
        )
    return result.stdout


def blind_reason(result: DiffAuditResult, root: Path) -> str:
    """Why *result* can't be read as an audit, or ``""`` when it can. *root* is the checkout its units are
    named under (``path_root``, else the repo path).

    Silence about code the model never saw is not a clean diff (a blind scan): a changed file with code to
    review that went unreviewed, or nothing the change affects reviewed at all (no changed file had a unit,
    an import line say, and every importer went unreviewed, or there was no unit to review at all). Judged on the changed files first: their
    importers are mostly cached reviews, which would make a change whose own code went unreviewed look
    audited (#287, #289)."""
    unreviewed = set(result.unreviewed_files)
    unit_files = {u.file_path for u in result.units_analyzed}
    changed = {str(Path(root) / p) for p in result.impact.directly_changed}
    changed_with_units = changed & unit_files
    blind = changed_with_units & unreviewed
    if blind:
        return (f"the model couldn't review {len(blind)} of the {len(changed_with_units)} "
                f"changed file(s) with code to review")
    if unit_files and not unit_files - unreviewed:
        return f"the model reviewed none of the {len(unreviewed)} file(s) the change affects"
    if not unit_files:
        # No unit at all: nothing was reviewed. Only a change with no content left to read (deleted files,
        # pure renames, binary files) has nothing to review.
        with_content = {fd.new_path for fd in getattr(result, "file_diffs", None) or []
                        if fd.hunks and not fd.is_deleted and fd.new_path in result.impact.directly_changed}
        if with_content:
            return f"no code unit was reviewed for the {len(with_content)} changed file(s) with content"
    return ""


def run_diff_audit(
    repo: RepoConfig,
    diff_text: str,
    llm: LLMClient | None = None,
    graph=None,
    *,
    path_root: Path | None = None,
) -> DiffAuditResult:
    """Audit only the files touched by a unified diff.

    Args:
        repo: repository config entry (provides path, name).
        diff_text: unified diff string (git diff or diff -u format).
        llm: optional shared LLMClient; a repo-scoped one is created if absent.
        graph: optional ecosystem GraphBuilder for cross-repo briefing context.
        path_root: the checkout units and findings are named under, when the code is read from a copy
            of it (the merge refresh reads an export of the merge commit, #285). The model's prompt and
            the review cache key carry the file path, so naming units by the copy's temporary path
            would show the model that path and miss every cached review of the same code.
    """
    # Looked up at call time, not bound at import: an import made while a test had it patched kept the patch.
    repo_path = repo_resolver.resolve_repo_path(repo)

    # 1. Parse diff → changed files
    file_diffs = parse_diff(diff_text)
    # Paths come from the caller's diff text: never read anything outside the repo.
    changed = _contained_paths(repo_path, diff_changed_files(file_diffs))
    # A vendored copy is fixed at its source, which is audited on its own (#303).
    vend = vendored.for_checkout(repo_path, IGNORE_DIRS)
    read = vendored.disk_reader(repo_path)
    changed = [p for p in changed if not vend.why(str(p), read)]
    # Files the repo's config names as not product code (argus-ci's suite-rules fixtures) are not audited.
    exclude = tuple(getattr(repo, "exclude", ()) or ())
    changed = [p for p in changed if not excluded(str(p), exclude)]

    if not changed:
        return DiffAuditResult(
            repo=repo.name,
            file_diffs=[],
            impact=ImpactResult(
                directly_changed=frozenset(),
                transitively_affected=frozenset(),
            ),
            units_analyzed=[],
            findings=[],
        )

    # 2. Impact analysis — which other files import from the changed files?
    impact = analyze_impact(repo_path, changed)
    all_paths = sorted(p for p in impact.directly_changed | impact.transitively_affected
                       if not vend.why(str(p), read) and not excluded(str(p), exclude))

    # 3. Extract CodeUnits from every affected file
    all_units: list[CodeUnit] = []
    for rel_path in _contained_paths(repo_path, all_paths):
        abs_path = repo_path / rel_path
        if abs_path.is_file():
            all_units.extend(extract_code_units(repo.name, abs_path))

    # 4. Filter to units whose line range overlaps with a changed hunk
    relevant_units = _filter_units_to_hunks(all_units, file_diffs, repo_root=repo_path)

    # 5. LLM analysis on relevant units
    briefing = build_repo_briefing(repo.name, repo_path, graph=graph)
    if llm is None:
        audit_llm = LLMClient(repo_briefing=briefing)
    else:
        audit_llm = LLMClient(
            provider_config=llm.provider_config,
            num_gpu_layers=llm.num_gpu_layers,
            repo_briefing=briefing,
        )

    named_root = Path(path_root) if path_root is not None else repo_path
    if path_root is not None:
        relevant_units = [_renamed_unit(u, repo_path, named_root) for u in relevant_units]

    findings: list[Finding] = []
    for unit in relevant_units:
        findings.extend(audit_llm.analyze_code(unit, repo_path=str(named_root)))

    # 6. Static analysis on the directly changed files only
    changed_abs = [
        str(repo_path / p)
        for p in _contained_paths(repo_path, sorted(impact.directly_changed))
        if (repo_path / p).is_file()
    ]
    with recording_failures() as static_failed:
        static = run_static_checks_on_files(repo.name, changed_abs, root=str(repo_path), exclude=exclude)
    if path_root is not None:
        static = [_renamed_finding(f, repo_path, named_root) for f in static]
    findings.extend(static)

    return DiffAuditResult(
        repo=repo.name,
        file_diffs=file_diffs,
        impact=impact,
        units_analyzed=relevant_units,
        findings=findings,
        unreviewed_files=sorted(getattr(audit_llm, "unreviewed_files", None) or []),
        static_failures=list(static_failed),
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _moved(path: str, src: Path, dest: Path) -> str:
    """*path* under *src* as the same path under *dest*; anything else unchanged."""
    if not path or not Path(path).is_absolute():
        return path
    for root in (src, src.resolve()):
        try:
            return str(dest / Path(path).relative_to(root))
        except ValueError:
            continue
    return path


def _renamed_unit(unit: CodeUnit, src: Path, dest: Path) -> CodeUnit:
    import dataclasses

    return dataclasses.replace(unit, file_path=_moved(unit.file_path, src, dest))


def _renamed_finding(finding: Finding, src: Path, dest: Path) -> Finding:
    import dataclasses

    return dataclasses.replace(finding, file_path=_moved(finding.file_path, src, dest))


def _contained_paths(repo_path: Path, paths: list[str]) -> list[str]:
    """Keep only repo-relative paths that stay inside *repo_path*.

    Absolute paths, ``..`` segments and anything resolving (e.g. via a symlink)
    outside the repository root are dropped with a warning.
    """
    root = repo_path.resolve()
    kept: list[str] = []
    for p in paths:
        pure = Path(p)
        if not p or pure.is_absolute() or ".." in pure.parts:
            logger.warning("diff audit: ignoring path outside the repo: %r", p)
            continue
        try:
            inside = (root / pure).resolve().is_relative_to(root)
        except (OSError, RuntimeError):
            inside = False
        if not inside:
            logger.warning("diff audit: ignoring path outside the repo: %r", p)
            continue
        kept.append(p)
    return kept


def _filter_units_to_hunks(
    units: list[CodeUnit],
    file_diffs: list[FileDiff],
    repo_root: Path | None = None,
) -> list[CodeUnit]:
    """Return units whose line range overlaps with at least one changed hunk.

    New files are fully included (every line is "changed").
    Units from transitively-affected files (not in the diff) are included wholesale
    since we want to flag any issues introduced by the change in their callers.
    """
    # Build lookup structures from the diff
    hunk_ranges: dict[str, list[tuple[int, int]]] = {}  # path → [(start, end), ...]
    new_file_paths: set[str] = set()
    diff_paths: set[str] = set()

    for fd in file_diffs:
        key = fd.new_path or fd.old_path
        if not key:
            continue
        diff_paths.add(key)
        if fd.is_new_file:
            new_file_paths.add(key)
        for h in fd.hunks:
            start, end = hunk_new_range(h)
            hunk_ranges.setdefault(key, []).append((start, end))

    result: list[CodeUnit] = []
    seen: set[str] = set()

    for unit in units:
        if unit.id in seen:
            continue
        matched_key = _match_path(unit.file_path, diff_paths, repo_root)

        if matched_key is None:
            # Transitively affected file — include the whole unit
            result.append(unit)
            seen.add(unit.id)
            continue

        if matched_key in new_file_paths:
            result.append(unit)
            seen.add(unit.id)
            continue

        for h_start, h_end in hunk_ranges.get(matched_key, []):
            if _ranges_overlap(unit.start_line, unit.end_line, h_start, h_end):
                result.append(unit)
                seen.add(unit.id)
                break

    return result


def _match_path(unit_path: str, candidates: set[str], repo_root: Path | None = None) -> str | None:
    """Match an (absolute or relative) unit path against a set of repo-relative paths.

    With *repo_root*, a unit under the root is made repo-relative and compared exactly,
    so ``other/utils.py`` never matches a diff entry for ``utils.py``. Otherwise the
    longest (most specific) suffix match wins, independent of set order.
    """
    if repo_root is not None:
        try:
            rel = Path(unit_path).relative_to(repo_root)
        except ValueError:
            rel = None
        if rel is not None:
            key = os.path.normpath(str(rel))
            return key if key in candidates else None
    matches = [c for c in candidates if unit_path == c or unit_path.endswith("/" + c)]
    return max(matches, key=len) if matches else None


def _ranges_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start <= b_end and b_start <= a_end
