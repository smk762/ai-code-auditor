"""A draft PR with no repo name is spoken as "pull request #N", never "None#N" or "#N" (#ed8c17a781)."""
from __future__ import annotations

from conductor.briefing import build_briefing, render_speakable_markdown
from conductor.schemas import DraftPr, FindingsSummary, MithrandirStatus, RestWindowInfo
from conductor.wrapup import build_status


def _status(pr: DraftPr) -> MithrandirStatus:
    """The real producer path: wrap_up reads the session's draft PRs through build_status."""
    return build_status(
        run_id="rest-20260101T003000-abc123", ended_reason="completed",
        window=RestWindowInfo(start="00:30", end="06:00"), repos=["argus-ci"], scanner_counts={},
        findings=FindingsSummary(), draft_prs=[pr], decisions_needed=[], worker_stats={},
    )


def _pr(repo: str, url: str = "https://github.com/smk762/ai-code-auditor/pull/42") -> DraftPr:
    return DraftPr(url=url, title="t", severity="HIGH", repo=repo, action="review")


def test_a_numbered_pr_with_a_repo_still_reads_repo_hash_n() -> None:
    md = render_speakable_markdown(_status(_pr("ai-code-auditor")))
    assert "ai-code-auditor#42" in md


def test_a_numbered_pr_without_a_repo_does_not_say_none_hash() -> None:
    for empty in ("", None):
        pr = _pr("")
        object.__setattr__(pr, "repo", empty)  # the wire can carry null for repo
        md = render_speakable_markdown(_status(pr))
        assert "pull request #42" in md
        assert "None#" not in md and "#42" not in md.replace("pull request #42", "")


def test_an_unnumbered_pr_without_a_repo_still_falls_back_to_a_pull_request() -> None:
    md = render_speakable_markdown(_status(_pr("", url="")))
    assert "a pull request" in md and "None" not in md


def test_the_spoken_brief_passes_the_tts_rules() -> None:
    md, speakable = build_briefing(_status(_pr("")))
    assert speakable and "pull request #42" in md
