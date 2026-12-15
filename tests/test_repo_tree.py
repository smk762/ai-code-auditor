"""Mirrors.tree's contract: a name outside the scanned set is Unreadable, and stays outside the set."""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor.repo_tree import Mirrors, Unreadable


def test_an_unknown_repo_name_raises_unreadable_and_is_not_recorded_as_scanned(tmp_path: Path) -> None:
    mirrors = Mirrors({"demo": tmp_path / "no-mirror"}, {"checkout": "actions"})
    assert mirrors.known("actions") is False
    with pytest.raises(Unreadable, match="actions"):
        mirrors.tree("actions")
    # A second lookup is the same contract, not a cached result of some other type.
    with pytest.raises(Unreadable, match="actions"):
        mirrors.tree("actions")
    with pytest.raises(Unreadable, match="actions"):
        mirrors.tree("checkout")  # alias of a name that was never scanned
    assert mirrors.known("actions") is False
    assert mirrors.known("checkout") is False
    assert "actions" not in mirrors.names()
    # A scanned repo whose mirror can't be read stays known, and still raises Unreadable.
    assert mirrors.known("demo") is True
    with pytest.raises(Unreadable, match="demo"):
        mirrors.tree("demo")
    assert mirrors.known("demo") is True
