"""A repo's open PRs as GitHub gives them to ``auditor/pr_sort.py``, and who opened them, for the tests of what reads it."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auditor import pr_sort

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
SLUG = "owner/demo"
OPUS, HAIKU, GROK = "claude-code:claude-opus-5.6", "claude-code:claude-haiku-5.5", "cursor:grok-4.7"
MODEL = {OPUS: "claude-opus-5-6", HAIKU: "claude-haiku-5-5"}


def check(name: str = "Tests", conclusion: str | None = "SUCCESS") -> dict[str, Any]:
    return {"__typename": "CheckRun", "name": name, "conclusion": conclusion,
            "status": "COMPLETED" if conclusion else "IN_PROGRESS"}


def review(state: str = "SUCCESS", note: str = "not needed: under 400 added lines") -> dict[str, Any]:
    return {"__typename": "StatusContext", "context": "pre-merge review", "state": state, "description": note}


class Board:
    """``add`` a PR; what :mod:`auditor.pr_sort` then reads is counted in ``reads``. ``down`` makes GitHub fail."""

    def __init__(self, out: Path) -> None:
        self.out, self.nodes, self.reads = out, [], 0
        self.down = self.dev_red = False
        self.reviews_here = True
        self.owners = "/auditor/limits.py @owner\n"
        self.opened: dict[str, dict[str, Any]] = {}
        self.routed: dict[int, dict[str, Any]] = {}  # PR → the merge route's answer

    def add(self, number: int, *, author: str = OPUS, labels: tuple[str, ...] = (), checks: list[dict] | None = None,
            mergeable: str = "MERGEABLE", draft: bool = False, body: str = "", days: float = 1, fork: bool = False,
            files: tuple[str, ...] = ("src/a.py",), tracked: bool = True, **more: Any) -> dict[str, Any]:
        url, head = f"https://github.com/{SLUG}/pull/{number}", f"{number:040x}"
        node = {
            "number": number, "title": f"Change {number}", "url": url, "isDraft": draft, "isCrossRepository": fork,
            "createdAt": (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z"), "body": body, "additions": 30,
            "deletions": 4, "changedFiles": len(files), "mergeable": mergeable, "headRefName": f"fix/{number}", "headRefOid": head,
            "labels": {"nodes": [{"name": n} for n in labels]}, "latestOpinionatedReviews": {"nodes": []},
            "reviewThreads": {"nodes": []},
            "files": {"pageInfo": {"hasNextPage": False}, "nodes": [{"path": f} for f in files]},
            "commits": {"nodes": [{"commit": {"message": f"Fix it\n\nAgent: {author}"}}]},
            "tip": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": {"contexts": {
                "pageInfo": {"hasNextPage": False}, "nodes": [check(), review()] if checks is None else checks}}}}]}, **more}
        self.nodes.append(node)
        if tracked:
            self.opened[url] = {"repo": "demo", "model": MODEL.get(author, ""), "author": author, "state": "open",
                                "pack_id": f"pack-{number}"}
            self.save()
        return node

    def red(self, number: int, **kw: Any) -> None:
        self.add(number, checks=[check(conclusion="FAILURE"), review()], **kw)

    def save(self) -> None:
        d = self.out / "pack_loop"
        d.mkdir(parents=True, exist_ok=True)
        (d / "prs.json").write_text(json.dumps(self.opened))

    def read(self, slug: str) -> dict[str, Any]:
        assert slug == SLUG
        self.reads += 1
        if self.down:
            raise OSError("GitHub is down")
        return {"dev_red": self.dev_red, "owners": self.owners, "reviews_here": self.reviews_here, "prs": self.nodes}

    def route(self, repo: str, pr: int, **_kw: Any) -> dict[str, Any]:
        return self.routed.get(pr) or {"would_merge": False, "agent": None, "codes": ["over_rank"],
                                       "reasons": ["its agent's rank is pr"]}

    def rows(self) -> dict[int, dict[str, Any]]:
        snap = pr_sort.snapshot(self.out, "demo", max_age_s=0, now=NOW)
        return {r["number"]: r for r in pr_sort.rows(self.out, "demo", snap, now=NOW)}


def install(out: Path, monkeypatch: pytest.MonkeyPatch) -> Board:
    from auditor import server_merge

    board = Board(out)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")
    monkeypatch.setattr(pr_sort, "read_github", board.read)
    monkeypatch.setattr(server_merge, "preview", board.route)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    return board
