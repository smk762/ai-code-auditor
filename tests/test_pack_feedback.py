"""Agent feedback on packs (#242): recorded, shown on the brief and page, and never moves a pack."""

from __future__ import annotations

from pathlib import Path

import pytest

from auditor import pack_feedback
from auditor.agent_pack import index_path, pack_file_path, rebuild_index, write_pack
from tests.test_agent_pack import _client, _mk_pack

MSG = "The cited query is parameterised two lines above; nothing to fix."


def _seed(out: Path, pid: str = "pack-one") -> None:
    write_pack(_mk_pack(pid), out)
    rebuild_index(out)


def test_feedback_is_recorded_and_shown_on_the_brief(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path)
    client = _client(tmp_path, monkeypatch)
    r = client.post("/audit/packs/pack-one/feedback",
                    json={"category": "false_positive", "message": MSG, "agent": "claude-code:claude-opus-5.5"})
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 1 and r.json()["category"] == "false_positive"
    brief = client.get("/audit/packs/pack-one/brief").text
    assert "## Agent feedback" in brief and "**false_positive** (claude-code:claude-opus-5.5)" in brief
    summary = client.get("/audit/feedback.json").json()
    assert summary["count"] == 1 and summary["by_category"]["false_positive"] == 1
    assert summary["by_pack"] == {"pack-one": 1}


def test_feedback_never_moves_the_pack_or_its_index(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path)
    before = pack_file_path(tmp_path, "pack-one").read_bytes(), index_path(tmp_path).read_bytes()
    client = _client(tmp_path, monkeypatch)
    for cat in pack_feedback.CATEGORIES:
        assert client.post("/audit/packs/pack-one/feedback", json={"category": cat, "message": MSG}).status_code == 200
    assert (pack_file_path(tmp_path, "pack-one").read_bytes(), index_path(tmp_path).read_bytes()) == before


def test_nothing_that_resolves_closes_or_measures_packs_reads_feedback() -> None:
    root = Path(pack_feedback.__file__).resolve().parent
    for mod in ("evidence", "validator", "class_packs", "pack_gc", "revalidate", "agent_pack", "trust_metrics",
                "trust_eval", "autonomy", "extraction", "structure_packs", "outcome_causes"):
        src = (root / f"{mod}.py").read_text(encoding="utf-8")
        assert "pack_feedback" not in src, f"{mod}.py reads agent feedback: it is for people to read, never evidence"


@pytest.mark.parametrize("body, code", [
    ({"category": "nope", "message": MSG}, 422),
    ({"category": "other", "message": "short"}, 422),
    ({"category": "other", "message": "x" * 2001}, 422),
])
def test_bad_feedback_is_refused(tmp_path: Path, monkeypatch, body: dict, code: int) -> None:
    _seed(tmp_path)
    assert _client(tmp_path, monkeypatch).post("/audit/packs/pack-one/feedback", json=body).status_code == code
    assert pack_feedback.for_pack(tmp_path, "pack-one") == []


def test_feedback_on_a_missing_pack_is_404(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path)
    r = _client(tmp_path, monkeypatch).post("/audit/packs/nope/feedback", json={"category": "other", "message": MSG})
    assert r.status_code == 404


def test_feedback_needs_the_token(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path)
    client = _client(tmp_path, monkeypatch)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "tok")
    body = {"category": "other", "message": MSG}
    assert client.post("/audit/packs/pack-one/feedback", json=body).status_code == 401
    assert client.post("/audit/packs/pack-one/feedback", json=body, headers={"X-API-Token": "tok"}).status_code == 200


def test_a_torn_last_line_keeps_the_earlier_entries(tmp_path: Path) -> None:
    pack_feedback.record(tmp_path, "pack-one", category="unclear", message=MSG)
    path = tmp_path / pack_feedback.DIR_NAME / "pack-one.jsonl"
    path.write_text(path.read_text() + '{"pack_id": "pack-one", "categ')
    assert [e["category"] for e in pack_feedback.for_pack(tmp_path, "pack-one")] == ["unclear"]


def test_the_brief_shows_the_latest_few_newest_first() -> None:
    rows = [{"category": "other", "message": f"note {i}", "at": f"2026-11-{10 + i}T00:00:00+00:00"} for i in range(8)]
    section = pack_feedback.brief_section(rows)
    assert "8 report(s)" in section
    assert section.index("note 7") < section.index("note 3") and "note 2" not in section


def test_the_pack_page_lists_feedback(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path)
    client = _client(tmp_path, monkeypatch)
    client.post("/audit/packs/pack-one/feedback", json={"category": "blocked_by_env", "message": MSG})
    page = client.get("/ui/packs/pack-one").text
    assert '"feedback": [{"pack_id": "pack-one", "category": "blocked_by_env"' in page


def test_patterns_name_the_rules_agents_keep_calling_wrong_and_what_stops_them(tmp_path: Path) -> None:
    import json
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    packs = [{"id": f"n{i}", "repo": "r", "title": "a.b.noisy-rule", "status": "wontfix", "detected_at": now.isoformat()}
             for i in range(5)]
    packs += [{"id": f"g{i}", "repo": "r", "title": "good-rule: a message", "status": "wontfix" if i < 5 else "resolved",
               "detected_at": now.isoformat()} for i in range(15)]
    index_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    index_path(tmp_path).write_text(json.dumps({"packs": packs}))
    for p in packs:
        if p["status"] == "wontfix":
            pack_feedback.record(tmp_path, p["id"], category="false_positive", message=MSG)
    pack_feedback.record(tmp_path, "n0", category="harness_problem", message="the tool printed nothing at all")
    pack_feedback.record(tmp_path, "n1", category="blocked_by_env", message="one report is not a pattern yet")
    got = pack_feedback.patterns(tmp_path, now=now)
    assert [(r["rule"], r["false_positive"], r["active"]) for r in got["noisy_rules"]] == [("a.b.noisy-rule", 5, True)]
    assert [(b["category"], b["packs"]) for b in got["blocked"]] == [("harness_problem", 1)]
    assert "noisy-rule" in pack_feedback.render_patterns(got)
    assert pack_feedback.patterns(tmp_path / "none") == {"noisy_rules": [], "blocked": []}


def test_patterns_read_a_long_snake_case_title_in_linear_time(tmp_path: Path) -> None:
    """pack-ai-code-auditor-9b772a4be8: "a_b_c_… and prose" made the rule-id pattern backtrack exponentially
    (about 2^n tries for n separators); a title that isn't a rule id is now read in one pass."""
    import json
    import time
    from datetime import UTC, datetime

    title = "unvalidated" + "_x" * 24 + " leads to a crash"
    index_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    index_path(tmp_path).write_text(json.dumps({"packs": [
        {"id": "p1", "repo": "r", "title": title, "status": "wontfix"},
        {"id": "p2", "repo": "r", "title": "python.lang.x_y-z: a message", "status": "open"}]}))
    start = time.monotonic()
    got = pack_feedback.patterns(tmp_path, now=datetime.now(UTC))
    assert time.monotonic() - start < 1.0
    assert got["noisy_rules"] == []


@pytest.mark.parametrize("title,rule", [
    ("a.b.noisy-rule", "a.b.noisy-rule"), ("good-rule: a message", "good-rule"), ("x_y", "x_y"),
    ("a.b.", None), ("a..b", None), ("abc", None), ("a-", None), ("rule-id and prose", None), ("1a.b", None),
])
def test_rule_of_reads_rule_ids_as_the_old_pattern_did(title: str, rule: str | None) -> None:
    assert pack_feedback._rule_of(title) == rule
