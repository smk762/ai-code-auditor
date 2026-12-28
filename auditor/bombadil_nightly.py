"""The nightly run of the Bombadil ingest (``auditor/bombadil.py``), and what the watchdog reads about it.

``pipelines/nightly_repo_audit.py`` calls :func:`run_quietly` once its own run is recorded, before the packs are
classified and the pack loop starts. The place matters twice. Findings are stored on the newest finished repo-audit
run, so an ingest from a timer of its own would be hidden by the next audit, and here it always follows the audit
that would hide it. And a pack made here is worked the same night.

A new run holds no Bombadil findings yet, so :func:`auditor.bombadil.carry_forward` first copies the last run's onto
it. A workflow whose ingest then fails, or whose run says nothing, keeps its findings on the page; one that was read
replaces them.

Each repo is one ``ai-audit bombadil --repo`` process, killed after :data:`REPO_TIMEOUT_S`, and the whole step stops
at :data:`NIGHT_TIMEOUT_S`: a hung download or a bad artifact costs its own repo. Nothing here raises. What happened
goes to :data:`REPORT_NAME`, and the watchdog's ``bombadil`` check (:func:`checks`) fails on a repo that couldn't be
ingested, on a step that raised, on an empty mirror set and on a report that stopped being written. No model call.
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.bombadil import Mirror, carry_forward, discover, mirrors_from_config
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME = "bombadil_nightly.json"
REPO_TIMEOUT_S = 300.0
NIGHT_TIMEOUT_S = 900.0
STALE_H = 36.0  # a night's batch review may end hours later than the last one's
CLI = Path(__file__).resolve().parents[1] / "cli.py"

Runner = Callable[[str, float], dict[str, Any]]


def ingest_repo(repo: str, timeout_s: float) -> dict[str, Any]:
    """``ai-audit bombadil --repo`` in a process of its own: its JSON result. Raises when there is none."""
    done = subprocess.run([sys.executable, str(CLI), "bombadil", "--repo", repo, "--json"],
                          capture_output=True, text=True, errors="replace", timeout=timeout_s, check=False)
    try:
        result = json.loads(done.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):  # it exits 1 with a result when a workflow failed, and with none when it crashed
        logger.warning("bombadil: %s gave no result: %s", repo, done.stderr[-2000:])
        raise RuntimeError(f"the ingest ended with exit code {done.returncode} and no result")
    return result


def _row(repo: str, result: dict[str, Any]) -> dict[str, Any]:
    """One repo's line in the report, from its ingest's result."""
    row: dict[str, Any] = {"repo": repo, "status": "ok", "findings": len(result.get("findings") or []),
                           "packs": len(result.get("packs") or []), "held": len(result.get("held") or [])}
    errors = [str(e.get("error") or "") for e in result.get("errors") or []]
    # a workflow that ended without success and gave no finding. One that has not run yet is not news
    unread = [str(s.get("reason") or "") for s in result.get("skipped") or []
              if s.get("workflow") and not str(s.get("reason") or "").startswith("no completed run")]
    # it is only asked about a repo where this process found a workflow
    if any(not s.get("workflow") for s in result.get("skipped") or []):
        errors.append("the ingest found no nightly Bombadil workflow, where this step had found one")
    if errors:
        row.update(status="failed", detail="; ".join(errors)[:300])
    elif unread:
        row.update(status="unread", detail="; ".join(unread)[:300])
    return row


def _unreadable(files: list[str]) -> str:
    return f"workflows unreadable, or with no Bombadil command found: {', '.join(files)}"[:300]


def run(output_dir: str | Path, *, mirrors: list[Mirror] | None = None, runner: Runner | None = None,
        clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Ingest every configured repo with a nightly Bombadil workflow, and write the report."""
    one = runner or ingest_repo
    began = clock()
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    workflows: dict[str, set[str]] = {}
    broken: dict[str, list[str]] = {}
    mirrors = mirrors_from_config() if mirrors is None else mirrors
    for m in mirrors:
        if not m.path.is_dir():
            missing.append(m.repo)
            continue
        bad: list[str] = []
        try:
            found = {wf.filename for wf in discover(m.path, bad)}
        except Exception as exc:  # one repo's workflow file is that repo's failure
            logger.warning("bombadil: %s's workflows are unreadable: %s", m.repo, exc, exc_info=True)
            rows.append({"repo": m.repo, "status": "failed", "detail": f"workflows unreadable: {type(exc).__name__}"})
            continue
        if bad:
            broken[m.repo] = bad
        if found:
            workflows[m.repo] = found
        elif bad:
            rows.append({"repo": m.repo, "status": "failed", "detail": _unreadable(bad)})
    unreadable = {r["repo"] for r in rows} | set(missing)
    report: dict[str, Any] = {"ran_at": datetime.now(UTC).isoformat(timespec="seconds"), "mirrors": len(mirrors),
                              "missing_mirrors": missing}
    if workflows or unreadable or not mirrors:  # with no mirror to look in, no workflow is known to be gone
        try:
            report["carried"] = carry_forward(
                lambda repo, wf: (not mirrors or repo in unreadable or wf in workflows.get(repo, set())
                                  or wf in broken.get(repo, [])))
        except Exception as exc:  # the ingest can still store and pack what it reads
            logger.exception("bombadil: findings not carried forward")
            report["carry_error"] = type(exc).__name__
    for repo in workflows:
        left = NIGHT_TIMEOUT_S - (clock() - began)
        if left <= 0:
            rows.append({"repo": repo, "status": "failed",
                         "detail": f"not reached: the night's {NIGHT_TIMEOUT_S:.0f}s for this step were spent"})
            continue
        try:
            rows.append(_row(repo, one(repo, min(REPO_TIMEOUT_S, left))))
        except subprocess.TimeoutExpired as exc:
            rows.append({"repo": repo, "status": "failed", "detail": f"stopped after {exc.timeout:.0f}s"})
        except Exception as exc:  # reported, and the next repo goes on
            logger.warning("bombadil: %s failed: %s", repo, exc, exc_info=True)
            rows.append({"repo": repo, "status": "failed", "detail": f"{type(exc).__name__}: {exc}"[:300]})
    for row in rows:  # a repo with one good workflow and one broken one was ingested only in part
        if row["repo"] in workflows and row["repo"] in broken:
            detail = "; ".join(filter(None, [_unreadable(broken[row["repo"]]), row.get("detail")]))
            row.update(status="failed", detail=detail[:300])
    report["repos"] = rows
    atomic_write_text(Path(output_dir) / REPORT_NAME, json.dumps(report, indent=1))
    return report


