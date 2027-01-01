"""Usage joined to PRs (#1612): every session once, a session with several PRs split, and nothing dropped."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from auditor import audit_api, pr_usage, profile, session_usage
from auditor.spend_ledger import SpendLedger
from tests.test_session_usage import LOOP, NOW, OPUS, A, B, Host, M, ran, said

SINCE, UNTIL = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 23, tzinfo=UTC)
URL = "https://github.com/me/demo/pull/"
C, D = (f"{c * 8}-0000-4000-8000-000000000000" for c in "ef")
AT = "2026-12-20T10:00:00Z"


def fact(state: str = "merged", made: str = AT) -> dict[str, Any]:
    return {"created_at": made, "merged_at": "2026-12-21T09:00:00Z" if state == "merged" else None, "state": state,
            "base": "dev"}


class Records(Host):
    """The interactive host, with the loop's logs, its ledger and what GitHub said of the PRs."""

    def facts(self, **prs: dict[str, Any]) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / pr_usage.FACTS_NAME).write_text(json.dumps(
            {"at": AT, "problems": [], "prs": {URL + n[1:]: f for n, f in prs.items()}}), encoding="utf-8")

    def ran_loop(self, name: str = "2026-12-20", **row: Any) -> None:
        log = self.out / "pack_loop" / f"{name}.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"started_at": AT, "ended_at": "2026-12-20T10:20:00Z", "billing": "api", **row}) + "\n")

    def charge(self, usd: float, key: str = "", lane: str = "pack_loop", note: str = "", at: str = AT) -> None:
        ledger = SpendLedger(self.ledger)
        ledger.record(lane, OPUS, 10, 1, key=key or None, note=note)
        with sqlite3.connect(self.ledger) as c:
            c.execute("UPDATE spend SET cost_usd = ?, ts = ? WHERE rowid = (SELECT MAX(rowid) FROM spend)",
                      (usd, datetime.fromisoformat(at).timestamp()))

    def report(self, **kw: Any) -> dict[str, Any]:
        rep = pr_usage.report(self.out, store=self.db, ledger_path=self.ledger, **{"since": SINCE, "until": UNTIL, **kw})
        for key in ("usd", "est_usd"):  # nothing is lost or counted twice, whatever the case
            assert sum(s[key] for s in rep["by_state"]) + rep["unmatched"][key] == pytest.approx(rep["total"][key], abs=1e-4)
            assert sum(r[key] for r in rep["unmatched"]["reasons"]) == pytest.approx(rep["unmatched"][key], abs=1e-4)
            assert sum(p[key] for p in [*rep["prs"], rep["outside"]]) == pytest.approx(rep["matched"][key], abs=1e-4)
        for k in pr_usage.TOKENS:
            assert (sum(p["tokens"][k] for p in [*rep["prs"], rep["outside"]]) + rep["unmatched"]["tokens"][k]) == rep["total"]["tokens"][k]
        return rep


@pytest.fixture()
def rec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Records:
    monkeypatch.setattr(pr_usage, "covered_repos", lambda: {"me/demo"})
    return Records(tmp_path)


def made(*numbers: int) -> list[dict]:
    return ran("t", "gh pr create", "\n".join(f"{URL}{n}" for n in numbers))


def by_url(rep: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["url"].rsplit("/", 1)[1]: p for p in rep["prs"]}


def test_a_merged_pr_carries_the_usage_of_both_records_and_never_one_sum(rec: Records) -> None:
    rec.write(A, said("m1", o=M), *made(1))
    rec.collect()
    rec.charge(0.5, f"pack_loop:{LOOP}:{OPUS}")
    rec.ran_loop("ci-2026-12-20", session_id=LOOP, url=URL + "1", cost_usd=9.0)  # the ledger's figure is the billed one
    rec.ran_loop(session_id=B, pr_url=URL + "1", billing="plan", cost_usd=2.0, tokens={"in": 1, "out": 2, "cache_read": 3})
    rec.facts(n1=fact())
    rep = rec.report()
    (pr,) = rep["prs"]
    assert (pr["usd"], pr["est_usd"], pr["sessions"], pr["shared_sessions"]) == (0.5, 22.0, 3, 0)
    assert pr["tokens"] == {"input": 11, "output": M + 3, "cache_write": 0, "cache_read": 3}
    assert {k: (v["usd"], v["est_usd"]) for k, v in pr["sources"].items()} == {"interactive": (0, 20.0), "loop": (0.5, 2.0)}
    assert rep["per_merged_pr"] == {"prs": 1, "usd": 0.5, "est_usd": 22.0, "tokens": pr["tokens"]}
    assert "22.5" not in json.dumps(rep)


