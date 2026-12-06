"""Mission prompts and structured worker task definitions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from auditor.untrusted import NOTE as UNTRUSTED_NOTE
from auditor.untrusted import block

MissionType = Literal["security", "bughunt", "invariants", "refactor", "pr_review", "pr_fix"]


@dataclass(slots=True)
class WorkerTask:
    id: str
    mission: MissionType
    title: str
    repo: str
    repo_path: str
    prompt: str
    intensity: str = "high"
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WorkerResult:
    task_id: str
    status: Literal["COMPLETED", "PARTIAL", "FAILED", "ESCALATE"]
    summary: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    patch_notes: str = ""
    escalate_reason: str = ""
    raw: str = ""
    # The tool loop's transcript and counters (#210): written beside the result in the hand-off, never part of
    # the result's JSON schema, so packs, the classifier and autonomy read the same thing either way.
    trace: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "summary": self.summary,
            "findings": self.findings,
            "patch_notes": self.patch_notes,
            "escalate_reason": self.escalate_reason,
        }


# Every findings worker gets the schema spelled out: each prompt is sent alone, so "the same
# schema as the security worker" told the bughunt and invariants workers nothing, and their
# replies came back without status or summary (every run read PARTIAL with no summary).
FINDINGS_JSON = """Return ONLY JSON:
{"status":"COMPLETED|PARTIAL|FAILED|ESCALATE","summary":"...","findings":[{"category":"...","file":"...","line":0,"symbol":"...","severity":"HIGH","title":"...","call_path":[],"missing_evidence":"..."}],"escalate_reason":""}"""

SECURITY_SYSTEM = f"""You are a security Hunter worker. Find real, reachable vulnerabilities.
{FINDINGS_JSON}
Cap findings at 5. Cite concrete files/symbols. Do not invent issues."""

BUGHUNT_SYSTEM = f"""You are a bug-hunt worker for logic, concurrency, and error-path bugs.
{FINDINGS_JSON}
Cap at 5 findings."""

INVARIANTS_SYSTEM = f"""You are an architecture invariants worker. Check architecture_rules /
service-role / forbidden cross-repo calls.
{FINDINGS_JSON}
Cap findings at 5."""

REFACTOR_SYSTEM = """You are a behavior-preserving refactor worker. Propose small safe cleanups only.
Return ONLY JSON: {"status":"...","summary":"...","findings":[],"patch_notes":"...","escalate_reason":""}"""

PR_REVIEW_SYSTEM = """You are an independent PR code reviewer (not the author). Review the diff.
Intensity levels: standard=bugs/regressions/tests; high=+security+call paths; max=+skeptic+architecture.
Return ONLY JSON:
{"status":"COMPLETED|ESCALATE","summary":"...","verdict":"clean|needs_fix|escalate","findings":[{"file":"...","title":"...","severity":"..."}],"escalate_reason":""}"""

PR_FIX_SYSTEM = """You are a PR fix worker. Apply the smallest patch addressing reviewer findings.
Return ONLY JSON: {"status":"...","summary":"...","findings":[],"patch_notes":"...","escalate_reason":""}"""


def system_for(mission: MissionType) -> str:
    return {
        "security": SECURITY_SYSTEM,
        "bughunt": BUGHUNT_SYSTEM,
        "invariants": INVARIANTS_SYSTEM,
        "refactor": REFACTOR_SYSTEM,
        "pr_review": PR_REVIEW_SYSTEM,
        "pr_fix": PR_FIX_SYSTEM,
    }[mission]


_FENCED_JSON = re.compile(r"```(?:json)?\s*\n([\s\S]*?)\n?```", re.IGNORECASE)


def extract_json_object(raw: str, key: str) -> dict[str, Any] | None:
    """The reply's JSON object carrying *key*, or None.

    A reply may quote code, dict literals or patches with braces around its JSON, so one
    first-'{'-to-last-'}' span is often not JSON. Tried in order: the whole text, fenced
    ```json blocks, then a ``raw_decode`` from every '{'. The first dict holding *key* wins;
    failing that, the first dict found (a reply that left *key* out is still a reply).
    """
    text = (raw or "").strip()
    if not text:
        return None
    decoder = json.JSONDecoder()
    first: dict[str, Any] | None = None
    candidates = [text, *(m.group(1).strip() for m in _FENCED_JSON.finditer(text))]
    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            if key in data:
                return data
            first = first or data
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            data, _ = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            if key in data:
                return data
            first = first or data
    return first


def _findings_list(value: Any) -> list[Any]:
    """A worker's ``findings`` as a list. A lone object or string is one finding (not its
    keys or characters); a number, bool or null carries none."""
    if isinstance(value, list):
        return value
    if isinstance(value, (dict, str)) and value:
        return [value]
    return []


def parse_worker_json(raw: str, task_id: str) -> WorkerResult:
    text = raw.strip()
    if "{" not in text:
        return WorkerResult(task_id=task_id, status="FAILED", summary="no JSON", raw=raw)
    data = extract_json_object(text, "status")
    if data is None:
        return WorkerResult(task_id=task_id, status="FAILED", summary="invalid JSON", raw=raw)
    status = str(data.get("status") or "PARTIAL").upper()
    if status not in ("COMPLETED", "PARTIAL", "FAILED", "ESCALATE"):
        status = "PARTIAL"
    return WorkerResult(
        task_id=task_id,
        status=status,  # type: ignore[arg-type]
        summary=str(data.get("summary") or ""),
        findings=_findings_list(data.get("findings"))[:10],
        patch_notes=str(data.get("patch_notes") or ""),
        escalate_reason=str(data.get("escalate_reason") or ""),
        raw=raw,
    )


def _awareness_block(awareness_brief: str) -> str:
    return f"\nOpen PRs/issues (do not duplicate):\n{awareness_brief}\n" if awareness_brief else ""


# Code around each scanner hit, so the single-shot security worker reads the lines it judges (argus-cull#154 was
# a provisional HIGH from a worker that had only the scanner's one-line titles). Bounded so a night's prompts stay
# small: ~6k tokens at most per repo.
_EXCERPT_CONTEXT = 15          # lines either side of a hit
_WHOLE_FILE_LINES = 200        # a file this short goes in whole: a workflow's trigger sits far above its steps
_EXCERPT_MAX_CHARS = 24_000    # all excerpts of one task together
# Hits whose lines must not reach a model: a gitleaks hit's line is the secret itself.
_NO_EXCERPT_SOURCES = {"gitleaks"}


def _repo_file(repo_path: Path, file_path: str) -> Path | None:
    """*file_path* (a scanner's repo-relative or absolute path) as a file inside *repo_path*, or None."""
    rel = str(file_path or "").removeprefix("file://")
    if not rel:
        return None
    root = Path(repo_path).resolve()
    try:
        path = (root / rel).resolve()
        path.relative_to(root)  # no ../ or symlink out of the repo
    except (OSError, ValueError):
        return None
    return path if path.is_file() else None


def scanner_excerpts(repo_path: Path, scanner_findings: list[Any], *, context: int = _EXCERPT_CONTEXT,
                     max_chars: int = _EXCERPT_MAX_CHARS) -> str:
    """The repo's lines around each hit, one numbered excerpt per file (overlapping windows merged, a short file
    whole), each in an untrusted-repo-data block. Hits without a readable file or line, and secret-scanner hits,
    get none."""

    windows: dict[Path, list[tuple[int, int]]] = {}
    names: dict[Path, str] = {}
    for f in scanner_findings:
        if str(getattr(f, "source", "") or getattr(f, "type", "")).lower() in _NO_EXCERPT_SOURCES:
            continue
        line = int(getattr(f, "line", 0) or 0)
        path = _repo_file(repo_path, str(getattr(f, "file_path", "") or ""))
        if path is None or line <= 0:
            continue
        names[path] = str(getattr(f, "file_path", "")).removeprefix("file://")
        windows.setdefault(path, []).append((max(1, line - context), line + context))
    parts: list[str] = []
    used = 0
    for path, spans in windows.items():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if len(lines) <= _WHOLE_FILE_LINES:
            spans = [(1, len(lines))]
        merged: list[list[int]] = []
        for a, b in sorted(spans):
            if merged and a <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        body = "\n...\n".join(
            "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(a, min(b, len(lines)) + 1))
            for a, b in merged if a <= len(lines))
        if not body:
            continue
        part = f"{names[path]}:\n{block(body)}"
        if used + len(part) > max_chars:
            parts.append(f"(excerpts stop here: {max_chars} characters reached)")
            break
        parts.append(part)
        used += len(part)
    return "\n\n".join(parts)


def security_task(*, repo: str, repo_path: Path, scanner_findings: list[Any], awareness_brief: str = "") -> WorkerTask:
    """The security mission's task. The conductor plans one only when the scanners hit something; the hunter
    eval (#210) also builds one with no hits, which is what a night whose scanners found nothing looks like."""
    sample = scanner_findings[:15]
    brief = "\n".join(
        f"- [{getattr(f, 'severity', '?')}] {getattr(f, 'file_path', '')}:{getattr(f, 'line', 0)} {getattr(f, 'title', '')}"
        for f in sample
    ) or "(none this run: look for reachable vulnerabilities yourself)"
    excerpts = scanner_excerpts(repo_path, sample)
    code = (
        "\nThe repo's code around those hits (line numbers on the left). Judge only what these lines show; a "
        "finding that needs code not shown here goes in with status PARTIAL and what's missing in "
        f"missing_evidence. {UNTRUSTED_NOTE}\n{excerpts}\n"
    ) if excerpts else ""
    return WorkerTask(
        id=f"{repo}-security-001",
        mission="security",
        title=f"Security pass on {repo}",
        repo=repo,
        repo_path=str(repo_path),
        intensity="max",
        prompt=(
            f"Repo: {repo} at {repo_path} (branch:dev)\n"
            f"Scanner hits to triage and deepen:\n{brief}\n"
            f"{code}"
            f"{_awareness_block(awareness_brief)}"
            "Confirm reachable issues; dismiss false positives and anything already covered by an open PR/issue."
        ),
    )


def bughunt_task(*, repo: str, repo_path: Path, awareness_brief: str = "") -> WorkerTask:
    return WorkerTask(
        id=f"{repo}-bughunt-001",
        mission="bughunt",
        title=f"Bug hunt on {repo}",
        repo=repo,
        repo_path=str(repo_path),
        intensity="high",
        prompt=(
            f"Repo: {repo} at {repo_path} (branch:dev). "
            f"Hunt logic/concurrency/error-path bugs in critical modules."
            f"{_awareness_block(awareness_brief)}"
        ),
    )


def build_tasks_from_scanners(
    *,
    repo: str,
    repo_path: Path,
    scanner_findings: list[Any],
    architecture_rules_path: Path,
    max_tasks: int = 12,
    awareness_brief: str = "",
) -> list[WorkerTask]:
    """Conductor planning heuristic (deterministic) — LLM planner can replace later."""
    tasks: list[WorkerTask] = []
    awareness_block = _awareness_block(awareness_brief)
    if scanner_findings:
        tasks.append(security_task(repo=repo, repo_path=repo_path, scanner_findings=scanner_findings,
                                   awareness_brief=awareness_brief))
    tasks.append(bughunt_task(repo=repo, repo_path=repo_path, awareness_brief=awareness_brief))
    rules_text = ""
    if architecture_rules_path.exists():
        rules_text = architecture_rules_path.read_text(encoding="utf-8")[:4000]
    tasks.append(
        WorkerTask(
            id=f"{repo}-invariants-001",
            mission="invariants",
            title=f"Architecture invariants for {repo}",
            repo=repo,
            repo_path=str(repo_path),
            intensity="high",
            prompt=(
                f"Repo: {repo}. Architecture rules excerpt:\n{rules_text}\n"
                f"Check for violations involving this repo.{awareness_block}"
            ),
        )
    )
    return tasks[:max_tasks]
