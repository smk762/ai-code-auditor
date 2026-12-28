"""#617 task 4 / #645 task 1: a merge refresh's ``pre_existing`` finding becomes a pack only when it is HIGH or above
or its file is one the nightly scan never reads. Every other one is kept as a counted report row
(``merge_report_rows.jsonl``), never dropped. ``AI_AUDIT_MERGE_PRE_EXISTING_PACKS=1`` restores a pack for each."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor import merge_hook, trust_metrics
from auditor.config import RepoConfig
from auditor.contracts import DiffAuditResult, Finding, ImpactResult
from auditor.diff_auditor import INTRODUCED, PRE_EXISTING
from auditor.diff_parser import parse_diff
from auditor.repo_scanner import scanned_paths

ORACLE = Path(__file__).parent / "fixtures" / "merge_pre_existing_oracle.json"


def _finding(path: str, line: int, severity: str, title: str) -> Finding:
    return Finding(id=f"f-{title}", type="bug", severity=severity, repo="r", file_path=path, line=line,
                   title=title, description="d", evidence="e", recommendation="fix it", source="llm")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, findings_for) -> tuple[dict[str, Any], Path]:
    repo = tmp_path / "r"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t")):
        _git(repo, *args)
    (repo / "a.py").write_text("one = 1\nfour = 4\nfive = 5\n", encoding="utf-8")
    (repo / "README.md").write_text("# r\n\nold text\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "c0")
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("one = 1\ntwo = 2\nfour = 4\nfive = 5\n", encoding="utf-8")
    (repo / "README.md").write_text("# r\n\nold text\nnew text\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "c1")
    after = _git(repo, "rev-parse", "HEAD")

    import auditor.agent_pack as ap
    import auditor.config as config
    import auditor.diff_auditor as da
    import auditor.repo_resolver as rr

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr(config, "load_ecosystem_config",
                        lambda: SimpleNamespace(repos=[SimpleNamespace(name="r")], output_dir=str(out_dir)))
    monkeypatch.setattr(rr, "resolve_repo_path", lambda _cfg: repo)
    monkeypatch.setattr(ap, "pack_rag_ingest_enabled", lambda _x=None: False)
    monkeypatch.setattr(ap, "emit_world_model_packs", lambda **kw: [])
    monkeypatch.setattr(merge_hook, "model_unhealthy", lambda *_a, **_kw: "")
    monkeypatch.setattr(da, "blind_reason", lambda *_a, **_kw: "")
    findings = findings_for(repo)

    def fake_audit(cfg: Any, diff_text: str, **_kw: Any) -> DiffAuditResult:
        return DiffAuditResult(repo="r", file_diffs=parse_diff(diff_text),
                               impact=ImpactResult(directly_changed={"a.py", "README.md"}, transitively_affected=set()),
                               units_analyzed=[], findings=findings)

    monkeypatch.setattr(da, "run_diff_audit", fake_audit)
    res = merge_hook.run_merge_refresh(merge_hook.MergeEvent(repo="r", before=before, after=after),
                                       sync_mirror=False)
    assert res["audited"], res
    return res, out_dir


def _four(repo: Path) -> list[Finding]:
    return [_finding(str(repo / "a.py"), 2, "LOW", "introduced low"),
            _finding(str(repo / "a.py"), 3, "MEDIUM", "old medium in scope"),
            _finding(str(repo / "a.py"), 4, "HIGH", "old high in scope"),
            _finding(str(repo / "README.md"), 3, "MEDIUM", "old medium outside nightly scope")]


def _pack_titles(out_dir: Path) -> dict[str, str]:
    index = json.loads((out_dir / "agent_packs" / "INDEX.json").read_text())
    return {e["title"]: e.get("diff_origin") for e in index["packs"]}


def test_a_pre_existing_medium_the_nightly_reads_is_a_counted_report_row_not_a_pack(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_MERGE_PRE_EXISTING_PACKS", raising=False)
    res, out_dir = _refresh(tmp_path, monkeypatch, _four)

    # introduced, pre_existing HIGH and pre_existing outside the nightly's scope are packs as before
    assert _pack_titles(out_dir) == {"introduced low": INTRODUCED, "old high in scope": PRE_EXISTING,
                                     "old medium outside nightly scope": PRE_EXISTING}
    assert res["findings"] == 4 and res["findings_by_origin"] == {INTRODUCED: 1, PRE_EXISTING: 3}
    assert res["pre_existing_report_rows"] == 1
    assert "1 pre-existing finding(s) kept as report rows" in res["message"]
    (logged,) = trust_metrics.load_merge_audits(out_dir)
    assert logged["pre_existing_report_rows"] == 1
    rows = [json.loads(line) for line in (out_dir / merge_hook.REPORT_ROWS_LOG).read_text().splitlines()]
    assert len(rows) == 1
    (row,) = rows
    assert (row["repo"], row["run_id"], row["file"], row["line"], row["severity"], row["class"], row["title"]) == (
        "r", res["run_id"], "a.py", 3, "MEDIUM", "bug", "old medium in scope")
    # enough of the finding to promote it to a pack later
    assert Finding(**row["finding"]).title == "old medium in scope"
    assert trust_metrics.introduced_metric([logged], now=trust_metrics._parse_ts(logged["at"]))[
        "pre_existing_report_rows"] == 1


def test_the_switch_restores_a_pack_for_every_pre_existing_finding(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_MERGE_PRE_EXISTING_PACKS", "1")
    res, out_dir = _refresh(tmp_path, monkeypatch, _four)
    assert set(_pack_titles(out_dir)) == {f.title for f in _four(tmp_path)}
    assert res["pre_existing_report_rows"] == 0
    assert not (out_dir / merge_hook.REPORT_ROWS_LOG).exists()


def test_rows_that_cannot_be_written_become_packs_never_lost(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_MERGE_PRE_EXISTING_PACKS", raising=False)

    def fail(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(merge_hook, "_append_report_rows", fail)
    res, out_dir = _refresh(tmp_path, monkeypatch, _four)
    assert "old medium in scope" in _pack_titles(out_dir)
    assert res["pre_existing_report_rows"] == 0


@pytest.mark.parametrize(("origin", "severity", "nightly_reads", "want"), [
    (INTRODUCED, "LOW", True, True),
    (INTRODUCED, "MEDIUM", False, True),
    (PRE_EXISTING, "CRITICAL", True, True),
    (PRE_EXISTING, "HIGH", True, True),
    (PRE_EXISTING, "MEDIUM", True, False),
    (PRE_EXISTING, "LOW", True, False),
    (PRE_EXISTING, "MEDIUM", False, True),
    (PRE_EXISTING, "LOW", False, True),
])
def test_becomes_pack(origin: str, severity: str, nightly_reads: bool, want: bool) -> None:
    assert merge_hook.becomes_pack(origin, severity, nightly_reads=nightly_reads) is want


def test_the_nightly_scope_is_the_scanners_own(tmp_path: Path) -> None:
    for rel in ("a.py", "web/app.ts", "docs/guide.md", "node_modules/x/index.js", "config/x.yaml",
                "fixtures/sample.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x = 1\n", encoding="utf-8")
    cfg = RepoConfig(name="r", path=str(tmp_path), exclude=("fixtures/**",))
    assert scanned_paths(cfg) == {"a.py", "web/app.ts"}
    sub = RepoConfig(name="r", path=str(tmp_path), subpath="web")
    assert scanned_paths(sub) == {"web/app.ts"}  # repo-root relative, subpath included


def test_the_oracle_of_proven_importer_bugs_keeps_every_high(tmp_path: Path) -> None:
    """The 108 diff_audit packs proven by a repro test on a file the merge didn't change (measured 2026-12-12): every
    one is ``pre_existing`` (an importer's line is never added by the diff). The rule keeps the 83 HIGH and leaves
    16 MEDIUM and 9 LOW as report rows: the accepted loss. All their files are ones the nightly reads."""
    oracle = json.loads(ORACLE.read_text(encoding="utf-8"))
    assert len(oracle) == 108
    for e in oracle:
        p = tmp_path / e["file"]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n", encoding="utf-8")
    scope = scanned_paths(RepoConfig(name="oracle", path=str(tmp_path)))
    kept = [e for e in oracle if merge_hook.becomes_pack(PRE_EXISTING, e["severity"],
                                                         nightly_reads=e["file"] in scope)]
    assert all(e["file"] in scope for e in oracle)
    assert len(kept) == 83 and {e["severity"] for e in kept} == {"HIGH"}
    rows = [e["severity"] for e in oracle if e not in kept]
    assert (rows.count("MEDIUM"), rows.count("LOW")) == (16, 9)
