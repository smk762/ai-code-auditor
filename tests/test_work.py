"""The work page (auditor/work.py): every pack a repo needs done, its trend, and the agent hand-off by API."""
from __future__ import annotations

import json
import shlex
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import trust_metrics as tm
from auditor import work

NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)  # a Wednesday


def at(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


def pv(pid: str, *, kind: str = "nightly", status: str = "open", repo: str = "r",
       history: list[tuple[str, float]] = ()) -> tm.PackView:
    return tm.pack_view({"work_item_id": pid, "kind": kind, "status": status, "repo": {"name": repo},
                         "location": {"file_path": f"/m/{repo}/a.py"}, "narrative": {"title": pid},
                         "provenance": {"detected_at": at(0), "run_id": "r"},
                         "status_history": [{"status": s, "at": at(d), "note": ""} for s, d in history]})


def entry(pid: str, *, kind: str = "nightly", status: str = "open", repo: str = "r", severity: str = "HIGH",
          score: float = 1.0) -> dict:
    return {"id": pid, "kind": kind, "status": status, "repo": repo, "severity": severity, "score": score,
            "title": f"title {pid}", "file_path": f"/m/{repo}/app/x.py", "line": 3, "status_updated_at": at(1)}


def write_index(out: Path, entries: list[dict]) -> None:
    (out / "agent_packs").mkdir(parents=True, exist_ok=True)
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))


# ── the trend ────────────────────────────────────────────────────────────────

def test_closures_count_each_move_into_an_outcome_by_week() -> None:
    packs = [
        pv("a", status="resolved", history=[("claimed", 3), ("resolved", 2), ("resolved", 1)]),  # one closure
        pv("b", status="resolved", history=[("wontfix", 20), ("open", 15), ("resolved", 9)]),     # closed twice
        pv("c", status="obsolete", history=[("obsolete", 400)]),                                 # outside the window
        pv("w", kind="world_model", history=[("resolved", 1)]),                                   # context, not work
        pv("o", repo="other", history=[("wontfix", 1)]),
    ]
    rows = work.closures(packs, NOW)
    assert set(rows) == {"r", "other"}
    weeks = rows["r"]
    assert len(weeks) == work.TREND_WEEKS and weeks[-1]["week"] == "2026-11-30"
    total = {o: sum(w[o] for w in weeks) for o in work.OUTCOMES}
    assert total == {"resolved": 2, "wontfix": 1, "obsolete": 0}
    assert weeks[-1]["resolved"] == 1  # a, two days ago


def test_refresh_snapshots_once_a_day_and_never_rewrites_the_log(tmp_path: Path) -> None:
    packs = [pv("a"), pv("b", status="claimed"), pv("c", status="unverified"), pv("d", status="resolved"),
             pv("w", kind="world_model")]
    work.refresh(tmp_path, packs, now=NOW)
    first = (tmp_path / work.HISTORY_NAME).read_text()
    assert [json.loads(x) for x in first.splitlines()] == [
        {"date": "2026-12-02", "repo": "r", "todo": 1, "in_flight": 1, "unverified": 1}]
    work.refresh(tmp_path, packs, now=NOW + timedelta(hours=3))  # same day: nothing appended
    assert (tmp_path / work.HISTORY_NAME).read_text() == first
    # The next day the repo has no open work left: a zero row, so its line reaches the floor, and day one stays as written.
    t = work.refresh(tmp_path, [pv("a", status="resolved", history=[("resolved", 0)])], now=NOW + timedelta(days=1))
    text = (tmp_path / work.HISTORY_NAME).read_text()
    assert text.startswith(first)
    assert json.loads(text.splitlines()[-1]) == {"date": "2026-12-03", "repo": "r", "todo": 0, "in_flight": 0, "unverified": 0}
    assert [s["todo"] for s in t["repos"]["r"]["backlog"]] == [1, 0]
    assert json.loads((tmp_path / work.TREND_NAME).read_text())["repos"]["r"]["backlog"] == t["repos"]["r"]["backlog"]


def test_the_trust_refresh_writes_the_work_trend_and_a_failure_there_never_stops_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(tm, "build", lambda out, **kw: (kw["packs_out"].extend([pv("a")]),
                                                        {"generated_at": NOW.isoformat(), "headline": {},
                                                         "inputs": {"scans": 1}})[1])
    tm.refresh(tmp_path)
    assert json.loads((tmp_path / work.TREND_NAME).read_text())["repos"]["r"]["backlog"][0]["todo"] == 1

    def boom(*a, **k):
        raise RuntimeError("chart broke")
    monkeypatch.setattr(work, "refresh", boom)
    (tmp_path / tm.REPORT_NAME).unlink()  # the first refresh wrote one: only this refresh may make it exist
    tm.refresh(tmp_path)  # still writes the trust report
    assert (tmp_path / tm.REPORT_NAME).exists()


# ── the page's data ──────────────────────────────────────────────────────────

