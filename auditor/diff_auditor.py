"""Orchestrate a diff-targeted audit: parse diff → impact analysis → LLM + static checks."""
from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import Any
from pathlib import Path

from argus_cortex.fs import PathRefused, safe_join

from auditor import pack_awareness, repo_resolver, vendored
from auditor.chunker import extract_code_units
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit, DiffAuditResult, FileDiff, Finding, ImpactResult
from auditor.diff_parser import changed_files as diff_changed_files, hunk_new_range, parse_diff
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.git_ops import GitError, failure_cause, redact_secrets
from auditor.impact_analyzer import analyze_impact
from auditor.llm_client import LLMClient
from auditor.repo_paths import excluded
from auditor.repo_scanner import IGNORE_DIRS
from auditor.static_tools import recording_failures, recording_warnings, run_static_checks_on_files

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
        raise GitError(
            f"git diff {compare_branch!r}...HEAD failed: {redact_secrets(result.stderr.strip())[:400]}",
            public=f"git diff {compare_branch!r}...HEAD failed: {failure_cause(result.stderr, 'diff')}",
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


def blind_reason(result: DiffAuditResult, root: Path, *, waiting: set[str] | frozenset[str] = frozenset()) -> str:
    """Why *result* can't be read as an audit, or ``""`` when it can. *root* is the checkout its units are
    named under (``path_root``, else the repo path).

    Silence about code the model never saw is not a clean diff (a blind scan): a changed file with code to
    review that went unreviewed, or nothing the change affects reviewed at all (no changed file had a unit,
    an import line say, and every importer went unreviewed, or there was no unit to review at all). Judged on the changed files first: their
    importers are mostly cached reviews, which would make a change whose own code went unreviewed look
    audited (#287, #289). Files in *waiting* (their reviews are in a batch still running: ``pending_files``) are
    judged as reviewed here: the caller reports the result as waiting on them, not as blind."""
    checkout = root.resolve()

    def canonical(path: str) -> str:
        candidate = Path(path)
        return str((candidate if candidate.is_absolute() else checkout / candidate).resolve())

    unreviewed = {canonical(path) for path in result.unreviewed_files}
    unreviewed -= {canonical(path) for path in waiting}
    unit_files = {canonical(u.file_path) for u in result.units_analyzed}
    changed = {canonical(path) for path in result.impact.directly_changed}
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
        with_content = {canonical(fd.new_path) for fd in getattr(result, "file_diffs", None) or []
                        if fd.hunks and not fd.is_deleted and canonical(fd.new_path) in changed}
        if with_content:
            return f"no code unit was reviewed for the {len(with_content)} changed file(s) with content"
    return ""


def run_diff_audit(
    repo: RepoConfig,
    diff_text: str,
    llm: LLMClient | None = None,
    *,
    path_root: Path | None = None,
    background: bool = False,
    lane: str | None = None,
    only_added: bool = False,
    dry_run: bool = False,
) -> DiffAuditResult:
    """Audit only the files touched by a unified diff.

    Args:
        repo: repository config entry (provides path, name).
        diff_text: unified diff string (git diff or diff -u format).
        llm: optional shared LLMClient; a repo-scoped one is created if absent.
        path_root: the checkout units and findings are named under, when the code is read from a copy
            of it (the merge refresh reads an export of the merge commit, #285). The model's prompt and
            the review cache key carry the file path, so naming units by the copy's temporary path
            would show the model that path and miss every cached review of the same code.
        background: nobody waits on the answer (the merge refresh): review-cache misses are sent as one
            Message Batch at half price instead of one call each (``batch_review.audit_queue``). Their files are
            unreviewed for now and listed in ``pending_files``, the batch in ``pending_batches``; a later audit
            of the same code finds the reviews cached once a refresh has harvested them. A unit a batch already
            tried without leaving a review gets one sync call. Anthropic only; other providers call as before.
        lane: the spend-ledger lane its model calls are charged to; None is the client's own default.
        only_added: review only units that hold a line the diff adds, never an importer of the change: for a caller
            that keeps only introduced findings (``auditor/pr_audit.py``). Importers were most of the units (up to
            4,592 for one PR), and none of them can hold an added line.
        dry_run: choose the units and stop: no model call, no static check, no findings.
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
    # The generated agent-packs stub is ai-code-auditor's own text, reviewed here; a finding on a suite repo's
    # synced copy can't be fixed there (#1029). Only an exact, stub-only change is skipped.
    by_path = {fd.new_path: fd for fd in file_diffs if fd.new_path and not fd.is_deleted}
    changed = [p for p in changed if not _generated_stub(repo.name, p, by_path.get(p), read)]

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
    affected = impact.directly_changed if only_added else impact.directly_changed | impact.transitively_affected
    all_paths = sorted(p for p in affected
                       if not vend.why(str(p), read) and not excluded(str(p), exclude))

    # 3. Extract CodeUnits from every affected file
    all_units: list[CodeUnit] = []
    for rel_path in _contained_paths(repo_path, all_paths):
        try:
            abs_path = safe_join(repo_path, rel_path)
        except PathRefused:
            logger.warning("diff audit: ignoring path outside the repo: %r", rel_path)
            continue
        if abs_path.is_file():
            all_units.extend(extract_code_units(repo.name, abs_path))

    # 4. Filter to units whose line range overlaps with a changed hunk
    relevant_units = _filter_units_to_hunks(all_units, file_diffs, repo_root=repo_path)
    if only_added:
        added = added_lines(file_diffs)
        relevant_units = [u for u in relevant_units if _holds_added_line(u, added, repo_path)]

    # 5. LLM analysis on relevant units
    briefing = build_repo_briefing(repo.name, repo_path)
    if llm is None:
        audit_llm = LLMClient(repo_briefing=briefing, lane=lane)
    else:
        audit_llm = LLMClient(
            provider_config=llm.provider_config,
            num_gpu_layers=llm.num_gpu_layers,
            repo_briefing=briefing,
            lane=lane,
        )

    named_root = Path(path_root) if path_root is not None else repo_path
    if path_root is not None:
        relevant_units = [_renamed_unit(u, repo_path, named_root) for u in relevant_units]

    if dry_run:
        return DiffAuditResult(repo=repo.name, file_diffs=file_diffs, impact=impact, units_analyzed=relevant_units,
                               findings=[])

    queue = _batch_queue(audit_llm) if background else None
    findings: list[Finding] = []
    for unit in relevant_units:
        findings.extend(audit_llm.analyze_code(unit, repo_path=str(named_root)))
    if queue is not None:
        _submit(audit_llm, queue)

    # 6. Static analysis on the directly changed files only
    changed_abs = [
        str(repo_path / p)
        for p in _contained_paths(repo_path, sorted(impact.directly_changed))
        if (repo_path / p).is_file()
    ]
    with recording_failures() as static_failed, recording_warnings() as static_warned:
        static = run_static_checks_on_files(repo.name, changed_abs, root=str(repo_path), exclude=exclude)
    if path_root is not None:
        static = [_renamed_finding(f, repo_path, named_root) for f in static]
        static_warned = [{**w, "file": _moved(w.get("file", ""), repo_path, named_root)} for w in static_warned]
        # a failure is "<tool>: <why>" with the tool's own words (its stderr), which name files where it ran
        for src in dict.fromkeys((str(repo_path.resolve()), str(repo_path))):
            static_failed = [f.replace(src, str(named_root)) for f in static_failed]
    findings.extend(static)

    return DiffAuditResult(
        repo=repo.name,
        file_diffs=file_diffs,
        impact=impact,
        units_analyzed=relevant_units,
        findings=findings,
        unreviewed_files=sorted(getattr(audit_llm, "unreviewed_files", None) or []),
        static_failures=list(static_failed),
        static_warnings=list(static_warned),
        pending_batches=sorted(queue.waiting) if queue is not None else [],
        # a file a sync call failed on is a failure, even with another of its units in flight
        pending_files=sorted(queue.pending_files - queue.failed_files) if queue is not None else [],
    )


def _holds_added_line(unit: CodeUnit, added: dict[str, tuple[frozenset[int], bool]], root: Path) -> bool:
    """Whether *unit* holds a line the diff adds (any unit of a file the diff creates does)."""
    key = added_path(unit.file_path, added, root)
    if key is None:
        return False
    lines, is_new = added[key]
    return is_new or any(unit.start_line <= n <= unit.end_line for n in lines)


def _batch_queue(llm: LLMClient) -> Any:
    """A background audit's batch queue, set on *llm*; None (calls go out one by one) for a provider without
    Message Batches, a cache-only or cacheless client, or when the queue can't be built."""
    if getattr(llm, "provider", "") != "anthropic" or getattr(llm, "cache", None) is None or llm.cache_only:
        return None
    from auditor import batch_review

    try:
        llm.batch_queue = batch_review.audit_queue(llm)
    except Exception as exc:  # the audit still runs, one call per miss
        logger.warning("audit batch queue unavailable, reviewing one call at a time: %s", exc, exc_info=True)
        return None
    return llm.batch_queue


def _submit(llm: LLMClient, queue: Any) -> None:
    """Send *queue*'s misses as one batch. Not sent (the budget is spent, the API refused): its files stay
    unreviewed, so the audit counts as an ordinary failed attempt; refused or unanswered, its units are marked
    tried, so the next attempt reviews them with one sync call each, never a second batch. Sent, the batch is never marked tried, whatever else fails."""
    from auditor import batch_review
    from auditor.spend_ledger import BudgetExceeded

    llm.batch_queue = None
    try:
        batch_review.submit_queue(llm, queue)
    except BudgetExceeded as exc:
        logger.warning("audit batch not sent (%d review(s)): %s", len(queue.items), exc)
    except (batch_review.BatchNotSent, batch_review.BatchMaybeSent) as exc:
        logger.warning("audit batch %s (%d review(s)), next attempt reviews them sync: %s",
                       "refused" if isinstance(exc, batch_review.BatchNotSent) else "got no answer",
                       len(queue.items), exc)
        try:
            batch_review.mark_tried(llm, list(queue.items))
        except Exception as mark_exc:  # noqa: BLE001 - the attempt still counts; the retry batches again
            logger.warning("could not mark the refused reviews tried: %s", mark_exc)
    except Exception as exc:  # the attempt counts; nothing is marked tried
        logger.warning("audit batch not sent (%d review(s)): %s", len(queue.items), exc, exc_info=True)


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


def _generated_stub(repo: str, rel: str, fd: FileDiff | None, read: Any) -> bool:
    """Whether *rel*'s change only installs the agent-packs stub ``pack_awareness`` generates for *repo*."""
    if fd is None or rel.replace("\\", "/").removeprefix("./") not in pack_awareness.AWARENESS_FILES:
        return False
    raw = read(rel)
    if raw is None:
        return False
    return pack_awareness.generated_stub_change(repo, rel, raw.decode("utf-8", errors="replace"), fd)


def _contained_paths(repo_path: Path, paths: list[str]) -> list[str]:
    """Keep only repo-relative paths that stay inside *repo_path*.

    Absolute paths, ``..`` segments and anything resolving (e.g. via a symlink)
    outside the repository root are dropped with a warning.
    """
    kept: list[str] = []
    for p in paths:
        try:  # the caller's spelling goes on to git, which reads it lexically: no ".." even when it stays inside
            if ".." in Path(p).parts:
                raise PathRefused("path: has a '..'")
            safe_join(repo_path, p)
        except PathRefused:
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

    New files are fully included (every line is "changed"). A unit from a file that imports the change
    (not in the diff) is included only when its text names a symbol the change defines
    (:func:`_changed_names`): those are the callers a change can break. Taking every importer whole
    reviewed up to three import hops of untouched code on each merge, so a four-file change to a widely
    imported module filed ~800 packs about code it never touched.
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
    importers: list[CodeUnit] = []
    seen: set[str] = set()

    for unit in units:
        if unit.id in seen:
            continue
        matched_key = _match_path(unit.file_path, diff_paths, repo_root)

        if matched_key is None:
            # An importer of the change: kept below only when it names a changed symbol.
            importers.append(unit)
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

    # Names of what changed, before the units below: those use a changed import, and didn't change.
    names = _changed_names(result)
    if names:
        uses = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in sorted(names)) + r")\b")
        callers = [u for u in importers if uses.search(u.raw_text or "")]
    else:
        callers = []
    # A hunk no unit covers (an import line): the file's own units that name what it added or removed are
    # where the change shows (a dropped import still used below).
    by_file: dict[str, list[CodeUnit]] = {}
    for unit in units:
        if (key := _match_path(unit.file_path, diff_paths, repo_root)) is not None:
            by_file.setdefault(key, []).append(unit)
    for fd in file_diffs:
        key = fd.new_path or fd.old_path
        if not key or not key.endswith(".py"):
            continue
        for h in fd.hunks:
            start, end = hunk_new_range(h)
            if any(u.id in seen and _ranges_overlap(u.start_line, u.end_line, start, end)
                   for u in by_file.get(key, [])):
                continue
            idents = _hunk_identifiers(h.raw_hunk)
            if not idents:
                continue
            named = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in sorted(idents)) + r")\b")
            for u in by_file.get(key, []):
                if u.id not in seen and named.search(u.raw_text or ""):
                    result.append(u)
                    seen.add(u.id)

    result.extend(callers)
    return result


