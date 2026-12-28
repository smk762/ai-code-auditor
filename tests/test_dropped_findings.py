"""Candidates the scan drops are recorded with a reason (#166), and the record changes nothing else."""
from __future__ import annotations

import inspect
import json
import os
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from auditor import audit_api, dropped_findings, suite_rules
from auditor.aggregator import dedupe_findings
from auditor.config import ModelProviderConfig
from auditor.contracts import CodeUnit, Finding
from auditor.llm_client import LLMClient

ROOT = Path(__file__).resolve().parent.parent

REPLY = json.dumps([
    {"title": "off by one", "type": "bug", "severity": "MEDIUM", "line": 11},
    "a stray note the model left in the array",
    {"title": "off by one", "type": "bug", "severity": "MEDIUM", "line": 11},  # the same finding twice
    {"title": "unchecked input", "type": "security", "severity": "HIGH", "line": 12},
    42,
])


def _unit(uid: str = "u1", path: str = "/m/r/app.py") -> CodeUnit:
    return CodeUnit(id=uid, repo="r", file_path=path, symbol="f", kind="function", language="python",
                    start_line=10, end_line=12, raw_text="def f():\n    return 1\n")


def _client(monkeypatch, replies: list[str]) -> LLMClient:
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "0")
    c = LLMClient(provider_config=ModelProviderConfig(provider="ollama", model="m", endpoint="http://x/api/generate"))
    it = iter(replies)
    monkeypatch.setattr(c, "generate", lambda prompt, **kw: next(it))
    monkeypatch.setattr(c, "build_prompt_blocks", lambda unit, repo_path="": "p")
    return c


def _suite(monkeypatch, tmp_path: Path) -> list[Finding]:
    """A suite-rules scan whose catalogue reports a guard hit, a convention hit, an unknown rule and a broken hit."""
    out = {"rules": {"g1": {"kind": "guard", "class": "bug", "message": "Guard. More."},
                     "c1": {"kind": "convention", "message": "A shape."}},
           "hits": [{"rule": "g1", "path": "app.py", "line": 3}, {"rule": "c1", "path": "app.py", "line": 4},
                    {"rule": "zz", "path": "app.py", "line": 5}, {"rule": "", "path": "app.py"}]}
    monkeypatch.setattr(suite_rules, "_run", lambda cdir, args, timeout=900:
                        subprocess.CompletedProcess(args, 0, json.dumps(out), ""))
    return suite_rules.scan("r", tmp_path, cdir=tmp_path)


def test_a_fixture_scan_accounts_for_every_candidate(monkeypatch, tmp_path: Path) -> None:
    """Candidates in = findings kept + drops by reason, at every stage and overall."""
    client = _client(monkeypatch, [REPLY, "I could not review this code, sorry."])
    with dropped_findings.recording(dropped_findings.Record(run_id="run-1")) as rec:
        model = client.analyze_code(_unit()) + client.analyze_code(_unit("u2", "/m/r/b.py"))
        suite = _suite(monkeypatch, tmp_path)
        kept = dedupe_findings(model + suite)
    d = rec.to_dict()
    for stage, c in d["stages"].items():
        assert c["in"] == c["kept"] + c["dropped"], (stage, c)
    by_reason = {(r["stage"], r["reason"]): r["count"] for r in d["drops"]}
    assert by_reason == {("response", "unparseable"): 1, ("parse", "not_an_object"): 2,
                         ("suite", "convention_rule"): 1, ("suite", "unknown_rule"): 1,
                         ("suite", "malformed_hit"): 1, ("dedupe", "duplicate"): 1}
    # Everything the model and the catalogue offered is either a finding now or a recorded drop. The
    # unparseable reply's own candidates are unknown: heuristics stood in for it, as before.
    heuristic = [f for f in model if f.source == "heuristic"]
    offered = d["stages"]["parse"]["in"] + d["stages"]["suite"]["in"] + len(heuristic)
    dropped = sum(n for (stage, _), n in by_reason.items() if stage != "response")
    assert offered == len(kept) + dropped
    [dup] = next(r for r in d["drops"] if r["reason"] == "duplicate")["examples"]
    assert dup["title"] == "off by one" and dup["file"] == "app.py" and dup["duplicate_of"]


