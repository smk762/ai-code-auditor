"""Guards on request cost: what an agent or a page hits per request must not grow with the data.

Counted, not timed, so the guard is deterministic. Background: a claim once re-parsed every pack
(12 s at 4,400 packs) and the topology map ran ~8 s of regex inside the API process; both held
the GIL and stalled every other request."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_pack, api_app, api_core, api_evidence, audit_api, ui_topology, yamlio
from auditor.agent_pack import rebuild_index, write_pack
from tests.test_agent_pack import _mk_pack
from tests.api_config import patch_api_config

HOT_AGENT_CALLS = [
    ("GET", "/audit/packs/pack-hot", None),
    ("GET", "/audit/packs/pack-hot/brief", None),
    ("GET", "/audit/packs/pack-missing", None),
    ("GET", "/audit/packs/bundle?repo=argus-cortex", None),
    ("GET", "/audit/packs?status=open", None),
    ("POST", "/audit/packs/pack-hot/status", {"status": "claimed"}),
    ("POST", "/audit/packs/pack-hot/status", {"status": "open"}),
]


def _yaml_reads(tmp_path: Path, monkeypatch, n_other: int) -> dict[str, int]:
    out = tmp_path / f"n{n_other}"
    write_pack(_mk_pack("pack-hot"), out)
    for i in range(n_other):  # growth elsewhere in the suite must not cost this repo's agents
        write_pack(_mk_pack(f"pack-other-{i}", repo="argus-lens"), out)
    rebuild_index(out)

    class _Cfg:
        output_dir = str(out)
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos: list = []

    patch_api_config(monkeypatch, lambda: _Cfg())
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    reads = {"n": 0}
    real = agent_pack._load_yaml

    def counting(text):
        reads["n"] += 1
        return real(text)

    monkeypatch.setattr(agent_pack, "_load_yaml", counting)
    client = TestClient(api_app.app)
    costs = {}
    for method, url, body in HOT_AGENT_CALLS:
        reads["n"] = 0
        r = client.request(method, url, json=body)
        assert r.status_code in (200, 404), (url, r.text)
        costs[f"{method} {url} {body or ''}"] = reads["n"]
    return costs


def test_agent_hot_paths_cost_the_same_at_any_pack_count(tmp_path: Path, monkeypatch) -> None:
    small = _yaml_reads(tmp_path, monkeypatch, 10)
    large = _yaml_reads(tmp_path, monkeypatch, 60)
    assert small == large  # O(1) in the number of packs
    assert max(large.values()) <= 3, large


def test_topology_patterns_run_only_on_files_holding_one_of_their_words(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from auditor import repo_resolver
    from wiki import sources

    seen: list[str] = []

    class Spy:
        def __init__(self, rx):
            self.rx = rx

        def search(self, text):
            seen.append(text)
            return self.rx.search(text)

    texts = {"plain.py": "x = 1\n", "net.py": "import requests\n", "llm.py": "client = Ollama()\n",
             "vec.py": "PORT = ':6333'\n"}
    for name, text in texts.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    # the real _scan, reading these files as one repo's sources
    monkeypatch.setattr(repo_resolver, "resolve_scan_root", lambda repo: tmp_path)
    monkeypatch.setattr(sources, "source_files", lambda repo: sorted(tmp_path / n for n in texts))
    monkeypatch.setattr(ui_topology, "_SERVICE_RE", {k: Spy(v) for k, v in ui_topology._SERVICE_RE.items()})
    _imports, uses, files = ui_topology._scan([SimpleNamespace(name="r")])
    assert files == {"r": 4}
    assert set(seen) == {"client = Ollama()\n", "PORT = ':6333'\n"}
    assert {sid: [e["path"] for e in ev] for sid, ev in uses["r"].items()} == {"ollama": ["llm.py"],
                                                                               "qdrant": ["vec.py"]}


def _branches(pattern: str) -> list[str]:
    """A pattern's top-level alternatives, with every group, set and optional character blanked out."""
    out, depth = [""], 0
    # `[^)]` not `.`: `)?` / `)*` quantifies a group. Eating the closer leaves depth stuck
    # above zero, so a later top-level `|` is treated as nested and never split.
    for ch in re.sub(r"\[[^\]]*\]|\\[bB]|[^)][?*]", " ", pattern.removeprefix("(?i)").replace("(ql)?", " ")):
        depth += (ch == "(") - (ch == ")")
        if ch == "|" and not depth:
            out.append("")
        else:
            out[-1] += " " if depth or ch == ")" else ch
    return out


