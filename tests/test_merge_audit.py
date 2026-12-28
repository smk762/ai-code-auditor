import json
from pathlib import Path

from auditor.merge_hook import MERGE_AUDITS_LOG, record_merge_audit


def test_record_merge_audit_owns_timestamp(tmp_path: Path) -> None:
    record_merge_audit(tmp_path, {"repo": "example", "at": "caller-controlled"})

    line = (tmp_path / MERGE_AUDITS_LOG).read_text(encoding="utf-8").strip()
    logged = json.loads(line)
    assert logged["repo"] == "example"
    assert logged["at"] != "caller-controlled"
