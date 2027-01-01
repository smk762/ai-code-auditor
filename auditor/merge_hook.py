"""Lightweight merge-to-dev refresh: fetch the merge (never into the mirror) → diff audit → packs + RAG.

Nightly / ecosystem runs remain the source of truth for full-suite world models.
This path keeps agent pack + ``audit_docs`` RAG fresh after merges without
re-running the whole ecosystem.

Debounce
--------
* **Per-repo** — rapid pushes to the same repo reset a quiet window
  (``AI_AUDIT_MERGE_DEBOUNCE_S``, default 900s / 15 min) and coalesce to the
  earliest ``before`` + latest ``after`` SHAs.
* **Global gap** — after one merge job finishes, wait
  ``AI_AUDIT_MERGE_GLOBAL_GAP_S`` (default 120s) before starting the next
  pending repo so burst merges across the suite do not stampede the LLM.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import tarfile
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auditor.config import _bool_env
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

_ZERO_SHA = "0" * 40
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _require_sha(name: str, value: str) -> str:
    """*value* if empty or a commit SHA, else ValueError: event refs reach git, and a value
    such as ``--output=/path`` must never be read as an option."""
    if value and not _SHA_RE.match(value):
        raise ValueError(f"merge event {name} {value[:60]!r} is not a commit SHA")
    return value


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError:
        return default


def merge_hook_enabled() -> bool:
    return _bool_env("AI_AUDIT_MERGE_HOOK_ENABLED", True)


PENDING_BATCH = "pending batch"  # a merge job's state while its reviews wait in a Message Batch


def merge_audit_batch() -> bool:
    """A merge refresh sends its review-cache misses as one Message Batch (half price) and waits for it as
    ``pending batch`` (nobody waits on a merge refresh). Off, it calls the model per miss."""
    return _bool_env("AI_AUDIT_MERGE_AUDIT_BATCH", True)


def merge_pre_existing_packs() -> bool:
    """Every ``pre_existing`` finding of a merge refresh becomes a pack, as before #617 task 4. Off (the default),
    only :func:`becomes_pack`'s do, and the rest are kept as report rows (:data:`REPORT_ROWS_LOG`)."""
    return _bool_env("AI_AUDIT_MERGE_PRE_EXISTING_PACKS", False)


_PACK_SEVERITIES = frozenset({"CRITICAL", "HIGH"})


def becomes_pack(origin: str, severity: str, *, nightly_reads: bool) -> bool:
    """Whether a merge refresh's finding becomes a pack (#617 task 4, #645 task 1). An ``introduced`` one always
    does. A ``pre_existing`` one (old code the review re-read: the hunk's unit or an importer) does when it is HIGH
    or above, or when its file is one the nightly scan never reads (``repo_scanner.scanned_paths``), so nothing else
    would report it. The importer review stays as it is: on 2026-12-12 it held 108 bugs proven by a repro test, all
    pre-existing; this keeps their 83 HIGH and leaves 16 MEDIUM and 9 LOW as report rows."""
    from auditor.diff_auditor import INTRODUCED

    return origin == INTRODUCED or str(severity or "").upper() in _PACK_SEVERITIES or not nightly_reads


def merge_debounce_s() -> int:
    return max(0, _int_env("AI_AUDIT_MERGE_DEBOUNCE_S", 900))


def merge_global_gap_s() -> int:
    return max(0, _int_env("AI_AUDIT_MERGE_GLOBAL_GAP_S", 120))


def merge_branch() -> str:
    return (os.getenv("AI_AUDIT_MERGE_BRANCH") or "dev").strip() or "dev"


def merge_webhook_secret() -> str:
    return (os.getenv("AI_AUDIT_MERGE_WEBHOOK_SECRET") or "").strip()


@dataclass
class MergeEvent:
    repo: str
    before: str = ""
    after: str = ""
    ref: str = ""
    source: str = "api"  # api | github | cli
    received_at: float = field(default_factory=time.time)
    force: bool = False  # skip debounce when True
    sync_mirror: bool = True
    retry: bool = False  # set by the scheduler: the repo's pending unaudited merge, sent again

    def coalesce(self, other: "MergeEvent") -> "MergeEvent":
        """Keep earliest non-zero ``before`` and latest ``after`` across a burst."""
        older, newer = (
            (self, other) if self.received_at <= other.received_at else (other, self)
        )
        before = ""
        for ev in (older, newer):
            if ev.before and ev.before != _ZERO_SHA:
                before = ev.before
                break
        after = newer.after or older.after
        return MergeEvent(
            repo=self.repo or other.repo,
            before=before,
            after=after,
            ref=newer.ref or older.ref,
            source=newer.source or older.source,
            received_at=older.received_at,
            force=self.force or other.force,
            sync_mirror=self.sync_mirror and other.sync_mirror,
        )


@dataclass
class MergeJobStatus:
    repo: str
    state: str  # pending | running | done | pending batch (waiting on its batch review, not failed) | error | skipped
    before: str = ""
    after: str = ""
    scheduled_for: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    error: str = ""
    result: dict[str, Any] = field(default_factory=dict)


def verify_github_signature(body: bytes, signature_header: str | None, secret: str) -> bool:
    """Validate ``X-Hub-Signature-256`` against *secret*. Fails closed: with no secret nothing
    verifies (the webhook route then refuses every request, without calling this)."""
    if not secret:
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    # Bytes: compare_digest raises TypeError on a str with non-ASCII characters (a 500, not a 401).
    provided = signature_header.strip().encode("utf-8", "surrogateescape")
    return hmac.compare_digest(expected.encode("ascii"), provided)


