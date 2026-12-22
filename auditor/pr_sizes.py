"""The size of every PR a pack-loop or CI session worked on, cached from GitHub for the cost report's size bands.

The cost report (:mod:`auditor.cost_efficiency`) is built from local files only, so it reads sizes from
``<output_dir>/pr_sizes.json`` and never asks GitHub itself. :func:`refresh`, in the nightly pipeline before the
report, sizes the PRs the run logs name in the report's window (``pr_url`` of a pack-loop run, ``url`` of a CI
run) that aren't cached yet, and sizes an open one again, since it can still change. A merged or closed PR is
sized once. Read-only on GitHub, with the API's read token.

Each entry is :meth:`auditor.diff_size.Size.as_dict` plus the PR's ``state`` and ``head`` and ``sized_at``. The
size is the PR's own hand-written lines; its stack parent is any PR of the repo (open, merged or closed) whose head
is one of its commits, so a session is credited with the lines it wrote, not its parent's (:mod:`auditor.diff_size`).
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
MAX_PER_RUN = 400  # PRs sized in one run: a first run over a 30-day window is ~750, so two nights backfill it
# Pages of 100 PRs read per repo for stack parents, newest first: a stack's parent is opened near its child.
CANDIDATE_PAGES = 10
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


def due(urls: Iterable[str], cache: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The URLs to size: not cached, or cached while still open."""
    return [u for u in urls if u not in cache or str(cache[u].get("state") or "") == "open"]


class Refused(LookupError):
    """GitHub refused the token or rate-limited it: every later read would fail the same way."""


def _hub_get(hub: Any) -> diff_size.Get:
    def get(path: str) -> Any:
        status, body = hub.get(path)
        if status in (401, 403, 429):
            raise Refused(f"GET {path.split('?')[0]}: {status}")
        if status != 200:
            raise LookupError(f"GET {path.split('?')[0]}: {status or 'unreachable'}")
        return body
    return get


def refresh(output_dir: str | Path, *, hub: Any = None, now: datetime | None = None,
            limit: int = MAX_PER_RUN) -> dict[str, Any]:
    """Size the due PRs of the cost report's window and write the cache. One PR's failure is counted and the rest
    go on."""
    from auditor import action_record, agent_usage
    from auditor.cost_efficiency import DEFAULT_DAYS

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    if hub is None:
        from auditor.merge_enforcement import GitHubReadHub

        hub = GitHubReadHub()
    get = _hub_get(hub)
    cache = load(out)
    urls = session_urls(agent_usage.load_loop_runs(out), action_record.load_ci_runs(out),
                        since=now - timedelta(days=DEFAULT_DAYS))
    todo = due(urls, cache)
    heads: dict[str, dict[int, str]] = {}
    sized = failed = 0
    stopped = ""
    for url in todo[:limit]:
        repo, number = parse_url(url) or ("", 0)
        try:
            pr = get(f"/repos/{repo}/pulls/{number}")
            files = diff_size.pages(get, f"/repos/{repo}/pulls/{number}/files")
            if repo not in heads:
                heads[repo] = {int(p["number"]): str((p.get("head") or {}).get("sha") or "")
                               for p in diff_size.pages(get, f"/repos/{repo}/pulls?state=all&sort=created"
                                                             f"&direction=desc", max_pages=CANDIDATE_PAGES)
                               if p.get("number")}
            head = str((pr.get("head") or {}).get("sha") or "")
            size = diff_size.measure(get, repo, number, head, files, heads[repo])
        except Refused as exc:  # no token, or the hour's reads spent: stop rather than fail every PR left
            stopped = str(exc)
            break
        except (LookupError, KeyError, TypeError, ValueError) as exc:
            failed += 1
            logger.info("pr sizes: %s not sized: %s", url, exc)
            continue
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
