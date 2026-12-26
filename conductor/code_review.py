"""Optional draft-PR code-review phase (off/standard/high/max).

One fresh reviewer worker (not the author) reads the PR's diff, capped and in an untrusted-repo-data block. A PR
whose diff can't be fetched is not reviewed: a reviewer given only the URL and title can't see the change (#416).
There are no fix rounds: the fix worker's reply was never applied to the PR, so a rejected PR goes to a person.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from auditor.untrusted import NOTE as UNTRUSTED_NOTE
from auditor.untrusted import block
from conductor.draft_pr import annotate_pr_review, fetch_pr_diff
from conductor.missions import WorkerTask, extract_json_object, parse_worker_json
from conductor.schemas import CodeReviewSummary, DraftPr
from conductor.workers import run_worker

logger = logging.getLogger(__name__)

VERDICTS = ("clean", "needs_fix", "escalate")

# The diff the reviewer reads, at most: a conductor draft PR is one finding's fix, so this is room to spare
# (~12k tokens). A longer diff is cut at a line and the reviewer is told so.
MAX_DIFF_CHARS = 48_000


@dataclass(slots=True)
class ReviewConfig:
    intensity_default: str = "high"
    intensity_by_mission: dict[str, str] | None = None


def load_review_config(path: str | Path | None = None) -> ReviewConfig:
    from auditor.profile import config_path

    p = Path(path or config_path("code_review.yaml"))
    raw: dict[str, Any] = {}
    if p.exists():
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return ReviewConfig(
        intensity_default=str(raw.get("intensity_default") or "high"),
        intensity_by_mission=dict(raw.get("intensity_by_mission") or {}),
    )


def intensity_for(mission: str, cfg: ReviewConfig | None = None) -> str:
    cfg = cfg or load_review_config()
    by = cfg.intensity_by_mission or {}
    return str(by.get(mission) or cfg.intensity_default or "high")


def diff_for_review(diff: str, max_chars: int = MAX_DIFF_CHARS) -> str:
    """*diff* cut at a line to *max_chars*, in an untrusted-repo-data block, with a note when cut."""
    text = diff or ""
    cut = len(text) > max_chars
    if cut:
        text = text[:max_chars].rsplit("\n", 1)[0]
    note = f"\n(diff cut at {max_chars} characters of {len(diff)}: judge only what is shown)" if cut else ""
    return block(text) + note


def review_draft_pr(
    draft: DraftPr,
    *,
    mission: str,
    repo_path: str,
    dry_run: bool = False,
    skip: bool = False,
) -> DraftPr:
    """Run a fresh reviewer worker (not the author) on the PR's diff. Updates draft.action / code_review."""
    cfg = load_review_config()
    intensity = intensity_for(mission, cfg)
    if intensity == "off" or skip:
        return annotate_pr_review(
            draft,
            CodeReviewSummary(
                intensity=intensity if intensity != "off" else "off",
                status="review_skipped_time_budget" if skip else "skipped",
            ),
        )
    if dry_run:  # a dry run's PR URL is a placeholder: nothing to fetch, nothing to pay for
        # Nothing was reviewed, so not "clean": only a completed review makes a PR merge-ready.
        return annotate_pr_review(draft, CodeReviewSummary(intensity=intensity, status="dry_run"))

    diff = fetch_pr_diff(draft.url, repo_path)
    if not diff.strip():
        # No diff, no review: the model would judge a title. A person looks at it instead.
        return annotate_pr_review(draft, CodeReviewSummary(intensity=intensity, status="review_no_diff"))

    task = WorkerTask(
        id=f"review-{draft.repo}-0",
        mission="pr_review",
        title=f"Review draft PR {draft.url}",  # not the PR title: the worker prints this outside any fence
        repo=draft.repo,
        repo_path=repo_path,
        intensity=intensity,
        prompt=(
            f"Review draft PR {draft.url} for repo {draft.repo}.\n"
            f"Intensity: {intensity}\n"
            "You are not the author. Be skeptical.\n"
            # The PR author writes the title as well as the diff: both are data, inside the fence.
            f"{UNTRUSTED_NOTE}\nThe PR's title.\n{block(draft.title)}\n"
            f"The PR's diff.\n{diff_for_review(diff)}\n"
        ),
    )
    result = run_worker(task, dry_run=dry_run)
    again = parse_worker_json(result.raw or result.summary, task.id)
    findings = again.findings or result.findings
    # The verdict comes from the reviewer's structured JSON, never from a substring of
    # its prose ("no need to escalate", "privilege escalation", ...).
    declared = _declared_verdict(result.raw or result.summary)
    if result.status == "ESCALATE":
        # The worker's own status word: it asks for a person, and its verdict isn't a review either way.
        status = "escalate"
    elif result.status not in ("COMPLETED", "PARTIAL"):
        # The review never ran (FAILED, timeout, unparseable): say so. No verdict in its leftover text
        # changes that, "clean" as little as "escalate": a review that didn't complete declared nothing
        # about the PR.
        status = "review_failed"
    elif declared == "escalate":
        status = "escalate"
    elif not findings:
        # Merge-ready only from a review that completed and declared the PR clean: a PARTIAL review, a
        # needs_fix verdict with nothing to fix, or no structured verdict at all (prose, JSON without the
        # field, a value outside the allowed set) goes to a person.
        status = "clean" if result.status == "COMPLETED" and declared == "clean" else "escalate"
    else:
        # Findings (a "clean" verdict that lists findings contradicts itself: the findings win). Nothing
        # applies a fix, so a person takes it.
        status = "escalate"

    return annotate_pr_review(
        draft,
        CodeReviewSummary(intensity=intensity, status=status, findings_count=len(findings)),
    )


def _declared_verdict(raw: str) -> str:
    """The reviewer's explicit ``verdict`` field (clean|needs_fix|escalate), or ''.

    The JSON is found among any code or dict literals the reply quotes; a verdict outside
    the allowed set ("approved", "pass", ...) is no declared verdict."""
    data = extract_json_object(raw or "", "verdict")
    if not data:
        return ""
    verdict = re.sub(r"[\s-]+", "_", str(data.get("verdict") or "").strip().lower())
    return verdict if verdict in VERDICTS else ""
