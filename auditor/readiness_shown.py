"""A readiness pack's check, run on the change a PR carries: evidence for that PR's labels before it merges.

A readiness pack (:mod:`auditor.readiness_packs`) resolves only when its check passes on ``dev``. So its own PR could
never be proven, and carried ``needs-evidence`` and ``test-missing`` until it merged, whatever anyone ran. Now
``validate_patch`` runs the pack's check on the patched files (:func:`on_patch`) and, when the run passes, keeps each
check that passed with the change's fingerprints (:func:`record`). :func:`shown` finds them again for a PR's exact diff.

What it shows is read by the PR's evidence labels and the nightly re-validation, and nothing else: the pack stays
``in_progress`` until ``dev`` passes, and merge trust, autonomy and the merge route never see it.

The files are read from git's index as the patch left it, before any of the patch's code runs, in a child process with
a time limit: nobody has reviewed them yet, and a file made to be slow to parse must not hold the API. Two checks don't read
the files alone, so they stay unknown here and are never shown: ``test_env`` (the validator's env report) and
``ci_green`` (GitHub's state of ``dev``).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

from auditor import merge_trust
from auditor.textio import LENIENT_TEXT

logger = logging.getLogger(__name__)

RECORD_NAME = "readiness_shown.jsonl"
READ_TIMEOUT_S = 120.0  # for all of a request's checks


def check_id(pack: Mapping[str, Any] | None) -> str:
    """The readiness check *pack* asks for, or "" when it is no readiness pack."""
    if not pack or pack.get("kind") != "readiness":
        return ""
    return str((pack.get("verification") or {}).get("readiness_check") or "")


def on_patch(repo: str, checks: Mapping[str, str], tree: Path, index: Path) -> dict[str, dict[str, str]]:
    """``{pack id: {check, status, why}}`` for *checks* (``{pack id: check id}``), read from *index*, the git index
    ``merge_trust.applied_diff`` made in *tree*. Call it before any of the patch's code runs. Never raises: a tree that
    can't be read, or not in time, is unknown."""
    if not checks:
        return {}
    from auditor.proc import child_env
    from auditor.proc import run as proc_run
    from auditor.repo_readiness import UNKNOWN, _mirrors_config

    try:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-c", "user.name=ai-audit", "-c", "user.email=ai-audit@localhost", *args],
                                  cwd=tree, capture_output=True, encoding="utf-8", errors="replace", timeout=120, check=True,
                                  env={**os.environ, "GIT_INDEX_FILE": str(index)}).stdout.strip()

        # A commit on top of the base, not the bare tree: ``doc_refs`` asks the history what was deleted, and
        # ``git log`` of a tree answers nothing without an error, so a dead reference read as a pass.
        rev = git("commit-tree", git("write-tree"), "-p", "HEAD", "-m", "the patch")
        paths, aliases = _mirrors_config(None)
        ask = {"repo": repo, "checks": dict(checks), "tree": str(tree.resolve()), "rev": rev,
               "mirrors": {k: str(Path(v).resolve()) for k, v in paths.items()}, "aliases": aliases}
        # the host's own git config, not a decoy HOME's: it says which mirrors git may read
        env = child_env() | {k: v for k, v in os.environ.items() if k == "HOME" or k.startswith("GIT_")}
        done = proc_run([sys.executable, "-m", "auditor.readiness_shown"], input=json.dumps(ask), env=env, check=True,
                        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=READ_TIMEOUT_S,
                        **LENIENT_TEXT)
        got = json.loads(done.stdout)
        return {pid: got[pid] for pid in checks}
    except Exception as exc:  # what can't be read is unknown, and the validation goes on
        logger.warning("readiness on the patch unread for %s: %s", repo, exc, exc_info=True)
        return {pid: {"check": cid, "status": UNKNOWN, "why": f"not read: {type(exc).__name__}"}
                for pid, cid in checks.items()}


