"""The prompt gate's retention set (#278): MEDIUM+ issues proven real, to ask whether a candidate scan prompt
keeps what the incumbent catches.

A random sample of code units holds too few known MEDIUM+ issues to decide the gate (#224). Packs resolved on
``repro`` evidence are bugs a test proved: it failed on ``dev`` and passed with the fix. Each pack's evidence
records ``base_sha``, the ``dev`` commit the fix was tested against, which still has the bug. The set's unit is
the code unit holding the pack's finding, cut from the file at ``base_sha`` by the scan's own chunker
(``chunker.units_from_text``), so the arms are sent exactly what the scan would have sent.

Every one of these issues was found by the production scan (Haiku on the v2 prompt), so v2 re-finds them by
construction and a candidate can only lose them here. The set answers one question: does the candidate keep
the MEDIUM+ issues v2 catches. Gains, false positives and the weighed totals stay on the random sample.

The sample is stratified by repo (at most ``PER_REPO`` packs each, as one repo alone holds a quarter of the
set), seeded, and takes one pack per code unit. Packs a person labelled as not exercising their bug
(``repro_fidelity``, #251) are left out. Mirrors are read with ``git show`` only.

Which unit: the pack's ``location.evidence`` is the scan unit's symbol, and its line is the model's, which
may count from the unit's top rather than the file's. So the unit is the one with that symbol (the one holding
the line, if several do), else the unit holding the line.
"""
from __future__ import annotations

import json
import random
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from auditor import limits
from auditor.agent_pack import index_path, load_pack
from auditor.chunker import units_from_text
from auditor.contracts import CodeUnit
from auditor.evidence import proves_a_bug
from auditor.repo_scanner import SOURCE_EXTENSIONS

MEDIUM_PLUS = frozenset({"CRITICAL", "HIGH", "MEDIUM"})
PER_REPO = 4
HIGH_FIDELITY = "exercises_the_bug"
_SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Known:
    """One proven MEDIUM+ issue: what the pack says it is and where."""
    pack: str
    repo: str
    severity: str
    title: str
    description: str
    rel_path: str
    line: int
    symbol: str
    base_sha: str