def parse_github_push_event(payload: dict[str, Any]) -> MergeEvent | None:
    """Return a MergeEvent for pushes to the configured branch, else None.

    A branch deletion (``deleted``, or an empty / all-zero ``after``) is not a merge: there is
    no commit to audit."""
    ref = str(payload.get("ref") or "")
    branch = merge_branch()
    expected = f"refs/heads/{branch}"
    if ref != expected:
        return None
    repo_obj = payload.get("repository") or {}
    name = str(repo_obj.get("name") or "").strip()
    if not name:
        return None
    after = str(payload.get("after") or "").strip()
    if payload.get("deleted") or not after or after == _ZERO_SHA:
        return None
    return MergeEvent(
        repo=name,
        before=str(payload.get("before") or ""),
        after=after,
        ref=ref,
        source="github",
    )


def _is_ancestor(git_dir, older: str, newer: str) -> bool | None:
    """Whether *older* is an ancestor of *newer* in the repository at *git_dir*: True or False when git
    answers, None when it can't (a timeout, an ambiguous or unknown short sha, any other error). The
    caller must not read None as either answer. A full sha the repository lacks while it holds *newer*
    is False: the repository was just fetched with *newer*'s whole history."""
    from auditor.validate_base import _git

    try:
        def resolves(rev: str) -> int:  # git's exit code: 0 found, 1 not there, else an error
            return _git("rev-parse", "-q", "--verify", f"{rev}^{{commit}}", git_dir=git_dir).returncode

        # Only a full sha: rev-parse also exits 1 for an ambiguous prefix, which may well be an ancestor.
        if re.fullmatch(r"[0-9a-fA-F]{40}", older) and resolves(older) == 1 and resolves(newer) == 0:
            # The repository holds *newer*'s whole history (it was just fetched), so a commit it lacks
            # can't be in it: a tip a force-push overwrote before it was ever fetched.
            return False
        r = _git("merge-base", "--is-ancestor", "--", older, newer, git_dir=git_dir)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("ancestry check %s..%s in %s failed: %s", older[:12], newer[:12], git_dir, exc)
        return None
    if r.returncode in (0, 1):
        return r.returncode == 0
    logger.warning("ancestry check %s..%s in %s failed: %s", older[:12], newer[:12], git_dir, r.stderr.strip()[:200])
    return None


def _is_root_commit(git_dir, sha: str) -> bool:
    """Whether *sha* is a commit with no parents, read from the commit object itself (``rev-list`` would
    honour a shallow graft and call a boundary commit a root). False when git can't say."""
    from auditor.validate_base import _git

    try:
        r = _git("cat-file", "-p", f"{sha}^{{commit}}", git_dir=git_dir)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    header = r.stdout.split("\n\n", 1)[0]
    return not any(line.startswith("parent ") for line in header.splitlines())


def _git_rev(repo_path, rev: str = "HEAD", *, git_dir=None) -> str:
    """*rev* as a commit sha, read in the checkout at *repo_path* or the repository at *git_dir*; "" when it
    doesn't resolve. Read-only."""
    from auditor.validate_base import _verify

    try:
        return _verify(rev, cwd=None if git_dir else Path(repo_path), git_dir=git_dir)
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _sha_or_empty(name: str, value: str) -> str:
    """*value* when it is a commit sha, else "" (logged): values read back from the state file reach git."""
    try:
        return _require_sha(name, value.strip())
    except ValueError as exc:
        logger.warning("ignoring %s", exc)
        return ""


def _shaless_start(mirror, git_dir, last_audited: str) -> tuple[str, str, str, str]:
    """Where a range with no ``before`` starts: ``(sha, label, error, mirror tip)``. The later of the last merge a refresh
    audited and the mirror's tip (the nightly sync). When git can't say which is later (unrelated histories,
    an unknown commit, a failed check), the mirror's tip: the earlier start audits more, never less."""
    tip = _git_rev(mirror, "HEAD")
    if not tip:
        return "", "", "could not read the mirror's HEAD, where the nightly audit stopped", ""
    if last_audited:
        done = _git_rev(mirror, last_audited, git_dir=git_dir)
        if done and done != tip and _is_ancestor(git_dir, tip, done) is True:
            return done, "last_audited", "", tip
    return tip, "mirror_tip", "", tip


def _cover_pending(mirror, git_dir, pending: dict[str, Any], after: str, start: str, requested_before: str,
                   requested_after: str, shaless_start: str) -> str | None:
    """Where a range must start to cover *pending* as well as the merge at *after*: a sha, ``_ZERO_SHA`` for
    the empty tree, "" to keep *start* (already early enough), or None when *pending*'s range doesn't lead to
    *after* (a rewrite since; it stays pending and is retried on its own)."""
    p_before = str(pending.get("before") or "")
    p_after_raw = str(pending.get("after") or "")
    if requested_before == p_before and requested_after and requested_after == p_after_raw:
        return ""  # this refresh is the pending merge's own retry
    p_after = _git_rev(mirror, p_after_raw, git_dir=git_dir) if p_after_raw else ""
    if not p_after or not (p_after == after or _is_ancestor(git_dir, p_after, after) is True):
        return None
    if p_before == _ZERO_SHA:
        return _ZERO_SHA
    p_start = (_git_rev(mirror, p_before, git_dir=git_dir) if p_before else shaless_start) or ""
    if not p_start or (p_start != after and _is_ancestor(git_dir, p_start, after) is not True):
        return None
    if start and (start == p_start or _is_ancestor(git_dir, start, p_start) is True):
        return ""  # this range already starts at or before the pending one
    return p_start


LLM_ALERT_NAME = "llm_health_alert.json"
LLM_ALERT_EVERY_S = 24 * 3600


