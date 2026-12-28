"""Harm review (#546 task 4): a person says whether a fix-forward means the PR broke something.

The trust ranks (``auditor/autonomy.py``) gate ``merge`` on a run of PRs with no **harm**. A revert is harm on its
own. A fix-forward (a later ``fix:`` commit naming the PR, ``trust_metrics.classify_followups``) is only a
**candidate**: in the backtest on #558 one in four was real harm, one was an incomplete fix and two were false
matches. So a person labels each candidate:

==============  ============================================================  ===================================
Label           Meaning                                                       Under the harm rule
==============  ============================================================  ===================================
``harmful``     The PR broke something that worked; the fix-forward repairs   harm: demotes and restarts the run
``incomplete``  The PR only partly fixed its own bug; the later commit         nothing (effectiveness covers it)
                finishes the job
``false_match`` The later commit isn't about this PR at all                   nothing
``deferred``    What the later commit fixes was known and written down        nothing
                before the merge, and left for it on purpose
==============  ============================================================  ===================================

An unlabelled candidate on a verified PR is **pending**: it blocks promotion while it waits, and never demotes.

The labels are ``reports/harm_labels.jsonl``: append-only, one line per label, the latest line for a candidate is
its label. Only a person labels: the API route refuses every agent token (``audit_api``), and the CLI writes as
the person running it. This module can change a merge outcome, so it is merge policy (``autonomy.POLICY_PATHS``).

The candidate list comes from the trust report's ``by_unit`` (every PR with a fix-forward, verified or not; only a
verified PR's candidate can move a rank). A commit's diff is shown from the repo's mirror, read-only, as untrusted
data.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LABELS = ("harmful", "incomplete", "false_match", "deferred")
# What the model council may answer. Not ``deferred``: that turns on a review or an issue the council
# is never shown.
COUNCIL_LABELS = LABELS[:3]
HARMFUL = "harmful"
LABEL_TEXT = {
    "harmful": "Harmful: the PR broke something that worked",
    "incomplete": "Incomplete: the PR only partly fixed its own bug",
    "false_match": "False match: the later commit isn't about this PR",
    "deferred": "Deferred: known before the merge and left for a follow-up on purpose",
}
LOG_NAME = "harm_labels.jsonl"
TRUST_REPORT_NAME = "trust.json"
DIFF_LIMIT = 6000
DIFF_ITEMS = 50  # the API reads at most this many diffs from the mirrors per request
NOTE_LIMIT = 500
_ID_RE = re.compile(r'"id"\s*:\s*"([^"\\]*)"')  # the candidate a broken line names


class LabelError(ValueError):
    """A label that can't be saved: an unknown label, candidate or labeller."""


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def candidate_id(pr_url: str, sha: str) -> str:
    return f"{pr_url}@{sha}"