def test_work_data_lists_every_kind_but_context_and_reads_no_pack_file(tmp_path: Path, monkeypatch) -> None:
    write_index(tmp_path, [entry("f1"), entry("d1", kind="diff_audit", severity="LOW"),
                           entry("x1", kind="extraction", status="in_progress"), entry("a1", kind="architecture", status="wontfix"),
                           entry("wm", kind="world_model"), entry("o1", repo="other")])
    monkeypatch.setattr(tm, "load_packs", lambda *_: pytest.fail("the page must not load pack files"))
    d = work.work_data(tmp_path)
    assert "items" not in d and {r["repo"]: r["todo"] for r in d["repos"]} == {"r": 2, "other": 1}
    d = work.work_data(tmp_path, "r")
    assert [i["id"] for i in d["items"]] == ["a1", "f1", "x1", "d1"]  # most severe first; no world model
    assert d["counts"] == {"todo": 2, "in_flight": 1, "wontfix": 1}
    assert set(d["by_kind"]) == {"Finding", "Diff review", "Extraction", "Architecture"}
    assert d["items"][1]["path"] == "app/x.py"


def test_a_dedupe_duplicate_is_its_own_group_and_a_decided_wontfix_stays_wontfix(tmp_path: Path) -> None:
    """Dedupe's wontfix (``duplicate_of``) is bookkeeping, so the page can hide it apart from decisions."""
    write_index(tmp_path, [entry("w1", status="wontfix"), {**entry("dup", status="wontfix"), "duplicate_of": "w1"},
                           {**entry("o1"), "duplicate_of": "w1"}])  # an open pack keeps its group whatever it says
    d = work.work_data(tmp_path, "r")
    assert {i["id"]: i["group"] for i in d["items"]} == {"w1": "wontfix", "dup": "duplicate", "o1": "todo"}
    assert d["counts"] == {"wontfix": 1, "duplicate": 1, "todo": 1}


def test_across_repos_next_up_names_each_packs_repo_whatever_its_id_says(tmp_path: Path) -> None:
    """A page that ticks next_up off-page can't read the repo from its rows, and an id need not carry it."""
    write_index(tmp_path, [entry("pack-abc123", repo="My_Repo"), entry("o1"), entry("c1", status="claimed")])
    q = work.queue(tmp_path)
    assert q["next_up_repos"] == {"pack-abc123": "My_Repo", "o1": "r"}
    assert set(q["next_up"]) == set(q["next_up_repos"])


def test_the_queue_is_one_page_of_what_matches_with_the_counts_of_the_whole_repo(tmp_path: Path) -> None:
    write_index(tmp_path, [entry("o1"), entry("o2", kind="diff_audit"), entry("c1", status="claimed"),
                           entry("u1", status="unverified"), entry("w1", status="wontfix"), entry("x", repo="other")])
    every = work.queue(tmp_path, "r")
    assert {i["id"] for i in every["rows"]} == {"o1", "o2", "c1", "u1", "w1"} and every["total"] == 5
    assert every["counts"] == work.work_data(tmp_path, "r")["counts"]
    assert set(every["next_up"]) == {"o1", "o2", "u1"} and every["open"] == 3  # what a hand-off would take
    assert work.handoff(tmp_path, "r", every["next_up"], base_url="http://h")["skipped"] == []
    todo = work.queue(tmp_path, "r", show="todo,in_flight", kind="Finding")
    assert {i["id"] for i in todo["rows"]} == {"o1", "c1"} and todo["counts"] == every["counts"]
    assert todo["kinds"] == {"Diff review": 1, "Finding": 2}  # the other kinds stay on offer
    page = work.queue(tmp_path, "r", limit=2, offset=2)
    assert [i["id"] for i in page["rows"]] == [i["id"] for i in every["rows"]][2:4] and page["total"] == 5
    assert [i["id"] for i in work.queue(tmp_path, "r", q="C1")["rows"]] == ["c1"]
    assert work.queue(tmp_path, "r", severity="info")["rows"] == []
    assert {i["id"] for i in work.queue(tmp_path, "r", show="in_flight, unverified")["rows"]} == {"c1", "u1"}
    assert work.queue(tmp_path, "r", show="open")["rows"] == []  # a status, not a group: never the whole repo


def test_the_queue_hands_over_the_most_severe_however_it_is_sorted(tmp_path: Path) -> None:
    packs = [{**entry(f"p{i:02}"), "severity": "HIGH" if i > 25 else "LOW", "status_updated_at": f"2026-01-{i + 1:02}"}
             for i in range(30)]
    write_index(tmp_path, packs)
    q = work.queue(tmp_path, "r", sort="updated")
    assert q["rows"][0]["id"] == "p29" and q["rows"][-1]["id"] == "p00"  # last moved first
    assert len(q["next_up"]) == work.MAX_HANDOFF == q["handoff_max"] and q["open"] == 30
    assert set(q["next_up"][:4]) == {"p26", "p27", "p28", "p29"}


