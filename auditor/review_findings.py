"""What each pre-merge review found, kept against the head it examined (#1451): information only.

The marker comment (:mod:`auditor.pre_merge_review`) says a head was reviewed, not what the review found, so a review
of a later head could not see what was raised before. Each review the pack loop runs appends one row here: the PR,
the commit the reviewer read, the commit holding its fixes when it pushed any, and its findings (file, lines,
severity after the reviewer's re-check, and whether each was fixed, left open or judged not real).

* The fix loop's review (:func:`auditor.fix_loop.run_review`, outside models) hands over its findings as a tool call,
  and the loop records them.
* A Claude review session (``pack_loop.REVIEW``) ends with a ``FINDINGS:`` line of JSON, which the loop reads from
  the session's result (:func:`parse`) and records beside the head the worktree stood on before the session.
* A review an interactive agent runs by hand (house rules §2) is recorded through ``POST /audit/prs/reviewed``
  (:mod:`auditor.review_records`, #713), which takes the reviewer from the agent's own token. A person's records
  nothing here yet.

Each row also names the agent that opened the PR (``author``), where the writer knew it, so who reviewed whom can be
read from one file (:mod:`auditor.review_records`).

The file is ``pack_loop/review_findings.jsonl`` under the output directory: append-only, on the audit host, never on
the PR. A finding's words are the model's and may describe a bug that is still there, so no route or export serves
them; a credential they quote is replaced by its placeholder before the row is written (``auditor/secret_screen.py``),
and where the screen can't run the row keeps no findings. Nothing decides by this file: the ``pre-merge review``
status, merge trust, decide and the merge route do not read it, and a row is not a review marker. ``accepted`` is a
status only a person can give, with a name and a reason; no path here writes it.

:func:`history` gives a PR's reviews oldest first, and :func:`compare` says which findings of an earlier head a later
review raised again. ``python -m auditor.review_findings --repo R --pr N`` prints both.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import pr_lease, secret_screen
from auditor.fsutil import append_line
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

LOG_NAME = "review_findings.jsonl"
SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
STATUSES = ("fixed", "open", "not_real")  # what a reviewer may say; "accepted" is a person's, and nothing writes it yet
MAX_FINDINGS = 200  # a row holds at most this many; the rest are counted in ``cut``, never dropped in silence
MAX_WHAT = 500
_SCREENED = 8 * MAX_WHAT  # how much of a finding's words the credential screen reads, before they are cut to MAX_WHAT
_SHA = re.compile(r"^[0-9a-f]{40}\Z")
_LINES = re.compile(r"^(\d{1,7})(?:-(\d{1,7}))?\Z")
_PR_URL = re.compile(r"/pull/(\d+)/?\Z")
FINDINGS_PREFIX = "FINDINGS:"


def path(output_dir: str | Path) -> Path:
    return Path(output_dir) / pr_lease.REPORT_DIR / LOG_NAME


def pr_number(pr_url: str) -> int:
    """The number a PR's URL ends with; 0 when it has none."""
    m = _PR_URL.search(str(pr_url or ""))
    return int(m.group(1)) if m else 0


def _encodable(value: Any) -> str:
    """*value* as text that can be encoded. A lone surrogate (half of an escaped pair in the reviewer's JSON) becomes
    ``?``: it can't be encoded, so printing the row would raise."""
    return ("" if value is None else str(value)).encode("utf-8", "replace").decode("utf-8")


def _text(value: Any, limit: int) -> str:
    """One line of the reviewer's words, with no control characters or lone surrogates, cut to *limit*."""
    return " ".join("".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in _encodable(value)).split())[:limit]