@pytest.mark.parametrize("sid", sorted(ui_topology.SERVICES))
def test_every_branch_of_a_service_pattern_needs_one_of_its_words(sid: str) -> None:
    # A branch without one is a service the map would silently miss.
    for branch in _branches(ui_topology.SERVICES[sid][3]):
        assert any(w in branch.lower() for w in ui_topology.SERVICE_WORDS[sid]), f"{sid}: {branch!r}"


def test_the_branch_check_sees_a_word_that_is_optional_or_in_a_group() -> None:
    assert _branches(r"(?i)a(b|c)|de?\b") == ["a     ", "d  "]


def test_quantified_group_close_does_not_hide_a_top_level_alternative() -> None:
    # `)?` / `)*` must stay a group close plus a quantifier, not an optional character.
    assert _branches(r"(a|b)?|c") == ["     ?", "c"]
    assert _branches(r"(a|b)*|c") == ["     *", "c"]


def test_topology_rebuilds_outside_the_api_process(monkeypatch, tmp_path: Path) -> None:
    calls = {}
    empty = {"nodes": [], "edges": [], "mentions": [], "groups": {}, "stage_colours": {}, "counts": {},
             "topology_generated_at": None, "min_files": 2}
    monkeypatch.setattr("auditor.ui_topology.topology_data", lambda out, **kw: calls.update(kw) or empty)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    assert TestClient(api_app.app).get("/audit/topology/map.json").status_code == 200
    assert calls == {"isolate": True}


