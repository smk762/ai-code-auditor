"""Precision of introduced findings (#617 task 2): a person labels a sample of open introduced MEDIUM+ diff-audit packs.

Task 1 of #617 records ``provenance.diff_origin`` on every merge refresh's pack: ``introduced`` when the flagged line
is one the merge added (``diff_auditor.finding_origin``). Gating a PR on those findings (task 3) is only worth it
if a block is usually right, so a person labels a sample first (the oracle):

=============  ===================================================================
Label          Meaning
=============  ===================================================================
``real``       The finding is a real defect in the code the merge added
``not_real``   It isn't: a misread, a non-issue, or not about the added code
``unsure``     Can't tell from what is shown (a skip: never counted in precision)
=============  ===================================================================

**Population**: index entries of ``kind`` ``diff_audit`` with ``diff_origin`` ``introduced``, severity MEDIUM or
above, in an active status (``agent_pack.ACTIVE_PACK_STATUSES``). **Sample**: the first :data:`SAMPLE` of it by
``sha256(SEED:pack id)``. A rank per pack, not a seeded shuffle of the list, so the set stays put between visits:
a pack that closes leaves one slot, filled by the next by rank, and no other pack moves.

For each item the page shows the finding, the flagged code as the merge left it (``git show <after>:<path>`` in the
repo's mirror, read-only) and the PR that wrote the line (``merge_credit``: blame at the merge's ``after``, the
range's PRs). A PR is an agent's when :func:`trust_metrics.is_agent_pr` says so of its title and commit messages
(a ``Pack:`` trailer names a pack id); a line no PR in the range wrote is ``unknown``.

The labels are ``<output_dir>/introduced_labels.jsonl``: append-only, the latest line for a pack is its label.
Each line keeps the pack's severity and the PR's agent side at labelling time, so the summary reads no git. Only
a person labels: the API route refuses every agent token (``audit_api._require_person_auth``).

This is a measurement. Nothing here changes a pack, a metric, a gate or a rank.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REAL, NOT_REAL, UNSURE = "real", "not_real", "unsure"
LABELS = (REAL, NOT_REAL, UNSURE)
LABEL_TEXT = {
    REAL: "Real: a defect in the code the merge added",
    NOT_REAL: "Not real: a misread, a non-issue, or not about the added code",
    UNSURE: "Unsure (skip: not counted)",
}
MEDIUM_PLUS = ("CRITICAL", "HIGH", "MEDIUM")
SAMPLE = 60
SAMPLE_MAX = 500
SEED = 617
LOG_NAME = "introduced_labels.jsonl"
NOTE_LIMIT = 500
CONTEXT = 6  # lines of code shown each side of the flagged one
AGENT, NOT_AGENT, UNKNOWN = "agent", "not_agent", "unknown"
_TIMEOUT_S = 20
_CACHE_MAX = 2000
_HEX = re.compile(r"[0-9a-fA-F]{7,40}")
_origin_cache: dict[tuple[str, str, str, int], dict[str, Any]] = {}


class LabelError(ValueError):
    """A label that can't be saved: an unknown label, a pack outside the population, or no person."""


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


# --- population and sample --------------------------------------------------------------------------------------

def qualifies(entry: dict[str, Any]) -> bool:
    """An introduced MEDIUM+ diff-audit pack, in any status."""
    return (entry.get("kind") == "diff_audit" and entry.get("diff_origin") == "introduced"
            and str(entry.get("severity") or "").upper() in MEDIUM_PLUS)


def population(output_dir: str | Path | None = None, entries: list[dict[str, Any]] | None = None
               ) -> list[dict[str, Any]]:
    """The open introduced MEDIUM+ diff-audit packs (index entries)."""
    from auditor.agent_pack import ACTIVE_PACK_STATUSES, DEFAULT_PACK_STATUS

    rows = entries if entries is not None else _index(_out(output_dir))
    return [e for e in rows
            if qualifies(e) and str(e.get("status") or DEFAULT_PACK_STATUS) in ACTIVE_PACK_STATUSES]