def _read(ask: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """What :func:`on_patch` asks its child process: each check's answer on the commit it made."""
    from auditor.repo_readiness import CHECKS, UNKNOWN, Ctx, run_check
    from auditor.repo_tree import MirrorTree, Mirrors

    by_id = {c.id: c for c in CHECKS}
    patched = MirrorTree(Path(ask["tree"]), rev=ask["rev"])
    ctx = Ctx(ask["repo"], Mirrors({k: Path(v) for k, v in ask["mirrors"].items()}, ask["aliases"]), None)
    got = {}
    for pid, cid in ask["checks"].items():
        r = run_check(by_id[cid], patched, ctx) if cid in by_id else None
        got[pid] = {"check": cid, "status": r.status if r else UNKNOWN, "why": (r.detail if r else "no such check")[:300]}
    return got


def record(output_dir: str | Path, *, repo: str, applied: str, got: Mapping[str, Mapping[str, str]]) -> bool:
    """Keep the checks in *got* that passed on *applied* (``merge_trust.applied_diff``), for a run that passed. False
    when there is nothing to keep, or no way to match it to a PR later (a binary file, no diff)."""
    packs = {pid: r["check"] for pid, r in got.items() if r.get("status") == "pass"}
    try:
        keys = _keys(applied) if packs else None
    except merge_trust.DiffError as exc:
        logger.info("readiness shown for %s not recorded: %s", repo, exc)
        return False
    if not keys:
        return False
    line = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "repo": repo, "fingerprint": keys[0],
            "context_fingerprint": keys[1], "packs": packs}
    path = Path(output_dir) / RECORD_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, sort_keys=True) + "\n")
    return True


def shown(output_dir: str | Path, repo: str, diff: str) -> frozenset[str]:
    """The readiness packs whose check passed on exactly the change *diff* makes, and that ``dev`` hasn't passed and
    lost again since (a revert). Empty when it can't be told."""
    try:
        keys = _keys(diff)
        # strict-decode: a damaged record shows nothing, so the labels stay on
        lines = (Path(output_dir) / RECORD_NAME).read_text(encoding="utf-8").splitlines()
    except (merge_trust.DiffError, OSError, UnicodeDecodeError):
        return frozenset()
    out: set[str] = set()
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if keys and isinstance(rec, dict) and rec.get("repo") == repo and merge_trust.run_matches(rec, *keys):
            packs = rec.get("packs")
            if not isinstance(packs, dict):  # a damaged record shows nothing
                continue
            out |= {pid for pid in packs if not _lost_since(output_dir, pid, str(rec.get("at") or ""))}
    return frozenset(out)


def _lost_since(output_dir: str | Path, pack_id: str, at: str) -> bool:
    """Whether ``dev`` passed *pack_id*'s check and failed it again after *at*: the change was merged and then undone,
    so what was shown before that says nothing for a PR that lands it again (``auditor/reland.py``)."""
    from auditor.agent_pack import load_pack

    try:
        history = (load_pack(output_dir, pack_id) or {}).get("status_history") or []
        return any(was.get("status") == "resolved" and now.get("status") == "open"
                   and datetime.fromisoformat(str(now.get("at"))) > datetime.fromisoformat(at)
                   for was, now in pairwise(history))
    except (OSError, ValueError, TypeError, AttributeError) as exc:  # can't tell: the labels stay on
        logger.warning("readiness shown for %s not used, its history is unreadable: %s", pack_id, exc)
        return True


def _keys(diff: str) -> tuple[str, str] | None:
    """The fingerprints of a text-only change; None for an empty one or one with a binary file."""
    if merge_trust.binary_fingerprint(diff):
        return None
    fp, cfp = merge_trust.fingerprint(diff), merge_trust.context_fingerprint(diff)
    return (fp, cfp) if fp and cfp else None


if __name__ == "__main__":  # on_patch's child
    print(json.dumps(_read(json.load(sys.stdin))))