def test_packs_blocked_on_another_repo_take_no_place_in_the_next_hand_off(tmp_path: Path) -> None:
    from auditor import pack_feedback

    blocked = [f"b{i:02}" for i in range(work.MAX_HANDOFF)]
    write_index(tmp_path, [*(entry(b) for b in blocked), entry("lower", severity="LOW")])
    for b in blocked:
        pack_feedback.record(tmp_path, b, category="blocked_on_repo", message="the fix belongs in another repo")
    q = work.queue(tmp_path, "r")
    assert q["next_up"] == ["lower"] and q["open"] == work.MAX_HANDOFF + 1
    assert work.handoff(tmp_path, "r", q["next_up"], base_url="http://h")["ids"] == ["lower"]
    assert q["blocked"] == work.MAX_HANDOFF
    why = {r["id"]: r["blocked"] and r["blocked"]["message"] for r in q["rows"]}
    assert why["b00"] == "the fix belongs in another repo" and why["lower"] is None
    assert (work.pack_row(tmp_path, "b00") or {})["blocked"] and (work.pack_row(tmp_path, "lower") or {})["blocked"] is None
    write_index(tmp_path, [entry("b00", status="claimed")])  # not up for a hand-off anyway: nothing to say
    q = work.queue(tmp_path, "r")
    assert q["blocked"] == 0 and q["rows"][0]["blocked"] is None


def test_the_queue_lists_every_repo_when_none_is_named(tmp_path: Path) -> None:
    write_index(tmp_path, [entry("a", repo="r", severity="LOW"), entry("b", repo="s"), entry("c", repo="r", status="claimed")])
    q = work.queue(tmp_path)
    assert [(i["id"], i["repo"]) for i in q["rows"]] == [("b", "s"), ("c", "r"), ("a", "r")]
    assert q["counts"] == {"todo": 2, "in_flight": 1} and q["next_up"] == ["b", "a"]
    assert [i["id"] for i in work.queue(tmp_path, q="S")["rows"]] == ["b"]  # a repo's name matches too
    assert [i["id"] for i in work.queue(tmp_path, "r")["rows"]] == ["c", "a"]


def test_the_queue_filters_by_class_layer_and_either_name_of_a_kind(tmp_path: Path) -> None:
    write_index(tmp_path, [
        entry("f", kind="diff_audit") | {"finding_class": "ssrf"}, entry("pack-class-ssrf", kind="class_guard"),
        entry("g"), entry("w", kind="world_model"),
    ])
    assert [i["id"] for i in work.queue(tmp_path, cls="ssrf")["rows"]] == ["f", "pack-class-ssrf"]
    assert [i["id"] for i in work.queue(tmp_path, kind="diff_audit")["rows"]] == \
        [i["id"] for i in work.queue(tmp_path, kind="Diff review")["rows"]] == ["f"]
    assert "w" not in [i["id"] for i in work.queue(tmp_path)["rows"]]
    world = work.queue(tmp_path, layer="world_model")
    assert [i["id"] for i in world["rows"]] == ["w"] and world["next_up"] == [] and world["open"] == 0  # context, not work
    assert [i["id"] for i in work.queue(tmp_path, layer="specialist")["rows"]] == ["f", "g", "pack-class-ssrf"]
    assert work.queue(tmp_path, cls="ssrf")["classes"] == ["ssrf"]


def test_the_queue_sorts_by_last_moved_or_newest_found(tmp_path: Path) -> None:
    write_index(tmp_path, [entry("old") | {"detected_at": at(9), "status_updated_at": at(1)},
                           entry("new", severity="LOW") | {"detected_at": at(2), "status_updated_at": at(5)},
                           entry("never", severity="LOW") | {"detected_at": None, "status_updated_at": None}])

    def ids(sort: str) -> list[str]:
        return [i["id"] for i in work.queue(tmp_path, sort=sort)["rows"]]

    assert (ids("severity"), ids("updated"), ids("found")) == (
        ["old", "never", "new"], ["old", "new", "never"], ["new", "old", "never"])
    r = work.queue(tmp_path, limit=1, offset=1)
    assert [i["id"] for i in r["rows"]] == ["never"] and r["total"] == 3


def test_the_web_apps_work_routes_answer_one_part_each(tmp_path: Path, monkeypatch) -> None:
    from auditor import api_app

    write_index(tmp_path, [entry("f1")])
    (tmp_path / work.TREND_NAME).write_text(json.dumps({"generated_at": "2026-01-02", "repos": {"r": {
        "closed": [{"week": "2025-12-29", "resolved": 1, "wontfix": 0, "obsolete": 0}], "backlog": []}}}))
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    c = TestClient(api_app.app)
    every = c.get("/audit/work/queue.json").json()
    assert [r["repo"] for r in every["repos"]] == ["r"] and [i["id"] for i in every["rows"]] == ["f1"]
    assert c.get("/audit/work/queue.json", params={"sort": "found", "cls": "x", "layer": "world_model"}).json()["total"] == 0
    assert [i["id"] for i in c.get("/audit/work/queue.json", params={"repo": "r", "show": "todo"}).json()["rows"]] == ["f1"]
    assert c.get("/audit/work/queue.json", params={"repo": "r", "limit": 0}).status_code == 422
    h = c.get("/audit/work/history.json", params={"repo": "r"}).json()
    assert h["closed"][0]["resolved"] == 1 and "rows" not in h and "items" not in h
    p = c.get("/audit/work/pack.json", params={"id": "f1"}).json()
    assert (p["pack"]["repo"], p["pack"]["id"], p["brief_html"]) == ("r", "f1", "")  # its file is gone: the row still shows
    assert c.get("/audit/work/pack.json", params={"id": "../f1"}).status_code == 404