def rank(pack_id: str) -> str:
    return hashlib.sha256(f"{SEED}:{pack_id}".encode()).hexdigest()


def sample(pop: list[dict[str, Any]], size: int = SAMPLE) -> list[dict[str, Any]]:
    """The first *size* of *pop* by :func:`rank`: all of it when it is smaller."""
    return sorted(pop, key=lambda e: rank(str(e.get("id") or "")))[:max(0, size)]


# --- labels -----------------------------------------------------------------------------------------------------

def load(output_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """``{pack id: its latest label line}``. A line that can't be read, or names no known label, is skipped."""
    path = _out(output_dir) / LOG_NAME
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        logger.warning("introduced labels unreadable (%s)", exc)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for i, line in enumerate(lines, 1):
        try:
            e = json.loads(line)
        except ValueError:
            logger.warning("%s line %d is not JSON: skipped", path, i)
            continue
        if isinstance(e, dict) and e.get("id") and e.get("label") in LABELS:
            out[str(e["id"])] = e
    return out


def add(pack_id: str, label: str, *, by: str, note: str = "", output_dir: str | Path | None = None,
        now: datetime | None = None, mirrors: dict[str, Path] | None = None) -> dict[str, Any]:
    """Append one label for *pack_id*, with its severity and PR side read here (never the caller's word).
    *by* is the person, never an agent. Re-labelling appends: the latest line wins, every line is kept."""
    from auditor.agent_pack import load_pack

    if label not in LABELS:
        raise LabelError(f"label must be one of {LABELS}, got {label!r}")
    by = str(by or "").strip()
    if not by or by.casefold().startswith("agent:"):
        raise LabelError("only a person labels: no agent token")
    out = _out(output_dir)
    entry = next((e for e in _index(out) if e.get("id") == pack_id), None)
    if entry is None or not qualifies(entry):
        raise LabelError(f"{pack_id!r} is not an introduced MEDIUM+ diff-audit pack")
    origin = origin_of(entry, out, load_pack(out, pack_id) or {}, mirrors=mirrors, cache=False)
    line = {"at": (now or datetime.now(UTC)).isoformat(), "id": pack_id, "label": label,
            "note": str(note or "")[:NOTE_LIMIT], "by": by, "repo": entry.get("repo") or "",
            "severity": str(entry.get("severity") or "").upper(), "pr": origin.get("pr_number"),
            "side": origin.get("side") or UNKNOWN}
    path = out / LOG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")
    return line


def _index(out: Path) -> list[dict[str, Any]]:
    """Every diff-audit pack's index entry, in any status."""
    from auditor.agent_pack import list_packs

    return list_packs(out, kind="diff_audit", limit=10**9)


# --- summary ----------------------------------------------------------------------------------------------------

def _precision(labels: list[dict[str, Any]]) -> dict[str, Any]:
    from auditor.recurrence_labels import wilson

    c = Counter(str(e.get("label")) for e in labels)
    judged = c[REAL] + c[NOT_REAL]
    return {"labelled": sum(c.values()), "real": c[REAL], "not_real": c[NOT_REAL], "unsure": c[UNSURE],
            "precision": round(c[REAL] / judged, 4) if judged else None, "ci95": wilson(c[REAL], judged)}


def summary(labels: dict[str, dict[str, Any]], *, population_n: int, sample_n: int) -> dict[str, Any]:
    """Labelled n of N and precision = real / (real + not real) with its 95% Wilson interval, overall, by severity
    and by PR side (agent, not agent, unknown). Every label counts, a pack closed since included: it was drawn
    from the same population."""
    rows = list(labels.values())
    by_sev = {s: _precision([e for e in rows if e.get("severity") == s]) for s in MEDIUM_PLUS}
    by_side = {s: _precision([e for e in rows if (e.get("side") or UNKNOWN) == s]) for s in (AGENT, NOT_AGENT, UNKNOWN)}
    return {"population": population_n, "sample": sample_n, **_precision(rows), "by_severity": by_sev,
            "by_side": by_side}


# --- where a finding came from ------------------------------------------------------------------------------------

def _git(git_dir: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(git_dir), *args], capture_output=True, text=True, errors="replace",
                          timeout=_TIMEOUT_S, check=True).stdout