_DEF_NAME = re.compile(r"^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+([A-Za-z_]\w*)", re.MULTILINE)
_MODULE_NAME = re.compile(r"^([A-Za-z_]\w*)[ \t]*(?::[^=\n]*)?=(?!=)", re.MULTILINE)


# Names nearly every module defines for itself: a match says nothing about calling the changed one.
_UBIQUITOUS_NAMES = frozenset({"logger", "log", "app", "router", "main", "run", "cli", "self", "cls"})


_IDENT = re.compile(r"[A-Za-z_]\w*")


def _hunk_identifiers(raw_hunk: str) -> set[str]:
    """Identifiers on a hunk's added and removed lines, less keywords and :data:`_UBIQUITOUS_NAMES`."""
    import keyword

    # A raw hunk holds its @@ header and body only (diff_parser), so a "+++"/"---" line here is content
    # ("--flag" removed, "++i" added), never a file header.
    lines = [ln[1:] for ln in raw_hunk.split("\n") if ln[:1] in "+-"]
    return {n for ln in lines for n in _IDENT.findall(ln.split("#", 1)[0])
            if not keyword.iskeyword(n) and n not in _UBIQUITOUS_NAMES}


def _changed_names(changed_units: list[CodeUnit]) -> set[str]:
    """Names a caller could use from *changed_units*: each Python unit's symbol, the defs and classes inside
    it (a changed method is called by its own name), and a module unit's top-level assignments. Other
    languages' units aren't imported by the Python importers the impact walk finds (a pyproject's
    ``name =`` would match every caller of ``.name``). Dunders and
    :data:`_UBIQUITOUS_NAMES` match too much code to say anything about a caller."""
    names: set[str] = set()
    for u in changed_units:
        if u.language != "python":
            continue
        text = u.raw_text or ""
        if u.symbol and u.symbol != "<module>":
            names.add(u.symbol)
        names.update(_DEF_NAME.findall(text))
        if u.kind == "module":
            names.update(_MODULE_NAME.findall(text))
    return {n for n in names if n not in _UBIQUITOUS_NAMES and not (n.startswith("__") and n.endswith("__"))}


