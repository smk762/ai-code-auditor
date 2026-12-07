"""The repo's own files for tests that check the whole tree: tracked files plus new ones not yet added, never
ignored ones. Walking the working tree instead reads whatever a machine has lying around (validate venvs under
``reports/``, local output), which makes a test slow, crash on a stray non-UTF-8 file, or pass and fail by host."""
from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def repo_files(*patterns: str, root: Path = ROOT) -> list[Path]:
    """Files under ``root`` matching git pathspec ``patterns`` (e.g. ``"*.py"``), tracked or untracked but not
    ignored, sorted. Deleted-but-tracked files are left out."""
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *patterns],
                         cwd=root, capture_output=True, check=True).stdout
    paths = {root / p for p in out.decode("utf-8", "surrogateescape").split("\0") if p}
    return sorted(p for p in paths if p.is_file())