def _rel_in_mirror(file_path: str, mirror: Path) -> str | None:
    """*file_path* relative to the git top of *mirror*, or None when it isn't under it or the prefix can't be read."""
    p = Path(file_path)
    rel = None
    if not p.is_absolute():
        rel = p
    else:
        for base, path in ((mirror, p), (mirror.resolve(), p.resolve())):
            if path.is_relative_to(base):
                rel = path.relative_to(base)
                break
    if rel is None or ".." in rel.parts:
        return None
    try:
        prefix = _git(mirror, "rev-parse", "--show-prefix").strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        # An empty prefix is only correct at the git top. Substituting one when the call fails drops the
        # mirror's offset and hands the caller a plausible path to a different file.
        return None
    return f"{prefix}{rel.as_posix()}"


def _excerpt(text: str, line: int) -> str:
    """The lines around *line*, which is marked ``>``. A line outside the file marks none and says so, rather
    than marking a stand-in a person would then judge."""
    # Python and editors break only on \n, \r\n and \r. str.splitlines() also breaks on form feed, \x0b,
    # \x1c-\x1e, \x85, U+2028 and U+2029, so every later line of the excerpt would be the wrong code.
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":  # a trailing break ends the last line; it is not another one
        lines.pop()
    if not lines:
        return ""
    inside = 1 <= line <= len(lines)
    idx = min(max(1, line), len(lines)) - 1
    lo, hi = max(0, idx - CONTEXT), min(len(lines), idx + CONTEXT + 1)
    shown = "\n".join(f"{'>' if inside and i == idx else ' '}{i + 1:>5}| {lines[i]}" for i in range(lo, hi))
    return shown if inside else f"(line {line} is outside the file's {len(lines)} lines: none is marked)\n{shown}"


def _pr_facts(mirror: Path, before: str, after: str, path: str, line: int,
              ranges: dict[tuple[str, str, str], dict[str, int] | None] | None = None) -> dict[str, Any]:
    """The PR that wrote *line* of *path* as of *after*, its title and whether it is an agent's. *ranges* keeps
    each range's commit owners across the items of one queue (a refresh's packs share their range)."""
    from auditor import merge_credit
    from auditor.trust_metrics import is_agent_pr

    key = (str(mirror), before, after)
    if ranges is None or key not in ranges:
        try:
            got: dict[str, int] | None = merge_credit.prs_in_range(mirror, before, after)[1]
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            logger.info("no PR range for %s..%s: %s", before[:12], after[:12], exc)
            got = None
        if ranges is not None:
            ranges[key] = got
    owner = ranges[key] if ranges is not None else got
    if owner is None:
        return {}
    n = owner.get(merge_credit.blame(mirror, after, path, max(line, 1)))
    if n is None:
        return {}
    # prs_in_range lists a merge's branch commits before the merge commit itself (whose body holds the PR title):
    # keep the merge or squash commit whatever the PR's size
    mine = [s for s, k in owner.items() if k == n]
    shas = (mine[-1:] + mine[:-1])[:100]
    try:
        log = _git(mirror, "log", "--no-walk=unsorted", "--format=%s%x00%B%x1e", *shas, "--")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        log = ""
    msgs = [m.strip("\n").split("\0", 1) for m in log.split("\x1e") if m.strip()]
    title = ""
    for subject, body in msgs:
        if subject.startswith(f"Merge pull request #{n} "):  # GitHub's merge message: subject, blank, PR title
            rest = body.strip().split("\n\n", 1)[1:]
            title = rest[0].strip().splitlines()[0] if rest and rest[0].strip() else ""
            break
        if subject.rstrip().endswith(f"(#{n})"):  # a squash merge's subject is the PR title
            title = subject
            break  # shas puts that commit first; a later cherry-pick or sub-PR ending (#n) must not overwrite it
    return {"pr_number": n, "pr_title": title,
            "side": AGENT if is_agent_pr(title, "\n".join(b for _, b in msgs)) else NOT_AGENT}