def test_the_work_panel_renders_a_brief_with_raw_html_escaped(tmp_path: Path, monkeypatch) -> None:
    from auditor import api_app
    from auditor.agent_pack import AgentCodingPack

    write_index(tmp_path, [entry("f1")])
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("auditor.agent_pack.load_pack", lambda *_: {"work_item_id": "f1"})
    monkeypatch.setattr(AgentCodingPack, "to_brief_md", lambda *_, **__: "# Title\n\n<script>alert(1)</script>\n\n## Why\n")
    monkeypatch.setattr("auditor.pack_feedback.for_pack", lambda *_: [
        {"category": "blocked_on_repo", "agent": "a:b", "at": "2026-01-02", "message": "fix <b>elsewhere</b>"}])
    html = TestClient(api_app.app).get("/audit/work/pack.json", params={"id": "f1"}).json()["brief_html"]
    assert "<script" not in html and "&lt;script&gt;" in html and "Title" not in html and "Why" in html
    assert "Agent feedback" in html and "blocked_on_repo" in html and "<b>elsewhere" not in html


# ── the hand-off ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("loop", [False, True])
def test_the_handoff_sends_the_agents_own_token_never_the_shared_one(tmp_path: Path, loop: bool) -> None:
    """#270: agents authenticate with their own work-scoped token; the shared token is for people and the CLI."""
    write_index(tmp_path, [entry("f1")])
    text = work.handoff(tmp_path, "r", ["f1"], base_url="http://h", loop=loop)["prompt"]
    assert '-H "X-API-Token: $AI_AUDIT_AGENT_TOKEN"' in text
    assert "$AI_AUDIT_API_TOKEN" not in text  # named only as the token not to send, never as one to use
    assert "ai-audit agent-token add --agent <your listed agent id> --scope work" in text  # how the user issues one
    assert "<tool>:<model> --scope" not in text  # never a token for a model of the agent's choosing


@pytest.mark.parametrize("loop", [False, True])
def test_the_handoff_points_at_the_suite_file_for_the_agent_token(tmp_path: Path, loop: bool) -> None:
    """Agents in other repos load their own token from /etc/argus/suite.env, one line only: sourcing the whole
    file would put the shared token and the provider keys in their shell."""
    from auditor import agent_tokens

    write_index(tmp_path, [entry("f1")])
    text = work.handoff(tmp_path, "r", ["f1"], base_url="http://h", loop=loop)["prompt"]
    assert agent_tokens.SUITE_TOKEN_STEP in text
    assert "/etc/argus/suite.env" in text and "sed -n 's/^AUDIT_WORK_OPUS=//p'" in text
    assert all(v in text for v in agent_tokens.SUITE_TOKEN_VARS)
    # pack-ai-code-auditor-f912acdfcd: a person's own suite file comes first, and the agent uses its own model's
    # token or none (a token already in the environment may be another model's)
    assert text.index("/.config}/argus/suite.env") < text.index("/etc/argus/suite.env 2>/dev/null")
    assert "`attribution.agent`" in text and "never work under another model's token" in text
    for reach in (". /etc/argus/suite.env", "source /etc/argus", "cat /etc/argus", "set -a"):
        assert reach not in text, reach


def _load(tmp_path: Path, home: Path, var: str, etc: Path) -> subprocess.CompletedProcess:
    from auditor import agent_tokens

    cmd = agent_tokens.suite_token_command(var, (agent_tokens.USER_SUITE_FILE, shlex.quote(str(etc))))
    return subprocess.run(["sh", "-c", cmd + ' && printf %s "$AI_AUDIT_AGENT_TOKEN"'], capture_output=True, text=True,
                          env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, cwd=tmp_path, check=False)


def test_an_empty_assignment_in_an_earlier_file_does_not_mask_a_later_files_token(tmp_path: Path) -> None:
    """pack-ai-code-auditor-841c0f77f0: `sed | head` took the first match, so `VAR=` in the user's suite file
    made the command exit 1 even when a later file held a real token. `VAR=""` and `VAR=''` are empty only after
    quotes are dropped, so that drop has to happen before the blank line is discarded."""
    home, etc = tmp_path / "home", tmp_path / "etc-suite.env"
    (home / ".config/argus").mkdir(parents=True)
    user = home / ".config/argus/suite.env"
    user.write_text("AUDIT_WORK_OPUS=\nAI_AUDIT_API_TOKEN=shared\n")
    etc.write_text("AUDIT_WORK_OPUS=aat_etc_opus\n")
    got = _load(tmp_path, home, "AUDIT_WORK_OPUS", etc)
    assert got.returncode == 0 and got.stdout == "aat_etc_opus"
    assert "shared" not in got.stdout + got.stderr
    for blank in ('AUDIT_WORK_OPUS=""\n', "AUDIT_WORK_OPUS=''\n", "AUDIT_WORK_OPUS= \n", 'AUDIT_WORK_OPUS=" "\n'):
        user.write_text(blank + "AI_AUDIT_API_TOKEN=shared\n")
        got = _load(tmp_path, home, "AUDIT_WORK_OPUS", etc)
        assert got.returncode == 0 and got.stdout == "aat_etc_opus", blank
        assert "shared" not in got.stdout + got.stderr
    etc.write_text("AUDIT_WORK_OPUS=\n")
    missing = _load(tmp_path, home, "AUDIT_WORK_OPUS", etc)
    assert missing.returncode != 0 and missing.stdout == "" and "no AUDIT_WORK_OPUS" in missing.stderr
    assert "shared" not in missing.stdout + missing.stderr


