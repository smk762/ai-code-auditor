"""Which packs only a person may work: the one rule the pack loop skips by, the triage list groups by and the work
hand-off warns by. A leaf module, so ``auditor/work.py`` can use it without importing the loop."""
from __future__ import annotations

import fnmatch
from typing import Any

from auditor.protected_paths import LOOP_CONTROLS

# Changes that need a person and `ai-audit harness-change add` (CLAUDE.md), whatever repo they are in.
# A pack's path may be absolute, so each matches at any depth.
HARNESS_PATHS = tuple(f"*{p}" for p in LOOP_CONTROLS)
# Kinds whose change is a guard across repos: CLAUDE.md wants a person and a harness-change record.
PERSON_KINDS = frozenset({"class_guard", "rule_fix"})


def _harness_path(entry: dict[str, Any]) -> bool:
    path = str(entry.get("file_path") or "")
    return bool(path) and any(fnmatch.fnmatch(path, g) for g in HARNESS_PATHS)


def person_only(entry: dict[str, Any]) -> str:
    """Why only a person may change what this pack asks for, or "": the loop never takes such a pack."""
    if str(entry.get("kind") or "") in PERSON_KINDS:
        return "a class guard or rule fix: a guard or scanner-rule change needs a harness-change record and a person"
    if _harness_path(entry):
        return "a harness file (prompt, guard, seed, evidence, autonomy, loop control): needs a person and a harness-change"
    return ""
