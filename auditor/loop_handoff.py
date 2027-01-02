"""The pack loop's hand-off of a PR to a person, and its end when a person lifts the PR's hold.

The loop hands a PR over (``needs_human`` in ``pack_loop/prs.json``, :func:`auditor.pack_loop.ci_pass`) when its tries ran
out, a session said it can't, or no agent may work it. From then on no bot is offered it. :func:`hand_back` ends that for
``pr_labeller.after_lifting``, which checks who lifted the hold and what is left on the PR. Apart from both, so neither
imports the other.
"""
from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from auditor import pr_lease, pre_escalation
from auditor.fsutil import atomic_write_text

PRS_NAME = "prs.json"  # pack_loop.PRS_NAME


def handed_over(output_dir: str | Path, url: str) -> bool:
    """Whether the loop handed *url* to a person. Raises when its file can't be read."""
    prs = pr_lease.read_map(Path(output_dir) / pr_lease.REPORT_DIR / PRS_NAME)
    return bool(prs.get(url, {}).get("needs_human"))


def hand_back(output_dir: str | Path, url: str, lifted_at: datetime, *, dry_run: bool = False) -> bool:
    """End the loop's hand-off of *url* for the hold lifted at *lifted_at*, and say whether it was (or would be).

    Only for a lifting newer than the hand-off (``handed_at``) and than the last one that did this, so each gives the PR
    one fresh set of tries: as many as a new PR gets, the senior's bonus try (:mod:`auditor.pre_escalation`, one per PR
    ever) not among them again. An entry from before ``handed_at`` was kept goes by when it was last checked, and
    without that it stays handed over. Written under the file's own lock, which the loop takes too."""
    file = Path(output_dir) / pr_lease.REPORT_DIR / PRS_NAME
    with nullcontext() if dry_run else pr_lease.locked(file):
        prs = pr_lease.read_map(file)
        cur = prs.get(url, {})
        handed = cur.get("handed_at") or cur.get("checked_at")
        if not cur.get("needs_human") or cur.get("state") in ("merged", "closed") or not handed:
            return False
        if any(lifted_at <= datetime.fromisoformat(t) for t in (handed, cur.get("hold_lifted_at")) if t):
            return False
        if not dry_run:
            # ci_pass adds the bonus to the most a fix or a conflict gets, so one already given counts as used
            bonus = int(pre_escalation.has_retry_grant(output_dir, url))
            cur.update(needs_human=False, handed_at="", hold_lifted_at=lifted_at.isoformat(), fixes=bonus,
                       conflicts=bonus, reviews=0)
            atomic_write_text(file, json.dumps(prs, indent=1, sort_keys=True))
    return True
