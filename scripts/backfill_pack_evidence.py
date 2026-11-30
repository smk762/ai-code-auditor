#!/usr/bin/env python3
"""Put back the validate_patch evidence a rescan wiped from packs (#230). Dry run unless --apply.

Before #230 a repo audit re-emitting a finding pack rebuilt ``verification`` and dropped
``verification.evidence``. The status history still holds the note validate_patch wrote, which names
the tool, and either the evidence kind (``evidence=<kind>`` on a resolution) or the reason (on an
``unverified`` decision). Only that much is restored, marked ``backfilled``, and only while the pack is
still in the status that decision set. A waiver's own text was never in the note, so it stays unknown;
nothing is guessed.

    python scripts/backfill_pack_evidence.py            # counts and examples, writes nothing
    python scripts/backfill_pack_evidence.py --apply    # write them
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from auditor.agent_pack import (
    AgentCodingPack,
    load_pack,
    pack_lock,
    packs_dir,
    write_pack,
)

_TOOL = re.compile(r"\btool=([a-z_+]+)")
_KIND = re.compile(r"\bevidence=([a-z_]+)")
_UNVERIFIED = re.compile(r"^validate_patch passed, unverified \([^)]*\): (.*)$", re.DOTALL)
BACKFILLED = "from the validate_patch status note (#230)"


def evidence_from_history(history: list[Any], status: str) -> tuple[dict[str, Any] | None, str]:
    """(evidence, "") rebuilt from the last validate_patch note, or (None, why not)."""
    entry = next((h for h in reversed(history or []) if isinstance(h, dict)
                  and str(h.get("note") or "").startswith("validate_patch passed")), None)
    if entry is None:
        return None, "no validate_patch note"
    if entry.get("status") != status:
        return None, "moved on since that decision"
    note = str(entry.get("note") or "")
    tool = _TOOL.search(note)
    base = {"tool": tool.group(1) if tool else "", "at": str(entry.get("at") or ""), "backfilled": BACKFILLED}
    if kind := _KIND.search(note):
        return {**base, "kind": kind.group(1), "reason": ""}, ""
    if unverified := _UNVERIFIED.match(note):
        reason = unverified.group(1).split("; extraction stays in progress", 1)[0].strip()
        return {**base, "kind": "none", "reason": reason}, ""
    return None, "resolved before the evidence bar (no kind in the note)"


def plan(output_dir: Path) -> tuple[dict[str, dict[str, Any]], Counter[str]]:
    """Evidence to restore per pack id, and why the others are left alone."""
    import yaml

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    todo: dict[str, dict[str, Any]] = {}
    skipped: Counter[str] = Counter()
    for path in sorted(packs_dir(output_dir).glob("*.yaml")):
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=loader)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            skipped["unreadable"] += 1
            continue
        if not isinstance(data, dict) or not data.get("work_item_id"):
            continue
        history = data.get("status_history") or []
        if not any(isinstance(h, dict) and str(h.get("note") or "").startswith("validate_patch passed")
                   for h in history):
            continue
        if (data.get("verification") or {}).get("evidence"):
            continue
        ev, why = evidence_from_history(history, str(data.get("status") or ""))
        if ev is None:
            skipped[why] += 1
        else:
            todo[str(data["work_item_id"])] = ev
    return todo, skipped


def apply(output_dir: Path, todo: dict[str, dict[str, Any]]) -> int:
    """Write each one, re-checked under the pack lock: a pack that gained evidence or moved is left alone."""
    written = 0
    for pid, ev in todo.items():
        with pack_lock(output_dir):
            data = load_pack(output_dir, pid)
            if data is None:
                continue
            pack = AgentCodingPack.from_dict(data, fallback_id=pid)
            again, _ = evidence_from_history(pack.status_history, pack.status or "")
            if pack.verification.get("evidence") or again != ev:
                continue
            pack.verification["evidence"] = ev
            write_pack(pack, output_dir, preserve_status=False)
            written += 1
    return written


def main(argv: list[str] | None = None) -> int:
    from auditor.config import load_ecosystem_config

    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--output-dir", default="", help="reports dir (default: the configured one)")
    ap.add_argument("--apply", action="store_true", help="write the evidence (default: dry run)")
    args = ap.parse_args(argv)
    out = Path(args.output_dir or load_ecosystem_config().output_dir)
    todo, skipped = plan(out)
    by = Counter(f"{load_pack(out, pid).get('status')}/{ev['kind']}" for pid, ev in todo.items())
    print(json.dumps({"restore": len(todo), "by_status_kind": dict(sorted(by.items())),
                      "left_alone": dict(skipped), "examples": dict(list(todo.items())[:3])}, indent=2))
    if args.apply:
        print(f"wrote evidence on {apply(out, todo)} pack(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