def test_a_session_in_both_records_counts_once(rec: Records) -> None:
    rec.write(LOOP, said("l1", o=M), *made(1))
    rec.collect()  # before the loop logged it
    rec.ran_loop(session_id=LOOP, pr_url=URL + "1", cost_usd=0.75)
    rec.ran_loop("ci-2026-12-20", session_id=LOOP, url=URL + "1", cost_usd=0.75)  # and logged twice
    rec.charge(0.5, f"pack_loop:{LOOP}:{OPUS}")
    rec.charge(0.25, f"pack_loop:{LOOP}:other")  # its subagents' model
    rec.facts(n1=fact())
    rep = rec.report()
    assert (rep["total"]["sessions"], rep["total"]["usd"], rep["total"]["est_usd"]) == (1, 0.75, 0)
    assert rep["records"]["in_both_records"] == 1 and rep["prs"][0]["sessions"] == 1


def test_a_forked_session_and_a_subagent_count_once(rec: Records) -> None:
    rows = [said("m1", o=M), *made(1)]
    rec.write(A, *rows)
    rec.write(A, said("m1", o=M), said("s1", o=M), agent="x")
    rec.write(B, *({**r, "forkedFrom": {"sessionId": A, "messageUuid": "u"}} for r in rows),
              said("b1", "2026-12-20T12:00:00Z", o=M))
    rec.collect()
    rec.facts(n1=fact())
    rep = rec.report()
    assert rep["total"]["est_usd"] == 60 and rep["prs"][0]["est_usd"] == 40  # m1 and s1; the fork's own answer is apart
    assert rep["unmatched"]["est_usd"] == 20 and rep["unmatched"]["sessions"] == 1


def test_a_session_with_several_prs_is_split_and_says_so(rec: Records) -> None:
    rec.write(A, said("m1", o=M + 1), *made(1, 2, 3))
    rec.write(B, said("b1", o=M), *made(4))
    rec.collect()
    rec.facts(n1=fact(), n2=fact(), n3=fact("open"), n4=fact())
    rep = rec.report()
    got = by_url(rep)
    whole = 20 * (M + 1) / M
    assert [got[n]["est_usd"] for n in "123"] == [pytest.approx(whole / 3, abs=1e-4)] * 3  # never each PR the whole
    assert sorted(got[n]["tokens"]["output"] for n in "123") == [333333, 333334, 333334]
    assert got["1"]["shared_est_usd"] == got["1"]["est_usd"] and got["4"]["shared_est_usd"] == 0
    assert (rep["matched"]["sessions"], rep["matched"]["shared_sessions"]) == (2, 1)
    assert {s["state"]: s["prs"] for s in rep["by_state"]} == {"merged": 3, "open": 1, "closed": 0, "unknown": 0}
    assert "(partly split)" in "\n".join(pr_usage.lines(rep))


def test_what_no_pr_gets_is_its_own_figure_by_reason(rec: Records) -> None:
    rec.write(A, said("m1", o=M), {"type": "pr-link", "prRepository": "me/demo", "prNumber": 1})
    rec.write(B, said("b1", o=M), *made(2))  # printed by the command, made a week earlier
    rec.write(C, said("c1", o=M))
    rec.collect()
    rec.ran_loop(session_id=D, pr_url="", cost_usd=0.3)
    rec.charge(0.2, f"pack_loop:{LOOP}:{OPUS}")
    rec.charge(0.1, lane="wiki")
    rec.facts(n1=fact(), n2=fact(made="2026-12-13T10:00:00Z"))
    rep = rec.report()
    assert {(r["reason"], r["source"]): (r["sessions"], r["usd"], r["est_usd"]) for r in rep["unmatched"]["reasons"]} == {
        ("only_linked", "interactive"): (1, 0, 20.0), ("made_elsewhere", "interactive"): (1, 0, 20.0),
        ("no_pr", "interactive"): (1, 0, 20.0), ("no_pr", "loop"): (1, 0.3, 0),
        ("not_logged", "loop"): (1, 0.2, 0), ("server_job", "other"): (None, 0.1, 0)}
    assert rep["prs"] == [] and rep["per_merged_pr"] is None and rep["records"]["credits_refused"] == 1
    assert rep["merged_without_usage"] == rep["merged_in_window"] == 2
    text = "\n".join(pr_usage.lines(rep))
    assert "no PR (unmatched)" in text and all(r in text for r in pr_usage.REASONS)


