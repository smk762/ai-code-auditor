"""scripts/build_service_icons.py: each generic glyph is a list of path elements."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ICONS = ROOT / "web" / "src" / "app" / "ui" / "topology" / "service-icons.json"

# The two braces subpaths. A missing comma between the literals concatenates them into one element.
_LEFT = "M8 4C6 4 5 5 5 7v2c0 1-1 2-2 2 1 0 2 1 2 2v2c0 2 1 3 3 3"
_RIGHT = "M16 4c2 0 3 1 3 3v2c0 1 1 2 2 2-1 0-2 1-2 2v2c0 2-1 3-3 3"


def _mod():
    spec = importlib.util.spec_from_file_location(
        "build_service_icons", ROOT / "scripts" / "build_service_icons.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_braces_glyph_is_two_path_elements() -> None:
    # pack-ai-code-auditor-922f2d09bf: no comma between the path strings, so Python concatenated them.
    mod = _mod()
    assert mod.GENERIC["braces"] == [_LEFT, _RIGHT]
    for name, paths in mod.GENERIC.items():
        assert len(paths) == 2, name
    # main() copies GENERIC[glyph] into the icon the map iterates (EcosystemMap paths.map).
    assert mod.GENERIC[mod.GENERIC_FOR["openai"]] == [_LEFT, _RIGHT]
    shipped = json.loads(ICONS.read_text(encoding="utf-8"))["icons"]["openai"]["paths"]
    assert shipped == [_LEFT, _RIGHT]
