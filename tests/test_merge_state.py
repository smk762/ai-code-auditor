"""auditor.merge_state.save_state: the state file is durable before its name moves."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from auditor import merge_state


def test_save_state_fsyncs_the_data_before_the_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-d7b2ac92fa: without an fsync before os.replace, a power loss could leave the name
    # on an empty file, and every pending merge with it.
    calls: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(merge_state.os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(merge_state.os, "replace", lambda a, b: (calls.append("replace"), real_replace(a, b))[1])
    path = tmp_path / "merge_poll_state.json"
    merge_state.save_state(path, {"repos": {"r": "abc"}})
    assert "replace" in calls and "fsync" in calls[:calls.index("replace")]
    assert json.loads(path.read_text())["repos"] == {"r": "abc"}


def test_a_deeply_nested_state_is_unreadable_not_a_crash(tmp_path: Path) -> None:
    # pack-ai-code-auditor-91c2549b47: json.loads raises RecursionError on deep nesting, which escaped the
    # (OSError, ValueError) handler: pages crashed instead of showing an empty state, writers got no StateUnreadable.
    state = tmp_path / "merge_poll_state.json"
    state.write_text("[" * 200_000, encoding="utf-8")
    assert merge_state.load_state(state) == {"repos": {}, "pending": {}, "audited": {}, "updated_at": ""}
    with pytest.raises(merge_state.StateUnreadable, match="RecursionError"):
        merge_state.load_state(state, strict=True)


def test_every_load_state_path_returns_the_same_keys(tmp_path: Path) -> None:
    # pack-ai-code-auditor-287159f7cc: the empty-state returns (missing file, malformed file) lacked 'pending' and
    # 'audited', so a writer's state['pending'][repo] = ... raised KeyError on a fresh install.
    empty_shape = {"repos": {}, "pending": {}, "audited": {}, "updated_at": ""}
    missing = tmp_path / "missing.json"
    assert merge_state.load_state(missing) == empty_shape
    assert merge_state.load_state(missing)["pending"] is not merge_state.load_state(missing)["pending"]
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    assert merge_state.load_state(malformed) == empty_shape
    parsed = tmp_path / "parsed.json"
    parsed.write_text(json.dumps({"repos": {"r": "abc"}}), encoding="utf-8")
    assert merge_state.load_state(parsed) == {"repos": {"r": "abc"}, "pending": {}, "audited": {}, "updated_at": ""}