def test_outside_a_run_nothing_is_recorded_and_the_findings_are_the_same(monkeypatch, tmp_path: Path) -> None:
    """Recording changes no finding, so scan coverage, GC and the trust metrics see the same input."""
    def scan() -> list[tuple]:
        client = _client(monkeypatch, [REPLY])
        found = dedupe_findings(client.analyze_code(_unit()) + _suite(monkeypatch, tmp_path))
        return [(f.id, f.file_path, f.line, f.title, f.severity, f.type, f.source) for f in found]

    off = scan()
    with dropped_findings.recording(dropped_findings.Record(run_id="run-1")) as rec:
        on = scan()
    assert on == off and rec.drops


def test_nothing_that_counts_closes_or_measures_reads_the_record() -> None:
    import auditor.class_packs
    import auditor.evidence
    import auditor.pack_gc
    import auditor.persistence
    import auditor.revalidate
    import auditor.trust_eval
    import auditor.trust_metrics

    for mod in (auditor.pack_gc, auditor.trust_metrics, auditor.trust_eval, auditor.persistence,
                auditor.evidence, auditor.revalidate, auditor.class_packs):
        assert "dropped_findings" not in inspect.getsource(mod), mod.__name__


def test_a_retried_repo_counts_only_the_attempt_that_succeeded() -> None:
    run = dropped_findings.Record(run_id="r")
    failed, good = dropped_findings.Record(run_id="r"), dropped_findings.Record(run_id="r")
    for rec in (failed, good):
        with dropped_findings.recording(rec):
            dropped_findings.dedupe(2, 1)
            dropped_findings.duplicate(Finding(id="a", type="bug", severity="LOW", repo="r", file_path="x.py", line=1,
                                               title="t", description="", evidence="", recommendation="",
                                               source="llm"), "b")
    run.merge(good)  # the pipeline merges only the attempt with_retries returned
    assert run.to_dict()["stages"]["dedupe"] == {"in": 2, "kept": 1, "dropped": 1}


def test_records_are_bounded_and_kept_out_of_git(tmp_path: Path) -> None:
    for i in range(dropped_findings.KEEP_RUNS + 3):
        rec = dropped_findings.Record(run_id=f"run-{i}")
        for _ in range(dropped_findings.EXAMPLES + 4):
            rec.drop("dedupe", "duplicate", repo="r", example={"title": "x" * 1000})
        path = dropped_findings.write(rec, tmp_path)
        os.utime(path, (i, i))  # mtimes in write order, however fast the loop runs
    files = sorted(p.name for p in (tmp_path / dropped_findings.DIR_NAME).glob("*.json"))
    assert len(files) == dropped_findings.KEEP_RUNS
    latest = dropped_findings.latest(tmp_path)
    assert latest["run_id"] == f"run-{dropped_findings.KEEP_RUNS + 2}"
    [row] = latest["drops"]
    assert row["count"] == dropped_findings.EXAMPLES + 4 and len(row["examples"]) == dropped_findings.EXAMPLES
    assert len(row["examples"][0]["title"]) == dropped_findings.TEXT_LIMIT
    # They quote finding titles: git must ignore them where the nightly run writes them.
    r = subprocess.run(["git", "check-ignore", "-q", "reports/dropped_findings/run-1.json"], cwd=ROOT, check=False)
    assert r.returncode == 0


def test_the_endpoint_serves_the_newest_record(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(audit_api.app)
    assert client.get("/audit/dropped-findings.json").status_code == 404
    rec = dropped_findings.Record(run_id="run-9")
    rec.drop("parse", "not_an_object", repo="r", example={"item": "1"})
    dropped_findings.write(rec, tmp_path)
    body = client.get("/audit/dropped-findings.json").json()
    assert body["run_id"] == "run-9" and body["drops"][0]["reason"] == "not_an_object"