def test_slow_requests_are_counted_and_reported(monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SLOW_REQUEST_MS", "0")
    monkeypatch.setattr(api_core, "_slow_requests", {})
    client = TestClient(api_app.app)
    client.get("/audit/health")
    body = client.get("/audit/health").json()
    assert body["slow_requests"]["GET /audit/health"]["count"] >= 1


def test_slow_by_design_routes_are_not_counted(monkeypatch) -> None:
    assert "/audit/validate_patch" in api_core.SLOW_BY_DESIGN
    routes = {getattr(r, "path", "") for r in api_app.app.routes}
    assert api_core.SLOW_BY_DESIGN <= routes  # a renamed route can't silently drop its exemption


def test_validations_over_the_cap_get_429_not_a_queue(monkeypatch, set_limits) -> None:
    import threading

    set_limits({"validate.max_concurrent": 1})
    monkeypatch.setattr(api_evidence, "_validate_slots", None)
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    started, release = threading.Event(), threading.Event()

    def slow(request):
        started.set()
        release.wait(10)
        return audit_api.JSONResponse({"ok": True})

    # Replace the endpoint body only; the route keeps its dependencies (auth, the slot).
    route = next(r for r in api_app.app.routes if getattr(r, "path", "") == "/audit/validate_patch")
    monkeypatch.setattr(route.dependant, "call", slow)
    client = TestClient(api_app.app)
    body = {"repo": "x", "patch": "p"}
    first = threading.Thread(target=lambda: client.post("/audit/validate_patch", json=body))
    first.start()
    assert started.wait(5)
    busy = client.post("/audit/validate_patch", json=body)
    assert busy.status_code == 429 and 30 <= int(busy.headers["Retry-After"]) <= 40
    release.set()
    first.join(10)
    started.clear()
    release.set()
    assert client.post("/audit/validate_patch", json=body).status_code == 200  # the slot came back


def test_a_busy_validator_spreads_its_refused_clients_out(monkeypatch) -> None:
    from collections import deque

    monkeypatch.setattr(api_evidence, "_validate_refusals", deque(maxlen=500))
    waits = [api_evidence._retry_after_s(1000.0) for _ in range(100)]
    top = api_evidence.VALIDATE_RETRY_AFTER_MAX_S
    assert 30 <= waits[0] <= 40 and min(waits[-20:]) >= top and max(waits) <= top + top // 3
    assert len(set(waits[-20:])) > 1  # refused together, they don't return together
    assert api_evidence._retry_after_s(1061.0) <= 40  # a quiet minute resets it


def _decision_reads(tmp_path: Path, monkeypatch, n_other: int) -> list[int]:
    """Packs parsed by each approve, dismiss and withdraw, for a cycle and an extraction candidate."""
    import yaml

    from auditor import extraction, structure, structure_packs

    root = tmp_path / f"d{n_other}"
    out = root / "reports"
    out.mkdir(parents=True)
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.setenv("AI_AUDIT_STRUCTURE_DECISIONS_PATH", str(root / "s.json"))
    monkeypatch.setenv("AI_AUDIT_STRUCTURE_PROPOSALS_PATH", str(root / "p.json"))
    for i in range(n_other):
        write_pack(_mk_pack(f"pack-other-{i}"), out)
    rebuild_index(out)
    scan = structure.scan_sources({"a/__init__.py": "", "a/x.py": "from a.y import f\nL = 1\n",
                                   "a/y.py": "def f():\n    from a.x import L\n    return L\n"})
    (out / structure.REPORT_NAME).write_text(json.dumps({"repos": {"mono": scan}}))
    from tests.test_extraction import NOW, _cand

    (out / "extraction_candidates.yaml").write_text(yaml.safe_dump({"candidates": [_cand("ext-1", NOW)]}))
    reads = {"n": 0}
    real = agent_pack._load_yaml

    def counting(text):
        reads["n"] += 1
        return real(text)

    cid = structure_packs.cycle_id("mono", ["a/x.py", "a/y.py"])
    path = str(root / "e.json")
    calls = [lambda: structure_packs.decide(out, cid, "approved", note="Move L into a/limits.py, f is the real use"),
             lambda: structure_packs.decide(out, cid, "dismissed"), lambda: structure_packs.withdraw(out, cid),
             lambda: extraction.decide(out, "ext-1", "approved", path=path),
             lambda: extraction.decide(out, "ext-1", "dismissed", path=path),
             lambda: extraction.withdraw(out, "ext-1", path=path)]
    costs = []
    with monkeypatch.context() as m:
        m.setattr(agent_pack, "_load_yaml", counting)
        for call in calls:
            reads["n"] = 0
            assert call() is not None
            costs.append(reads["n"])
    by_id = {e["id"]: e["status"] for e in json.loads((out / "agent_packs" / "INDEX.json").read_text())["packs"]}
    rebuilt = {e["id"]: e["status"] for e in rebuild_index(out)["packs"]}
    assert by_id == rebuilt and by_id[structure_packs.pack_id(cid)] == "obsolete"  # the index is as a rebuild leaves it
    return costs


def test_a_decision_costs_the_same_at_any_pack_count(tmp_path: Path, monkeypatch) -> None:
    few, many = (_decision_reads(tmp_path, monkeypatch, n) for n in (2, 40))
    assert few == many


def test_action_records_and_agent_usage_are_served_never_built_in_the_api_process(monkeypatch, tmp_path: Path) -> None:
    """Both read every changed pack's YAML (seconds at 8,000 packs): the GETs serve what the nightly run, the pack
    loop or the refresh route's child process stored, and filter it in memory."""
    from auditor import action_record, agent_usage, usage_store

    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    usage_store.refresh(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))

    def built(*_a, **_k):
        raise AssertionError("built in the API process")

    for mod, name in ((action_record, "records"), (action_record, "build"), (action_record, "query"),
                      (agent_usage, "usage"), (agent_usage, "compute"), (agent_usage, "load_pack_records"),
                      (usage_store, "refresh")):
        monkeypatch.setattr(mod, name, built)
    client = TestClient(api_app.app)
    for url in ("/audit/actions/records.json", "/audit/actions/summary.json", "/audit/agents/usage.json",
                "/audit/actions/records.json?action_type=claim&group_by=agent"):
        assert client.get(url).status_code == 200, url
    # a window the stored file doesn't hold is refused, never built here
    r = client.get("/audit/actions/records.json", params={"since": "2020-01-01"})
    assert r.status_code == 400 and "ai-audit actions" in r.json()["detail"]
    calls = []
    monkeypatch.setattr(usage_store, "refresh_isolated", lambda out: calls.append(out) or {})
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "1")
    assert client.post("/audit/actions/refresh").status_code == 200 and calls == [str(tmp_path)]


