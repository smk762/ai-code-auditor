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
import logging
import os
import re
import subprocess
import tarfile
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auditor.config import _bool_env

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
    state: str  # pending | running | done | error | skipped
    before: str = ""
    after: str = ""
    scheduled_for: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    error: str = ""
    result: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_github_signature(body: bytes, signature_header: str | None, secret: str) -> bool:
    """Validate ``X-Hub-Signature-256`` against *secret*. Fails closed: with no secret nothing
    verifies (the webhook route then asks for the API token instead, without calling this)."""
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


def run_merge_refresh(
    event: MergeEvent,
    *,
    output_dir: str | None = None,
    sync_mirror: bool = True,
    ingest_rag: bool | None = None,
) -> dict[str, Any]:
    """Diff-audit one repo's merge range and emit packs (+ optional RAG).

    The mirror is never written (#285): in the audit-api container it is mounted read-only, and only the
    nightly ``rest-run`` syncs it on the host. Instead the merge branch is fetched into the cache repo
    ``validate_patch`` uses (:func:`auditor.validate_base.resolve_base`, which borrows the mirror's
    objects), the range is diffed there, and the merged code is read from an export of the merge commit:
    the audit (whose units keep their mirror paths, so prompts and the review cache see the same path as
    the nightly scan) and the repo's world pack. *sync_mirror* (the name the API and CLI still use) turns
    that fetch on; off, the range must already be in the mirror.

    Without a ``before`` the range starts at the mirror's tip (what the nightly audit last saw). A
    ``before`` that isn't an ancestor of the merge (a force-push, a rewrite) is not where it started, and
    the range falls back to ``after~1``, recorded in ``fetch``.

    A merge that couldn't be fetched, found, placed or diffed, or with a changed file the model couldn't
    review (a spent budget, a backend down, a cache-only miss), is reported as not audited (``ok`` False,
    with the reason, no packs emitted), never as a clean ``findings=0``; its world pack is left as the
    last audited run built it. Importers of the change the model couldn't review are listed in
    ``unreviewed_files``."""
    import shutil
    import tempfile

    from auditor.agent_pack import (
        emit_packs_from_findings,
        emit_world_model_packs,
        pack_rag_ingest_enabled,
    )
    from auditor.config import load_ecosystem_config
    from auditor.diff_auditor import get_diff_between_refs, run_diff_audit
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

    if not not_audited:
        if before == _ZERO_SHA:
            start, label = "", "before"  # a new branch: audit the merge commit itself
        elif before:
            start, label = before, "before"
        else:
            # No SHAs: start at what the nightly audit last saw.
            start, label = _git_rev(mirror, "HEAD"), "mirror_tip"
            if not start:
                # Without it the range falls back to after~1, narrower than a multi-commit merge: say so.
                fetch_info["mirror_tip_error"] = "mirror HEAD unreadable; merge range falls back to after~1"
                logger.warning("mirror HEAD of %s unreadable; merge range falls back to after~1", repo_cfg.name)
        before = ""
        # A short or upper-case sha names the same commit: compare commits, not strings.
        start = (_git_rev(mirror, start, git_dir=git_dir) or start) if start else ""
        if start and start == after:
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

    diff_text = ""
    if not not_audited:
        try:
            diff_text = get_diff_between_refs(git_dir, before, after, relative=base.prefix.rstrip("/"))
        except RuntimeError as exc:
            # Not an empty diff: the merge was never audited, and the result must say so.
            not_audited = f"diff failed: {str(exc)[:500] or exc.__class__.__name__}"
            logger.warning("merge diff failed for %s (%s..%s): %s", repo_cfg.name, before, after, exc)

    findings_count = 0
    unreviewed: list[str] = []
    packs_ids: list[str] = []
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
            if diff_text.strip():
                audit_cfg = copy.copy(repo_cfg)
                audit_cfg.path = str(tree)
                audit_cfg.provider = "local"
                audit_cfg.subpath = ""
                result = run_diff_audit(audit_cfg, diff_text, path_root=mirror)
                files_changed = len(result.impact.directly_changed)
                findings_count = len(result.findings)
                unreviewed = sorted(result.unreviewed_files)
                # Judged on the changed files alone: their importers are mostly cached reviews, which
                # would make a merge whose own code went unreviewed look audited.
                changed = {str(mirror / p) for p in result.impact.directly_changed}
                changed_with_units = changed & {u.file_path for u in result.units_analyzed}
                blind = sorted(changed_with_units & set(unreviewed))
                reviewed = {u.file_path for u in result.units_analyzed} - set(unreviewed)
                if blind:
                    # Silence about code the model never saw is not a clean merge (a blind scan). Its
                    # other findings wait for a full audit rather than stand in for one.
                    not_audited = (f"the model couldn't review {len(blind)} of the {len(changed_with_units)} "
                                   f"changed file(s) with code to review; no packs emitted")
                elif result.units_analyzed and not reviewed:
                    # No changed file had a unit (an import line, say) and every importer went unreviewed.
                    not_audited = (f"the model reviewed none of the {len(unreviewed)} file(s) the change "
                                   f"affects; no packs emitted")
                else:
                    packs = emit_packs_from_findings(
                        result.findings,
                        output_dir=out,
                        repo_path=mirror,
                        code_root=tree,
                        kind="diff_audit",
                        run_id=run_id,
                        directly_changed=sorted(result.impact.directly_changed),
                        transitively_affected=sorted(result.impact.transitively_affected),
                        public_base_url=public_base_url(),
                        ingest_rag=do_rag,
                    )
                    packs_ids.extend(p.work_item_id for p in packs)
            else:
                message = "empty diff — refreshed world pack only"
            if unreviewed and not not_audited:
                # Only files importing the change can be left here: a changed one makes it not audited.
                message = (f"audited; {len(unreviewed)} file(s) importing the change couldn't be reviewed "
                           f"(unreviewed_files)")
            if not_audited:
                findings_count = 0  # none were emitted
                message = "merge not audited; world pack left as the last audited run built it"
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

    return {
        "repo": repo_cfg.name,
        "ok": not not_audited,
        "audited": not not_audited,
        "error": not_audited,
        "run_id": run_id,
        "before": before,
        "after": after,
        "fetch": fetch_info,
        "files_changed": files_changed,
        "findings": findings_count,
        "unreviewed_files": unreviewed,
        "agent_packs": packs_ids,
        "ingest_rag": do_rag,
        "message": message,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }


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

    def status(self) -> dict[str, Any]:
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
            }

    def enqueue(self, event: MergeEvent) -> dict[str, Any]:
        if not merge_hook_enabled() and not event.force:
            return {"accepted": False, "reason": "merge hook disabled", "repo": event.repo}

        repo = event.repo.strip()
        if not repo:
            return {"accepted": False, "reason": "empty repo", "repo": repo}

        delay = 0 if event.force else merge_debounce_s()
        with self._lock:
            existing = self._pending.get(repo)
            merged = existing.coalesce(event) if existing else event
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
        st = self._statuses.get(repo)
        if st:
            st.state = "pending"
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
                result = run_merge_refresh(event, sync_mirror=event.sync_mirror)
                with self._lock:
                    ok = result.get("ok", True) is not False
                    st.state = "done" if ok else "error"
                    st.finished_at = time.time()
                    st.result = result
                    if not ok:
                        st.error = str(result.get("error") or "merge refresh not ok")[:500]
                    self._history.appendleft({"repo": repo, **result, "ok": ok})
                if result.get("ok", True) is False:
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
