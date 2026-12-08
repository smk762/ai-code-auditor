"""Is the merge route the only thing that merges into dev? A read-only check, and a nightly reconciliation (#546 task 5).

The merge route (``auditor/server_merge.py``) merges only what decide allows, but GitHub doesn't know that: any
identity with write access can still merge a PR into ``dev``. Closing that is the owner's job on GitHub
(docs/deployment.md, "Server-side merge"): a ruleset, or classic branch protection, on ``dev`` that lets only the
merge identity and the owner update it. Nothing here changes a GitHub setting. It reads, with the API's read token
(``github_auth.github_token``), never the merge identity's:

- :func:`check` (``ai-audit merge-enforcement check``): per suite repo, whether ``dev`` is protected and whether
  updates to it are restricted to named actors (a ruleset's "restrict updates" rule, or classic protection's push
  restrictions), and who those actors are where the token can see them. ``restricted`` is the only status that
  means the forge refuses an out-of-band merge; ``open`` means any writer can merge; ``unknown`` is anything the
  token couldn't read, never a pass.
- :func:`reconcile` (nightly, and ``ai-audit merge-enforcement reconcile``): every PR merged into ``dev`` in the
  last ``days`` days, set against the merge route's log by merge commit sha. A merge the log doesn't account for is
  listed: where ``dev`` isn't restricted, an out-of-band merge is at least caught the next morning. Its share of
  merges carried out by the route is the metric that judges the change. ``reports/merge_reconciliation.json``.

The watchdog reads the reconciliation (``watchdog.check_merges``): once the route has merged anything, a merge
into dev after that which it doesn't account for is a notice.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME = "merge_reconciliation.json"
CHECK_NAME = "merge_enforcement.json"
BRANCH = "dev"
DAYS = 14
MAX_PAGES = 5
API = "https://api.github.com"
RESTRICTED, OPEN, UNKNOWN = "restricted", "open", "unknown"


class ReadHub(Protocol):
    """GET on GitHub's REST API: ``(status, body)``; a status of 0 for a transport failure."""

    def get(self, path: str) -> tuple[int, Any]: ...


class GitHubReadHub:
    def __init__(self, token: str = "", api: str = API) -> None:
        from auditor.github_auth import github_token

        self._token = token or github_token()
        self.api = api

    def get(self, path: str) -> tuple[int, Any]:
        from urllib.parse import urlsplit

        from auditor import http_open

        url = self.api + path
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("the GitHub API base must be http(s)")
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "ai-code-auditor-merge-enforcement"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with http_open.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            return exc.code, {}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.info("merge enforcement: GET %s failed: %s", path, type(exc).__name__)
            return 0, {}


def _targets(repos: list[str] | None) -> list[tuple[str, str]]:
    from auditor.merge_poll import list_poll_targets

    got = list_poll_targets()
    return [(n, s) for n, s in got if not repos or n in repos]


# ── the check ────────────────────────────────────────────────────────────────

def _actor(a: dict[str, Any]) -> str:
    mode = f" ({a['bypass_mode']})" if a.get("bypass_mode") else ""
    return f"{a.get('actor_type') or '?'}:{a.get('actor_id')}{mode}"


def check_repo(name: str, slug: str, hub: ReadHub) -> dict[str, Any]:
    """One repo's ``dev``: protected, restricted to whom, or unknown with why."""
    out: dict[str, Any] = {"repo": name, "slug": slug, "branch": BRANCH, "protected": None, "restricted": None,
                           "requires_pr": None, "who": None, "status": UNKNOWN, "detail": ""}
    code, branch = hub.get(f"/repos/{slug}/branches/{BRANCH}")
    if code != 200 or not isinstance(branch, dict):
        out["detail"] = f"the {BRANCH} branch couldn't be read (HTTP {code or 'error'})"
        return out
    out["protected"] = bool(branch.get("protected"))
    restricted, who, requires_pr, unread = False, [], False, []
    code, rules = hub.get(f"/repos/{slug}/rules/branches/{BRANCH}")
    if code == 200 and isinstance(rules, list):
        ids = set()
        for r in rules:
            if not isinstance(r, dict):
                continue
            if r.get("type") == "update":
                restricted = True
                if r.get("ruleset_id"):
                    ids.add(r["ruleset_id"])
            requires_pr |= r.get("type") == "pull_request"
        for rid in sorted(ids):
            c, rs = hub.get(f"/repos/{slug}/rulesets/{rid}")
            actors = rs.get("bypass_actors") if c == 200 and isinstance(rs, dict) else None
            if isinstance(actors, list):
                who += [_actor(a) for a in actors if isinstance(a, dict)]
            else:
                unread.append(f"ruleset {rid}'s bypass list (needs admin read)")
    else:
        unread.append(f"the rules on {BRANCH} (HTTP {code or 'error'})")
    if out["protected"]:
        c, prot = hub.get(f"/repos/{slug}/branches/{BRANCH}/protection")
        if c == 200 and isinstance(prot, dict):
            requires_pr |= bool(prot.get("required_pull_request_reviews"))
            rest = prot.get("restrictions")
            if isinstance(rest, dict):
                restricted = True
                who += [f"User:{u.get('login')}" for u in rest.get("users") or [] if isinstance(u, dict)]
                who += [f"Team:{t.get('slug')}" for t in rest.get("teams") or [] if isinstance(t, dict)]
                who += [f"App:{a.get('slug')}" for a in rest.get("apps") or [] if isinstance(a, dict)]
        else:
            unread.append(f"classic branch protection (HTTP {c or 'error'}; needs admin read)")
    out["requires_pr"] = requires_pr
    if restricted:
        out.update(restricted=True, status=RESTRICTED, who=sorted(set(who)) if who or not unread else None,
                   detail=f"updates to {BRANCH} are restricted" + (
                       f"; not read: {'; '.join(unread)}" if unread else ""))
    elif unread:
        out.update(detail=f"not read: {'; '.join(unread)}: whether {BRANCH} is restricted is unknown")
    else:
        out.update(restricted=False, status=OPEN,
                   detail=f"any identity with write access can merge into {BRANCH}"
                          + (" (it is protected, but updates aren't restricted to named actors)"
                             if out["protected"] else " (it isn't protected)"))
    return out


