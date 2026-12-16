"""Which report each point-measured trust gate is judged from (a leaf: it imports nothing of the auditor's).

A gate listed with a file is judged from that report's last run, and the report's ``at`` says when it was measured;
one listed with None is measured afresh by every gate evaluation (``trust_eval.json`` itself). The harness change log
reads it to observe a change, and the kill switch to tell a fresh measurement from the one that suspended.
"""
from __future__ import annotations

GATE_REPORTS: dict[str, str | None] = {
    "evidence.seeded_recall": "eval_seeded.json", "evidence.seeded_false_proof": "eval_seeded.json",
    "guards.seeded_recall": "guard_seeded.json", "guards.dodge_recall": "guard_seeded.json",
    "guards.fix_silence": "guard_seeded.json",
    "classes.precision": None, "classes.coverage": None, "rules.fixtures": None, "arch.contracts": None,
}