def test_the_refresh_builds_in_a_child_process(tmp_path: Path, monkeypatch) -> None:
    from auditor import action_record, usage_store

    # patched in this process only: a spawned child imports the real one
    monkeypatch.setattr(action_record, "records", lambda *a, **k: pytest.fail("built in the server's own process"))
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    head = usage_store.refresh_isolated(tmp_path)
    assert head["generated_at"] and usage_store.load_records(tmp_path) and usage_store.load_usage(tmp_path)


def test_a_prs_github_reads_go_out_together(monkeypatch) -> None:
    """/audit/autonomy/decide reads the PR, its commits, its diff and its files from GitHub on every call (#61):
    one after another, each paying its own connection and lookup, they took 19 s. The barrier lets no read finish
    until all four are in flight, so reads made one at a time break it."""
    import threading

    from auditor import awaiting_evidence as ae

    hub = ae.GitHubHub(token="t")
    together = threading.Barrier(4, timeout=10)
    sha = "b" * 40
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"

    def call(method, path, body=None, accept="application/vnd.github+json"):
        together.wait()
        if "diff" in accept:
            return diff
        if "/commits" in path:
            return [{"commit": {"message": "fix\n\nPack: pack-a"}}]
        if "/files" in path:
            return [{"filename": "x.py", "status": "modified", "sha": sha}]
        return {"title": "t", "draft": True, "state": "open", "head": {"sha": "c" * 40}, "body": "b"}

    monkeypatch.setattr(hub, "_call", call)
    # the same answer the serial reads gave
    assert hub.pull("o/r", 7) == {"title": "t", "draft": True, "state": "open", "head": "c" * 40, "node_id": "",
                                  "body": "b", "author": "", "head_ref": "", "labels": [],
                                  "messages": ["fix\n\nPack: pack-a"], "diff": diff,
                                  "files": [{"filename": "x.py", "status": "modified", "sha": sha}]}


def test_a_failed_read_still_fails_the_pull(monkeypatch) -> None:
    """Reading in parallel must not swallow an error: a PR that can't be read derives nothing (merge_trust)."""
    from auditor import awaiting_evidence as ae

    hub = ae.GitHubHub(token="t")

    def call(method, path, body=None, accept="application/vnd.github+json"):
        if "diff" in accept:
            raise OSError("GitHub is down")
        return [] if "/commits" in path or "/files" in path else {"title": "t"}

    monkeypatch.setattr(hub, "_call", call)
    with pytest.raises(OSError, match="GitHub is down"):
        hub.pull("o/r", 7)


def test_usage_json_is_built_once_until_the_ledger_changes(monkeypatch) -> None:
    """Pages poll /audit/usage.json every few seconds; each build is ~0.3 s of CPU in the API process. A poll with
    nothing new in the ledger serves the last build; any spend written rebuilds it, so it is never behind the
    ledger."""
    from auditor import usage_dashboard
    from auditor.spend_ledger import get_ledger

    builds = []
    real = usage_dashboard.usage_data
    monkeypatch.setattr(usage_dashboard, "usage_data", lambda r="month": builds.append(r) or real(r))
    client = TestClient(api_app.app)
    first = client.get("/audit/usage.json", params={"range": "month"})
    assert first.status_code == 200 and first.headers["content-type"] == "application/json"
    assert client.get("/audit/usage.json", params={"range": "month"}).content == first.content
    assert client.get("/audit/usage.json").content == first.content  # no range is the month
    assert builds == ["month"]
    client.get("/audit/usage.json", params={"range": "7d"})
    assert builds == ["month", "7d"]  # each range has its own

    get_ledger().record("audit", "claude-haiku-5-5", 1_000_000, 0, note="argus-cortex")  # $0.10
    after = client.get("/audit/usage.json", params={"range": "month"}).json()
    assert builds == ["month", "7d", "month"]
    assert after["month"]["spent"] == pytest.approx(first.json()["month"]["spent"] + 0.1)
    # the same answer as building it directly
    fresh = real("month")
    assert {k: v for k, v in after.items() if k != "generated_at"} == \
        {k: v for k, v in fresh.items() if k != "generated_at"}

    monkeypatch.setattr(usage_dashboard, "MEMO_TTL_S", 0.0)  # past its age it is rebuilt even with no new spend
    client.get("/audit/usage.json", params={"range": "month"})
    assert builds[-1] == "month" and len(builds) == 4