def check(repos: list[str] | None = None, *, hub: ReadHub | None = None, output_dir: str | Path | None = None,
          targets: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Every suite repo's ``dev`` (or *repos*'). Reads only; writes ``merge_enforcement.json``."""
    hub = hub or GitHubReadHub()
    rows = [check_repo(n, s, hub) for n, s in (targets if targets is not None else _targets(repos))]
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    rep = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "branch": BRANCH, "counts": counts, "repos": rows}
    try:
        atomic_write_text(_out(output_dir) / CHECK_NAME, json.dumps(rep, indent=1))
    except OSError as exc:
        logger.info("merge enforcement: report not written: %s", exc)
    return rep


# ── the reconciliation ───────────────────────────────────────────────────────

def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def _when(v: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def merged_into_dev(slug: str, hub: ReadHub, since: datetime) -> tuple[list[dict[str, Any]], str]:
    """PRs merged into ``dev`` since *since*: ``[{pr, url, merge_sha, merged_at}]``, and an error ("" for none)."""
    out: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        code, got = hub.get(f"/repos/{slug}/pulls?state=closed&base={BRANCH}&sort=updated&direction=desc"
                            f"&per_page=100&page={page}")
        if code != 200 or not isinstance(got, list):
            return out, f"closed PRs couldn't be listed (HTTP {code or 'error'})"
        for p in got:
            if not isinstance(p, dict):
                continue
            merged = _when(p.get("merged_at"))
            if merged and merged >= since and p.get("merge_commit_sha"):
                out.append({"pr": p.get("number"), "url": p.get("html_url"),
                            "merge_sha": str(p["merge_commit_sha"]), "merged_at": merged.isoformat()})
        last = _when(got[-1].get("updated_at")) if got and isinstance(got[-1], dict) else None
        if len(got) < 100 or (last is not None and last < since):
            return out, ""
    return out, f"more than {MAX_PAGES * 100} closed PRs updated in the window: the oldest weren't read"


def reconcile(output_dir: str | Path | None = None, *, repos: list[str] | None = None, hub: ReadHub | None = None,
              days: int = DAYS, now: datetime | None = None,
              targets: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Merges into dev the merge route's log doesn't account for, per repo, and the route's share."""
    from auditor import server_merge

    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    hub = hub or GitHubReadHub()
    logged = server_merge.merged_shas(output_dir)
    route_rows = [r for r in server_merge.read_log(output_dir) if r.get("outcome") == "merged"]
    first = min((t for r in route_rows if (t := _when(r.get("at")))), default=None)
    per: dict[str, Any] = {}
    total = by_route = 0
    unaccounted: list[dict[str, Any]] = []
    for name, slug in (targets if targets is not None else _targets(repos)):
        merges, err = merged_into_dev(slug, hub, since)
        mine = [m for m in merges if m["merge_sha"] in logged]
        other = [{**m, "repo": name, "after_route_live": bool(first and (_when(m["merged_at"]) or since) >= first)}
                 for m in merges if m["merge_sha"] not in logged]
        per[name] = {"merged": len(merges), "by_route": len(mine), "unaccounted": other, "error": err or None}
        total += len(merges)
        by_route += len(mine)
        unaccounted += other
    rep = {"at": now.isoformat(timespec="seconds"), "since": since.isoformat(timespec="seconds"), "days": days,
           "branch": BRANCH, "merged": total, "by_route": by_route,
           "share_by_route": round(by_route / total, 4) if total else None,
           "route_first_merge": first.isoformat(timespec="seconds") if first else None,
           "unaccounted": len(unaccounted),
           "unaccounted_after_route_live": sum(1 for u in unaccounted if u["after_route_live"]),
           "errors": sorted(n for n, r in per.items() if r["error"]), "repos": per}
    atomic_write_text(_out(output_dir) / REPORT_NAME, json.dumps(rep, indent=1))
    return rep


def reconcile_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Pipeline tail: never raises."""
    try:
        rep = reconcile(output_dir, **kw)
    except Exception as exc:  # noqa: BLE001 — pipeline tail: the error is in the result
        logger.warning("merge reconciliation failed: %s", exc)
        return {"error": str(exc)[:300]}
    return {k: rep[k] for k in ("merged", "by_route", "unaccounted", "unaccounted_after_route_live", "errors")}


def load_reconciliation(output_dir: str | Path | None = None) -> dict[str, Any] | None:
    try:
        data = json.loads((_out(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None

