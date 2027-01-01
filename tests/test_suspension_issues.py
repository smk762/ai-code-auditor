"""Each automatic suspension is a P0 issue until it lifts (auditor/suspension_issues.py)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auditor import suspension, suspension_issues, watchdog

SLUG = "owner/ai-code-auditor"


class FakeGitHub:
    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.comments: list[tuple[int, str]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        if method == "GET":
            assert "labels=P0" in path and "state=all" in path
            return [dict(i) for i in self.issues] + [{"number": 99, "title": "Autonomy suspended (x)", "pull_request": {}}]
        if method == "POST" and path.endswith("/issues"):
            issue = {"number": len(self.issues) + 1, "state": "open", **body}
            self.issues.append(issue)
            return issue
        n = int(path.split("/issues/")[1].split("/")[0])
        if path.endswith("/comments"):
            self.comments.append((n, body["body"]))
        else:
            next(i for i in self.issues if i["number"] == n).update(body)
        return {}


def _red(gate: str = "evidence.seeded_recall") -> dict:
    return {"at": datetime.now(UTC).isoformat(), "gates": [
        {"id": gate, "status": "fail", "op": ">=", "threshold": 1.0, "value": 5 / 6, "n": 6,
         "description": "Seeded bugs in real repos whose real test the bar finds as the reproduction"}]}


def test_an_automatic_suspension_opens_one_p0_issue_and_a_persons_opens_none(tmp_path: Path) -> None:
    gh = FakeGitHub()
    sus = suspension.auto_suspend(_red(), output_dir=tmp_path, notify=lambda _r: None)
    suspension.suspend(reason="checking a revert by hand this afternoon", by="cli", output_dir=tmp_path)
    for _ in range(2):  # every night: still the one issue
        done = suspension_issues.sync(tmp_path, gates_report=_red(), github=(SLUG, gh))
    assert done["errors"] == [] and len(gh.issues) == 1
    issue = gh.issues[0]
    assert issue["labels"] == ["P0"] and sus["id"] in issue["title"] and "evidence.seeded_recall" in issue["title"]
    due = (datetime.fromisoformat(sus["at"]) + timedelta(days=3)).date().isoformat()
    assert f"Due {due}" in issue["body"] and "83.3% (n=6)" in issue["body"] and f"--id {sus['id']}" in issue["body"]


def test_closing_the_issue_by_hand_lifts_nothing_and_it_reopens(tmp_path: Path) -> None:
    gh = FakeGitHub()
    suspension.auto_suspend(_red(), output_dir=tmp_path, notify=lambda _r: None)
    suspension_issues.sync(tmp_path, gates_report=_red(), github=(SLUG, gh))
    gh.issues[0]["state"] = "closed"
    assert suspension_issues.sync(tmp_path, github=(SLUG, gh))["reopened"] == ["#1"]
    assert gh.issues[0]["state"] == "open" and "Closing the issue lifts nothing" in gh.comments[-1][1]


def test_the_issue_closes_with_the_run_that_lifted_it(tmp_path: Path) -> None:
    gh = FakeGitHub()
    sus = suspension.suspend(reason="", by="auto:rules.fixtures", gates=["rules.fixtures"], output_dir=tmp_path,
                             now=datetime.now(UTC) - timedelta(hours=5))
    suspension_issues.sync(tmp_path, gates_report=_red("rules.fixtures"), github=(SLUG, gh))
    green = {"at": datetime.now(UTC).isoformat(),
             "gates": [{"id": "rules.fixtures", "status": "pass", "op": ">=", "threshold": 1.0}]}
    assert suspension.auto_resume(green, output_dir=tmp_path)[0]
    assert suspension_issues.sync(tmp_path, github=(SLUG, gh))["closed"] == ["#1"]
    assert gh.issues[0]["state"] == "closed" and gh.issues[0]["state_reason"] == "completed"
    assert "rules.fixtures passed on a fresh run" in gh.comments[-1][1] and sus["id"] not in {
        s["id"] for s in suspension.active(tmp_path)}
    assert suspension_issues.sync(tmp_path, github=(SLUG, gh))["closed"] == []  # once


def test_a_failed_close_is_retried_without_a_second_lift_comment(tmp_path: Path) -> None:
    """A PATCH that fails must not leave a lift comment for the next nightly run to repeat."""
    gh = FakeGitHub()
    suspension.suspend(reason="", by="auto:rules.fixtures", gates=["rules.fixtures"], output_dir=tmp_path,
                       now=datetime.now(UTC) - timedelta(hours=5))
    suspension_issues.sync(tmp_path, gates_report=_red("rules.fixtures"), github=(SLUG, gh))
    green = {"at": datetime.now(UTC).isoformat(),
             "gates": [{"id": "rules.fixtures", "status": "pass", "op": ">=", "threshold": 1.0}]}
    assert suspension.auto_resume(green, output_dir=tmp_path)[0]
    failed = {"n": 0}

    def flaky(method: str, path: str, body: Any = None) -> Any:
        if method == "PATCH" and isinstance(body, dict) and body.get("state") == "closed" and not failed["n"]:
            failed["n"] = 1
            raise RuntimeError("github 500")
        return gh(method, path, body)

    first = suspension_issues.sync(tmp_path, github=(SLUG, flaky))
    assert first["closed"] == [] and first["errors"] and "RuntimeError" in first["errors"][0]
    assert gh.issues[0]["state"] == "open"
    again = suspension_issues.sync(tmp_path, github=(SLUG, flaky))
    assert again["closed"] == ["#1"] and again["errors"] == []
    assert gh.issues[0]["state"] == "closed"
    assert len([text for _, text in gh.comments if text.startswith("Lifted ")]) == 1


def test_a_parenthesised_tag_before_the_suspension_id_still_closes_the_issue(tmp_path: Path) -> None:
    gh = FakeGitHub()
    sus = suspension.suspend(reason="", by="auto:rules.fixtures", gates=["rules.fixtures"], output_dir=tmp_path,
                             now=datetime.now(UTC) - timedelta(hours=5))
    suspension_issues.sync(tmp_path, gates_report=_red("rules.fixtures"), github=(SLUG, gh))
    gh.issues[0]["title"] = gh.issues[0]["title"].replace(" (", " (urgent) (", 1)
    gh.issues.append({"number": 2, "state": "open", "title": "Autonomy suspended (manual): unrelated note",
                      "labels": ["P0"]})
    # While active, find() still matches the edited issue and opens no duplicate.
    again = suspension_issues.sync(tmp_path, gates_report=_red("rules.fixtures"), github=(SLUG, gh))
    assert again["opened"] == [] and len(gh.issues) == 2
    # Once lifted, the close loop extracts the same suspension id and closes #1 (leaving #2 alone).
    green = {"at": datetime.now(UTC).isoformat(),
             "gates": [{"id": "rules.fixtures", "status": "pass", "op": ">=", "threshold": 1.0}]}
    assert suspension.auto_resume(green, output_dir=tmp_path)[0]
    assert suspension_issues.sync(tmp_path, github=(SLUG, gh))["closed"] == ["#1"]
    assert gh.issues[0]["state"] == "closed" and gh.issues[1]["state"] == "open"
    assert sus["id"] in gh.issues[0]["title"]


def test_find_and_close_agree_when_a_title_mentions_another_suspension_id(tmp_path: Path) -> None:
    gh = FakeGitHub()
    older = suspension.suspend(reason="", by="auto:rules.fixtures", gates=["rules.fixtures"], output_dir=tmp_path,
                               now=datetime.now(UTC) - timedelta(hours=5))
    newer = suspension.suspend(reason="", by="auto:evidence.seeded_recall", gates=["evidence.seeded_recall"],
                               output_dir=tmp_path, now=datetime.now(UTC) - timedelta(hours=4))
    gh.issues.append({"number": 1, "state": "open", "labels": ["P0"],
                      "title": f"Autonomy suspended ({older['id']}): see also ({newer['id']})"})
    done = suspension_issues.sync(tmp_path, gates_report=_red("evidence.seeded_recall"), github=(SLUG, gh))
    assert done["opened"] == ["#2"] and newer["id"] in gh.issues[1]["title"]


def test_the_lifted_comment_screens_the_reason_before_it_leaves_the_host(tmp_path: Path) -> None:
    gh = FakeGitHub()
    sus = suspension.suspend(reason="", by="auto:rules.fixtures", gates=["rules.fixtures"], output_dir=tmp_path,
                             now=datetime.now(UTC) - timedelta(hours=5))
    suspension_issues.sync(tmp_path, gates_report=_red("rules.fixtures"), github=(SLUG, gh))
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    green = {"at": datetime.now(UTC).isoformat(),
             "gates": [{"id": "rules.fixtures", "status": "pass", "op": ">=", "threshold": 1.0}]}
    suspension.resume(sus["id"], reason=f"fixed the checker, it leaked {key} in a log", gates_report=green,
                      by="cli", output_dir=tmp_path)
    assert suspension_issues.sync(tmp_path, github=(SLUG, gh))["closed"] == ["#1"]
    assert key not in gh.comments[-1][1] and "fixed the checker" in gh.comments[-1][1]


def test_no_token_is_reported_and_a_profile_refuses(tmp_path: Path, monkeypatch) -> None:
    for var in ("GITHUB_TOKEN", "GH_TOKEN", "AI_AUDIT_GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    assert suspension_issues.sync(tmp_path)["errors"] == ["no GitHub token or no GitHub mirror for this repo"]
    from auditor import profile

    monkeypatch.setattr(profile, "active", lambda: type("P", (), {"name": "p"})())
    with pytest.raises(profile.ProfileRefused):
        suspension_issues.sync(tmp_path, github=(SLUG, FakeGitHub()))
    assert suspension_issues.sync_quietly(tmp_path).startswith("skipped")


@pytest.mark.parametrize("text", ["{cut short", "[1, 2]"])
def test_the_nightly_step_says_when_the_gates_report_cannot_be_read(tmp_path: Path, monkeypatch, text: str) -> None:
    """The issues follow the suspension records either way; an unreadable report is named, not passed over."""
    for var in ("GITHUB_TOKEN", "GH_TOKEN", "AI_AUDIT_GITHUB_TOKEN"):  # no token: the step reaches no forge
        monkeypatch.delenv(var, raising=False)
    quiet = suspension_issues.sync_quietly(tmp_path)  # no gate run yet: nothing to say about the report
    assert "no GitHub token" in quiet and "gates report" not in quiet
    (tmp_path / "trust_eval.json").write_text(text)
    assert suspension_issues.sync_quietly(tmp_path) == f"{quiet}, gates report unreadable (trust_eval.json): " \
                                                       "a new issue names its gates only"
    (tmp_path / "trust_eval.json").write_text('{"gates": []}')
    assert suspension_issues.sync_quietly(tmp_path) == quiet


def test_an_issue_past_the_tenth_page_is_still_found_so_no_duplicate_opens(tmp_path: Path) -> None:
    """A full tenth page is not the end of state=all: stopping there misses an older issue and opens another."""
    sus = suspension.auto_suspend(_red(), output_dir=tmp_path, notify=lambda _r: None)
    old = {"number": 7, "state": "open", "labels": ["P0"],
           "title": f"Autonomy suspended ({sus['id']}): evidence.seeded_recall failed"}
    posted: list[Any] = []
    seen: list[int] = []

    def call(method: str, path: str, body: Any = None) -> Any:
        if method == "GET":
            assert "labels=P0" in path and "state=all" in path and "per_page=100" in path
            page = int(path.rsplit("page=", 1)[1])
            seen.append(page)
            if page <= 10:
                return [{"number": page * 100 + i, "state": "open", "title": f"other P0 {page}-{i}",
                         "labels": ["P0"]} for i in range(100)]
            if page == 11:
                return [dict(old)]
            return []
        if method == "POST" and path.endswith("/issues"):
            posted.append(body)
            return {"number": 8, "state": "open", **(body or {})}
        raise AssertionError(f"{method} {path}")

    done = suspension_issues.sync(tmp_path, gates_report=_red(), github=(SLUG, call))
    assert done["opened"] == [] and done["errors"] == [] and posted == []
    assert seen == list(range(1, 12))


def test_the_watchdog_warns_while_a_suspension_holds_and_fails_once_it_is_overdue(tmp_path: Path) -> None:
    assert [c.status for c in watchdog.check_suspensions(output_dir=tmp_path)] == ["ok"]
    at = datetime(2026, 12, 16, 19, 39, tzinfo=UTC)
    sus = suspension.suspend(reason="", by="auto:evidence.seeded_recall", gates=["evidence.seeded_recall"],
                             output_dir=tmp_path, now=at)
    [held] = watchdog.check_suspensions(output_dir=tmp_path, now=at + timedelta(days=2))
    assert held.status == "warn" and "due 2026-12-19" in held.detail and "lifts the night" in held.next_step
    [late] = watchdog.check_suspensions(output_dir=tmp_path, now=at + timedelta(days=3, hours=1))
    assert late.status == "fail" and late.name == f"suspension:overdue:{sus['id']}" and "overdue" in late.detail
    # the all-clear shares the failures' family (the name before the first colon), so a lifted one reads as cleared
    assert late.name.split(":")[0] == watchdog.check_suspensions(output_dir=tmp_path / "x")[0].name