def test_the_token_command_reads_the_first_suite_file_that_has_the_models_line(tmp_path: Path) -> None:
    """pack-ai-code-auditor-f912acdfcd: the command read /etc/argus/suite.env only, so a machine whose tokens are in
    the user's own suite file exported an empty token. Run for real, against files of the test's own."""
    from auditor import agent_tokens

    home, etc = tmp_path / "home", tmp_path / "etc-suite.env"
    (home / ".config/argus").mkdir(parents=True)
    user = home / ".config/argus/suite.env"
    user.write_text("AI_AUDIT_API_TOKEN=shared\nAUDIT_WORK_OPUS=\"aat_user_opus\"\nXAUDIT_WORK_FABLE=no\n")
    etc.write_text("AI_AUDIT_API_TOKEN=shared\nAUDIT_WORK_OPUS=aat_etc_opus\n"
                   "AUDIT_WORK_FABLE='aat_etc_fable'\nAUDIT_WORK_FABLE=second\n")
    assert _load(tmp_path, home, "AUDIT_WORK_OPUS", etc).stdout == "aat_user_opus"   # the user's file first, unquoted
    assert _load(tmp_path, home, "AUDIT_WORK_FABLE", etc).stdout == "aat_etc_fable"  # not there: the next file
    user.unlink()
    assert _load(tmp_path, home, "AUDIT_WORK_OPUS", etc).stdout == "aat_etc_opus"    # no user file at all
    missing = _load(tmp_path, home, "AUDIT_WORK_HAIKU", etc)
    assert missing.returncode != 0 and missing.stdout == "" and "no AUDIT_WORK_HAIKU" in missing.stderr
    assert "shared" not in missing.stdout + missing.stderr
    assert agent_tokens.SUITE_TOKEN_COMMAND == agent_tokens.suite_token_command(
        "AUDIT_WORK_OPUS", (agent_tokens.USER_SUITE_FILE, agent_tokens.SUITE_FILE))
    assert agent_tokens.SUITE_TOKEN_COMMAND in (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text()


def _agent_surfaces() -> dict[str, str]:
    """Each surface that hands agents the loop, as an agent reads it (the MCP 401 rendered, not its source)."""
    import httpx

    from auditor import mcp_server, pack_awareness

    root = Path(__file__).resolve().parents[1]
    return {
        "hand-off": work.api_note("http://h"),
        "awareness (served flow)": pack_awareness.render_flow("r", "https://h"),
        "AGENTS.md": (root / "AGENTS.md").read_text(encoding="utf-8"),
        "mcp 401": mcp_server._explain(httpx.Response(401, json={"detail": "no token"})),
    }


def test_every_agent_surface_names_the_suite_file_token() -> None:
    """The hand-off, the awareness block other repos get, AGENTS.md and the MCP 401 all say where the token is, so
    naming a constant never stands in for its value."""
    from auditor import agent_tokens

    for name, text in _agent_surfaces().items():
        assert agent_tokens.SUITE_FILE in text, name
        assert all(v in text for v in agent_tokens.SUITE_TOKEN_VARS), name
        # A non-Claude agent (Grok in Cursor) must find its own line's name, not only the Claude ones.
        assert agent_tokens.SUITE_OTHER_EXAMPLE in text, name


def test_every_agent_surface_says_only_the_listed_models_work_packs() -> None:
    """A Cursor session on its own model (cursor:composer) asked the user for a token, since every surface said to ask
    for `<tool>:<model>`. Each surface now lists the models that may work packs, tells any other model to stop and
    ask the user to switch, and asks a token only for a listed agent id."""
    from auditor import agent_tokens

    for name, text in _agent_surfaces().items():
        flat = " ".join(text.split())  # AGENTS.md and the flow wrap lines
        assert agent_tokens.LISTED_ONLY in flat, name
        for _, aid, var in agent_tokens.LISTED_MODELS:
            assert aid in text and var in text, (name, aid)
        assert "<tool>:<model> --scope" not in text, name
        assert "--agent <your listed agent id>" in text, name
    from auditor import mcp_server

    # An MCP session that already holds a token never sees the 401: the server's instructions say it first.
    assert agent_tokens.LISTED_ONLY in mcp_server.INSTRUCTIONS
    assert all(aid in mcp_server.INSTRUCTIONS for _, aid, _ in agent_tokens.LISTED_MODELS)


def test_every_agent_surface_says_to_load_the_token_with_each_write() -> None:
    """Exported once, the token was gone in the next command's shell, and a background validate_patch loop resolved
    three packs under the model the settings file names."""
    from auditor import agent_tokens

    for name, text in _agent_surfaces().items():
        if name != "mcp 401":  # that one is about the connection's header, not a shell's
            flat = " ".join(text.split())
            assert agent_tokens.SAME_COMMAND in flat and agent_tokens.AGENT_HEADER in flat, name


def test_an_interactive_handoff_names_its_agent_on_every_write(tmp_path: Path) -> None:
    """The pack loop's sessions hold their own model's token, so theirs doesn't ask."""
    from auditor import agent_tokens, unblock

    write_index(tmp_path, [entry("f1")])
    text = work.handoff(tmp_path, "r", ["f1"], base_url="http://h")["prompt"]
    for part in (text, "\n".join(unblock.steps("http://h"))):
        posts = [ln for ln in part.splitlines() if "curl -s -X POST" in ln and work.AUTH_HEADER in ln]
        assert posts and all(work.WRITE_HEADERS in ln for ln in posts), posts
    assert f'-H "{agent_tokens.AGENT_HEADER}:' not in work.handoff(tmp_path, "r", ["f1"], base_url="http://h",
                                                                  loop=True)["prompt"]


def test_the_other_handoffs_and_the_agents_md_examples_name_the_agent_too() -> None:
    from auditor import agent_tokens, opened_prs, review_records

    for mod in (opened_prs, review_records):
        assert work.WRITE_HEADERS in mod.handoff("http://h", "r", 7)["prompt"], mod.__name__
    text = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    curls = [c for block in text.split("```bash")[1:]
             for c in block.split("```")[0].replace("\\\n", " ").splitlines() if "X-API-Token" in c]
    assert curls and all(f"{agent_tokens.AGENT_HEADER}: <your listed agent id>" in c for c in curls), curls


def test_an_unblock_session_doesnt_take_a_wrong_token_for_a_pr_that_isnt_its_own() -> None:
    """Both answer 403: read as "not yours", a session on another model's token would pass over its whole list."""
    from auditor import agent_tokens, unblock

    claim = unblock.steps("http://h")[0]
    assert f"A 403 that names {agent_tokens.AGENT_HEADER} means your token is another model's" in claim
    assert "Any other 403 means it isn't yours" in claim


def test_the_loop_hand_off_never_tells_a_session_to_replace_its_own_token() -> None:
    """In the agent box there is no suite file: loading from it would empty the token the loop gave the session."""
    note = work.api_note("http://h", loop=True)
    assert "So load your line" not in note and "So where you load your line" in note


def test_each_listed_model_names_the_line_its_token_is_issued_under() -> None:
    from auditor import agent_tokens

    for _, aid, var in agent_tokens.LISTED_MODELS:
        assert agent_tokens.suite_var(aid, "work") == var, aid
    assert set(agent_tokens.SUITE_TOKEN_VARS) <= {var for _, _, var in agent_tokens.LISTED_MODELS}


def test_handoff_gives_only_open_or_unverified_packs_of_the_repo_and_says_why_not(tmp_path: Path) -> None:
    write_index(tmp_path, [entry("f1"), entry("u1", status="unverified", severity="CRITICAL"),
                           entry("c1", status="claimed"), entry("o1", repo="other"), entry("wm", kind="world_model"),
                           entry("m1", kind="module_cycle", severity="MEDIUM")])
    res = work.handoff(tmp_path, "r", ["f1", "u1", "c1", "o1", "wm", "nope", "m1", "f1"], base_url="http://h:8765/")
    assert res["ids"] == ["u1", "f1", "m1"]
    assert {s["id"]: s["why"].split(":")[0] for s in res["skipped"]} == {
        "c1": "status is claimed", "o1": "belongs to other, not r", "wm": "context for agents, not work", "nope": "no such pack"}
    text = res["prompt"]
    for cmd in ("curl -s http://h:8765/audit/packs/<id>/brief", "http://h:8765/audit/packs/<id>/status",
                "POST http://h:8765/audit/validate_patch", "http://h:8765/audit/packs/<id>/feedback",
                "http://h:8765/audit/pr-summary?packs=<id>"):
        assert cmd in text
    # the commit step names the subject too (#311): an agent commits before it reaches the PR step
    assert '"title" as the commit\'s subject, never the finding\'s title' in " ".join(text.split())
    assert work.KIND_NOTES["module_cycle"] in text and work.KIND_NOTES["extraction"] not in text
    assert "· app/x.py:3 —" in text and "/m/r/" not in text  # repo-relative, never this host's mirror path
    # The page copies one line that fetches the same text from the API: the path a loop without the page uses.
    assert res["instruction"] == "Fetch your instructions from the ai-code-auditor and follow them: " \
        "curl -s \"http://h:8765/audit/work/handoff?repo=r&ids=u1,f1,m1&format=text\""


def test_handoff_caps_the_batch_after_sorting_and_says_when_nothing_can_go(tmp_path: Path) -> None:
    # 35 LOW packs listed first, then 5 CRITICAL: the cap keeps the CRITICAL ones however the ids were ordered.
    write_index(tmp_path, [entry(f"low{i}", severity="LOW") for i in range(35)]
                + [entry(f"crit{i}", severity="CRITICAL") for i in range(5)] + [entry("done", status="resolved")])
    res = work.handoff(tmp_path, "r", [f"low{i}" for i in range(35)] + [f"crit{i}" for i in range(5)], base_url="http://h")
    assert len(res["ids"]) == work.MAX_HANDOFF and res["ids"][:5] == [f"crit{i}" for i in range(5)]
    over = [s for s in res["skipped"] if s["why"].startswith(f"over the {work.MAX_HANDOFF}-pack cap")]
    assert len(over) == 15
    res = work.handoff(tmp_path, "r", ["done"], base_url="http://h")
    assert res["ids"] == [] and res["instruction"] == "" and res["prompt"].startswith("Nothing to hand over")


def test_nothing_on_the_page_or_the_hand_off_writes_a_pack(tmp_path: Path) -> None:
    write_index(tmp_path, [entry("f1"), entry("u1", status="unverified")])
    before = (tmp_path / "agent_packs" / "INDEX.json").read_bytes()
    work.work_data(tmp_path, "r")
    work.handoff(tmp_path, "r", ["f1", "u1"], base_url="http://h")
    assert (tmp_path / "agent_packs" / "INDEX.json").read_bytes() == before
    assert sorted(p.name for p in (tmp_path / "agent_packs").iterdir()) == ["INDEX.json"]


def test_handoff_many_gives_each_repo_its_part_and_one_instruction(tmp_path: Path) -> None:
    write_index(tmp_path, [entry("a1"), entry("a2", severity="CRITICAL"), entry("b1", repo="other"),
                           entry("b2", repo="other", status="claimed")])
    res = work.handoff_many(tmp_path, ["a1", "b1", "b2", "a2", "ghost"], base_url="http://h")
    assert res["repos"] == ["other", "r"] and res["ids"] == ["b1", "a2", "a1"]
    assert [p["repo"] for p in res["parts"]] == ["other", "r"]
    assert {s["id"] for s in res["skipped"]} == {"ghost", "b2"}
    assert res["instruction"].splitlines()[1:] == [
        "- other: curl -s \"http://h/audit/work/handoff?repo=other&ids=b1&format=text\"",
        "- r: curl -s \"http://h/audit/work/handoff?repo=r&ids=a2,a1&format=text\""]
    assert res["prompt"].count("Work these") + res["prompt"].count("Work this") == 2
    # One repo: exactly the single-repo hand-off's instruction.
    one = work.handoff_many(tmp_path, ["a1", "a2"], base_url="http://h")
    assert one["instruction"] == work.handoff(tmp_path, "r", ["a1", "a2"], base_url="http://h")["instruction"]
    assert work.handoff_many(tmp_path, ["b2"], base_url="http://h")["instruction"] == ""


# ── the routes ───────────────────────────────────────────────────────────────

def test_the_loop_hand_off_stops_at_the_pr_and_the_page_hand_off_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    """#417: the pack loop's session must not be told both "watch CI" (the hand-off) and "don't" (its preamble)."""
    from auditor import api_app, trailers

    write_index(tmp_path, [entry("f1")])
    page = work.handoff(tmp_path, "r", ["f1"], base_url="http://h")
    loop = work.handoff(tmp_path, "r", ["f1"], base_url="http://h", loop=True)
    assert trailers.PR_STEP in page["prompt"] and trailers.LOOP_PR_STEP not in page["prompt"]
    assert trailers.LOOP_PR_STEP in loop["prompt"] and trailers.PR_STEP not in loop["prompt"]
    for said in ("watch CI,", "GET /audit/house-rules", "/audit/autonomy/decide"):
        assert said not in loop["prompt"]
    # only the claim (the loop dealt it the pack: tests/test_reserved_packs.py), the last step, the several-packs note,
    # whom to ask about a person's choice and the header naming the agent (the loop's session holds its own model's
    # token) differ, and the page's copy line and URL are the same
    claim = '{"status":"claimed","take_reserved":true,"take_past_cap":true}'
    assert claim in loop["prompt"] and "take_reserved" not in page["prompt"]
    assert work.SEVERAL_PACKS in page["prompt"] and work.SEVERAL_PACKS not in loop["prompt"]
    as_page = (loop["prompt"].replace(trailers.LOOP_PR_STEP, trailers.PR_STEP)
               .replace(work.LOOP_CHOICE, work.USER_CHOICE)
               .replace(claim, '{"status":"claimed"}')
               .replace(" Both flags are for the pack you were given: claim any other pack without them, and leave one "
                        "that gets a 409.", ""))
    assert as_page == (page["prompt"].replace(work.SEVERAL_PACKS, "").replace(", or it is reserved for a comparison", "")
                       .replace(" One that lists open PRs to clear means the repo has too many: clear one of those first, "
                                "then claim again.", "")
                       .replace(work.WRITE_HEADERS, work.AUTH_HEADER).replace(work.NAMED, ""))
    assert (loop["instruction"], loop["url"]) == (page["instruction"], page["url"])

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "http://h")
    c = TestClient(api_app.app)
    assert c.get("/audit/work/handoff", params={"repo": "r", "ids": "f1", "loop": 1}).json()["prompt"] == loop["prompt"]
    assert c.get("/audit/work/handoff", params={"repo": "r", "ids": "f1"}).json()["prompt"] == page["prompt"]


