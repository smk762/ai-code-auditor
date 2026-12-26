"""The parts of the trust documents the trust pages read (``auditor/ui_trust.py``): the same numbers as the whole
document, and none of what no page shows."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import autonomy as au
from auditor import harness_changes, trust_eval, trust_policy, trust_status, ui_trust
from auditor import trust_metrics as tm
from tests.test_autonomy import CC, _pr, _units
from tests.test_trust_metrics import LINT, PYTEST, pack, scan

WAIVED = "validate_patch passed (repo=x, tool=lint_only, evidence=waiver)"


def _report() -> dict:
    packs = [
        pack("pack-x-0000000001", title="Missing timeout on HTTP call", status="resolved", history=[("resolved", 5, LINT)]),
        pack("pack-x-0000000002", title="Unclosed file", status="resolved", line=90, history=[("resolved", 5, PYTEST)]),
        pack("pack-y-0000000003", title="Race on shutdown", status="resolved", repo="y", history=[("resolved", 6, WAIVED)]),
        pack("pack-y-0000000004", title="Open one", repo="y"),
    ]
    scans = [scan("s1", 1, [("app.py", "Missing timeout on HTTP call", 10)]),
             scan("s2", 8, [("app.py", "Missing timeout on HTTP call", 12)])]
    prs = [{"repo": "x", "number": n, "title": "fix(x): 1 pack", "url": f"https://github.com/o/x/pull/{n}", "body": "",
            "merged_at": (datetime.now(UTC) - timedelta(days=n)).isoformat(), "merge_sha": "a" * 40, "trailers": True,
            "pack_ids": ["pack-x-0000000001"], "commits": []} for n in (3, 40)]
    return tm.compute(packs, scans, prs, lambda repo: [])


def _store(out: Path, report: dict) -> None:
    (out / tm.REPORT_NAME).write_text(json.dumps(report), encoding="utf-8")


def test_the_headline_is_the_reports_own_numbers(client: TestClient, tmp_path: Path) -> None:
    rep = _report()
    _store(tmp_path, rep)
    got = client.get("/audit/trust/headline.json").json()
    whole = client.get("/audit/trust.json").json()
    for part in ("false_resolve", "recurrence", "scan_persistence", "agent_prs"):
        assert got[part] == {k: whole[part][k] for k in got[part]}, part
    assert got["recurrence"]["regressed"] == 1 and got["reopen_rate"] == whole["reopen"]["rate"]
    assert got["inputs"]["open_finding_packs"] == whole["headline"]["open_finding_packs"]
    assert got["agent_prs"]["mature_days"] == whole["agent_prs"]["mature_days"] > 0


def test_the_headline_holds_without_a_pr_list(client: TestClient, tmp_path: Path) -> None:
    _store(tmp_path, tm.compute([], [], None, None))
    assert client.get("/audit/trust/headline.json").json()["agent_prs"] is None
    assert client.get("/audit/trust/activity.json").json()["agent_prs"] is None


def test_evidence_and_activity_hold_the_reports_rows_and_nothing_else(client: TestClient, tmp_path: Path) -> None:
    rep = _report()
    _store(tmp_path, rep)
    ev = client.get("/audit/trust/evidence.json").json()
    assert {r["repo"] for r in ev["repos"]} == {"x", "y"}
    for r in ev["repos"]:
        assert r["validator"] == rep["false_resolve"]["by_repo"].get(r["repo"], {}).get("validator", 0)
        assert r["lint_rate"] == rep["false_resolve"]["by_repo"].get(r["repo"], {}).get("rate")
        assert r["regressed"] == rep["recurrence"]["by_repo"].get(r["repo"], {}).get("regressed", 0)
    assert ev["causes"]["total"] == rep["outcome_causes"]["total"]
    assert ev["runtime"]["total"] == rep["runtime_unchecked"]["total"]
    act = client.get("/audit/trust/activity.json").json()
    assert [r["pack_id"] for r in act["recurrences"]] == [e["pack_id"] for e in rep["recurrence"]["examples"]]
    assert act["recurrences_total"] == 1 and act["flow"] == rep["flow"]
    assert [p["number"] for p in act["agent_prs"]["prs"]] == [3, 40]
    for body in (ev, act):
        assert not {"by_unit", "by_scope"} & set(body)


def test_a_long_list_of_examples_is_cut_and_its_count_is_not() -> None:
    rep = _report()
    rows = [{"pack_id": f"p{i}", "repo": "x", "outcome": "waived", "rule": "", "title": "t"} for i in range(20)]
    rep["outcome_causes"].update(total=20, by_cause={"unknown": 20}, examples={"unknown": rows})
    got = ui_trust.evidence(rep)["causes"]
    assert len(got["examples"]["unknown"]) == ui_trust.CAUSE_EXAMPLES and got["by_cause"]["unknown"] == 20


@pytest.mark.parametrize("part", ["headline", "evidence", "activity"])
def test_no_report_yet_says_how_to_make_one(client: TestClient, part: str) -> None:
    r = client.get(f"/audit/trust/{part}.json")
    assert r.status_code == 404 and "ai-audit trust" in r.json()["detail"]
    assert client.get("/audit/trust/history.json").json() == {"history": []}


def test_the_history_is_the_whole_documents(client: TestClient, tmp_path: Path) -> None:
    rows = [{"at": "2026-11-02T01:00:00+00:00", "scan_persistence": 0.5, "recurrence_rate": 0.1, "recurrence_observed": 4}]
    (tmp_path / tm.HISTORY_NAME).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    assert client.get("/audit/trust/history.json").json() == client.get("/audit/trust.json?history=1").json()
    assert len(client.get("/audit/trust/history.json").json()["history"]) == 1


def test_a_units_row_is_what_the_whole_document_says(client: TestClient, tmp_path: Path) -> None:
    au.refresh(tmp_path, trust_report={"by_unit": {
        **_units([_pr(i, days_ago=40 - i, fixes=("f" * 40,) if i == 2 else ()) for i in range(4)]),
        **_units([_pr(9, tiers=("HIGH",), reverts=("b" * 40,))], tier="HIGH")}}, cfg=au.load_config())
    doc = client.get("/audit/trust/ranks.json").json()
    got = client.get("/audit/trust/units.json").json()
    whole = {c["unit"]: c for c in doc["units"]}
    assert {r["unit"] for r in got["units"]} == {k for k, c in whole.items() if c["history"]} >= {f"{CC}/LOW", f"{CC}/HIGH"}
    assert {(r["agent"], r["tier"]) for r in got["no_history"]} == {(c["agent"], c["tier"]) for c in whole.values()
                                                                   if not c["history"]}
    state = {u["unit"]: u for u in trust_policy.build(tmp_path)["state"]["units"]}
    for r in got["units"]:
        c = whole[r["unit"]]
        assert (r["rank"], r["run"], r["n"], r["harms"]) == (c["rank"], c["run"]["run"], c["run"]["n"], c["run"]["harms"])
        assert r["blocker"] == (c["next"]["needs"][0]["text"] if c["next"]["needs"] else None)
        assert (r["run"], r["harms"], r["waiting_labels"], r["verdict"], r["came_back"], r["packs"], r["lower"],
                r["upper"]) == tuple(state[r["unit"]][k] for k in ("run", "harms", "candidates", "verdict", "came_back",
                                                                   "packs", "lower", "upper"))


def test_the_gates_are_the_policys_with_the_last_readings(client: TestClient, tmp_path: Path) -> None:
    before = client.get("/audit/trust/gates.json").json()
    assert before["summary"] is None and before["exit"] is None and before["gates"][0]["status"] == "insufficient"
    trust_eval.evaluate(tmp_path)
    got = client.get("/audit/trust/gates.json").json()
    read = {g["id"]: g for g in client.get("/audit/trust/eval.json").json()["gates"]}
    assert [g["id"] for g in got["gates"]] == [g["id"] for g in trust_policy.build(tmp_path)["gates"]["gates"]]
    for g in got["gates"]:
        for k in ("status", "value", "n", "threshold", "op", "min_n", "interval", "bound_note", "informational"):
            assert g[k] == read[g["id"]][k], (g["id"], k)
    assert got["summary"]["fail"] == sum(g["status"] == "fail" and not g["informational"] for g in got["gates"])


@pytest.mark.parametrize("report", [[], None, "text", {"gates": [None, "not a gate"]}])
def test_non_object_or_malformed_gate_readings_are_treated_as_no_evaluation(client: TestClient, tmp_path: Path,
                                                                            report: object) -> None:
    """The gates endpoint tolerates a partially overwritten evaluation report."""
    (tmp_path / trust_eval.REPORT_NAME).write_text(json.dumps(report), encoding="utf-8")

    response = client.get("/audit/trust/gates.json")

    assert response.status_code == 200
    body = response.json()
    assert body["summary"] is None and body["exit"] is None
    assert body["gates"] and all(g["interval"] is None and g["bound_note"] == "" for g in body["gates"])


def test_the_policy_parts_cover_the_whole_policy(client: TestClient) -> None:
    """A block added to the policy document must reach one of its pages."""
    doc = client.get("/audit/trust/policy.json").json()
    rules, merge, tag = (client.get(f"/audit/trust/policy/{p}.json").json() for p in ("rules", "merge", "tag"))
    assert rules["defines"] == doc["defines"] and rules["earned"] == doc["earned"]
    assert {**rules["unlocks"], "merge_route": merge["merge_route"], "tag_route": tag["tag_route"]} == doc["unlocks"]
    grants = {**merge["merge_grants"], "live": doc["overrides"]["merge_grants"]["live"]}  # live: grants.json
    assert {**rules["overrides"], "merge_grants": grants, "tag_grants": tag["tag_grants"]} == doc["overrides"]
    # the units are units.json, the gates gates.json
    assert set(doc) == {"generated_at", "profile", "defines", "earned", "unlocks", "overrides", "state", "gates"}


def test_a_bad_policy_is_an_error_on_every_part(client: TestClient, monkeypatch) -> None:
    def bad(*a, **kw):
        raise ValueError("ceiling: nope")

    monkeypatch.setattr(trust_policy, "build", bad)
    monkeypatch.setattr(trust_status, "build", bad)
    for path in ("policy/rules", "policy/merge", "policy/tag", "units"):
        r = client.get(f"/audit/trust/{path}.json")
        assert r.status_code == 500 and "ceiling: nope" in r.json()["detail"], path


def test_the_tagging_state_is_the_ranks_documents_block(client: TestClient) -> None:
    assert client.get("/audit/trust/tagging/state.json").json() == client.get("/audit/trust/ranks.json").json()["tagging"]


def test_harness_changes_page_and_filter_and_give_everything_by_default(client: TestClient, tmp_path: Path) -> None:
    for i in range(5):
        harness_changes.add(tmp_path, component="guard", change=f"change {i}", rationale="a reason long enough to be kept", metric="manual:x",
                            better="up", before={"value": 0.5, "n": 10, "min_n": 5})
    ids = [c["id"] for c in harness_changes.report(tmp_path)["changes"]]
    harness_changes.observe(tmp_path, ids[1], after={"value": 0.7, "n": 10, "min_n": 5})
    whole = client.get("/audit/trust/harness-changes.json").json()
    assert [c["id"] for c in whole["changes"]] == ids and whole["total"] == 5
    page = client.get("/audit/trust/harness-changes.json?limit=2&offset=1").json()
    assert [c["id"] for c in page["changes"]] == ids[1:3] and page["total"] == 5 and page["counts"] == whole["counts"]
    judged = client.get("/audit/trust/harness-changes.json?state=as_expected&limit=10").json()
    assert [c["id"] for c in judged["changes"]] == [ids[1]] and judged["total"] == 1
    assert judged["counts"]["waiting"] == 4, "the counts are of every change"


def test_a_fixture_observation_is_never_before_the_change_it_measures() -> None:
    # web/fixtures/trust/harness-changes.json is the UI's fixture of the harness change log: a nightly
    # observation dated before its change is an impossible timeline, and the since-change readings would pass on it.
    path = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "trust" / "harness-changes.json"
    changes = json.loads(path.read_text(encoding="utf-8"))["changes"]
    early = [c["id"] for c in changes if c.get("latest") and c["latest"]["at"] < c["at"]]
    assert early == [], "observations dated before the change they measure"
