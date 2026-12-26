from __future__ import annotations

import json
from pathlib import Path
import pytest

from auditor import pr_audit


def test_answer_id_zero_does_not_collapse_to_empty_string(tmp_path: Path) -> None:
    repo, pr = "lantern", 1
    rows = [
        {"repo": repo, "pr": pr, "kind": "dealt", "arm": pr_audit.AUDITED, "added": 200, "eligible": True},
        {"repo": repo, "pr": pr, "kind": "answer", "id": 0, "answer": "fixed"},
        {"repo": repo, "pr": pr, "kind": "answer", "id": "", "answer": "dismissed"},
    ]
    path = pr_audit.path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    st = pr_audit.state_of(tmp_path, repo, pr)
    assert st.answers is not None
    assert "0" in st.answers
    assert st.answers["0"]["answer"] == "fixed"
    assert st.answers[""]["answer"] == "dismissed"