def test_only_the_interactive_hand_off_says_to_send_several_packs_in_one_call() -> None:
    """Agents sent one patch once per pack because the step showed only ``pack_id``. The loop's session works one pack,
    and its prompt is under test in running trials: its validate step is pinned word for word."""
    from auditor import api_evidence

    loop = work.pack_steps("https://api", "r", loop=True)[3]
    assert loop == (
        'Validate: POST https://api/audit/validate_patch {"repo": "r", "patch": "<unified diff>", "pack_id": "<id>"}. '
        'Name your test with "pack_tests": {"<id>": ["tests/test_x.py::test_y"]} when its file isn\'t named for the cited '
        "module. A pass with evidence resolves the pack; on a fail, fix and re-run. A 429 means the validator is busy: "
        "sleep for its Retry-After header's seconds, then resend, never sooner. If it times out or can't run the tests, "
        "don't retry: open the PR as a draft; registering it labels it needs-evidence (house rules §2) and a nightly pass "
        "re-validates it.")
    page = work.pack_steps("https://api", "r")[3]
    assert page.replace(work.SEVERAL_PACKS, "") == loop
    for said in ('"pack_ids": ["<id>", "<id>"] in place of "pack_id"',
                 f"{api_evidence.MAX_PACKS_PER_VALIDATION} packs at most",
                 'a pack that cites no file needs its tests named in "pack_tests"',
                 '"evidence_waiver" applies to every pack, so send a pack that needs a waiver in its own call',
                 'each pack\'s result in the answer\'s "packs"', 'top-level "pack" and "evidence" describe only the first'):
        assert said in work.SEVERAL_PACKS, said


