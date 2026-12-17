"""#675: a merge refresh's introduced findings split by the PR that wrote each flagged line, and the trust
report's introduced findings per merged PR by credited agent."""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import merge_credit, trust_metrics


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", rel)


@pytest.fixture
def history(tmp_path: Path) -> dict[str, object]:
    """dev: base, then PR #5 merged (two commits), PR #6 squashed, then a direct push."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _write(repo, "sub/a.py", "one = 1\n")
    _git(repo, "commit", "-qm", "base")
    before = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "sub/a.py", "one = 1\nfive_a = 5\n")
    _git(repo, "commit", "-qm", "pr5 one")
    _write(repo, "sub/b.py", "five_b = 5\n")
    _git(repo, "commit", "-qm", "pr5 two")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "-q", "--no-ff", "feat", "-m", "Merge pull request #5 from o/feat")
    _write(repo, "sub/a.py", "one = 1\nfive_a = 5\nsix = 6\n")
    _git(repo, "commit", "-qm", "Squashed fix (#6)")
    _write(repo, "sub/a.py", "one = 1\nfive_a = 5\nsix = 6\ndirect = 1\n")
    _git(repo, "commit", "-qm", "direct push")
    return {"repo": repo, "before": before, "after": _git(repo, "rev-parse", "HEAD")}


def test_the_prs_a_range_merged_and_who_owns_each_commit(history):
    repo, before, after = history["repo"], history["before"], history["after"]
    prs, owner = merge_credit.prs_in_range(repo, before, after)
    assert prs == [5, 6]
    assert sorted(set(owner.values())) == [5, 6] and len(owner) == 4  # pr5's two commits and merge, pr6's squash


def test_each_introduced_finding_goes_to_the_pr_that_wrote_its_line(history):
    repo, before, after = history["repo"], history["before"], history["after"]
    got = merge_credit.credit(repo, before, after, [("a.py", 2, "high"), ("b.py", 1, "MEDIUM"), ("a.py", 3, "LOW"),
                                                    ("a.py", 4, "HIGH"), ("a.py", 99, "HIGH")], prefix="sub/")
    assert got == {"prs": [5, 6], "introduced_by_pr": {"5": {"HIGH": 1, "MEDIUM": 1}, "6": {"LOW": 1}},
                   "introduced_unattributed": 2}  # the direct push's line, and a line blame can't find


def test_a_range_git_cannot_read_is_unknown_not_no_prs(history):
    got = merge_credit.credit(history["repo"], "f" * 40, history["after"], [("a.py", 2, "HIGH")], prefix="sub")
    assert got == {"prs": None, "introduced_by_pr": {}, "introduced_unattributed": 1}


def _row(prs, by_pr, *, repo="r", at=None, unattributed=0):
    return {"repo": repo, "at": (at or datetime.now(UTC)).isoformat(), "prs": prs, "introduced_by_pr": by_pr,
            "introduced_unattributed": unattributed}


def test_introduced_per_pr_by_credited_agent():
    now = datetime.now(UTC)
    pr_rows = [{"repo": "r", "number": n, "agent": "opus", "verified": True} for n in range(1, 11)]
    pr_rows.append({"repo": "r", "number": 11, "agent": "unknown"})
    pr_rows.append({"repo": "r", "number": 12, "agent": "sonnet", "verified": False})  # a self-reported name
    rows = [_row(list(range(1, 6)), {"1": {"MEDIUM": 2, "LOW": 4}}),
            _row([*range(5, 12), 12], {"11": {"HIGH": 1}, "12": {"HIGH": 4}}, unattributed=3),
            _row([20], {"20": {"CRITICAL": 1}}),
            {"repo": "r", "at": now.isoformat(), "introduced_by_severity": {"HIGH": 9}},  # before #675: no split
            _row([30], {"30": {"HIGH": 5}}, at=now - timedelta(days=30))]  # outside the window
    got = trust_metrics.introduced_by_agent(rows, pr_rows, now=now)
    assert (got["refreshes_split"], got["refreshes_unsplit"], got["unattributed"]) == (3, 1, 3)
    a = got["agents"]
    assert a["opus"]["prs"] == 10 and a["opus"]["introduced_medium_plus"] == 2 and a["opus"]["medium_plus_per_pr"] == 0.2
    assert "sonnet" not in a  # unverified: the claim is not that agent's
    assert a["unknown"] == {"prs": 2, "introduced_by_severity": {"HIGH": 5}, "introduced_medium_plus": 5,
                            "medium_plus_per_pr": None}  # below the floor: no rate
    assert a[trust_metrics.NOT_AGENT]["introduced_medium_plus"] == 1