def model_unhealthy(output_dir: str | Path, *, notify: Callable[[dict[str, Any]], Any] | None = None) -> str:
    """Why the audit model can't be called, or ``""``. Free for Anthropic (a token count through the same base URL
    and key). A failure is sent to the status webhooks once per reason, and again after a day: from 2026-12-03 to
    12-05 every merge refresh in 28 repos 404'd on a misrouted endpoint, and the only trace was "not audited" in
    each repo's pending entry. A healthy answer ends the incident, so the same reason coming back alerts again."""
    from auditor.llm_client import LLMClient

    try:
        ok, reason = LLMClient().health_check()
    except Exception as exc:  # noqa: BLE001 - a probe that can't run is a failed probe
        ok, reason = False, f"{type(exc).__name__}: {exc}"
    path = Path(output_dir) / LLM_ALERT_NAME
    if ok:
        try:
            path.unlink(missing_ok=True)
        except OSError:  # alerting never stops the refresh
            logger.exception("could not clear the llm health alert in %s", path)
        return ""
    reason = str(reason)[:400]
    try:
        last = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    if not isinstance(last, dict):
        last = {}
    now = time.time()
    try:
        last_at = float(last.get("at") or 0)
    except (TypeError, ValueError):
        last_at = 0
    if last.get("reason") != reason or now - last_at >= LLM_ALERT_EVERY_S:
        summary = (f"Merge audits are failing: the audit model can't be called ({reason}). Every merge stays "
                   "'not audited' until it is fixed; the next refresh of each repo then audits from its first failure.")
        try:
            from conductor.webhook import nothing_to_retry, notify_extra_targets

            if notify is None:
                def notify(status: dict[str, Any]) -> Any:
                    return notify_extra_targets(status=status)
            results = notify({"type": "llm_unhealthy", "source": "ai-code-auditor", "summary": summary,
                              "summary_one_liner": summary})
            sent = nothing_to_retry(results)
            if not sent:
                logger.error("llm health alert reached no target: %s", results)
        except Exception:  # alerting never stops the refresh
            logger.exception("llm health alert failed")
            sent = False
        if sent:  # an alert that didn't go out is tried again on the next refresh, not held for a day
            try:
                atomic_write_text(path, json.dumps({"reason": reason, "at": now}))
            except OSError:  # alerting never stops the refresh: at worst the next refresh alerts again
                logger.exception("could not record the llm health alert in %s", path)
    logger.error("audit model unhealthy: %s", reason)
    return reason


# (output_dir, repo, *, mirror, git_dir, sha) -> a summary; see run_merge_refresh
AfterAudit = Callable[..., dict[str, Any]]


