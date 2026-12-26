"""A test run removes the temp directories it made: /tmp is often held in memory, and 12,500 had piled up in it."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("split", [[], ["-n", "2"]], ids=["one process", "xdist"])
def test_a_run_leaves_no_test_db_or_askpass_directory(tmp_path: Path, split: list[str]) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TEST_SHARD"))}
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *split,
                          "tests/test_repo_resolver_batch4.py", "-k", "askpass"],
                         cwd=ROOT, env={**env, "TMPDIR": str(tmp_path)}, capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert not sorted(p.name for p in tmp_path.glob("ai-audit-*"))
