"""ui_night._problems: blank or missing reasons never crash the night page."""
from __future__ import annotations

import json

from auditor import ui_night


def _m(status, summary="", reason="", id_="r-m-001"):
    return {"id": id_, "status": status, "summary": summary, "escalate_reason": reason}


def test_an_escalated_mission_already_asked_as_a_decision_is_listed_once(tmp_path):
    run = "rest-20261230T080000-abc123"
    (tmp_path / "conductor" / run).mkdir(parents=True)
    (tmp_path / "conductor" / run / "repo-m-001.json").write_text(json.dumps(
        {"task": {"id": "repo-m-001", "mission": "m"}, "result": {"status": "ESCALATED", "escalate_reason": "needs a call"}}))
    (tmp_path / "mithrandir").mkdir()
    (tmp_path / "mithrandir" / "LATEST.json").write_text(json.dumps({"run_id": run, "decisions_needed": [{"id": "repo-m-001"}]}))
    problems = ui_night.night_data(tmp_path)["session"]["problems"]
    assert not any("repo-m-001" in p.get("missions", []) for p in problems)


def test_whitespace_only_reason_falls_back_instead_of_crashing():
    out = ui_night._problems([_m("FAILED", reason="\n  \n", summary="  tool crashed\nmore")], None)
    assert out[0]["text"] == "failed: tool crashed"
    out = ui_night._problems([_m("ESCALATED", reason=" ", summary="\n")], None)
    assert out[0]["text"] == "escalated: no reason recorded"


def test_missing_or_none_summary_does_not_crash():
    missions = [{"id": "a", "status": "RUNNING", "summary": None, "escalate_reason": None},
                {"id": "b", "status": "DONE"},
                _m("PARTIAL", summary="\n  repo not found on disk\n", id_="c")]
    out = ui_night._problems(missions, None)
    assert out == [{"kind": "mission", "text": "incomplete: repo not found on disk", "missions": ["c"]}]
