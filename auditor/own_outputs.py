"""The auditor's own output files, refused in a patch (#545 task 8).

``validate_patch`` calls :func:`own_output_refusal` once a patch has applied, before any of its code runs. Only
names are compared: nothing here reads those files, and the write-time hook stays advice, never evidence."""
from __future__ import annotations

import os
from pathlib import Path

from auditor.guard_hook import HISTORY_NAME, LOCK_DIR

# What the auditor writes under its own output dir, by name: the write-time hook's history and locks, and the
# suite-rules catalogue export. The history and the export were once written into the repo an agent was editing and
# committed with its fix (#543), and the scan then read the copies as that repo's code.
OWN_OUTPUT_DIR_NAMES = frozenset({"_suite_rules", LOCK_DIR})
OWN_OUTPUT_FILE_NAMES = frozenset({HISTORY_NAME})


def own_output_paths(tree: Path, changed: list[str]) -> list[str]:
    """Paths in *changed* that are the auditor's own output and that the patched *tree* holds: a file with one of
    those names, or anything under a directory with one, at any depth (the stray copies sat under a sub-project's
    ``reports/``). A patch that deletes such a file leaves nothing there, so removing a stray copy still passes."""
    out = []
    for rel in changed:
        parts = Path(rel).parts
        if not parts or not (parts[-1] in OWN_OUTPUT_FILE_NAMES or OWN_OUTPUT_DIR_NAMES.intersection(parts[:-1])):
            continue
        if os.path.lexists(tree / rel):
            out.append(rel)
    return sorted(out)


def own_output_refusal(tree: Path, changed: list[str]) -> str:
    """Why a patch isn't validated, or ``""``: it adds or changes a file at one of the auditor's own output paths."""
    found = own_output_paths(tree, changed)
    if not found:
        return ""
    more = f" (and {len(found) - 3} more)" if len(found) > 3 else ""
    return (f"the patch writes the auditor's own output into the repo: {', '.join(found[:3])}{more}. Those files "
            f"(a `_suite_rules` directory, `{HISTORY_NAME}`) belong under the auditor's output dir and are "
            f"never committed to a scanned repo: take them out of the patch and send it again. Deleting one is fine.")