def test_a_ledger_row_from_before_ids_is_its_sessions_and_not_charged_twice(rec: Records) -> None:
    rec.ran_loop(pick={"id": "pack-demo-1"}, pr_url=URL + "1", cost_usd=0.4)
    rec.charge(0.5, note="pack:pack-demo-1", at="2026-12-20T10:19:00Z")
    rec.charge(0.7, note="pack:pack-demo-1", at="2026-12-20T14:00:00Z")  # another session's
    rec.facts(n1=fact())
    rep = rec.report()
    assert rep["prs"][0]["usd"] == 0.5 and rep["total"]["usd"] == pytest.approx(1.2)
    assert [r["reason"] for r in rep["unmatched"]["reasons"]] == ["not_logged"]


def test_windows_side_by_side_count_a_session_once(rec: Records) -> None:
    rec.write(A, said("m1", "2026-12-10T23:59:00Z", o=M), said("m2", "2026-12-11T00:01:00Z", o=M))
    rec.collect()
    rec.ran_loop(session_id=LOOP, started_at="2026-12-10T23:50:00Z", ended_at="2026-12-11T00:10:00Z", pr_url=URL + "1")
    rec.charge(0.5, f"pack_loop:{LOOP}:{OPUS}", at="2026-12-11T00:10:00Z")
    cut = datetime(2026, 12, 11, tzinfo=UTC)
    before, after = rec.report(until=cut), rec.report(since=cut)
    assert [(r["total"]["usd"], r["total"]["est_usd"]) for r in (before, after)] == [(0.5, 20.0), (0, 20.0)]
    with pytest.raises(ValueError, match="not before"):
        rec.report(since=UNTIL)


def test_a_window_cut_mid_day_is_refused(rec: Records) -> None:
    """The store knows days only: two windows meeting at noon would both count that day's interactive usage."""
    rec.write(A, said("m1", "2026-12-11T09:00:00Z", o=M))
    rec.collect()
    noon = datetime(2026, 12, 11, 12, tzinfo=UTC)
    for bound in ({"until": noon}, {"since": noon}):
        with pytest.raises(ValueError, match="whole UTC days"):
            rec.report(**bound)


def test_a_ledger_row_joins_its_sessions_line_that_has_no_id(rec: Records) -> None:
    rec.ran_loop(pick={"id": "pack-demo-1"}, pr_url=URL + "1", cost_usd=0.4)
    rec.charge(0.5, f"pack_loop:{LOOP}:{OPUS}", note="pack:pack-demo-1", at="2026-12-20T10:19:00Z")
    rec.ran_loop(session_id=B, pick={"id": "pack-demo-2"}, pr_url=URL + "2", cost_usd=0.1)
    rec.charge(0.7, f"pack_loop:{A}:{OPUS}", note="pack:pack-demo-2", at="2026-12-20T10:19:00Z")  # not B's
    rep = rec.report()
    assert {n: p["usd"] for n, p in by_url(rep).items()} == {"1": 0.5, "2": 0.1}
    assert rep["total"]["usd"] == pytest.approx(1.3) and rep["total"]["sessions"] == 3


def _with_an_outside_repo(rec: Records) -> None:
    rec.write(A, said("m1", o=M), *made(1))
    rec.write(B, said("b1", o=M), *ran("u", "gh pr create", "https://github.com/me/hush/pull/5\n"
                                                            "https://github.com/other/demo/pull/6"))
    rec.collect()
    rec.out.mkdir(exist_ok=True)
    (rec.out / pr_usage.FACTS_NAME).write_text(json.dumps({"at": AT, "prs": {URL + "1": fact()}, "problems": [
        {"repo": r, "problem": "403", "count": 1} for r in ("me/hush", "other/demo", "me/demo")]}))


