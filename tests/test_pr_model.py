"""``auditor.pr_model``: dependency references in PR and issue bodies."""
from __future__ import annotations

import pytest

from auditor.pr_model import parse_dependants, parse_dependencies


@pytest.mark.parametrize("body", ["Depends on PR#12", "depends on PR #12", "Blocked by issue#12",
                                  "waiting on pull request #12"])
def test_a_pr_or_issue_prefix_with_or_without_a_space_is_this_repo(body: str) -> None:
    # pack-ai-code-auditor-8ceba44ab5: "PR#12" skipped the prefix (it needed whitespace) and matched the
    # repo#N form, recording a dependency on o/PR#12, a repo that doesn't exist.
    assert parse_dependencies(body, owner="o", repo="r") == [{"slug": "o/r", "number": 12, "verb": "depends"}]
    assert parse_dependants(body.replace("Depends on", "Blocks").replace("depends on", "blocks")
                            .replace("Blocked by", "blocks").replace("waiting on", "blocks"),
                            owner="o", repo="r") == [{"slug": "o/r", "number": 12}]


def test_a_repo_named_like_a_word_still_parses_as_a_repo() -> None:
    assert parse_dependencies("Depends on argus-halo#9", owner="o", repo="r") == [
        {"slug": "o/argus-halo", "number": 9, "verb": "depends"}]