def test_a_hand_off_of_several_packs_asks_for_a_commit_per_root_cause_and_gated_work_apart(tmp_path: Path) -> None:
    """One hand-off became one commit and one PR, so a revert or a harm label covered unrelated fixes."""
    write_index(tmp_path, [entry("f1"), entry("f2")])
    several = work.handoff(tmp_path, "r", ["f1", "f2"], base_url="http://h")["prompt"]
    assert "\n".join(work.GROUPING) in several
    for said in ("One commit per root cause", "A gated change gets a PR of its own", "Validate once per PR"):
        assert said in several, said
    one = work.handoff(tmp_path, "r", ["f1"], base_url="http://h")["prompt"]
    assert work.GROUPING[0] not in one


def test_routes_serve_the_page_data_and_the_hand_off_as_json_or_text(tmp_path: Path, monkeypatch) -> None:
    from auditor import api_app

    write_index(tmp_path, [entry("f1")])
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "http://h:8765")
    c = TestClient(api_app.app)
    assert [i["id"] for i in c.get("/audit/work.json", params={"repo": "r"}).json()["items"]] == ["f1"]
    j = c.get("/audit/work/handoff", params={"repo": "r", "ids": "f1"}).json()
    assert j["ids"] == ["f1"]
    t = c.get("/audit/work/handoff", params={"repo": "r", "ids": "f1", "format": "text"})
    assert t.headers["content-type"].startswith("text/plain") and t.text == j["prompt"]
    assert c.get("/audit/work/handoff", params={"repo": "r"}).status_code == 422  # ids are required
    many = c.get("/audit/work/handoff", params={"ids": "f1"}).json()  # no repo: grouped by repo
    assert many["repos"] == ["r"] and many["instruction"] == j["instruction"]


