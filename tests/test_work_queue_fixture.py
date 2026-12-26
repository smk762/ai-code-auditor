"""``web/fixtures/work/queue.json`` is the work page's every-repo answer (``GET /audit/work/queue.json``).

``web/e2e/mock.ts`` serves this file unchanged, and ``auditor.work.queue`` builds ``repos`` and ``counts`` from the
same entries: the picker's per-repo open-work counts must sum to the counts the same answer reports.
"""
from __future__ import annotations

import json
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "work" / "queue.json"
OPEN_GROUPS = ("todo", "in_flight", "unverified")


def test_the_every_repo_queue_fixture_sums_its_repos_into_its_counts() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert body["repo"] == ""  # the unfiltered answer: every repo, so its counts are the per-repo sums
    for group in OPEN_GROUPS:
        assert sum(r[group] for r in body["repos"]) == body["counts"][group], group
    # every repo the picker offers holds packs: none is a name left over from a wider queue
    assert {r["repo"] for r in body["repos"]} <= {row["repo"] for row in body["rows"]}
