"""Nightly gitleaks over repos the suite owns but the auditor doesn't audit: demos, small side repos.

They are listed in ``config/secret_scan_only.yaml``, and private ones, which that public file must not name, in
:data:`HOST_LIST` on the host. Each is kept as a bare clone under ``<output_dir>/secret-scan/clones``, apart from
``~/mirrors``: nothing here enters the scan set, and no model reads it. gitleaks runs through
``scanners.run_scanners``, so a proved checksum and a dispositioned hit are dropped as in the full scan.

What is left is a decision for a person, naming the rule, the place and the commit, never the value. A repo that
couldn't be fetched or scanned is an error in the night's ``scanner_errors``, never a clean result. An audit profile
has its own repo set, so the sweep does nothing in one.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from argus_cortex.fs import safe_join

from auditor import profile, yamlio
from auditor.contracts import Finding
from conductor.mirrors import fetch_bare_clone
from conductor.scanners import filter_by_dispositions, run_scanners
from conductor.schemas import DecisionNeeded

logger = logging.getLogger(__name__)

CONFIG = Path("config/secret_scan_only.yaml")
HOST_LIST = Path("~/.config/ai-code-auditor/secret_scan_only.yaml")
SHOWN = 5  # places named in one decision
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# gitleaks' own message, which run_scanners keeps as the title (cut, so the commit can be short or gone)
_TITLE = re.compile(r"(?P<rule>\S+) has detected secret for file .*?(?: at commit (?P<commit>[0-9a-f]{7,64})\.?)?",
                    re.DOTALL)


@dataclass
class SweepResult:
    scanned: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # "repo: error", the form of SessionState.scanner_errors
    decisions: list[DecisionNeeded] = field(default_factory=list)
    hits: int = 0


def load_repos(paths: list[Path]) -> dict[str, str]:
    """name -> clone URL from each list that exists. ValueError on a malformed one: a list read as empty would read
    as nothing to scan."""
    repos: dict[str, str] = {}
    for path in paths:
        if not path.exists():
            continue
        data = yamlio.safe_load(path.read_text(encoding="utf-8")) or {}
        rows = data.get("repos") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValueError(f"{path.name}: repos must be a list")
        for row in rows:
            name = str(row.get("name") or "") if isinstance(row, dict) else ""
            url = str(row.get("url") or "") if isinstance(row, dict) else ""
            if not _NAME.fullmatch(name):
                raise ValueError(f"{path.name}: a repo needs a plain name")
            if not url:
                raise ValueError(f"{path.name}: {name} has no url")
            repos[name] = url
    return repos


def _place(f: Finding) -> str:
    """Where a hit is: rule, file and line, and the commit, since the line may be gone from the branch's tip."""
    m = _TITLE.fullmatch(f.title)
    rule = f"{m['rule']} in " if m else ""
    commit = f" at commit {m['commit'][:12]}" if m and m["commit"] else ""
    return f"{rule}{f.file_path}:{f.line}{commit}"


def sweep(output_dir: str | Path, dispositions: dict[str, dict[str, Any]],
          lists: list[Path] | None = None) -> SweepResult:
    """Fetch and scan every listed repo. One repo's failure never stops the others, or the night."""
    res = SweepResult()
    if profile.active() is not None:
        return res
    try:
        repos = load_repos([CONFIG, HOST_LIST.expanduser()] if lists is None else lists)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.error("secret sweep: %s", exc)
        res.errors.append(f"secret-sweep: gitleaks did not run: a repo list can't be read ({type(exc).__name__})")
        return res
    root = Path(output_dir).resolve() / "secret-scan"
    for name, url in repos.items():
        try:
            clone = safe_join(root / "clones", f"{name}.git", label="secret sweep clone")
            if error := fetch_bare_clone(url, clone):
                res.errors.append(f"{name}: gitleaks did not run: {error}")
                continue
            scan = run_scanners(clone, safe_join(root / "out", name, label="secret sweep output"), tools=("gitleaks",))
        except Exception as exc:
            logger.exception("secret sweep failed for %s", name)
            res.errors.append(f"{name}: gitleaks did not run: {type(exc).__name__}")
            continue
        if scan.error:
            res.errors.append(f"{name}: {scan.error}")
        else:
            res.scanned.append(name)
        if kept := filter_by_dispositions(scan.findings, dispositions):
            res.hits += len(kept)
            places = ", ".join(dict.fromkeys(_place(f) for f in kept[:SHOWN]))
            more = f" and {len(kept) - SHOWN} more" if len(kept) > SHOWN else ""
            res.decisions.append(DecisionNeeded(
                id=f"secret-{name}", repo=name,
                summary=f"gitleaks: {len(kept)} possible secret(s) in {name}: {places}{more}. If real, revoke it first."))
    return res
