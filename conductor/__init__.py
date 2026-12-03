"""Night Conductor — rest-window multi-agent audit orchestration."""

from __future__ import annotations

__all__ = ["__version__"]

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("ai-code-auditor")  # pyproject.toml's, so a release bump can't leave it behind
except PackageNotFoundError:  # a source tree that was never installed
    __version__ = "0+unknown"
