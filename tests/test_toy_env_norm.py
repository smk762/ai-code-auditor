from __future__ import annotations

import importlib.metadata
from tests.toy_env import _needs


def test_toy_env_needs_normalization():
    seen: dict[str, importlib.metadata.Distribution] = {}
    _needs("PYTEST", seen)
    # Check that canonicalized name is used as key and avoids duplicate/mixed case entries
    assert "pytest" in seen
    assert len(seen) >= 1
    # Check cycle detection / mixed case pass-through works correctly
    seen2: dict[str, importlib.metadata.Distribution] = {}
    _needs("PyTest", seen2)
    assert "pytest" in seen2
