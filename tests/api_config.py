"""Give the whole API a test's config: each of its modules that reads the config looks the loader up under its own name."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from auditor import api_core, api_evidence, audit_api


def patch_api_config(monkeypatch: pytest.MonkeyPatch, load: Callable[..., Any]) -> None:
    for module in (api_core, api_evidence, audit_api):
        monkeypatch.setattr(module, "load_ecosystem_config", load)
