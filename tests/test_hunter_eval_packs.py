"""Hunter-eval pack fixes. A finding path is model output and must not reach read_file unconfined."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1]


class _OpenReader:
    """A reader that does not confine: whatever path it is given, it returns that path's contents."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def read_file(self, path: str, start: int | None = None, end: int | None = None) -> SimpleNamespace:
        self.calls.append(path)
        return SimpleNamespace(text=f"HOSTFILE:{path}")


@pytest.mark.parametrize("bad", [
    "/etc/passwd",
    "../../.ssh/id_rsa",
    "a/../../secret",
    "foo/../../../etc/passwd",
    "foo/./../../etc/passwd",
    "~/id_rsa",
    "\\etc\\shadow",
    "..\\..\\.ssh\\id_rsa",
    "C:/Windows/secret",
    "C:\\Users\\secret",
    ":(top)etc/passwd",
    "a\x00b",
])
def test_cited_code_does_not_read_a_finding_path_outside_the_repo(bad: str) -> None:
    # pack-ai-code-auditor-549b421f60: path comes from a finding and was passed straight to read_file.
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    reader = _OpenReader()
    out = he.cited_code(reader, [{"file": bad, "line": 1}, {"file": "./src//pkg/./mod.py", "line": 4}])
    assert reader.calls == ["src/pkg/mod.py"]
    assert f"HOSTFILE:{bad}" not in out
    assert "HOSTFILE:src/pkg/mod.py" in out
    assert "not readable" in out


def test_run_spent_does_not_count_other_runs_sharing_an_id_prefix(tmp_path: Path) -> None:
    """pack-ai-code-auditor-1e43195c78: run_spent must delimit the run id so r1 never includes r10 or r1a."""
    from auditor.spend_ledger import SpendLedger

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    db = tmp_path / "spend.db"
    ledger = SpendLedger(db)
    arm_usd = ledger.record("hunter_loop", "claude-sonnet-5-5", 10000, 1000, note="hunter_eval:r1:single:t1")
    judge_usd = ledger.record("eval", "claude-opus-5-5", 5000, 500, note="hunter_eval:r1 judge")
    other1 = ledger.record("hunter_loop", "claude-sonnet-5-5", 50000, 5000, note="hunter_eval:r10:single:t1")
    other2 = ledger.record("eval", "claude-opus-5-5", 20000, 2000, note="hunter_eval:r1a judge")
    assert arm_usd > 0 and judge_usd > 0 and other1 > 0 and other2 > 0
    assert he.run_spent(db, 0.0, "r1") == pytest.approx(arm_usd + judge_usd)


def test_scanner_hits_raises_when_expected_sarif_files_are_missing(tmp_path: Path) -> None:
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    (tmp_path / "demo").mkdir()
    with pytest.raises(FileNotFoundError, match="semgrep"):
        he.scanner_hits("demo", tmp_path)