def test_a_pack_an_agent_said_is_blocked_on_another_repo_is_not_handed_out_again(tmp_path) -> None:
    """#346: 17 cortex packs were handed out again a day after an agent said only the auditor could fix them."""
    from auditor import pack_feedback, work

    entries = [{"id": p, "repo": "demo", "kind": "nightly", "status": "open"} for p in ("pack-a", "pack-b")]
    (tmp_path / "pack-a.yaml").write_text("work_item_id: pack-a\n")  # feedback files sit beside the pack
    pack_feedback.record(tmp_path, "pack-a", category="blocked_on_repo",
                         message="only ai-code-auditor's architecture_rules.yaml can fix this")
    res = work._handoff(entries, "demo", ["pack-a", "pack-b"], base_url="http://api", output_dir=tmp_path)
    assert res["ids"] == ["pack-b"]
    why = next(s["why"] for s in res["skipped"] if s["id"] == "pack-a")
    assert why.startswith("blocked on another repo") and "architecture_rules" not in why  # its words stay in the brief
    # a later word from an agent that it isn't blocked any more puts it back
    pack_feedback.record(tmp_path, "pack-a", category="unclear", message="the auditor fix landed; recheck it")
    assert work._handoff(entries, "demo", ["pack-a"], base_url="http://api", output_dir=tmp_path)["ids"] == ["pack-a"]


def test_the_hand_off_gives_the_feedback_body() -> None:
    from auditor import work

    prompt = work._handoff([{"id": "p1", "repo": "demo", "kind": "nightly", "status": "open"}], "demo", ["p1"],
                           base_url="http://api")["prompt"]
    assert '"category": "<false_positive|' in prompt and "blocked_on_repo" in prompt and '"message": "<' in prompt
    assert "}}" not in prompt
