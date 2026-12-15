"""The one YAML reader: ``yaml.safe_load`` through libyaml's C loader when PyYAML was built with it.

``CSafeLoader`` parses the ~2k pack files several times faster than the pure-Python ``SafeLoader`` and builds the
same plain objects (no tags that construct arbitrary Python), so a reader that wants speed gets it here instead of
picking a loader itself. ``tests/test_yaml_loader_guard.py`` refuses a loader picked anywhere else (a ``yaml.load`` or
``yaml.load_all`` call, a ``Loader=`` argument, a PyYAML loader class or ``yaml.cyaml``), and the lint workflow's S506
step refuses a ``yaml.load`` with an unsafe or unrecognised loader.
"""

from __future__ import annotations

from typing import IO, Any

import yaml

#: PyYAML was built with libyaml, so its C loader is there.
LIBYAML = hasattr(yaml, "CSafeLoader")


def safe_load(stream: str | bytes | IO[str] | IO[bytes]) -> Any:
    """``yaml.safe_load(stream)``, parsed by ``CSafeLoader`` when it is available."""
    if LIBYAML:
        return yaml.load(stream, Loader=yaml.CSafeLoader)
    return yaml.load(stream, Loader=yaml.SafeLoader)