def test_only_the_auditors_repos_are_named_and_the_totals_hold(rec: Records) -> None:
    _with_an_outside_repo(rec)
    rep = rec.report()  # Records.report holds the sums to the totals
    text = json.dumps(rep) + "\n".join(pr_usage.lines(rep))
    assert "hush" not in text and "other/demo" not in text  # nor another owner's repo of a covered name
    assert list(by_url(rep)) == ["1"] and rep["total"]["est_usd"] == 40
    assert (rep["outside"]["label"], rep["outside"]["prs"], rep["outside"]["est_usd"]) == (
        "repos outside the auditor", 2, 20)
    assert rep["records"]["facts_problems"] == [{"repo": "me/demo", "problem": "403", "count": 1},
                                                {"repo": None, "problem": "not read", "count": 2}]
    assert pr_usage.hide_outside(rep, {"me/demo"}) == rep
    named = rec.report(all_repos=True)
    assert len(named["prs"]) == 3 and named["outside"]["prs"] == 0 and "me/hush" in json.dumps(named)


def test_the_covered_repos_are_the_enabled_ones_by_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    class Repo:
        name = "demo"

    class Config:
        repos = [Repo]
    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: Config)
    monkeypatch.setattr("auditor.merge_poll.list_poll_targets", lambda: [("demo", "Me/demo"), ("off", "me/off")])
    assert pr_usage.covered_repos() == {"me/demo"}

    def broken() -> Any:
        raise ValueError("bad config")
    monkeypatch.setattr("auditor.config.load_ecosystem_config", broken)
    assert pr_usage.covered_repos() == set()


def test_the_stored_and_served_reports_name_no_outside_repo(rec: Records, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_an_outside_repo(rec)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(rec.out))
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(rec.ledger))
    monkeypatch.setenv("AI_AUDIT_SESSION_USAGE_DB", str(rec.db))
    build = pr_usage.report
    monkeypatch.setattr(pr_usage, "report", lambda out: build(out, since=SINCE, until=UNTIL))
    pr_usage.refresh(rec.out, hub=Hub({}))
    stored = rec.out / pr_usage.REPORT_NAME
    assert "hush" not in stored.read_text() and "other/demo" not in stored.read_text()
    for name in (pr_usage.REPORT_NAME, pr_usage.FACTS_NAME):
        assert (rec.out / name).stat().st_mode & 0o777 == 0o600
    api = TestClient(audit_api.app)
    body = api.get("/audit/cost/prs.json").json()
    assert (body["prs_total"], body["outside"]["prs"]) == (1, 2)
    monkeypatch.setattr(pr_usage, "covered_repos", lambda: set())  # disabled since the night
    r = api.get("/audit/cost/prs.json")
    assert "me/demo" not in r.text and r.json()["outside"]["prs"] == 3 and r.json()["total"] == body["total"]


def test_a_pr_github_was_not_asked_about_is_unknown_not_unmerged(rec: Records) -> None:
    rec.write(A, said("m1", o=M), *made(1))
    rec.collect()
    rep = rec.report()
    assert rep["prs"][0]["state"] == "unknown" and rep["per_merged_pr"] is None
    assert "--refresh" in "\n".join(pr_usage.lines(rep))


def test_a_record_that_cannot_be_read_is_named(rec: Records) -> None:
    rep = rec.report()
    assert (rep["records"]["interactive"], rep["records"]["ledger"]) == ("missing", "unreadable")
    rec.db.write_text("not a database, and long enough to be read as one" * 40, encoding="utf-8")
    rep = rec.report()
    assert rep["records"]["interactive"] == "unreadable"
    assert "NOT COUNTED: the interactive record is unreadable" in pr_usage.lines(rep)


def test_a_model_with_no_price_is_named_and_its_tokens_kept(rec: Records) -> None:
    rec.write(A, said("m1", o=7, model="claude-new-9"))
    rec.collect()
    rep = rec.report()
    assert rep["records"]["unpriced_models"] == ["claude-new-9"] and rep["total"]["tokens"]["output"] == 7


def test_the_report_writes_neither_record_and_holds_no_session_id(rec: Records) -> None:
    rec.write(A, said("m1", o=M), *made(1))
    rec.collect()
    rec.charge(0.5, f"pack_loop:{LOOP}:{OPUS}")
    before = rec.db.read_bytes(), rec.ledger.read_bytes()
    rep = rec.report()
    assert (rec.db.read_bytes(), rec.ledger.read_bytes()) == before
    assert rep["total"]["usd"] == 0.5  # the estimate is not in what was billed
    assert A not in json.dumps(rep) and LOOP not in json.dumps(rep)