# Where a diff audit's finding sits relative to the change (#617): on a line the diff adds, or on code the
# diff only came near (the unit around a hunk, or a file importing it). Only the first says the merge brought it in.
INTRODUCED = "introduced"
PRE_EXISTING = "pre_existing"


def added_lines(file_diffs: list[FileDiff]) -> dict[str, tuple[frozenset[int], bool]]:
    """Each changed file's added new-file lines and whether the diff creates the file, by repo-relative path.

    A deleted file is left out: nothing in it can be found afterwards."""
    out: dict[str, tuple[frozenset[int], bool]] = {}
    for fd in file_diffs:
        if fd.is_deleted or not fd.new_path:
            continue
        lines = frozenset(n for h in fd.hunks for n in h.added_lines)
        key = os.path.normpath(fd.new_path)
        prev = out.get(key)
        out[key] = (lines | prev[0], fd.is_new_file or prev[1]) if prev else (lines, fd.is_new_file)
    return out


def finding_origin(file_path: str, line: int, added: dict[str, tuple[frozenset[int], bool]],
                   repo_root: Path | None = None) -> str:
    """:data:`INTRODUCED` when the finding's line is one the diff adds, else :data:`PRE_EXISTING`.

    A finding with no line (0) is introduced only in a file the diff creates. The flagged line is a proxy: a
    finding can name an old line when a new one beside it is the cause, which this counts as pre-existing."""
    key = _match_path(file_path, set(added), repo_root)
    if key is None:
        return PRE_EXISTING
    lines, is_new = added[key]
    if line < 1:
        return INTRODUCED if is_new else PRE_EXISTING
    return INTRODUCED if line in lines else PRE_EXISTING


def added_path(file_path: str, added: dict[str, tuple[frozenset[int], bool]], repo_root: Path | None = None) -> str | None:
    """The diff path (as :func:`added_lines` keys it) *file_path* is, by :func:`finding_origin`'s matching."""
    return _match_path(file_path, set(added), repo_root)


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