def run_merge_refresh(
    event: MergeEvent,
    *,
    output_dir: str | None = None,
    sync_mirror: bool = True,
    ingest_rag: bool | None = None,
    pending: dict[str, Any] | None = None,
    last_audited: str = "",
    progress: dict[str, Any] | None = None,
    after_audit: AfterAudit | None = None,
) -> dict[str, Any]:
    """Diff-audit one repo's merge range and emit packs (+ optional RAG).

    *after_audit* runs once the merge is audited, and its answer is the result's ``pack_gc``: the API and the CLI
    pass :func:`auditor.pack_gc.after_merge`, so a pack the merge fixed by the way closes now rather than at the
    nightly GC. It is passed in, not imported: pack GC reads the trust metrics, which reach this module.

    The mirror is never written (#285): in the audit-api container it is mounted read-only, and only the
    nightly ``rest-run`` syncs it on the host. Instead the merge branch is fetched into the cache repo
    ``validate_patch`` uses (:func:`auditor.validate_base.resolve_base`, which borrows the mirror's
    objects), the range is diffed there, and the merged code is read from an export of the merge commit:
    the audit (whose units keep their mirror paths, so prompts and the review cache see the same path as
    the nightly scan) and the repo's world pack. *sync_mirror* (the name the API and CLI still use) turns
    that fetch on; off, the range must already be in the mirror.

    Without a ``before`` the range starts at the later of *last_audited* (the last merge a refresh audited)
    and the mirror's tip (what the nightly audit last saw); when git can't order them, at the mirror's tip. A
    ``before`` that isn't an ancestor of the merge (a force-push, a rewrite) is not where it started, and
    the range falls back to ``after~1``, recorded in ``fetch``.

    A merge that couldn't be fetched, found, placed or diffed, or with a changed file the model couldn't
    review (a spent budget, a backend down, a cache-only miss), is reported as not audited (``ok`` False,
    with the reason, no packs emitted), never as a clean ``findings=0``; its world pack is left as the
    last audited run built it. Importers of the change the model couldn't review are listed in
    ``unreviewed_files``.

    *pending* is an earlier merge of this repo that a refresh couldn't audit (#288, ``merge_state``): when its
    range leads to this merge, the range starts at its ``before`` (or earlier) and the result's
    ``pending_covered`` is True; otherwise ``fetch.pending_not_covered`` says so. ``range_start`` is the start
    this refresh computed, as far as it got. *progress*, when given, is filled with ``before`` and ``after``
    as they are learned, so a caller still knows them when the refresh raises.

    Callers that keep the retry state go through :func:`refresh_and_record`."""
    import shutil
    import tempfile

    from auditor import merge_credit
    from auditor.agent_pack import (
        emit_packs_from_findings,
        emit_world_model_packs,
        pack_rag_ingest_enabled,
    )
    from auditor.config import load_ecosystem_config
    from auditor.diff_auditor import (
        added_lines,
        added_path,
        blind_reason,
        INTRODUCED,
        finding_origin,
        get_diff_between_refs,
        run_diff_audit,
    )
    from auditor.diff_parser import parse_diff
    from auditor.repo_resolver import resolve_repo_path
    from auditor.validate_base import BaseRef, export_tree, resolve_base
    from conductor.publish import public_base_url

    cfg = load_ecosystem_config()
    out = output_dir or cfg.output_dir
    do_rag = pack_rag_ingest_enabled(ingest_rag)
    repo_cfg = next((r for r in cfg.repos if r.name == event.repo), None)
    if repo_cfg is None:
        # Allow bare GitHub repo name matching ecosystem entry case-insensitively.
        repo_cfg = next(
            (r for r in cfg.repos if r.name.lower() == event.repo.lower()),
            None,
        )
    if repo_cfg is None:
        raise ValueError(f"Repo {event.repo!r} not found in ecosystem config")

    # The suffix keeps two merges of one repo in the same second from sharing a run_id.
    run_id = f"merge-{repo_cfg.name}-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    before = _require_sha("before", event.before)
    after = _require_sha("after", event.after)
    last_audited = _sha_or_empty("last audited merge", last_audited)
    if pending is not None:
        p_before = str(pending.get("before") or "").strip()
        if not _sha_or_empty("pending after", str(pending.get("after") or "")) or (
                p_before and not _sha_or_empty("pending before", p_before)):
            pending = None
    mirror = resolve_repo_path(repo_cfg)

    # No merge commit named: the tip is the merge, so it must be fetched now, not taken from a cache
    # up to a TTL old.
    base = resolve_base(mirror, branch=merge_branch(), output_dir=out, fetch=sync_mirror,
                        force=sync_mirror and not after)
    if sync_mirror and after and base.source == "cached" and not _git_rev(mirror, after, git_dir=base.git_dir):
        # The cache fetched within its TTL, before this merge landed: fetch again.
        base = resolve_base(mirror, branch=merge_branch(), output_dir=out, fetch=True, force=True)
    fetch_info: dict[str, Any] = {"skipped": not sync_mirror, **base.describe()}
    git_dir = base.git_dir

    not_audited = ""
    # A SHA-less start is computed before the merge is looked for, so a refresh that fails on the way still
    # says where its range began (#288: a retry from "" would start wherever the next merge does).
    shaless_start, shaless_label, shaless_error, mirror_tip = "", "", "", ""
    if git_dir is not None and (not before or (pending is not None and not pending.get("before"))):
        shaless_start, shaless_label, shaless_error, mirror_tip = _shaless_start(mirror, git_dir, last_audited)
    range_start = before if before else shaless_start  # where this refresh's range starts, as far as it got
    covered = False

    if git_dir is None:
        not_audited = f"{mirror} is not a git checkout"
    elif sync_mirror and not after and base.fetch_error:
        # The mirror's own origin/dev is only as new as the nightly sync: auditing it as "the merge"
        # would call an old tip audited.
        not_audited = f"could not fetch {merge_branch()} to find the merge: {base.fetch_error}"
    else:
        after = after or base.sha
        after_sha = _git_rev(mirror, after, git_dir=git_dir) if after else ""
        if not after_sha:
            not_audited = f"merge commit {after[:12] or '(none)'} not found"
            if base.fetch_error:
                not_audited += f"; fetch failed: {base.fetch_error}"
        after = after_sha or after

    from_empty = False  # diff from the empty tree: a pending range that began at a new repo's root
    if not not_audited:
        if before == _ZERO_SHA:
            start, label = "", "before"  # a new branch: audit the merge commit itself
        elif before:
            start, label = before, "before"
        else:
            # No SHAs: start at the later of the last audited merge and the mirror's tip (the nightly sync).
            start, label = shaless_start, shaless_label
            if not start:
                # A mirror always has a HEAD: an unreadable one (a git error, a timeout, a stuck mount) leaves
                # the start unknown, and falling back to after~1 would audit a multi-commit merge only in
                # part while reporting it audited (#289).
                not_audited = shaless_error
                logger.warning("mirror HEAD of %s unreadable; merge not audited", repo_cfg.name)
        requested_before = before
        before = ""
        # A short or upper-case sha names the same commit: compare commits, not strings.
        start = (_git_rev(mirror, start, git_dir=git_dir) or start) if start else ""
        if pending and not not_audited:
            # An earlier merge this repo's refresh couldn't audit: start there when its range leads to this
            # merge, so clearing it means it was audited (#288).
            cover = _cover_pending(mirror, git_dir, pending, after, start, requested_before, event.after,
                                   shaless_start)
            if cover is None:
                fetch_info["pending_not_covered"] = {"before": str(pending.get("before") or ""),
                                                     "after": str(pending.get("after") or "")}
                logger.warning("pending unaudited merge of %s does not lead to %s; left pending",
                               repo_cfg.name, after[:12])
            else:
                covered = True
                if cover == _ZERO_SHA:
                    from_empty, start = True, ""
                elif cover:
                    start, label = cover, "pending"
        if label == "last_audited" and start != after and _is_ancestor(git_dir, start, after) is not True:
            # The last audited merge doesn't lead here (an older merge redelivered, a rewrite): the nightly
            # tip is the start, as before #288.
            start, label = mirror_tip, "mirror_tip"
        if from_empty:
            before = _ZERO_SHA
        elif start and start == after:
            # The mirror already had the merge (a redelivered webhook, a sync that got there first), or the
            # push named no change: it says nothing about where this merge started.
            pass
        elif start:
            ancestor = _is_ancestor(git_dir, start, after)
            if ancestor is None:
                not_audited = f"could not check whether {start[:12]} leads to {after[:12]}"
            elif ancestor:
                before = start
            else:
                # A force-push or an upstream rewrite: a diff from it would audit across the rewrite,
                # code the merge never touched.
                fetch_info[f"{label}_not_ancestor"] = start
                logger.warning("%s %s of %s is not an ancestor of %s; merge range falls back to after~1",
                               label, start[:12], repo_cfg.name, after[:12])
        if not not_audited and not before:
            # The parent of the commit being audited, not of the mirror's HEAD (which may be another
            # branch or already past *after*).
            before = _git_rev(mirror, f"{after}~1", git_dir=git_dir)
            if not before and _is_root_commit(git_dir, after):
                before = _ZERO_SHA  # a new repo's first push: the whole tree is the change
            elif not before:
                not_audited = f"could not find where the merge {after[:12]} started (no parent of it resolves)"
        range_start = before or start or range_start
    if progress is not None:
        progress.update({"before": range_start, "after": after})
    diff_text = ""
    if not not_audited:
        try:
            diff_text = get_diff_between_refs(git_dir, before, after, relative=base.prefix.rstrip("/"))
        except RuntimeError as exc:
            # Not an empty diff: the merge was never audited, and the result must say so.
            not_audited = f"diff failed: {str(exc)[:500] or exc.__class__.__name__}"
            logger.warning("merge diff failed for %s (%s..%s): %s", repo_cfg.name, before, after, exc)

    findings_count = 0
    report_rows = 0  # pre-existing findings kept as report rows instead of packs (#617 task 4)
    by_origin: dict[str, int] = {}  # findings on lines the merge added vs older code beside them (#617)
    introduced_sev: dict[str, int] = {}
    pr_credit: dict[str, Any] = {}  # introduced findings split by the PR that wrote the line (#675)
    unreviewed: list[str] = []
    static_failed: list[str] = []
    static_warned: list[dict[str, str]] = []
    packs_ids: list[str] = []
    waiting: list[str] = []  # the batches this merge's reviews are in, when it waits on them
    files_changed = 0
    message = ""

    tmp = Path(tempfile.mkdtemp(prefix="merge-refresh-")) if not not_audited else None
    try:
        tree = tmp / repo_cfg.name if tmp else None
        if tree is not None:
            try:
                export_tree(BaseRef(git_dir=git_dir, ref=after[:12], sha=after, prefix=base.prefix,
                                    source=base.source), mirror, tree)
            except (OSError, RuntimeError, tarfile.TarError) as exc:  # FilterError is a TarError
                not_audited = f"export of {after[:12]} failed: {str(exc)[:400] or exc.__class__.__name__}"
                logger.warning("merge refresh export failed for %s: %s", repo_cfg.name, exc)
        if not_audited:
            message = "merge not audited; world pack left as the last audited run built it"
        else:
            assert tree is not None
            if diff_text.strip() and (sick := model_unhealthy(out)):
                not_audited = f"LLM health check failed: {sick}"
            elif diff_text.strip():
                audit_cfg = copy.copy(repo_cfg)
                audit_cfg.path = str(tree)
                audit_cfg.provider = "local"
                audit_cfg.subpath = ""
                result = run_diff_audit(audit_cfg, diff_text, path_root=mirror, background=merge_audit_batch())
                files_changed = len(result.impact.directly_changed)
                findings_count = len(result.findings)
                unreviewed = sorted(result.unreviewed_files)
                static_failed = list(getattr(result, "static_failures", None) or [])
                static_warned = list(getattr(result, "static_warnings", None) or [])
                # A blind audit's other findings wait for a full audit rather than stand in for one. Files waiting
                # on a batch are judged apart: a merge whose only gap is reviews in flight waits for them (pending,
                # no attempt counted); one the model failed on besides is an ordinary failed attempt.
                in_flight = set(getattr(result, "pending_files", None) or [])
                if blind := blind_reason(result, mirror, waiting=in_flight):
                    not_audited = f"{blind}; no packs emitted"
                elif pending_batches := list(getattr(result, "pending_batches", None) or []):
                    waiting = pending_batches
                    not_audited = (f"pending batch {', '.join(waiting)}: {len(in_flight)} file(s) wait for their "
                                   f"reviews; no packs emitted")
                else:
                    added = added_lines(parse_diff(diff_text))
                    origins = [finding_origin(f.file_path, f.line, added, mirror) for f in result.findings]
                    by_origin = dict(Counter(origins))
                    introduced_sev = dict(Counter(f.severity for f, o in zip(result.findings, origins, strict=True)
                                                  if o == INTRODUCED))
                    assert git_dir is not None  # a refresh without one is not audited (above)
                    pr_credit = merge_credit.credit(
                        git_dir, before, after,
                        [(added_path(f.file_path, added, mirror) or "", f.line, f.severity)
                         for f, o in zip(result.findings, origins, strict=True) if o == INTRODUCED],
                        prefix=base.prefix)
                    to_pack, pack_origins = list(result.findings), list(origins)
                    if not merge_pre_existing_packs():
                        to_pack, pack_origins, report_rows = _split_report_rows(
                            result.findings, origins, repo_cfg, tree, mirror, out,
                            {"repo": repo_cfg.name, "run_id": run_id, "before": range_start, "after": after})
                    packs = emit_packs_from_findings(
                        to_pack,
                        output_dir=out,
                        repo_path=mirror,
                        code_root=tree,
                        kind="diff_audit",
                        run_id=run_id,
                        directly_changed=sorted(result.impact.directly_changed),
                        transitively_affected=sorted(result.impact.transitively_affected),
                        public_base_url=public_base_url(),
                        ingest_rag=do_rag,
                        diff_origins=pack_origins,
                    )
                    packs_ids.extend(p.work_item_id for p in packs)
            else:
                message = "empty diff — refreshed world pack only"
            if unreviewed and not not_audited:
                # Only files importing the change can be left here: a changed one makes it not audited.
                message = (f"audited; {len(unreviewed)} file(s) importing the change couldn't be reviewed "
                           f"(unreviewed_files)")
            if static_failed and not not_audited:
                # The model reviewed the change, but a scanner's silence is not a clean result: say so.
                message = "; ".join(x for x in (message or "audited", "static scan incomplete (static_failures)") if x)
            if static_warned and not not_audited:
                message = "; ".join((message or "audited",
                                     f"{len(static_warned)} scanner warning(s) to triage (static_warnings)"))
            if report_rows and not not_audited:
                kept = (f"{report_rows} pre-existing finding(s) kept as report rows ({REPORT_ROWS_LOG}), "
                        "left to the nightly scan")
                message = "; ".join((message or "audited", kept))
            if not_audited:
                findings_count = 0  # none were emitted
                by_origin, introduced_sev, pr_credit = {}, {}, {}
                report_rows = 0
                message = ("merge waiting for its batch review; the next poll audits it from the cache" if waiting
                           else "merge not audited; world pack left as the last audited run built it")
            else:
                # The world pack describes the merged code, read before the export goes.
                world = emit_world_model_packs(
                    output_dir=out,
                    run_id=run_id,
                    public_base_url=public_base_url(),
                    ingest_rag=do_rag,
                    include_ecosystem=False,
                    include_memory=False,
                    include_repos=True,
                    repos=[repo_cfg.name],
                    code_roots={repo_cfg.name: tree},
                )
                packs_ids.extend(p.work_item_id for p in world)
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)

    gc: dict[str, Any] = {}
    if not not_audited:
        record_merge_audit(out, {"repo": repo_cfg.name, "run_id": run_id, "before": range_start, "after": after,
                                 "findings": findings_count, "findings_by_origin": by_origin,
                                 "introduced_by_severity": introduced_sev,
                                 "pre_existing_report_rows": report_rows, **pr_credit})
        if after_audit is not None:
            gc = after_audit(out, repo_cfg.name, mirror=Path(mirror), git_dir=git_dir, sha=after or base.sha)
    return {
        "repo": repo_cfg.name,
        "ok": not not_audited,
        "audited": not not_audited,
        "error": not_audited,
        "run_id": run_id,
        "before": before,
        "after": after,
        "range_start": range_start,
        "pending_covered": covered and not not_audited,
        # Not audited yet, but waiting (not failing): its reviews are in these Message Batches (merge_state keeps
        # it pending without counting an attempt).
        "pending_batch": waiting,
        "fetch": fetch_info,
        "files_changed": files_changed,
        "findings": findings_count,
        "findings_by_origin": by_origin,
        "introduced_by_severity": introduced_sev,
        "pre_existing_report_rows": report_rows,
        "unreviewed_files": unreviewed,
        "static_failures": static_failed,
        # Files a scanner couldn't analyse: listed for triage; they don't make the audit incomplete.
        "static_warnings": static_warned,
        "agent_packs": packs_ids,
        "ingest_rag": do_rag,
        "message": message,
        "pack_gc": gc,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }


