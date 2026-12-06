"""ui_topology: tolerant flow-block parsing, malformed sidecar entries, a build timeout that bounds."""
from __future__ import annotations

import json
import multiprocessing
import time
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path

import pytest

from auditor import ui_topology

FLOW = "  quarry ──► curator\n             │\n             ▼\n           forge\n"
EXPECTED = [("quarry", "curator"), ("curator", "forge")]


@pytest.mark.parametrize("doc", [
    f"## Ecosystem flow\n\n```text\n{FLOW}```\n",
    f"## Ecosystem flow\n\n```\n{FLOW}```\n".replace("\n", "\r\n"),
    f"## Ecosystem flow\n\nHow data moves through the suite:\n\n```\n{FLOW}```\n",
], ids=["tagged_fence", "crlf", "intro_prose"])
def test_flow_block_is_found_in_common_markdown_variants(doc: str) -> None:
    assert ui_topology.parse_ecosystem_doc(doc)[1] == EXPECTED


def test_a_fence_in_a_later_section_is_not_taken_for_the_flow() -> None:
    doc = f"## Ecosystem flow\n\nTBD\n\n## Other\n\n```\n{FLOW}```\n"
    assert ui_topology.parse_ecosystem_doc(doc)[1] == []


@pytest.mark.parametrize("topo", [
    {"nodes": ["argus-forge", 3], "edges": ["x", None]},
    {"nodes": {"argus-forge": {}}, "edges": {"a": 1}},
    {"nodes": [{"name": "argus-forge", "violation_count": "lots"}],
     "edges": [{"from": ["argus-forge"], "to": "argus-quarry", "kind": "call_graph_violation"}]},
    {"nodes": [{"name": ["argus-forge"]}], "edges": [{"from": "argus-forge", "to": {"x": 1}, "kind": "violation"}]},
], ids=["scalar_entries", "mappings", "bad_count_and_unhashable_from", "unhashable_names"])
def test_malformed_sidecar_entries_add_nothing(tmp_path: Path, topo: dict) -> None:
    side = tmp_path / "service_topology.json"
    side.write_text(json.dumps(topo))
    doc = tmp_path / "eco.md"
    doc.write_text("")
    d = ui_topology._build(tmp_path, [], side, doc)
    assert [e for e in d["edges"] if e["kind"] == "violation"] == []


def test_good_sidecar_entries_survive_next_to_bad_ones(tmp_path: Path, monkeypatch) -> None:
    from auditor.config import RepoConfig

    repos = [RepoConfig(n, str(tmp_path / n)) for n in ("argus-forge", "argus-quarry")]
    for r in repos:
        Path(r.path).mkdir()
    side = tmp_path / "service_topology.json"
    side.write_text(json.dumps({
        "nodes": ["junk", {"name": "argus-forge", "violation_count": "2"}, {"name": "argus-quarry", "violation_count": "x"}],
        "edges": ["junk", {"from": "argus-forge", "to": "argus-quarry", "kind": "call_graph_violation"}]}))
    doc = tmp_path / "eco.md"
    doc.write_text("")
    d = ui_topology._build(tmp_path, repos, side, doc)
    nodes = {n["id"]: n for n in d["nodes"]}
    assert nodes["argus-forge"]["violations"] == 2 and nodes["argus-quarry"]["violations"] == 0
    assert [(e["source"], e["target"]) for e in d["edges"] if e["kind"] == "violation"] == [("argus-forge", "argus-quarry")]


def _hang(*_args):
    time.sleep(30)


def test_build_timeout_kills_the_hung_child_instead_of_waiting(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(ui_topology, "_build", _hang)
    monkeypatch.setattr(ui_topology, "BUILD_TIMEOUT_S", 3)
    t0 = time.monotonic()
    with pytest.raises(FutureTimeout):
        ui_topology._build_isolated(tmp_path, [], tmp_path / "service_topology.json")
    assert time.monotonic() - t0 < 15  # not the child's 30 s
    assert multiprocessing.active_children() == []  # the hung worker was terminated


class _Proc:
    def __init__(self, ignores_term: bool = False) -> None:
        self.alive, self.ignores_term, self.signals = True, ignores_term, []

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self) -> None:
        self.signals.append("TERM")
        self.alive = self.alive and self.ignores_term

    def kill(self) -> None:
        self.signals.append("KILL")
        self.alive = False

    def join(self, _t: float | None = None) -> None:
        pass


def test_reap_kills_a_worker_that_ignores_sigterm_and_a_replacement_started_meanwhile() -> None:
    stubborn, replacement = _Proc(ignores_term=True), _Proc()

    class _Ex:
        def __init__(self) -> None:
            self.calls = 0

        @property
        def _processes(self):
            self.calls += 1
            return {1: stubborn} if self.calls == 1 else {1: stubborn, 2: replacement}

        def shutdown(self, **_kw) -> None:
            pass

    ui_topology._reap(_Ex(), deadline_s=5)
    assert stubborn.signals[:2] == ["TERM", "KILL"] and not stubborn.alive
    assert not replacement.alive


def test_reap_still_finds_a_replacement_started_after_shutdown_dropped_the_process_table() -> None:
    # CPython's shutdown() sets _processes and _executor_manager_thread to None, but the manager
    # thread keeps the table it was given and can add a replacement worker to it afterwards.
    stubborn, replacement = _Proc(ignores_term=True), _Proc()
    table = {1: stubborn}

    class _Manager:
        joined = False

        def join(self, _t: float | None = None) -> None:
            self.joined = True

    manager = _Manager()

    class _Ex:
        def __init__(self) -> None:
            self._processes, self._executor_manager_thread = table, manager

        def shutdown(self, **_kw) -> None:
            self._processes = self._executor_manager_thread = None

    def kill_and_replace() -> None:
        stubborn.alive = False
        stubborn.signals.append("KILL")
        table[2] = replacement  # the manager thread starts a replacement as the worker dies

    stubborn.kill = kill_and_replace
    ui_topology._reap(_Ex(), deadline_s=5)
    assert not stubborn.alive
    assert not replacement.alive and replacement.signals
    assert manager.joined
