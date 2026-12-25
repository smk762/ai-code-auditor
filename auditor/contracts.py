from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from argus_cortex import timestamps


SEVERITY_LEVELS = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")


def utc_now_iso(timespec: timestamps.TimeSpec = "auto") -> str:
    """cortex's ``utc_now_iso`` with microseconds kept (``"auto"``), the spelling stored records already use."""
    return timestamps.utc_now_iso(timespec)


@dataclass(slots=True)
class CodeUnit:
    id: str
    repo: str
    file_path: str
    symbol: str
    kind: str
    language: str
    start_line: int
    end_line: int
    ast_features: dict[str, Any] = field(default_factory=dict)
    raw_text: str = ""
    raw_text_hash: str = ""


@dataclass(slots=True)
class Finding:
    id: str
    type: str
    severity: str
    repo: str
    file_path: str
    line: int
    title: str
    description: str
    evidence: str
    recommendation: str
    source: str
    detected_at: str = field(default_factory=utc_now_iso)
    # A model's finding: {"model", "effort"} of the review, and with a mix {"mix", "first", "reason", "opted_in"}, how
    # the unit was dealt or handed over (ReviewCache.add_deals), with its review key. None for a rule's or a scanner's.
    found_by: dict[str, Any] | None = None

    def validate(self) -> None:
        if self.severity not in SEVERITY_LEVELS:
            raise ValueError(f"Invalid severity: {self.severity}")
        if self.line < 0:
            raise ValueError("line must be >= 0")


@dataclass(slots=True)
class RuleViolation:
    rule_name: str
    violating_path: str
    entities: list[str]
    evidence: str
    severity: str = "HIGH"
    detected_at: str = field(default_factory=utc_now_iso)


@dataclass(slots=True)
class ObservedCallEdge:
    """An inter-service HTTP call detected in source, classified against policy."""
    from_repo: str
    to_service: str
    allowed: bool
    evidence: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PatternProposal:
    domain: str
    candidates: list[str]
    prevalence_by_repo: dict[str, int]
    risk_assessment: str
    recommendation: str
    status: str = "pending"


@dataclass(slots=True)
class BranchDiff:
    """Files that differ between two branches in a local repository."""
    base: str               # e.g. "main" or "dev"
    head: str               # e.g. "dev" or "feature/x"
    changed_files: frozenset[str]  # repo-relative paths


@dataclass(slots=True)
class ScanContext:
    """Result of a branch-aware repository scan."""
    files: list           # list[Path] — all scannable source files
    checked_out_branch: str
    diffs: list           # list[BranchDiff], ordered: feature→dev first, then dev→main/master


@dataclass(slots=True)
class CopilotResponse:
    answer: str
    supporting_entities: list[str]
    impacted_repos: list[str]
    confidence: float
    citations: list[str]


# ── Diff-audit contracts ─────────────────────────────────────────────────────

@dataclass(slots=True)
class DiffHunk:
    """A single @@ hunk within a unified diff."""
    file_path: str            # repo-relative canonical path (b-side)
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    raw_hunk: str             # hunk text (header + body lines joined by \n)
    added_lines: list[int]    # 1-indexed new-file line numbers that were added
    removed_lines: list[int]  # 1-indexed old-file line numbers that were removed


@dataclass(slots=True)
class FileDiff:
    """Diff for a single file (all hunks collected)."""
    old_path: str
    new_path: str
    hunks: list[DiffHunk]
    is_new_file: bool = False
    is_deleted: bool = False
    is_rename: bool = False


@dataclass(slots=True)
class ImpactResult:
    """Files directly changed plus those that transitively import them."""
    directly_changed: frozenset[str]
    transitively_affected: frozenset[str]


@dataclass(slots=True)
class ValidationResult:
    """Outcome of running the validation suite (tests/lint) for a repository."""
    passed: bool
    tool: str            # "pytest" | "npm_checks" | "node_check" | "npm_test" | "go_test" | "cargo_test" | "lint_only" | "none" (docs/config-only, no root project) | "skipped"; "+"-joined for a mixed patch ("pytest+npm_checks")
    duration_ms: int
    errors: list[str]
    raw_output: str      # truncated stdout + stderr
    skipped_reason: str = ""
    tests: dict = field(default_factory=dict)  # pytest counts and skips (validator.pytest_counts); empty for other tools
    # per project label: every test id that fails or errors on the base tree too, or only flaked ({"failed": [...],
    # "errored": [...], "flaky": [...]}), and for npm {"checks": {script: [error ids]}}; not counted against the
    # patch, and listed whole (the notes abbreviate)
    base_failures: dict = field(default_factory=dict)
    # why each Python project (or test directory) that got lint alone ran no tests ("<label>: <cause>"). Goes into pack
    # reasons, so into public PR comments: module names only, never a path or installer output
    lint_only_why: list[str] = field(default_factory=list)
    # refused on validate.first_tests alone: the whole suite never ran, so this says nothing about how long it takes
    stopped_first: bool = False


@dataclass(slots=True)
class DiffAuditResult:
    repo: str
    file_diffs: list[FileDiff]
    impact: ImpactResult
    units_analyzed: list[CodeUnit]
    findings: list[Finding]
    generated_at: str = field(default_factory=utc_now_iso)
    # files the model couldn't review (budget, backend, cache-only miss): unknown, never clean
    unreviewed_files: list[str] = field(default_factory=list)
    # static scanners that failed on the changed files ("<tool>: <why>"): their silence is not a clean result
    static_failures: list[str] = field(default_factory=list)
    # files a scanner couldn't analyse ({"tool", "file", "message"}): reported, but the scan still counts
    static_warnings: list[dict[str, str]] = field(default_factory=list)
    # a background audit (Message Batches): the batches holding reviews it is waiting for, and the files whose
    # units are in them (also in unreviewed_files: waiting, not reviewed)
    pending_batches: list[str] = field(default_factory=list)
    pending_files: list[str] = field(default_factory=list)