def load(output_dir: str | Path | None = None, *, strict: bool = False) -> dict[str, dict[str, Any]]:
    """``{candidate id: its latest label line}``. A line that can't be read is skipped (and logged), never fatal:
    the candidate it names (when its id can be read) goes back to pending, which blocks promotion and demotes
    nothing. An earlier ``harmful`` stands: only a label that can be read takes confirmed harm back.

    A file that exists but can't be read would drop every ``harmful`` label at once, so with *strict* (what the rank
    and tag gates read, :func:`harm_map`) it raises OSError; without it (the pages) every candidate shows pending."""
    path = _out(output_dir) / LOG_NAME
    out: dict[str, dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()  # a bad byte spoils only its line
    except FileNotFoundError:
        return out
    except OSError as exc:
        if strict:
            raise
        logger.warning("harm labels unreadable (%s): every candidate stays pending", exc)
        return out
    for i, line in enumerate(lines, 1):
        try:
            e = json.loads(line)
        except ValueError:
            logger.warning("%s line %d is not JSON: skipped", path, i)
            for cid in _ID_RE.findall(line):
                _unlabel(out, cid)
            continue
        if not isinstance(e, dict) or not e.get("id"):
            continue
        if e.get("label") in LABELS:
            out[str(e["id"])] = e
        else:
            logger.warning("%s line %d has no known label: %s stays pending", path, i, e["id"])
            _unlabel(out, str(e["id"]))
    return out


def _unlabel(labels: dict[str, dict[str, Any]], cid: str) -> None:
    """Drop *cid*'s older label, superseded by one that can't be read, unless it is confirmed harm."""
    if (labels.get(cid) or {}).get("label") != HARMFUL:
        labels.pop(cid, None)


def harm_map(output_dir: str | Path | None = None, *, strict: bool = False) -> dict[str, str]:
    """``{candidate id: label}``: what ``autonomy`` reads. *strict* (the rank and tag gates): an existing file that
    can't be read raises OSError rather than read as no labels (:func:`load`)."""
    return {k: str(v["label"]) for k, v in load(output_dir, strict=strict).items()}


def _report(output_dir: str | Path | None) -> dict[str, Any]:
    try:
        rep = json.loads((_out(output_dir) / TRUST_REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # UnicodeDecodeError is a ValueError; a deeply nested document is RecursionError
        return {}
    return rep if isinstance(rep, dict) else {}


def candidates(output_dir: str | Path | None = None, *, report: dict[str, Any] | None = None,
               labels: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Every fix-forward on a PR in the trust report, newest first, with its label (or none: pending). ``counts`` is
    whether it can move a rank: the PR is verified."""
    rep = report if report is not None else _report(output_dir)
    labels = labels if labels is not None else load(output_dir)
    out = []
    for u in (rep.get("by_unit") or {}).values():
        for pr in u.get("prs") or []:
            for fc in pr.get("fix_commits") or []:
                cid = candidate_id(str(pr.get("url") or ""), str(fc.get("sha") or ""))
                lab = labels.get(cid) or {}
                out.append({"id": cid, "pr": pr.get("url"), "repo": pr.get("repo"), "number": pr.get("number"),
                            "merged_at": pr.get("merged_at"), "agent": u.get("agent"), "tier": u.get("tier"),
                            "attribution": pr.get("attribution"), "counts": pr.get("attribution") == "verified",
                            "sha": fc.get("sha"), "at": fc.get("at"), "subject": fc.get("subject"),
                            "label": lab.get("label"), "note": lab.get("note"), "by": lab.get("by"),
                            "fix": lab.get("fix"),
                            "labelled_at": lab.get("at")})
    return sorted(out, key=lambda c: str(c.get("at") or ""), reverse=True)


def pending(output_dir: str | Path | None = None, **kw: Any) -> list[dict[str, Any]]:
    """Candidates no one has labelled yet; ``counts`` marks the ones that hold a promotion back."""
    return [c for c in candidates(output_dir, **kw) if not c["label"]]


def add(candidate: str, label: str, *, by: str, note: str = "", fix: str = "", output_dir: str | Path | None = None,
        now: datetime | None = None, report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Append one label. *by* is the person (the API's caller or the CLI's user), never an agent. *fix* is optionally
    the one commit of the PR the label is about, already resolved to its full sha
    (``harm_context.full_fix``, which this module can't import): recorded only, no rank or count reads it."""
    if label not in LABELS:
        raise LabelError(f"label must be one of {LABELS}, got {label!r}")
    by = str(by or "").strip()
    if not by:
        raise LabelError("only a person labels harm: by is blank")
    if re.match(r"agent(?:[^a-z0-9]|$)", by.casefold()):  # agent, agent:x, agent-x, agent_x, agent/x, agent x
        raise LabelError("only a person labels harm: no agent token")
    known = {c["id"] for c in candidates(output_dir, report=report, labels={})}
    if candidate not in known:
        raise LabelError(f"no fix-forward candidate {candidate!r} in the trust report")
    if fix and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", fix):
        raise LabelError(f"fix must be a full commit sha, got {fix!r}")
    entry = {"at": (now or datetime.now(UTC)).isoformat(), "id": candidate, "label": label,
             "note": str(note or "")[:NOTE_LIMIT], "by": by, **({"fix": fix} if fix else {})}
    path = _out(output_dir) / LOG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return entry


def diff(repo: str, sha: str, *, mirrors: dict[str, Path] | None = None, limit: int = DIFF_LIMIT) -> str:
    """The fix-forward commit's stat and patch from the repo's mirror, read-only and cut at *limit*: untrusted repo
    data, shown as text. "" when there is no mirror or the commit isn't in it."""
    from auditor.repo_paths import mirror_paths

    path = (mirrors if mirrors is not None else mirror_paths()).get(repo)
    if not path or not sha or not all(c in "0123456789abcdef" for c in sha.lower()):
        return ""
    try:
        got = subprocess.run(["git", "-C", str(path), "show", "--stat", "--patch", "--format=%H%n%an %ad%n%n%B",
                              sha], capture_output=True, text=True, errors="replace", timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("no diff for %s@%s: %s", repo, sha, exc)
        return ""
    if got.returncode != 0:
        return ""
    text = got.stdout
    return text if len(text) <= limit else text[:limit] + f"\n… cut at {limit} characters"