class Hub:
    def __init__(self, answers: dict[str, tuple[int, Any]]):
        self.answers, self.asked = answers, []

    def get(self, path: str) -> tuple[int, Any]:
        self.asked.append(path)
        return self.answers.get(path, (404, {}))


def _pr(n: int, made_at: str = AT, merged: str | None = None, state: str = "closed") -> dict[str, Any]:
    return {"number": n, "created_at": made_at, "merged_at": merged, "state": state, "base": {"ref": "dev"}}


def _list(repo: str, page: int = 1) -> str:
    return f"/repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&page={page}"


def test_facts_are_read_per_repo_and_a_failed_repo_keeps_what_was_known(rec: Records) -> None:
    rec.write(A, said("m1", o=1), *made(1, 9))
    rec.collect()
    rec.ran_loop(pr_url="https://github.com/me/shut/pull/5")
    shut = "https://github.com/me/shut/pull/5"
    rec.out.mkdir(exist_ok=True)
    (rec.out / pr_usage.FACTS_NAME).write_text(json.dumps({"at": AT, "problems": [], "prs": {shut: fact("open")}}))
    hub = Hub({_list("me/demo"): (200, [_pr(9, merged=AT), _pr(8, state="open"), _pr(7)]),
               "/repos/me/demo/pulls/1": (200, _pr(1, "2026-09-01T00:00:00Z", merged=AT))})
    got = pr_usage.refresh_facts(rec.out, hub=hub, now=NOW, store=rec.db)
    known = pr_usage.load_facts(rec.out)
    assert {u.rsplit("/", 1)[1]: f["state"] for u, f in known["prs"].items()} == {
        "9": "merged", "8": "open", "7": "closed", "1": "merged", "5": "open"}
    assert got["problems"] == 1 and known["problems"] == [{"repo": "me/shut", "problem": "404", "count": 1}]
    again = Hub(hub.answers)
    pr_usage.refresh_facts(rec.out, hub=again, now=NOW, store=rec.db)
    assert "/repos/me/demo/pulls/1" not in again.asked  # merged: it can't change


def test_single_pr_refresh_caps_newest_numbers_first(rec: Records, monkeypatch: pytest.MonkeyPatch) -> None:
    rec.ran_loop(pr_url="https://github.com/me/demo/pull/99")
    rec.ran_loop(pr_url="https://github.com/me/demo/pull/1000")
    monkeypatch.setattr(pr_usage, "MAX_SINGLE", 1)
    listed = [_pr(n, made_at="2026-01-01T00:00:00Z") for n in range(1, 99)]
    hub = Hub({_list("me/demo"): (200, listed),
               "/repos/me/demo/pulls/1000": (200, _pr(1000, state="open")),
               "/repos/me/demo/pulls/99": (200, _pr(99, state="open"))})

    pr_usage.refresh_facts(rec.out, hub=hub, now=NOW, store=rec.db)

    assert "/repos/me/demo/pulls/1000" in hub.asked
    assert "/repos/me/demo/pulls/99" not in hub.asked


def test_a_broken_repos_pr_does_not_use_up_the_single_pr_budget(rec: Records, monkeypatch: pytest.MonkeyPatch) -> None:
    rec.ran_loop(pr_url="https://github.com/me/shut/pull/1000")  # its listing fails, and it is the newest number
    rec.ran_loop(pr_url="https://github.com/me/demo/pull/5")
    monkeypatch.setattr(pr_usage, "MAX_SINGLE", 1)
    hub = Hub({_list("me/demo"): (200, []), "/repos/me/demo/pulls/5": (200, _pr(5, state="open"))})

    pr_usage.refresh_facts(rec.out, hub=hub, now=NOW, store=rec.db)

    assert "/repos/me/demo/pulls/5" in hub.asked
    assert "/repos/me/shut/pulls/1000" not in hub.asked


def test_facts_stop_when_github_refuses(rec: Records) -> None:
    rec.write(A, said("m1", o=1), *made(1))
    rec.collect()
    rec.ran_loop(pr_url="https://github.com/me/zoo/pull/5")
    hub = Hub({_list("me/demo"): (429, {})})
    pr_usage.refresh_facts(rec.out, hub=hub, now=NOW, store=rec.db)
    assert pr_usage.load_facts(rec.out)["problems"] == [{"repo": "me/demo", "problem": "429, stopped there", "count": 1}]
    assert len(hub.asked) == 1