def run_quietly(output_dir: str | Path, **kw: Any) -> dict[str, Any]:
    """The nightly pipeline's step: never raises. A run that raised is the report, so the watchdog fails on it, also
    when no run ever ended. If that can't be written either, the old report stays, and fails once it is stale."""
    try:
        report = run(output_dir, **kw)
    except Exception as exc:  # reported, not fatal
        logger.warning("bombadil ingest failed: %s", exc, exc_info=True)
        # the type alone: the watchdog's report is served without login
        raised = {"ran_at": datetime.now(UTC).isoformat(timespec="seconds"), "error": type(exc).__name__, "repos": []}
        try:
            atomic_write_text(Path(output_dir) / REPORT_NAME, json.dumps(raised, indent=1))
        except OSError:
            logger.exception("bombadil: the failure is in no report")
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    rows = report["repos"]
    return {"repos": len(rows), "failed": [r["repo"] for r in rows if r["status"] == "failed"],
            **{k: sum(r.get(k, 0) for r in rows) for k in ("findings", "packs", "held")}}


def checks(output_dir: str | Path, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """The watchdog's ``bombadil`` check, as ``watchdog.Check``'s fields."""
    now = now or datetime.now(UTC)
    journal = "journalctl --user -u ai-audit-batch-review.service --since -2d | grep -i bombadil"
    try:
        report = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
        ran = datetime.fromisoformat(report["ran_at"])
        stale = now - ran > timedelta(hours=STALE_H)
        rows = list(report["repos"])
        for r in rows:  # the loop below reads these; a row it can't is an unreadable report, not a crashed check
            if not isinstance(r, dict):
                raise TypeError("malformed repo row")
            if r["status"] in ("failed", "unread") and ("repo" not in r or "detail" not in r):
                raise KeyError("malformed repo row")
    except FileNotFoundError:
        return [{"name": "bombadil", "status": "warn", "alert_key": "never", "unread": True,
                 "detail": "the nightly Bombadil ingest has no recorded run",
                 "next_step": "The nightly batch review runs it; if one has ended since this was installed, look in "
                              "its journal", "commands": [journal]}]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [{"name": "bombadil", "status": "fail", "alert_key": "unreadable", "unread": True,
                 "detail": f"{REPORT_NAME} is unreadable: {type(exc).__name__}",
                 "next_step": "The next nightly run writes it again"}]
    if stale:
        return [{"name": "bombadil", "status": "fail", "alert_key": "stale", "unread": True,
                 "detail": f"the nightly Bombadil ingest last ran at {report['ran_at']}: a failed nightly in a repo "
                           "becomes no finding meanwhile",
                 "next_step": "See why the batch review didn't reach it", "commands": [journal]}]
    if report.get("error"):
        return [{"name": "bombadil", "status": "fail", "alert_key": "raised", "unread": True,
                 "detail": f"the nightly Bombadil ingest ended in an error ({report['error']}) at {report['ran_at']}: "
                           "what it read, if anything, is not recorded",
                 "next_step": "See the error in the batch review's journal", "commands": [journal]}]
    if report.get("mirrors") == 0:
        return [{"name": "bombadil", "status": "fail", "alert_key": "no-mirrors", "unread": True,
                 "detail": "the nightly Bombadil ingest had no mirror to look in: no repo's nightly was read",
                 "next_step": "Check the mirror set (repo_mirrors.yaml): it is missing, or lists no GitHub repo"}]
    out: list[dict[str, Any]] = []
    for r in rows:
        if r["status"] == "failed":
            out.append({"name": f"bombadil:{r['repo']}", "status": "fail", "alert_key": "failed",
                        "detail": f"{r['repo']}'s nightly Bombadil run was not ingested: {r['detail']}",
                        "next_step": "Tonight's run tries again; to see the error now",
                        "commands": [f"ai-audit bombadil --dry-run --repo {r['repo']}"]})
        elif r["status"] == "unread":
            out.append({"name": f"bombadil:{r['repo']}", "status": "warn", "alert_key": f"unread:{r['repo']}",
                        "detail": f"{r['repo']}'s nightly Bombadil run gave no finding, and did not pass: {r['detail']}",
                        "next_step": "Read that run on GitHub: its failure is in no pack"})
    if report.get("carry_error"):
        out.append({"name": "bombadil:carry", "status": "fail", "alert_key": "carry",
                    "detail": "the last run's Bombadil findings were not copied to the newest one "
                              f"({report['carry_error']}): some may be missing from the findings page",
                    "next_step": "Check the audit database", "commands": [journal]})
    if missing := report.get("missing_mirrors"):
        out.append({"name": "bombadil:mirrors", "status": "warn", "alert_key": ",".join(missing),
                    "detail": f"no mirror on this host for {', '.join(missing)}: a nightly there would not be seen",
                    "next_step": "Sync it, or take it out of the mirror set"})
    return out or [{"name": "bombadil", "status": "ok",
                    "detail": f"{len(rows)} repo(s) with a nightly Bombadil run ingested at {report['ran_at']}"}]
