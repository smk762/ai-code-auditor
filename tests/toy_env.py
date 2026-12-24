"""The interpreter for the toy projects a test hands to ``validate_patch``: a venv holding pytest and nothing else.

``ensure_test_venv`` gives a project an env of its declared deps plus pytest. Tests that stand in for it used to hand
out ``sys.executable``, whose env also holds this repo's hypothesis, xdist and anyio: pytest imports every installed
plugin at each start, which was half the time of the several hundred short runs those tests make.
"""
from __future__ import annotations

import atexit
import functools
import importlib.metadata
import re
import shutil
import tempfile
import venv
from pathlib import Path


def _needs(name: str, seen: dict[str, importlib.metadata.Distribution]) -> dict[str, importlib.metadata.Distribution]:
    """*name*'s installed distribution and, through its requirements, every one it needs."""
    if name not in seen:
        try:
            seen[name] = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            return seen  # for another platform or Python
        for req in seen[name].requires or []:
            if "extra ==" not in req:
                _needs(re.split(r"[^\w.-]", req, maxsplit=1)[0].lower(), seen)
    return seen


@functools.cache
def toy_python() -> Path:
    """One venv per test process, its packages links to the ones installed here. No test writes to it."""
    root = Path(tempfile.mkdtemp(prefix="ai-audit-toy-env-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    venv.create(root, symlinks=True, with_pip=False)
    [site] = root.glob("lib/python*/site-packages")
    for dist in _needs("pytest", {}).values():
        for top in {f.parts[0] for f in dist.files or [] if f.parts[0] not in ("..", "__pycache__")}:
            (site / top).symlink_to(Path(str(dist.locate_file(top))))
    return root / "bin" / "python"