def eligible(output_dir: str | Path, *, fidelity: dict[str, str] | None = None) -> list[Known]:
    """Every pack resolved on ``repro`` evidence with a MEDIUM+ severity, a ``base_sha`` and a cited source
    file the scan reads, in pack-id order. A pack with a repro-fidelity label other than "exercises the bug"
    is left out."""
    try:
        entries = json.loads(index_path(output_dir).read_text(encoding="utf-8")).get("packs") or []
    except (OSError, ValueError):
        return []
    fidelity = fidelity or {}
    out: list[Known] = []
    for e in sorted(entries, key=lambda e: str(e.get("id"))):
        if e.get("status") != "resolved" or str(e.get("severity")).upper() not in MEDIUM_PLUS:
            continue
        pid = str(e.get("id"))
        if pid in fidelity and fidelity[pid] != HIGH_FIDELITY:
            continue
        p = load_pack(output_dir, pid)
        if not p or p.get("status") != "resolved":
            continue
        ev = (p.get("verification") or {}).get("evidence") or {}
        sev = str((p.get("priority") or {}).get("severity") or e.get("severity")).upper()
        if not proves_a_bug(ev) or sev not in MEDIUM_PLUS or not _SHA.fullmatch(str(ev.get("base_sha") or "")):
            continue
        loc, narrative = p.get("location") or {}, p.get("narrative") or {}
        rel = _relative(str(loc.get("file_path") or ""), str((p.get("repo") or {}).get("path") or ""))
        if not rel or Path(rel).suffix not in SOURCE_EXTENSIONS:
            continue
        try:
            line = int(loc.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        out.append(Known(pack=pid, repo=str((p.get("repo") or {}).get("name") or e.get("repo")), severity=sev,
                         title=str(narrative.get("title") or e.get("title") or ""),
                         description=str(narrative.get("description") or ""), rel_path=rel, line=line,
                         symbol=str(loc.get("evidence") or loc.get("symbol") or ""), base_sha=str(ev["base_sha"])))
    return out


def _relative(file_path: str, repo_path: str) -> str:
    """The cited file's path inside its repo, or "" when it can't be placed there."""
    root = repo_path.rstrip("/")
    if not root or not file_path.startswith(root + "/"):
        return ""
    rel = file_path[len(root) + 1:]
    return "" if rel.startswith(("-", "/")) or ".." in rel.split("/") else rel


def git_show(mirror: Path, sha: str, path: str) -> str | None:
    """*path* at *sha* in *mirror*, or None. Read-only: ``git show`` with no optional locks writes nothing."""
    if not _SHA.fullmatch(sha) or path.startswith(("-", "/")) or ".." in path.split("/"):
        return None
    try:
        r = subprocess.run(["git", "--no-optional-locks", "show", f"{sha}:{path}"], cwd=mirror,
                           capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _holds(unit: CodeUnit, line: int) -> bool:
    segments = unit.ast_features.get("segments")
    if segments:
        return any(lo <= line <= hi for lo, hi in segments)
    return unit.start_line <= line <= unit.end_line


def pick_unit(units: list[CodeUnit], symbol: str, line: int) -> CodeUnit | None:
    """The unit the pack's finding came from: by symbol (the one holding the line, else the nearest), else the
    smallest unit holding the line."""
    named = [u for u in units if symbol and u.symbol == symbol]
    if named:
        return min(named, key=lambda u: (not _holds(u, line), abs(u.start_line - line)))
    holding = [u for u in units if _holds(u, line)]
    return min(holding, key=lambda u: u.end_line - u.start_line) if holding else None


def cut_unit(known: Known, mirror: Path) -> tuple[CodeUnit | None, str]:
    """The scan's unit for *known* at its ``base_sha``, with the mirror's path as its file, or None and why."""
    text = git_show(mirror, known.base_sha, known.rel_path)
    if text is None:
        return None, "file not at base_sha"
    unit = pick_unit(units_from_text(known.repo, mirror / known.rel_path, text), known.symbol, known.line)
    if unit is None:
        return None, "no unit holds the cited line"
    if len(unit.raw_text) > limits.count("scan.max_unit_chars"):  # a bigger unit is never reviewed
        return None, "unit too big for the scan"
    return unit, ""


def sample(candidates: list[Known], n: int, seed: int, mirrors: dict[str, Path],
           per_repo: int = PER_REPO) -> tuple[list[tuple[Known, CodeUnit]], Counter[str]]:
    """Up to *n* (issue, unit) pairs, at most *per_repo* from a repo and one per unit, seeded. Repos take turns
    in a shuffled order, so a short sample spreads across as many repos as it can. Returns what was skipped and
    why as well."""
    rng = random.Random(seed)
    by_repo: dict[str, list[Known]] = defaultdict(list)
    for k in candidates:
        by_repo[k.repo].append(k)
    repos = sorted(by_repo)
    rng.shuffle(repos)
    for r in repos:
        rng.shuffle(by_repo[r])
    picked: list[tuple[Known, CodeUnit]] = []
    taken: Counter[str] = Counter()
    seen: set[str] = set()
    skipped: Counter[str] = Counter()
    while len(picked) < n:
        progressed = False
        for r in repos:
            if len(picked) >= n:
                break
            if taken[r] >= per_repo:
                continue
            while by_repo[r]:
                k = by_repo[r].pop()
                if r not in mirrors:
                    skipped["no mirror"] += 1
                    continue
                unit, why = cut_unit(k, mirrors[r])
                if unit is None:
                    skipped[why] += 1
                    continue
                if unit.id in seen:
                    skipped["unit already sampled"] += 1
                    continue
                seen.add(unit.id)
                picked.append((k, unit))
                taken[r] += 1
                progressed = True
                break
        if not progressed:
            break
    return picked, skipped
