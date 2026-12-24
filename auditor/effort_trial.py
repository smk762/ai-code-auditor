"""The fix loop's thinking trial: a share of each named model's packs runs at a lower reasoning effort, the rest at the
provider's default, so the two can be compared on like work (``fix_loop_effort`` in ``config/models.yaml``).

A comparison (``auditor/comparisons.py``) tells its arms apart by model, so it can't split one model by effort. This
deal is made after it, inside the model the pack was given: ``sha256("<salt>:<pack id>")`` alone decides it
(``auditor/hash_deal.py``), so a pack keeps its effort on every retry, and its PR's CI fixes run at the one its session
ran at (``prs.json`` keeps it). A PR from before the trial, or an interactive agent's, stays at the default. Review
sessions are left at the default: they judge another session's work.

Each session's run-log line says which side it was on (``effort_arm``: the effort, or ``default``) and of which trial
(``effort_salt``). ``auditor/effort_report.py`` (``ai-audit compare effort``) counts only one trial's lines, so sessions
from before it, or of another salt, are never its control.
It informs a person; it moves no rank and changes no route.
"""
from __future__ import annotations

from auditor.hash_deal import point
from auditor.model_registry import REGISTRY, EffortTrial

DEFAULT = "default"


def deal(model: str, pack_id: str, trial: EffortTrial | None = None) -> str:
    """The side *pack_id* is on when *model* works it: the trial's effort, :data:`DEFAULT`, or "" for a model that isn't
    in the trial (or with no trial)."""
    trial = trial or REGISTRY.fix_loop_effort
    # "gemini/gemini-helium" is in it as "gemini-helium"; the same model behind a router is not
    if trial is None or model.split("/", 1)[-1] not in trial.models:
        return ""
    return trial.effort if point(trial.salt, pack_id) < trial.share_pct else DEFAULT


def salt(arm: str) -> str:
    """The salt of the trial that dealt *arm*, for the run log: "" when none did."""
    trial = REGISTRY.fix_loop_effort
    return trial.salt if arm and trial else ""


def sent(arm: str) -> str:
    """The ``reasoning_effort`` a session on side *arm* sends: "" leaves it out, which is the provider's default."""
    return "" if arm == DEFAULT else arm