MERGE_AUDITS_LOG = "merge_audits.jsonl"
REPORT_ROWS_LOG = "merge_report_rows.jsonl"


def _rel_to(path: str, root: Path) -> str:
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return Path(os.path.normpath(path)).as_posix()


def _split_report_rows(findings: list[Any], origins: list[str], repo_cfg: Any, tree: Path, mirror: Path,
                       out: str | Path, run: dict[str, Any]) -> tuple[list[Any], list[str], int]:
    """The findings that become packs, their origins, and how many were kept as report rows instead
    (:func:`becomes_pack`). Each row holds the whole finding, so it can be made a pack later. Rows that can't be
    written become packs: a finding is never dropped. A nightly scope that can't be read keeps every finding a pack."""
    from auditor.config import RepoConfig
    from auditor.repo_scanner import scanned_paths

    try:
        # The merged tree as the nightly reads the mirror: same subpath and excludes.
        scope = scanned_paths(RepoConfig(name=repo_cfg.name, path=str(tree),
                                         subpath=str(getattr(repo_cfg, "subpath", "") or ""),
                                         exclude=tuple(getattr(repo_cfg, "exclude", ()) or ())))
    except (OSError, ValueError) as exc:
        logger.warning("nightly scope of %s unreadable; every finding becomes a pack: %s", repo_cfg.name, exc)
        return list(findings), list(origins), 0
    keep: list[tuple[Any, str]] = []
    rows: list[dict[str, Any]] = []
    for f, o in zip(findings, origins, strict=True):
        rel = _rel_to(f.file_path, mirror)
        if becomes_pack(o, f.severity, nightly_reads=rel in scope):
            keep.append((f, o))
        else:
            rows.append({**run, "origin": o, "file": rel, "line": f.line, "severity": f.severity, "class": f.type,
                         "title": f.title, "finding": asdict(f)})
    if rows:
        try:
            _append_report_rows(out, rows)
        except OSError as exc:
            logger.warning("could not keep %d report rows of %s; they become packs: %s", len(rows), run["run_id"], exc)
            return list(findings), list(origins), 0
    return [f for f, _ in keep], [o for _, o in keep], len(rows)