def test_the_api_serves_the_stored_report(rec: Records, monkeypatch: pytest.MonkeyPatch) -> None:
    rec.out.mkdir()
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(rec.out))
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(rec.ledger))
    monkeypatch.setenv("AI_AUDIT_SESSION_USAGE_DB", str(rec.db))
    api = TestClient(audit_api.app)
    assert api.get("/audit/cost/prs.json").status_code == 404
    now = datetime.now(UTC) - timedelta(hours=2)
    at = now.isoformat()
    rec.write(A, said("m1", at, o=M), *ran("t", "gh pr create", f"{URL}1\n{URL}2", at=at))
    rec.collect(now=datetime.now(UTC))
    hub = Hub({_list("me/demo"): (200, [_pr(1, at, merged=at), _pr(2, at, state="open")])})
    pr_usage.refresh(rec.out, hub=hub)
    monkeypatch.setattr(pr_usage, "report", lambda *a, **k: pytest.fail("the API built a report"))
    body = api.get("/audit/cost/prs.json").json()  # tests/conftest.py holds it to its model
    assert body["prs_total"] == len(body["prs"]) == 2 and body["per_merged_pr"]["est_usd"] == 10
    cut = api.get("/audit/cost/prs.json?limit=1").json()
    assert (cut["prs_total"], len(cut["prs"])) == (2, 1) and cut["by_state"] == body["by_state"]


def test_the_nightly_step_never_raises_and_leaves_a_profile_out(rec: Records, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pr_usage, "refresh", lambda *a, **k: 1 / 0)
    assert "error" in pr_usage.refresh_quietly(rec.out)
    monkeypatch.setattr(profile, "active", lambda: object())
    assert "skipped" in pr_usage.refresh_quietly(rec.out)


def test_a_merged_fact_with_no_merge_time_does_not_fail_the_report(
        rec: Records, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """GitHub's facts file can say merged and still lack a time. The CLI report skips it instead of crashing."""
    import cli

    rec.write(A, said("m1", o=M), *made(1))
    rec.collect()
    rec.facts(n1={"created_at": AT, "state": "merged", "base": "dev"},
              n2={"created_at": AT, "merged_at": None, "state": "merged", "base": "dev"},
              n3={"created_at": AT, "merged_at": "", "state": "merged", "base": "dev"},
              n4={"created_at": AT, "merged_at": "not-a-time", "state": "merged", "base": "dev"},
              n5=fact(),
              n6={**fact(), "merged_at": "2026-11-01T00:00:00Z"})
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(rec.out))
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(rec.ledger))
    monkeypatch.setattr(session_usage, "store_path", lambda path=None: rec.db)
    monkeypatch.setattr(sys, "argv", ["ai-audit", "pr-usage", "--since", "2026-12-01", "--until", "2026-12-22", "--json"])
    cli.main()
    out = capsys.readouterr().out
    rep = json.loads(out[out.index("{"):])
    assert rep["merged_in_window"] == 1 and rep["merged_without_usage"] == 1
    row = next(p for p in rep["prs"] if p["url"].endswith("/1"))
    assert row["state"] == "merged" and row["merged_at"] is None


def test_the_command_prints_the_report(rec: Records, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    import cli

    rec.write(A, said("m1", o=M), *made(1))
    rec.collect()
    rec.facts(n1=fact())
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(rec.out))
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(rec.ledger))
    monkeypatch.setattr(session_usage, "store_path", lambda path=None: rec.db)
    monkeypatch.setattr(sys, "argv", ["ai-audit", "pr-usage", "--since", "2026-12-20", "--until", "2026-12-20", "--json"])
    cli.main()
    out = capsys.readouterr().out
    assert json.loads(out[out.index("{"):])["per_merged_pr"]["est_usd"] == 20
    monkeypatch.setattr(sys, "argv", ["ai-audit", "pr-usage", "--since", "soon"])
    with pytest.raises(SystemExit, match="ISO date"):
        cli.main()
    _with_an_outside_repo(rec)
    for flag, shown in (([], False), (["--all-repos"], True)):
        monkeypatch.setattr(sys, "argv", ["ai-audit", "pr-usage", "--since", "2026-12-20", "--until", "2026-12-20",
                                          "--json", *flag])
        cli.main()
        assert ("me/hush" in capsys.readouterr().out) is shown