def shaped(raw: Any) -> list[dict[str, str]] | None:
    """*raw* as findings, their words not screened yet, or None when *raw* is not a list of findings. A finding with
    an unknown severity or status makes the whole list unusable: a row never holds half of what a review said under
    the count of all of it."""
    if not isinstance(raw, list):
        return None
    out: list[dict[str, str]] = []
    for f in raw:
        if not isinstance(f, dict):
            return None
        severity = str(f.get("severity") or "").upper()
        raw_status = str(f.get("status") or "").strip().lower()
        status = {"left": "open"}.get(raw_status, raw_status)  # the fix loop's word
        file = _text(f.get("file"), 400)
        if severity not in SEVERITIES or status not in STATUSES or not file:
            return None
        lines = str(f.get("lines") or "").replace(" ", "")
        out.append({"file": file, "lines": lines if _LINES.match(lines) else "", "severity": severity,
                    "status": status, "what": _encodable(f.get("what"))[:_SCREENED]})
    return out


def clean(raw: Any) -> tuple[list[dict[str, str]], int] | None:
    """(*raw* as findings a row can hold, how many were cut at :data:`MAX_FINDINGS`), or None when *raw* is not a
    list of findings (:func:`shaped`) or the credential screen can't run."""
    out = shaped(raw)
    if out is None:
        return None
    kept = out[:MAX_FINDINGS]
    try:
        # the reviewer's words are prose the auditor stores: screened for credentials before they are written, and
        # before the cut, which could leave half a key that no pattern matches (auditor/secret_screen.py, task 3)
        for f in kept:
            f["what"] = _text(secret_screen.redact(f["what"], where="review finding"), MAX_WHAT)
    except secret_screen.ScreenUnavailable as exc:  # what can't be screened isn't kept
        logger.warning("review findings not kept, the credential screen can't run: %s", exc)
        return None
    return kept, max(0, len(out) - MAX_FINDINGS)


def parse(result: str) -> Any:
    """What the last ``FINDINGS:`` line of a session's *result* holds, as the session wrote it (:func:`clean` checks
    it), or None when there is no such line or it isn't JSON."""
    for line in reversed(str(result or "").splitlines()):
        if line.strip().startswith(FINDINGS_PREFIX):
            try:
                return json.loads(line.strip()[len(FINDINGS_PREFIX):])
            except (ValueError, RecursionError):  # brackets nested too deep to read are not JSON a row can hold
                return None
    return None


def record(output_dir: str | Path | None, *, repo: str, pr_url: str, head: str, reviewer: str, source: str,
           findings: Any, fix_head: str = "", marked: bool | None = None, session: str = "", level: str = "high",
           author: str = "", now: datetime | None = None) -> dict[str, Any] | None:
    """Append the review of *head* of *pr_url*, and return the row; None when nothing was written.

    *findings* is what the reviewer handed over (:func:`clean` checks it); when it can't be used the row still says a
    review of that head ran, with ``findings`` null, which is not the same as a review that found nothing.
    *fix_head* is the commit holding the review's fixes, when it pushed any. *marked* is whether the loop posted the
    marker for *head* (None where the session posts it itself, so the loop can't say). *author* is the agent that
    opened the PR, "" when the writer doesn't know it.

    It never raises: the review is done by the time this is called, and a store that can't be written must not
    turn it into a failed session."""
    try:
        number = pr_number(pr_url)
        if output_dir is None or not number or not _SHA.match(head or ""):
            return None
        got = clean(findings)
        # ``url``, never ``pr_url``: pack_loop._load_prs reads every .jsonl of this directory and follows the
        # ``pr_url`` of each row as a PR one of its runs opened
        row: dict[str, Any] = {
            "kind": "review", "at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds"),
            "repo": _text(repo, 200), "pr": number, "url": _text(pr_url, 300), "head": head,
            "fix_head": fix_head if _SHA.match(fix_head or "") and fix_head != head else "",
            "level": _text(level, 20), "reviewer": _text(reviewer, 80), "author": _text(author, 80),
            "source": _text(source, 40),
            "session": _text(session, 80), "marked": marked if isinstance(marked, bool) else None,
            "findings": got[0] if got else None, "cut": got[1] if got else 0}
        file = path(output_dir)
        with pr_lease.locked(file):
            append_line(file, json.dumps(row, sort_keys=True))
        return row
    except (OSError, ValueError, TypeError, RecursionError) as exc:  # see the docstring: information only
        logger.warning("review findings for %s not recorded: %s: %s", pr_url, type(exc).__name__, exc)
        return None


