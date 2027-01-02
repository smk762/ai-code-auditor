"""A failing or slow ``git cat-file --batch`` must not look like a repo with no imports.

``_load_blobs_batch`` returned ``{}`` for a timeout, an ``OSError`` and a non-zero exit, so the import
graph came back empty and the blast radius looked clean: callers could not tell that content was
never read. The failure now yields "no usable graph" so the file-only fallback is used instead.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from auditor import blast_radius


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _make_mirror(tmp_path: Path) -> Path:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "dev")
    (upstream / "utils.py").write_text("def helper(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (upstream / "orders.py").write_text(
        "import utils\n\ndef place_order(qty: int) -> int:\n    return utils.helper(qty)\n",
        encoding="utf-8",
    )
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "initial dev")
    mirror = tmp_path / "mirror-demo"
    subprocess.run(["git", "clone", "-q", str(upstream), str(mirror)], check=True, capture_output=True)
    _git(mirror, "fetch", "--all", "--prune")
    return mirror


def _cat_file_failure(mode: str) -> Any:
    """A ``subprocess.run`` stand-in that breaks only the ``git cat-file --batch`` call."""
    real_run = subprocess.run

    def fake_run(args: Any, *a: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and "cat-file" in [str(x) for x in args] and "--batch" in [
            str(x) for x in args
        ]:
            if mode == "timeout":
                raise subprocess.TimeoutExpired(args, kw.get("timeout") or 0)
            if mode == "oserror":
                raise FileNotFoundError("git")
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: bad object HEAD\n")
        return real_run(args, *a, **kw)

    return fake_run


@pytest.mark.parametrize("mode", ["timeout", "oserror", "nonzero"])
def test_git_blob_read_failure_is_not_an_empty_import_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    mirror = _make_mirror(tmp_path)
    out = tmp_path / "out"
    out.mkdir()

    # Sanity: with git working, the import graph is available and orders.py is coupled to utils.py.
    # Another hub_importers, so no graph is kept for the tracker below: one read at this commit would stay good.
    healthy = blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=4)
    assert healthy.has_mirror("demo") is True
    br_ok = healthy.for_pack("demo", "orders.py", line=4)
    assert br_ok.symbol_names or br_ok.non_hub_neighbors

    monkeypatch.setattr(blast_radius.subprocess, "run", _cat_file_failure(mode))

    tracker = blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=3)
    # The graph is unusable, not "a repo whose files import nothing".
    assert tracker.has_mirror("demo") is False
    # The caller still gets the file-only blast radius, never a falsely clean one.
    br = tracker.for_pack("demo", "orders.py", line=4)
    assert br.direct_files == frozenset({"orders.py"})
    # ... and it is the documented file-only fallback, with no import graph invented from the failure.
    assert br == blast_radius.BlastRadius.for_files("demo", ["orders.py"])

    # The failure isn't kept: once git answers again, the same commit gets its graph.
    monkeypatch.undo()
    assert blast_radius.BlastRadiusTracker(out, mirror_dirs={"demo": mirror}, hub_importers=3).has_mirror("demo") is True