def _append_report_rows(output_dir: str | Path, rows: list[dict[str, Any]]) -> None:
    at = datetime.now(timezone.utc).isoformat()
    text = "".join(json.dumps({"at": at, **r}, sort_keys=True, default=str) + "\n" for r in rows)
    with (Path(output_dir) / REPORT_ROWS_LOG).open("a", encoding="utf-8") as fh:
        fh.write(text)


def record_merge_audit(output_dir: str | Path, row: dict[str, Any]) -> None:
    """Append one audited merge refresh to ``<output_dir>/merge_audits.jsonl`` (#617): the denominator of
    "introduced findings per merge", which packs alone can't give (a clean merge writes none). A refresh
    may cover several merges the debounce coalesced. A failed write is logged, never raised."""
    line = json.dumps({**row, "at": datetime.now(timezone.utc).isoformat()}, sort_keys=True)
    try:
        with (Path(output_dir) / MERGE_AUDITS_LOG).open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        logger.warning("could not record the merge audit of %s: %s", row.get("repo"), exc)


def refresh_and_record(
    event: MergeEvent,
    *,
    state_path: Path | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """:func:`run_merge_refresh` with the retry state kept (#288, :mod:`auditor.merge_state`): the refresh
    starts from the repo's pending unaudited merge and its last audited one, and its outcome is recorded.
    Audited, it becomes the last audited merge and clears the pending entry it covered. Not audited, or
    raising (the exception is recorded, then re-raised), its range stays pending for the poll to retry,
    unless it never learned its merge commit. A state that can't be read or written is logged and never
    stops the refresh."""
    from auditor import merge_state

    path = state_path or merge_state.merge_poll_state_path()
    try:
        pending = merge_state.pending_for(path, event.repo)
        audited_sha = merge_state.last_audited(path, event.repo)
    except OSError as exc:
        logger.warning("merge state %s unreadable; refreshing %s without it: %s", path, event.repo, exc)
        pending, audited_sha = None, ""
    progress: dict[str, Any] = {}
    try:
        result = run_merge_refresh(event, pending=pending, last_audited=audited_sha, progress=progress, **kwargs)
    except Exception as exc:
        _record(path, event.repo, audited=False, before=progress.get("before") or event.before,
                after=progress.get("after") or event.after, covered=None,
                error=f"{exc.__class__.__name__}: {exc}")
        raise
    audited = result.get("ok", True) is not False and result.get("audited", True) is not False
    result["retry_state"] = _record(
        path, str(result.get("repo") or event.repo), audited=audited,
        before=str(result.get("range_start") or result.get("before") or event.before or ""),
        after=str(result.get("after") or (event.after if not audited else "") or ""),
        covered=pending if result.get("pending_covered") else None,
        error=str(result.get("error") or ""),
        batch=[str(b) for b in result.get("pending_batch") or []] if not audited else None,
    )
    return result


def _record(path: Path, repo: str, **kwargs: Any) -> str:
    from auditor import merge_state

    try:
        outcome = merge_state.record_outcome(path, repo, **kwargs)
    except (OSError, merge_state.StateUnreadable) as exc:
        logger.error("could not record the merge refresh of %s in %s: %s", repo, path, exc)
        return f"not recorded: {exc}"[:300]
    logger.info("merge state for %s: %s", repo, outcome)
    return outcome


class MergeHookScheduler:
    """In-process debounce + serial worker for merge refresh jobs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: dict[str, MergeEvent] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._ready: deque[str] = deque()
        self._statuses: dict[str, MergeJobStatus] = {}
        self._history: deque[dict[str, Any]] = deque(maxlen=50)
        self._running_repo: str | None = None
        self._worker_thread: threading.Thread | None = None
        # When the last refresh finished; the global gap runs from here, across worker restarts.
        self._last_finished: float = 0.0
        # The retry state (#288); None is merge_state.merge_poll_state_path(), the file the poll keeps.
        self.state_path: Path | None = None
        # Run after each audited merge (run_merge_refresh's after_audit); the API sets pack GC's.
        self.after_audit: AfterAudit | None = None

    def status(self) -> dict[str, Any]:
        from auditor import merge_state

        unaudited = self._unaudited()  # a file read: not under the scheduler's lock
        with self._lock:
            return {
                "enabled": merge_hook_enabled(),
                "debounce_s": merge_debounce_s(),
                "global_gap_s": merge_global_gap_s(),
                "branch": merge_branch(),
                "running": self._running_repo,
                "pending": {
                    name: {
                        "before": ev.before,
                        "after": ev.after,
                        "source": ev.source,
                        "scheduled_for": (
                            self._statuses.get(name).scheduled_for
                            if self._statuses.get(name)
                            else None
                        ),
                    }
                    for name, ev in self._pending.items()
                },
                "ready": list(self._ready),
                "recent": list(self._history),
                "unaudited": unaudited,
                # Of those, the merges waiting on their batch review (under 24 h): waiting, not failing.
                "waiting_on_batch": sorted(r for r, e in unaudited.items() if merge_state.batch_waiting(e)),
            }

    def _unaudited(self) -> dict[str, Any]:
        """Merges a refresh couldn't audit, still pending a retry (#288)."""
        from auditor import merge_state

        path = self.state_path or merge_state.merge_poll_state_path()
        pending = merge_state.load_state(path).get("pending")
        return dict(pending) if isinstance(pending, dict) else {}

    def _retries_pending(self, event: MergeEvent) -> bool:
        """Whether *event* is the poll sending the repo's unaudited merge again. Told by its range, the one recorded
        as pending: a retry that comes through the API carries no other mark."""
        from auditor import merge_state

        try:
            entry = merge_state.pending_for(self.state_path or merge_state.merge_poll_state_path(), event.repo.strip())
        except OSError as exc:
            logger.warning("merge state unreadable; %s queued as a new merge: %s", event.repo, exc)
            return False
        return bool(entry and event.after and str(entry.get("after") or "") == event.after
                    and str(entry.get("before") or "") == event.before)

    def enqueue(self, event: MergeEvent) -> dict[str, Any]:
        if not merge_hook_enabled() and not event.force:
            return {"accepted": False, "reason": "merge hook disabled", "repo": event.repo}

        repo = event.repo.strip()
        if not repo:
            return {"accepted": False, "reason": "empty repo", "repo": repo}

        delay = 0 if event.force else merge_debounce_s()
        is_retry = self._retries_pending(event)  # a file read: not under the scheduler's lock
        with self._lock:
            existing = self._pending.get(repo)
            if existing is not None and is_retry and not existing.retry:
                # The queued merge covers the pending one itself (run_merge_refresh). Coalesced as the latest push,
                # the retry would move ``after`` back to the older merge, and the queued one would never be audited.
                merged = replace(existing, force=existing.force or event.force,
                                 sync_mirror=existing.sync_mirror and event.sync_mirror)
            else:
                merged = existing.coalesce(event) if existing else event
                merged.retry = is_retry  # beside a queued push it is that push; beside an older retry, the newer one
            merged.repo = repo
            self._pending[repo] = merged
            run_at = time.time() + delay
            self._statuses[repo] = MergeJobStatus(
                repo=repo,
                state="pending",
                before=merged.before,
                after=merged.after,
                scheduled_for=run_at,
            )
            old = self._timers.pop(repo, None)
            if old is not None:
                old.cancel()
            if delay > 0 and repo in self._ready:
                # A new push restarts the quiet window even if the repo was
                # already armed and waiting behind the global gap.
                self._ready.remove(repo)
            if delay <= 0:
                self._arm_ready(repo)
            else:
                timer = threading.Timer(delay, self._on_debounce_fire, args=(repo,))
                # The callback gets its own Timer, so a stale one that fired while this lock
                # was held can tell it has been replaced.
                timer.args = (repo, timer)
                timer.daemon = True
                self._timers[repo] = timer
                timer.start()

        return {
            "accepted": True,
            "repo": repo,
            "debounced_s": delay,
            "coalesced": existing is not None,
            "before": merged.before,
            "after": merged.after,
            "scheduled_for": datetime.fromtimestamp(run_at, tz=timezone.utc).isoformat(),
        }

    def wait_idle(self, timeout: float | None = None, poll_s: float = 0.5) -> bool:
        """Block until no jobs are pending, ready, or running.

        Short-lived CLI processes must call this: timers and the worker are
        daemon threads and die with the interpreter.
        """
        deadline = None if timeout is None else time.time() + timeout
        while True:
            with self._lock:
                worker = self._worker_thread
                busy = bool(self._pending or self._ready or (worker and worker.is_alive()))
            if not busy:
                return True
            if deadline is not None and time.time() >= deadline:
                return False
            time.sleep(poll_s)

    def _on_debounce_fire(self, repo: str, timer: threading.Timer | None = None) -> None:
        with self._lock:
            if timer is not None and self._timers.get(repo) is not timer:
                # Cancelled too late: a newer push replaced this timer and restarted the window.
                return
            self._timers.pop(repo, None)
            if repo not in self._pending:
                return
            self._arm_ready(repo)

    def _arm_ready(self, repo: str) -> None:
        if repo not in self._ready:
            self._ready.append(repo)
        self._kick_worker()

    def _kick_worker(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        t = threading.Thread(target=self._worker_loop, name="merge-hook-worker", daemon=True)
        self._worker_thread = t
        t.start()

    def _worker_loop(self) -> None:
        gap = merge_global_gap_s()
        while True:
            with self._lock:
                if not self._ready:
                    self._running_repo = None
                    self._worker_thread = None
                    return
                # The gap counts from the last refresh, even one run by an earlier worker that
                # exited because the queue was briefly empty.
                wait = (self._last_finished + gap - time.time()) if gap > 0 and self._last_finished else 0.0
            if wait > 0:
                time.sleep(wait)
                continue
            with self._lock:
                if not self._ready:
                    continue
                repo = self._ready.popleft()
                event = self._pending.pop(repo, None)
                self._timers.pop(repo, None)
                if event is None:
                    self._running_repo = None
                    continue
                self._running_repo = repo
                # The status of the job that runs here. A push during the run replaces
                # self._statuses[repo] with a new pending one, which this job must not touch.
                st = self._statuses.get(repo) or MergeJobStatus(repo=repo, state="running")
                st.state = "running"
                st.started_at = time.time()
                st.before = event.before
                st.after = event.after
                self._statuses[repo] = st

            try:
                result = refresh_and_record(event, state_path=self.state_path, sync_mirror=event.sync_mirror,
                                            after_audit=self.after_audit)
                with self._lock:
                    ok = result.get("ok", True) is not False
                    waiting = not ok and bool(result.get("pending_batch"))
                    st.state = "done" if ok else PENDING_BATCH if waiting else "error"
                    st.finished_at = time.time()
                    st.result = result
                    if not ok:
                        st.error = str(result.get("error") or "merge refresh not ok")[:500]
                    self._history.appendleft({"repo": repo, **result, "ok": ok, "state": st.state})
                if waiting:
                    logger.info("merge refresh for %s waiting on its batch review: %s", repo, result.get("error"))
                elif result.get("ok", True) is False:
                    # Not "findings=0": nothing was audited, and the log must not read as a clean merge.
                    logger.warning("merge refresh for %s NOT AUDITED: %s", repo, result.get("error") or "unknown")
                else:
                    logger.info(
                        "merge refresh done for %s: findings=%s packs=%s",
                        repo,
                        result.get("findings"),
                        len(result.get("agent_packs") or []),
                    )
            except Exception as exc:
                logger.exception("merge refresh failed for %s", repo)
                with self._lock:
                    st.state = "error"
                    st.finished_at = time.time()
                    st.error = str(exc)[:500]
                    self._history.appendleft(
                        {
                            "repo": repo,
                            "ok": False,
                            "error": st.error,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )

            with self._lock:
                self._last_finished = time.time()
                self._running_repo = None


_SCHEDULER: MergeHookScheduler | None = None
_SCHEDULER_LOCK = threading.Lock()


def get_scheduler() -> MergeHookScheduler:
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is None:
            _SCHEDULER = MergeHookScheduler()
        return _SCHEDULER