def reviews(output_dir: str | Path) -> list[dict[str, Any]]:
    """Every recorded review, oldest first. A line that isn't a review row is passed over."""
    rows = []
    for line in read_text_lenient(path(output_dir), default="").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (isinstance(row, dict) and row.get("kind") == "review" and isinstance(row.get("pr"), int)
                and _SHA.match(str(row.get("head") or ""))):
            rows.append(row)
    return rows


def history(output_dir: str | Path, repo: str, pr: int) -> list[dict[str, Any]]:
    """The recorded reviews of *repo*'s PR *pr*, oldest first."""
    return [row for row in reviews(output_dir) if row.get("repo") == repo and row.get("pr") == pr]


def _span(lines: str) -> tuple[int, int] | None:
    m = _LINES.match(lines or "")
    if not m:
        return None
    first = int(m.group(1))
    return first, max(first, int(m.group(2) or first))


def same_place(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two findings are about the same place: the same file, and lines that overlap when both give them.
    Lines move between heads, so this is a pointer for a reader, not proof that it is the same defect."""
    if a.get("file") != b.get("file"):
        return False
    x, y = _span(str(a.get("lines") or "")), _span(str(b.get("lines") or ""))
    return x is None or y is None or (x[0] <= y[1] and y[0] <= x[1])


def compare(earlier: dict[str, Any], later: dict[str, Any]) -> list[dict[str, Any]]:
    """Each finding of review *earlier* that was real (not ``not_real``), with ``again``: the findings of review
    *later* at the same place (:func:`same_place`). An empty ``again`` on a finding left ``open`` does not mean it
    is fixed: the later review may not have looked there, or may have hit its cap."""
    now = later.get("findings") or []
    return [{**f, "again": [g for g in now if same_place(f, g)]}
            for f in earlier.get("findings") or [] if f.get("status") != "not_real"]


def render(rows: list[dict[str, Any]]) -> str:
    """*rows* (one PR's :func:`history`) as text: each review, then what the last one raised again."""
    if not rows:
        return "no review recorded"
    out = []
    for row in rows:
        found = row.get("findings")
        what = "findings not given" if found is None else f"{len(found)} finding(s)" + (
            f" (+{row['cut']} not kept)" if row.get("cut") else "")
        fixes = f", fixes in {row['fix_head'][:12]}" if row.get("fix_head") else ""
        out.append(f"{row.get('at')} {row['head'][:12]} by {row.get('reviewer') or '?'}: {what}{fixes}")
        out += [f"  {f['severity']:<8} {f['status']:<8} {f['file']}{':' + f['lines'] if f['lines'] else ''} {f['what']}"
                for f in found or []]
    if len(rows) > 1:
        out.append(f"raised before {rows[-1]['head'][:12]} and again there:")
        if rows[-1].get("findings") is None:  # not "nothing": what that review found was never handed over
            out.append("  not known: that review's findings were not given")
            return "\n".join(out)
        seen = [f"  {f['severity']:<8} was {f['status']:<8} {f['file']}{':' + f['lines'] if f['lines'] else ''} "
                f"({row['head'][:12]})" for row in rows[:-1] for f in compare(row, rows[-1]) if f["again"]]
        out += seen or ["  nothing"]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="A PR's recorded pre-merge reviews, by the head each examined.")
    ap.add_argument("--repo", required=True, help="the repo's name, as the pack loop knows it")
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--output-dir", default=os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rows = history(a.output_dir, a.repo, a.pr)
    print(json.dumps(rows, indent=1) if a.json else render(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
