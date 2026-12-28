"""The size of every PR a pack-loop or CI session worked on, cached from GitHub for the cost report's size bands.

The cost report (:mod:`auditor.cost_efficiency`) is built from local files only, so it reads sizes from
``<output_dir>/pr_sizes.json`` and never asks GitHub itself. :func:`refresh`, in the nightly pipeline before the
report, sizes the PRs the run logs name in the report's window (``pr_url`` of a pack-loop run, ``url`` of a CI
run) that aren't cached yet, and sizes an open one again, since it can still change. A merged or closed PR is
sized once. One GitHub won't size is cached ``unsized`` (no ``added``) and tried again after
:data:`RETRY_AFTER`. Read-only on GitHub, with the API's read token.

Each entry is :meth:`auditor.diff_size.Size.as_dict` plus the PR's ``state`` and ``head`` and ``sized_at``. The
size is the PR's own hand-written lines; its stack parent is any PR of the repo (open, merged or closed) whose head
is one of its commits, so a session is credited with the lines it wrote, not its parent's (:mod:`auditor.diff_size`).
A PR opened into this PR's branch (a review fix merged into it) or from it (an older PR on the same branch) is no
parent: its lines are this PR's own.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import diff_size
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

NAME = "pr_sizes.json"
# The cost report's window (cost_efficiency.DEFAULT_DAYS, which imports this module: a test keeps them equal).
WINDOW_DAYS = 30
MAX_PER_RUN = 400  # PRs sized in one run: a first run over a 30-day window is ~750, so two nights backfill it
# Stack parents: the repo's PRs newest first, back to this long before the window's start (a parent is opened
# before its child, usually within days), and never more than this many pages of 100.
CANDIDATE_MARGIN = timedelta(days=14)
CANDIDATE_PAGES = 60
# Failures in a row that stop a run: GitHub refusing every read (a 403 rate limit looks like a 403 permission).
STOP_AFTER = 5
# A PR GitHub wouldn't size (gone, or a repo the token can't read) is cached as ``unsized`` and tried again only
# after this long: retried every night, the oldest few would fill every run's STOP_AFTER and starve the rest.
RETRY_AFTER = timedelta(days=7)
_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)$")


def parse_url(url: str) -> tuple[str, int] | None:
    """``(owner/name, number)`` of a GitHub PR URL, or None."""
    m = _URL_RE.match((url or "").strip())
    return (m.group(1), int(m.group(2))) if m else None


def load(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """The cache: PR URL -> entry. Empty when there is none or it can't be read."""
    try:
        data = json.loads((Path(output_dir) / NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def session_urls(loop_runs: Iterable[Mapping[str, Any]], ci_runs: Iterable[Mapping[str, Any]], *,
                 since: datetime) -> list[str]:
    """The PR URLs the run logs name for sessions started at or after *since*, oldest first."""
    seen: dict[str, None] = {}
    rows = [(str(r.get("started_at") or ""), str(r.get("pr_url") or "")) for r in loop_runs if not r.get("preflight")]
    rows += [(str(r.get("started_at") or ""), str(r.get("url") or "")) for r in ci_runs]
    cut = since.isoformat(timespec="seconds")
    for at, url in sorted(rows):
        if url and at[:19] >= cut[:19] and parse_url(url):
            seen.setdefault(url, None)
    return list(seen)


def due(urls: Iterable[str], cache: Mapping[str, Mapping[str, Any]], *, now: datetime | None = None) -> list[str]:
    """The URLs to size: not cached, cached while still open, or left unsized more than :data:`RETRY_AFTER` ago."""
    now = now or datetime.now(UTC)

    def stale(entry: Mapping[str, Any]) -> bool:
        try:
            at = datetime.fromisoformat(str(entry.get("sized_at") or ""))
        except ValueError:
            return True
        return now - (at if at.tzinfo else at.replace(tzinfo=UTC)) >= RETRY_AFTER

    return [u for u in urls if u not in cache or str(cache[u].get("state") or "") == "open"
            or (str(cache[u].get("state") or "") == "unsized" and stale(cache[u]))]


class Refused(LookupError):
    """GitHub refused the token, rate-limited it or can't be reached: every later read would fail the same way. A
    403 is one PR's failure (a repo the token can't read), and only a run of them stops the run."""


def _hub_get(hub: Any) -> diff_size.Get:
    def get(path: str) -> Any:
        status, body = hub.get(path)
        if status in (0, 401, 429):
            raise Refused(f"GET {path.split('?')[0]}: {status or 'unreachable'}")
        if status != 200:
            raise LookupError(f"GET {path.split('?')[0]}: {status}")
        return body
    return get


Candidate = tuple[str, str, str]  # head sha, head ref, base ref


def candidates(get: diff_size.Get, repo: str, *, since: datetime) -> dict[int, Candidate]:
    """Every PR of *repo* opened since *since* (and the page that reaches past it), newest first."""
    out: dict[int, Candidate] = {}
    # GitHub's created_at values are UTC; make the caller's cutoff comparable even
    # when it is timezone-aware in another zone (or a naive UTC value).
    cut = (since.replace(tzinfo=UTC) if since.tzinfo is None else since).astimezone(UTC).isoformat(
        timespec="seconds")[:19]
    for page in range(1, CANDIDATE_PAGES + 1):
        got = get(f"/repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&page={page}") or []
        if not isinstance(got, list):
            break
        for p in got:
            if p.get("number"):
                out[int(p["number"])] = (str((p.get("head") or {}).get("sha") or ""),
                                         str((p.get("head") or {}).get("ref") or ""),
                                         str((p.get("base") or {}).get("ref") or ""))
        if len(got) < 100 or min(str(p.get("created_at") or "")[:19] for p in got) < cut:
            break
    return out


def parents_of(pr: Mapping[str, Any], cands: Mapping[int, Candidate]) -> dict[int, str]:
    """*cands* as :func:`auditor.diff_size.parent` takes them, less those opened into or from *pr*'s branch."""
    ref = str((pr.get("head") or {}).get("ref") or "")
    return {n: sha for n, (sha, head_ref, base_ref) in cands.items() if not ref or ref not in (head_ref, base_ref)}


def refresh(output_dir: str | Path, *, hub: Any = None, now: datetime | None = None,
            limit: int = MAX_PER_RUN) -> dict[str, Any]:
    """Size the due PRs of the cost report's window and write the cache. One PR's failure is counted and the rest
    go on."""
    from auditor import action_record, agent_usage

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    if hub is None:
        from auditor.merge_enforcement import GitHubReadHub

        hub = GitHubReadHub()
    get = _hub_get(hub)
    cache = load(out)
    since = now - timedelta(days=WINDOW_DAYS)
    urls = session_urls(agent_usage.load_loop_runs(out), action_record.load_ci_runs(out), since=since)
    todo = due(urls, cache, now=now)
    heads: dict[str, dict[int, Candidate]] = {}
    sized = failed = in_a_row = 0
    stopped = ""
    for url in todo[:limit]:
        repo, number = parse_url(url) or ("", 0)
        try:
            pr = get(f"/repos/{repo}/pulls/{number}")
            files = diff_size.pages(get, f"/repos/{repo}/pulls/{number}/files")
            if repo not in heads:
                heads[repo] = candidates(get, repo, since=since - CANDIDATE_MARGIN)
            head = str((pr.get("head") or {}).get("sha") or "")
            size = diff_size.measure(get, repo, number, head, files, parents_of(pr, heads[repo]))
        except Refused as exc:  # no token, the hour's reads spent, or no GitHub: stop rather than fail every PR left
            stopped = str(exc)
            break
        except Exception as exc:  # one PR's failure is counted and the rest go on; sizes so far stay cached
            failed += 1
            in_a_row += 1
            # A payload or transport error is not the LookupError GitHub's status becomes: keep its traceback.
            if isinstance(exc, (LookupError, KeyError, TypeError, ValueError)):
                logger.info("pr sizes: %s not sized: %s", url, exc)
            else:
                logger.warning("pr sizes: %s not sized: %s", url, exc, exc_info=True)
            if not isinstance((cache.get(url) or {}).get("added"), int):  # an open PR keeps its last size
                cache[url] = {"state": "unsized", "error": str(exc)[:200],
                              "sized_at": now.isoformat(timespec="seconds")}
            if in_a_row >= STOP_AFTER:
                stopped = f"{in_a_row} PRs in a row not sized, the last: {exc}"
                break
            continue
        in_a_row = 0
        cache[url] = {**size.as_dict(), "state": str(pr.get("state") or ""), "head": head,
                      "sized_at": now.isoformat(timespec="seconds")}
        sized += 1
    atomic_write_text(out / NAME, json.dumps(cache, sort_keys=True) + "\n")
    return {"named": len(urls), "due": len(todo), "sized": sized, "failed": failed,
            "left": len(todo) - sized - failed, "cached": len(cache), **({"stopped": stopped} if stopped else {})}


def refresh_quietly(output_dir: str | Path) -> dict[str, Any]:
    """Pipeline step before the cost report: never fail the caller over a size."""
    try:
        return refresh(output_dir)
    except Exception as exc:  # pipeline step: never fail the caller over a size
        logger.warning("pr sizes refresh failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
