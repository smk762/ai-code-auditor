"""#617 task 1: a diff audit's finding is ``introduced`` (on a line the diff adds) or ``pre_existing``, on its pack,
in the pack index, in the merge refresh's ``merge_audits.jsonl`` row, and in the trust report's ``introduced``."""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor import merge_hook, trust_metrics
from auditor.agent_pack import emit_packs_from_findings
from auditor.contracts import DiffAuditResult, Finding, ImpactResult
from auditor.diff_auditor import INTRODUCED, PRE_EXISTING, added_lines, finding_origin
from auditor.diff_parser import parse_diff

DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,3 +1,5 @@
 one = 1
+two = 2
+three = 3
 four = 4
 five = 5
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,1 @@
+x = 1
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,1 +0,0 @@
-y = 1
"""


def _finding(path: str, line: int, severity: str = "MEDIUM", title: str = "t") -> Finding:
    return Finding(id=f"f-{path}-{line}", type="bug", severity=severity, repo="r", file_path=path, line=line,
                   title=title, description="d", evidence="e", recommendation="r", source="llm")


@pytest.fixture
def added() -> dict[str, tuple[frozenset[int], bool]]:
    return added_lines(parse_diff(DIFF))


def test_added_lines_by_path_leaves_out_deleted_files(added: dict) -> None:
    assert added == {"a.py": (frozenset({2, 3}), False), "new.py": (frozenset({1}), True)}


@pytest.mark.parametrize(("path", "line", "want"), [
    ("a.py", 2, INTRODUCED),           # an added line
    ("a.py", 4, PRE_EXISTING),         # context: in the hunk, not added
    ("a.py", 0, PRE_EXISTING),         # no line, in a file that existed
    ("new.py", 0, INTRODUCED),         # no line, in a file the diff creates
    ("other.py", 2, PRE_EXISTING),     # a file the diff didn't touch (an importer)
    ("gone.py", 1, PRE_EXISTING),
])
def test_finding_origin(added: dict, path: str, line: int, want: str) -> None:
    assert finding_origin(path, line, added) == want


def test_finding_origin_reads_an_absolute_path_under_the_root(added: dict, tmp_path: Path) -> None:
    assert finding_origin(str(tmp_path / "a.py"), 3, added, tmp_path) == INTRODUCED
    # exact under the root: sub/a.py is not a.py
    assert finding_origin(str(tmp_path / "sub" / "a.py"), 3, added, tmp_path) == PRE_EXISTING


def test_emit_records_origin_on_the_pack_and_its_index_entry(tmp_path: Path) -> None:
    packs = emit_packs_from_findings([_finding("a.py", 2, title="new bug"), _finding("a.py", 4, title="old bug")],
                                     output_dir=tmp_path, kind="diff_audit", run_id="merge-r-1",
                                     diff_origins=[INTRODUCED, PRE_EXISTING])
    assert [p.provenance["diff_origin"] for p in packs] == [INTRODUCED, PRE_EXISTING]
    index = json.loads((tmp_path / "agent_packs" / "INDEX.json").read_text())
    got = {e["title"]: e.get("diff_origin") for e in index["packs"] if e.get("layer") != "world_model"}
    assert got == {"new bug": INTRODUCED, "old bug": PRE_EXISTING}


def test_emit_without_origins_writes_no_origin(tmp_path: Path) -> None:
    (pack,) = emit_packs_from_findings([_finding("a.py", 2)], output_dir=tmp_path, kind="nightly")
    assert "diff_origin" not in pack.provenance
    assert "diff_origin" not in pack.to_index_entry(path="p")


def test_emit_refuses_origins_that_do_not_line_up(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="1 diff origins for 2 findings"):
        emit_packs_from_findings([_finding("a.py", 2), _finding("a.py", 4)], output_dir=tmp_path,
                                 diff_origins=[INTRODUCED])


# --- the merge refresh, end to end ----------------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_merge_refresh_labels_its_packs_and_logs_the_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # every old-line finding a pack, as before #617 task 4 (test_merge_pre_existing_rows covers the default)
    monkeypatch.setenv("AI_AUDIT_MERGE_PRE_EXISTING_PACKS", "1")
    repo = tmp_path / "r"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t")):
        _git(repo, *args)
    (repo / "a.py").write_text("one = 1\nfour = 4\nfive = 5\n", encoding="utf-8")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "c0")
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("one = 1\ntwo = 2\nfour = 4\nfive = 5\n", encoding="utf-8")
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
    findings = [_finding(str(repo / "a.py"), 2, "HIGH", "added line bug"),
                _finding(str(repo / "a.py"), 4, "LOW", "old line bug")]

    def fake_audit(cfg: Any, diff_text: str, **_kw: Any) -> DiffAuditResult:
        return DiffAuditResult(repo="r", file_diffs=parse_diff(diff_text),
                               impact=ImpactResult(directly_changed={"a.py"}, transitively_affected=set()),
                               units_analyzed=[], findings=findings)

    monkeypatch.setattr(da, "run_diff_audit", fake_audit)
    res = merge_hook.run_merge_refresh(merge_hook.MergeEvent(repo="r", before=before, after=after),
                                       sync_mirror=False)

    assert res["audited"], res
    assert res["findings_by_origin"] == {INTRODUCED: 1, PRE_EXISTING: 1}
    assert res["introduced_by_severity"] == {"HIGH": 1}
    index = json.loads((out_dir / "agent_packs" / "INDEX.json").read_text())
    got = {e["title"]: e.get("diff_origin") for e in index["packs"]}
    assert got == {"added line bug": INTRODUCED, "old line bug": PRE_EXISTING}
    (row,) = trust_metrics.load_merge_audits(out_dir)
    assert (row["repo"], row["after"], row["introduced_by_severity"]) == ("r", after, {"HIGH": 1})
    # #675: c1 was pushed straight to the branch, so no PR wrote the flagged line
    assert (row["prs"], row["introduced_by_pr"], row["introduced_unattributed"]) == ([], {}, 1)


# --- the trust report ------------------------------------------------------------------------------------------------

def test_introduced_metric_counts_the_window_per_merge() -> None:
    now = datetime(2026, 12, 10, tzinfo=UTC)
    rows = [
        {"at": (now - timedelta(days=1)).isoformat(), "repo": "a", "findings_by_origin": {INTRODUCED: 2, PRE_EXISTING: 5},
         "introduced_by_severity": {"HIGH": 1, "LOW": 1}},
        {"at": (now - timedelta(days=2)).isoformat(), "repo": "b", "findings_by_origin": {},  # a clean merge counts
         "introduced_by_severity": {}},
        {"at": (now - timedelta(days=9)).isoformat(), "repo": "a", "findings_by_origin": {INTRODUCED: 9},
         "introduced_by_severity": {"CRITICAL": 9}},  # outside the window
        {"repo": "a"},  # no time: never in a window
    ]
    m = trust_metrics.introduced_metric(rows, now=now)
    assert (m["merges"], m["introduced"], m["pre_existing"]) == (2, 2, 5)
    assert (m["introduced_medium_plus"], m["medium_plus_per_merge"]) == (1, 0.5)
    assert m["medium_plus_by_repo"] == {"a": 1}
    assert trust_metrics.introduced_metric([], now=now)["medium_plus_per_merge"] is None


def test_load_merge_audits_skips_bad_lines(tmp_path: Path) -> None:
    assert trust_metrics.load_merge_audits(tmp_path) == []
    (tmp_path / "merge_audits.jsonl").write_text('{"repo": "a"}\nnot json\n[1]\n', encoding="utf-8")
    assert trust_metrics.load_merge_audits(tmp_path) == [{"repo": "a"}]