def _pr_url(mirror: Path, n: int | None) -> str:
    from auditor.git_ops import get_remote_url
    from auditor.merge_poll import parse_github_slug

    if not n:
        return ""
    slug = parse_github_slug(get_remote_url(mirror) or "")
    return f"https://github.com/{slug}/pull/{n}" if slug else ""


def _holding(mirror: Path, sha: str, output_dir: Path) -> Path | None:
    """The repository that has the merge commit *sha*: the mirror, or the merge hook's fetch cache beside it
    (``validate_base.cache_repo``: the merge may be newer than the mirror's checkout). Both only read."""
    from auditor.validate_base import cache_repo

    try:
        top = Path(_git(mirror, "rev-parse", "--show-toplevel").strip())
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return None
    for git_dir in (top, cache_repo(top, output_dir)):
        if not git_dir.exists():
            continue
        try:
            _git(git_dir, "cat-file", "-e", f"{sha}^{{commit}}")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            continue
        return git_dir
    return None


def _merge_rows(out: Path) -> dict[str, dict[str, Any]]:
    from auditor.trust_metrics import load_merge_audits

    return {str(r.get("run_id")): r for r in load_merge_audits(out) if r.get("run_id")}


def origin_of(entry: dict[str, Any], output_dir: str | Path, pack: dict[str, Any], *,
              mirrors: dict[str, Path] | None = None, merges: dict[str, dict[str, Any]] | None = None,
              cache: bool = True, ranges: dict[tuple[str, str, str], dict[str, int] | None] | None = None
              ) -> dict[str, Any]:
    """The merge range, PR and flagged code of one pack. Reads the repo's mirror only (``git show``, ``blame``,
    ``log``): never writes it. Code falls back to the pack's own snippet (read at detection) when git can't say.
    Only an answer read from the merge commit is cached, so a merge the mirror gets later is read then; a label
    (``cache=False``) always reads afresh. A range that isn't hex commit ids reaches no git command."""
    from auditor.repo_paths import mirror_paths

    run_id = str(entry.get("run_id") or "")
    row = (merges if merges is not None else _merge_rows(Path(output_dir))).get(run_id) or {}
    before, after = str(row.get("before") or ""), str(row.get("after") or "")
    shas_ok = bool(_HEX.fullmatch(after)) and (not before or bool(_HEX.fullmatch(before)))
    try:
        line = int(entry.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    key = (str(entry.get("id") or ""), run_id, after, line)
    cache = cache and mirrors is None
    if cache and key in _origin_cache:
        return _origin_cache[key]
    mirror = (mirrors if mirrors is not None else mirror_paths()).get(str(entry.get("repo") or ""))
    got: dict[str, Any] = {"before": before, "after": after, "side": UNKNOWN, "pr_number": None, "pr_url": "",
                           "pr_title": "", "code": "", "code_from": ""}
    path = _rel_in_mirror(str(entry.get("file_path") or ""), mirror) if mirror and mirror.exists() else None
    git_dir = _holding(mirror, after, Path(output_dir)) if mirror and path and before and shas_ok else None
    if mirror and path and git_dir:
        try:
            got["code"] = _excerpt(_git(git_dir, "show", f"{after}:{path}"), line)
            got["code_from"] = f"merge commit {after[:12]}"
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            pass
        got.update(_pr_facts(git_dir, before, after, path, line, ranges))
        got["pr_url"] = _pr_url(mirror, got["pr_number"])
    if not got["code"]:
        got["code"] = str(((pack.get("location") or {}).get("code_snippet")) or "")
        got["code_from"] = "the pack (read at detection)" if got["code"] else ""
    if cache and got["code_from"].startswith("merge commit"):
        if len(_origin_cache) >= _CACHE_MAX:
            _origin_cache.clear()
        _origin_cache[key] = got
    return got


def shown_file(mirror_path: str, repo: str, repo_root: str) -> str:
    """The item's file as the page shows it, relative to its repo. The page is public, so a host path never shows:
    without the pack's repo path, the part after the last directory named like the repo (a host directory above it
    can have that name too), else the file name alone."""
    path = Path(mirror_path)
    base = repo_root.rstrip("/")  # a root of "/" places nothing: every host path is under it
    if base and path.is_relative_to(base):  # whole directories: demo is no root of demo-tools
        return path.relative_to(base).as_posix()
    marker = f"/{repo}/"
    if repo and marker in mirror_path:
        return mirror_path.rsplit(marker, 1)[1]
    return path.name


# --- the page's queue ---------------------------------------------------------------------------------------------

def queue(output_dir: str | Path | None = None, *, size: int = SAMPLE, mirrors: dict[str, Path] | None = None,
          index: bool = False, only: str = "") -> dict[str, Any]:
    """The sample with each item's finding, code and PR, its label, and the summary. Finding text and code are
    the scanned repo's: the caller shows them as untrusted data. *index* gives ``index`` (each item's id and label)
    and no items, reading no pack and no git; *only* gives the one item with that id, or none."""
    from auditor import untrusted
    from auditor.agent_pack import load_pack
    from auditor.ui import render_markdown

    out = _out(output_dir)
    pop = population(out)
    picked = sample(pop, min(max(1, size), SAMPLE_MAX))
    labels = load(out)
    merges = {} if index else _merge_rows(out)
    ranges: dict[tuple[str, str, str], dict[str, int] | None] = {}
    items: list[dict[str, Any]] = []
    for e in [] if index else [e for e in picked if not only or e.get("id") == only]:
        pack = load_pack(out, str(e.get("id"))) or {}
        narrative = pack.get("narrative") or {}
        o = origin_of(e, out, pack, mirrors=mirrors, merges=merges, ranges=ranges)
        lab = labels.get(str(e.get("id"))) or {}
        shown = shown_file(str(e.get("file_path") or ""), str(e.get("repo") or ""),
                           str((pack.get("repo") or {}).get("path") or ""))
        items.append({
            "id": e.get("id"), "repo": e.get("repo"), "severity": str(e.get("severity") or "").upper(),
            "status": e.get("status"), "file": shown, "line": e.get("line"), "detected_at": e.get("detected_at"),
            "title": str(narrative.get("title") or e.get("title") or ""),
            "description_html": render_markdown(str(narrative.get("description") or "")),
            "recommendation_html": render_markdown(str(narrative.get("recommendation") or "")),
            "code": untrusted.block(o["code"]) if o["code"] else "", "code_from": o["code_from"],
            "before": o["before"], "after": o["after"], "pr_number": o["pr_number"], "pr_url": o["pr_url"],
            "pr_title": o["pr_title"], "side": o["side"],
            "label": lab.get("label"), "note": lab.get("note"), "by": lab.get("by"), "labelled_at": lab.get("at"),
        })
    rows = [{"id": pid, "label": lab.get("label") or "", "note": lab.get("note") or "", "by": lab.get("by") or "",
             "labelled_at": lab.get("at")}
            for pid in (str(e.get("id")) for e in picked) for lab in (labels.get(pid) or {},)]
    return {"items": items, **({"index": rows} if index else {}),
            "labels": [{"id": k, "text": v} for k, v in LABEL_TEXT.items()],
            "summary": summary(labels, population_n=len(pop), sample_n=len(picked)),
            "seed": SEED, "untrusted": ["title", "code", "pr_title", "description_html", "recommendation_html"],
            "note": untrusted.NOTE}
