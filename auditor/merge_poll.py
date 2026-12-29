"""Hourly GitHub API poll for ``dev`` tip changes → merge-refresh queue.

Outbound-only: no inbound webhook / LAN exposure required. Compares each
configured mirror's remote branch tip to a local state file and enqueues a
lightweight merge refresh when the SHA moves.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

from argus_cortex.limits import TooLarge, read_response

from auditor import http_credential, http_open
from auditor.config import _bool_env
from auditor.github_auth import github_token  # callers import it from here too
from auditor.merge_state import (  # callers import the state helpers from here too
    StateUnreadable,
    attempts_of,
    batch_waiting,
    get_entry,
    load_state,
    merge_poll_state_path,
    merge_retry_max,
    save_state,
    state_lock,
)

logger = logging.getLogger(__name__)

# scp-like remote: [user@]host:path (no scheme)
_SCP_REMOTE = re.compile(r"^(?:[^@/:]+@)?(?P<host>[^@/:]+):(?P<path>.+)$")
_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_SLUG_PART = re.compile(r"^[A-Za-z0-9_.-]+$")
MAX_GITHUB_REF_BYTES = 1 * 1024 * 1024


def merge_poll_enabled() -> bool:
    return _bool_env("AI_AUDIT_MERGE_POLL_ENABLED", True)


def parse_github_slug(url: str) -> str | None:
    """Return ``owner/repo`` from a GitHub remote URL, or None."""
    raw = (url or "").strip()
    if not raw:
        return None
    # The host must be GitHub exactly: notgithub.com, github.com.evil.example or
    # user:github.com@other.host would otherwise name a real GitHub repo.
    if "://" in raw:
        try:
            parsed = urlparse(raw)
            host, path = (parsed.hostname or "").lower(), parsed.path
        except ValueError:
            return None
    else:
        m = _SCP_REMOTE.match(raw)
        if not m:
            return None
        host, path = m.group("host").lower(), m.group("path")
    if host not in _GITHUB_HOSTS:
        return None
    parts = [p for p in path.strip("/").split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1].removesuffix(".git")
    if not all(_SLUG_PART.match(x) and x not in (".", "..") for x in (owner, repo)):
        return None
    return f"{owner}/{repo}"


@dataclass
class PollResult:
    polled_at: str
    branch: str
    checked: int = 0
    changed: list[str] = field(default_factory=list)
    changes: list[dict[str, str]] = field(default_factory=list)  # repo/before/after
    unchanged: list[str] = field(default_factory=list)
    baselined: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    queued: list[dict[str, Any]] = field(default_factory=list)
    # Merges a refresh couldn't audit (#288): retried this poll, and every one still pending.
    retried: list[dict[str, Any]] = field(default_factory=list)
    unaudited: list[dict[str, Any]] = field(default_factory=list)
    # Dispatches not sent because the API's address would carry the token in the clear (also in errors): no later
    # poll sends them until a setting changes, so ``ai-audit merge-poll`` fails when nothing else got through.
    refused: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _github_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-code-auditor-merge-poll",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def fetch_branch_tip(slug: str, branch: str, *, token: str = "", timeout_s: float = 20.0) -> str:
    """Return the commit SHA at ``heads/<branch>`` via the GitHub REST API.

    If *branch* is missing (404), ``main`` then ``master`` are probed only to say why: another branch's
    tip is never returned for *branch*. A 404 with no token usually means a private repo — set
    ``GITHUB_TOKEN``.
    """
    # Without a token, do not probe main/master after a 404 — private repos
    # always 404 anonymously and would burn the 60 req/hr IP budget.
    candidates = [branch]
    if token:
        for alt in ("main", "master"):
            if alt not in candidates:
                candidates.append(alt)

    last_err = ""
    missing: list[str] = []
    for cand in candidates:
        # Encoded: a ``#``, ``?`` or ``%`` in a branch name would otherwise cut the path to another branch's ref.
        url = f"https://api.github.com/repos/{slug}/git/ref/heads/{quote(cand, safe='/')}"
        req = http_credential.request(url, bearer=token, headers=_github_headers(), method="GET")
        try:
            with http_open.urlopen(req, timeout=timeout_s) as resp:
                payload = json.loads(read_response(resp, MAX_GITHUB_REF_BYTES, deadline=timeout_s,
                                                   what="GitHub ref response").decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            # An HTTPError is an open response too: close it or every 404 probe leaks a socket, and cap the
            # read as the success path does.
            with exc:
                body = exc.read(MAX_GITHUB_REF_BYTES).decode("utf-8", "replace")[:200]
            last_err = f"GitHub {exc.code} for {slug}@{cand}: {body}"
            if exc.code == 404:
                missing.append(cand)
                continue
            raise RuntimeError(last_err) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"GitHub unreachable for {slug}@{cand}: {exc}") from exc
        except TooLarge:  # a ValueError too, but an oversized answer is told as what it is
            raise
        except ValueError as exc:
            raise RuntimeError(f"Malformed GitHub response for {slug}@{cand}: {exc}") from exc

        # an exact ref or nothing: a list (prefix matches) or another branch's ref is this branch missing
        if not isinstance(payload, dict) or payload.get("ref", f"refs/heads/{cand}") != f"refs/heads/{cand}":
            last_err = f"GitHub 404 for {slug}@{cand}: no ref named exactly refs/heads/{cand}"
            missing.append(cand)
            continue
        obj = payload.get("object")
        sha = str((obj or {}).get("sha") or "").strip() if isinstance(obj, dict) else ""
        if sha and cand != branch:
            # The repo is visible but has no *branch*: another branch's tip would describe different code.
            raise RuntimeError(f"GitHub 404 for {slug}@{branch}: the repo has {cand} but no {branch} branch; "
                               f"not substituting {cand}'s tip")
        if sha:
            return sha
        last_err = f"No SHA in GitHub ref response for {slug}@{cand}"

    hint = ""
    if not token and "404" in last_err:
        hint = " (set GITHUB_TOKEN if the repo is private)"
    elif len(missing) > 1 and missing == candidates:
        # Every name 404'd: the repo itself is invisible to this token far more often than all three are missing.
        raise RuntimeError(f"GitHub 404 for {slug} on {', '.join(missing)}: GITHUB_TOKEN can't see the repo "
                           "(private and not granted to the token?) or none of those branches exist")
    raise RuntimeError((last_err or f"no tip for {slug}") + hint)


def list_poll_targets(
    mirrors_path: str | Path | None = None,
) -> list[tuple[str, str]]:
    """Return ``[(name, owner/repo), ...]`` from mirrors config."""
    from conductor.mirrors import load_mirrors_config

    cfg = load_mirrors_config(mirrors_path)
    out: list[tuple[str, str]] = []
    for item in cfg.get("mirrors") or []:
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if not name or not url:
            continue
        slug = parse_github_slug(url)
        if not slug:
            logger.warning("skip %s: not a GitHub URL (%s)", name, url)
            continue
        out.append((name, slug))
    return out


def poll_dev_tips(
    *,
    branch: str | None = None,
    mirrors_path: str | Path | None = None,
    state_path: Path | None = None,
    enqueue: bool = True,
    baseline_only: bool = False,
    force_queue: bool = True,
    token: str | None = None,
    dispatch: Callable[[Any], dict[str, Any]] | None = None,
) -> PollResult:
    """Poll each mirror's remote branch tip; enqueue merge refresh on SHA change.

    With ``enqueue=False`` (and not ``baseline_only``) the poll only reports: a change keeps
    its previous SHA in state, so a later enqueuing poll still queues it.

    First sighting of a repo only baselines the SHA (no refresh) unless
    ``baseline_only`` is already implied — avoids a stampede on first install.

    *dispatch* receives each :class:`MergeEvent` (default: the in-process
    scheduler's ``enqueue``). When dispatch raises or does not accept the
    event, the previous SHA is kept in state so the change is retried on the
    next poll instead of being silently dropped.

    A merge a refresh couldn't audit is kept in state as ``pending`` (#288, :mod:`auditor.merge_state`).
    A queued change for the repo covers it (the worker starts the range at the pending ``before``);
    otherwise the poll dispatches the pending range again while its ``attempts`` is below
    :func:`merge_retry_max`, listed in ``retried``. Every pending merge is listed in ``unaudited``.
    """
    from auditor.merge_hook import MergeEvent, get_scheduler, merge_branch, merge_hook_enabled

    br = (branch or merge_branch()).strip() or "dev"
    path = state_path or merge_poll_state_path()
    reset_error: dict[str, str] | None = None
    try:
        state = load_state(path, strict=True)
    except StateUnreadable as exc:
        # Keep the unreadable file for a human (a failed rename raises: the poll fails, state untouched),
        # and start fresh. Tips are re-baselined, so merges since the last good poll aren't audited: say so.
        aside = _set_aside(path)
        logger.error("merge poll state unreadable (%s); kept as %s. Repos are re-baselined, so merges since "
                     "the last good poll are not audited", exc, aside.name)
        state = {"repos": {}, "updated_at": ""}
        reset_error = {"repo": "*", "error": f"state unreadable, kept as {aside.name}; repos re-baselined "
                                             f"(merges since the last good poll are not audited): {exc}"[:400]}
    repos_state: dict[str, Any] = dict(state.get("repos") or {})
    tok = token if token is not None else github_token()

    result = PollResult(
        polled_at=datetime.now(timezone.utc).isoformat(),
        branch=br,
    )
    if reset_error:
        result.errors.append(reset_error)

    if not merge_poll_enabled():
        result.errors.append({"repo": "*", "error": "merge poll disabled"})
        return result

    targets = list_poll_targets(mirrors_path)
    for name, slug in targets:
        result.checked += 1
        try:
            tip = fetch_branch_tip(slug, br, token=tok)
        except Exception as exc:  # one repo's poll failure must not stop the others
            logger.warning("poll failed for %s (%s): %s", name, slug, exc, exc_info=True)
            result.errors.append({"repo": name, "error": str(exc)[:400]})
            # Kept on the repo's entry (its last good sha stays) so the watchdog sees how long it has failed (#364).
            prev = repos_state.get(name) or {}
            repos_state[name] = {**prev, "slug": slug, "error": str(exc)[:400], "checked_at": result.polled_at,
                                 "failing_since": prev.get("failing_since") or result.polled_at}
            time.sleep(0.05)
            continue

        prev = repos_state.get(name) or {}
        prev_sha = str(prev.get("sha") or "").strip()
        prev_branch = str(prev.get("branch") or "").strip()
        if prev_branch and prev_branch != br:
            # A SHA from another branch is no "before" for this one: baseline afresh.
            prev_sha = ""
        recorded_sha = tip
        change_accepted = False  # this repo's change was queued tonight: its pending range rides along

        if not prev_sha:
            result.baselined.append(name)
        elif prev_sha == tip:
            result.unchanged.append(name)
        else:
            result.changed.append(name)
            result.changes.append({"repo": name, "before": prev_sha, "after": tip})
            if not baseline_only and not enqueue:
                # Report-only: a later poll that does enqueue must still see this change.
                recorded_sha = prev_sha
            elif not baseline_only:
                if dispatch is None and not merge_hook_enabled():
                    result.errors.append(
                        {"repo": name, "error": "merge hook disabled; not queued"}
                    )
                    recorded_sha = prev_sha
                else:
                    event = MergeEvent(
                        repo=name,
                        before=prev_sha,
                        after=tip,
                        ref=f"refs/heads/{br}",
                        source="poll",
                        force=force_queue,
                    )
                    try:
                        # Resolved here, not before the try: a scheduler that fails to start must keep the old
                        # sha like any failed dispatch, not abort the poll before the state is saved.
                        send = dispatch or get_scheduler().enqueue
                        queued = send(event)
                    except Exception as exc:  # keeps the old sha, so the merge is retried next poll
                        logger.warning("dispatch failed for %s: %s", name, exc, exc_info=True)
                        _dispatch_failed(result, name, exc)
                        recorded_sha = prev_sha
                    else:
                        # A custom dispatch may return None or a bool: anything but an accepting
                        # dict is "not accepted", never an AttributeError that skips save_state.
                        accepted = isinstance(queued, dict) and bool(queued.get("accepted"))
                        if not isinstance(queued, dict):
                            queued = {"accepted": accepted, "repo": name}
                        elif not queued.get("repo"):
                            queued = {**queued, "repo": name}
                        result.queued.append(queued)
                        change_accepted = accepted
                        if not accepted:
                            recorded_sha = prev_sha

        pending = get_entry(state, "pending", name)
        if pending is not None:
            result.unaudited.append({"repo": name, **pending})
        if pending is not None and enqueue and not baseline_only and not change_accepted:
            _retry_pending(name, pending, br, result, dispatch=dispatch, force_queue=force_queue)

        repos_state[name] = {
            "slug": slug,
            "sha": recorded_sha,
            "branch": br,
            "checked_at": result.polled_at,
        }
        time.sleep(0.05)

    _save_repos(path, state, repos_state, br)
    logger.info(
        "merge poll: checked=%d changed=%d baselined=%d errors=%d queued=%d",
        result.checked,
        len(result.changed),
        len(result.baselined),
        len(result.errors),
        len(result.queued),
    )
    return result


def _dispatch_failed(result: PollResult, name: str, exc: Exception, *, prefix: str = "") -> None:
    result.errors.append({"repo": name, "error": f"{prefix}{str(exc)[:400]}"})
    if isinstance(exc, http_credential.CredentialRefused):
        result.refused.append({"repo": name, "error": str(exc)[:400]})


def _set_aside(path: Path) -> Path:
    aside = path.with_name(f"{path.name}.corrupt-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}")
    path.replace(aside)
    return aside


def _save_repos(path: Path, snapshot: dict[str, Any], repos_state: dict[str, Any], branch: str) -> None:
    """Write the poll's own keys (``repos``, ``branch``) into the state as it is on disk now, under the lock:
    the merge worker (here or in the API container) records ``pending`` and ``audited`` in the same file
    while the poll runs, and saving the snapshot read at the start would undo them."""
    with state_lock(path):
        try:
            disk = load_state(path, strict=True)
        except StateUnreadable as exc:
            aside = _set_aside(path)
            logger.error("merge poll state unreadable at save (%s); kept as %s, saved from this poll's copy",
                         exc, aside.name)
            disk = dict(snapshot)
        disk["repos"] = repos_state
        disk["branch"] = branch
        save_state(path, disk)


def _retry_pending(
    name: str,
    pending: dict[str, Any],
    branch: str,
    result: PollResult,
    *,
    dispatch: Callable[[Any], dict[str, Any]] | None,
    force_queue: bool,
) -> None:
    """Dispatch *name*'s unaudited merge again while it has attempts left."""
    from auditor.merge_hook import MergeEvent, get_scheduler, merge_hook_enabled

    before = str(pending.get("before") or "")
    after = str(pending.get("after") or "")
    attempts = attempts_of(pending)
    limit = merge_retry_max()
    if not after:
        return  # never recorded (merge_state.record_outcome): nothing to name
    waiting = batch_waiting(pending)
    if attempts >= limit and not waiting:  # a merge waiting on its batch is collected whatever its count
        logger.warning("merge %s of %s not audited after %d attempt(s); left for the nightly audit",
                       after[:12], name, attempts)
        return
    if dispatch is None and not merge_hook_enabled():
        result.errors.append({"repo": name, "error": "merge hook disabled; unaudited merge not retried"})
        return
    send = dispatch or get_scheduler().enqueue
    event = MergeEvent(repo=name, before=before, after=after, ref=f"refs/heads/{branch}",
                       source="poll-retry", force=force_queue)
    entry: dict[str, Any] = {"repo": name, "before": before, "after": after,
                             "attempt": attempts if waiting else attempts + 1, "of": limit}
    if waiting:
        # Collecting its batch review: the retry finds the reviews cached once the batch has ended, and a
        # retry that finds it still running waits again without counting an attempt.
        entry["waiting_on_batch"] = list((pending.get("batch") or {}).get("ids") or [])
    try:
        queued = send(event)
    except Exception as exc:  # the entry stays pending, so the next poll retries it
        logger.warning("retry dispatch failed for %s: %s", name, exc, exc_info=True)
        _dispatch_failed(result, name, exc, prefix="retry: ")
        return
    entry["accepted"] = isinstance(queued, dict) and bool(queued.get("accepted"))
    result.retried.append(entry)