def test_selecting_the_next_pack_reads_a_pack_once_until_its_file_changes(tmp_path: Path, monkeypatch) -> None:
    """``GET /audit/work/next`` parsed every open pack of the repo three times per call: 4 s at a thousand."""
    from auditor import pack_loop

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text("[project]\nname='demo'\n")
    out = tmp_path / "out"
    ids = [f"pack-s{i}" for i in range(4)]
    for pid in ids:
        write_pack(_mk_pack(pid, repo="demo", kind="nightly", severity="LOW"), out)
    rebuild_index(out)
    read: list[str] = []
    real = agent_pack.load_pack
    monkeypatch.setattr(agent_pack, "load_pack", lambda o, pid: read.append(pid) or real(o, pid))

    def select() -> tuple[dict[str, int], list[str]]:
        read.clear()
        picks, skipped = pack_loop.select(out, checkout_map={"demo": checkout})
        return {p.id: p.worked for p in picks}, [s["why"] for s in skipped]

    assert select() == (dict.fromkeys(ids, 0), []) and sorted(read) == ids
    assert select() == (dict.fromkeys(ids, 0), []) and read == []

    def attempts(pid: str, n: int) -> None:  # as record_attempt leaves the file: replaced, the index untouched
        pack = agent_pack.AgentCodingPack.from_dict(real(out, pid), fallback_id=pid)
        pack.verification["attempts"] = [{"outcome": "failed", "agent": "claude-code:x"} for _ in range(n)]
        write_pack(pack, out, preserve_status=False)

    attempts(ids[0], 1)
    assert select()[0][ids[0]] == 1 and read == [ids[0]]
    attempts(ids[0], pack_loop.MAX_FAILED_ATTEMPTS)
    left, why = select()
    assert ids[0] not in left and len(left) == 3 and "failed validate_patch runs" in why[0] and read == [ids[0]]


def test_the_cli_lists_packs_without_reading_their_files(tmp_path: Path, monkeypatch, capsys) -> None:
    """``ai-audit packs`` re-parsed every pack before each listing: 30 s at 19,500 packs."""
    import sys
    from types import SimpleNamespace

    import cli

    for i in range(3):
        write_pack(_mk_pack(f"pack-l{i}"), tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=False, auth_code_env="X", repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    reads = {"n": 0}
    real = yamlio.safe_load

    def counting(stream):
        reads["n"] += "work_item_id" in str(stream)  # a pack, not a config file
        return real(stream)

    monkeypatch.setattr(yamlio, "safe_load", counting)

    def listed(*flags: str) -> tuple[set[str], int]:
        reads["n"] = 0
        monkeypatch.setattr(sys, "argv", ["ai-audit", "packs", "--json", *flags])
        cli.main()
        out = capsys.readouterr().out
        return {p["id"] for p in json.loads(out[out.index("{"):])["packs"]}, reads["n"]

    every = {"pack-l0", "pack-l1", "pack-l2"}
    assert listed() == (every, 0)
    assert listed("--reindex") == (every, 3)
    agent_pack.index_path(tmp_path).unlink()  # no index: still rebuilt, never an empty answer
    assert listed()[0] == every
    agent_pack.index_path(tmp_path).write_text("{torn")
    assert listed()[0] == every


def test_a_window_after_the_stored_record_is_refused_not_empty(tmp_path: Path) -> None:
    from auditor import usage_store

    until = usage_store.refresh(tmp_path)["until"]
    later = (datetime.fromisoformat(until) + timedelta(days=3)).isoformat()
    with pytest.raises(ValueError, match="stored record holds"):
        usage_store.query(tmp_path, since=later)
    assert usage_store.query(tmp_path)["records"] == []


def test_a_branch_name_is_encoded_in_the_compare_url(monkeypatch) -> None:
    from auditor import awaiting_evidence as ae

    hub, asked = ae.GitHubHub(token="t"), []
    monkeypatch.setattr(hub, "_call", lambda method, path, body=None, accept="": asked.append(path) or {})
    hub.compare("o/r", "fix/a#b", "c" * 40)
    assert asked == [f"/repos/o/r/compare/fix/a%23b...{'c' * 40}"] * 2
