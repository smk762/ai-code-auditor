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
  token couldn't read, never a pass. With a GitHub App as the merge credential (``auditor/merge_app.py``), each repo
  also says whether the App is installed there (``app_installed``, read with the App's own JWT, nothing minted) and
  whether it is on the bypass list of a rule restricting updates to ``dev`` (``app_bypass``; None where the list
  couldn't be read).
- :func:`credential` (``ai-audit merge-enforcement credential``): which merge credential is configured and, for an
  App, one mint per repo (or the one asked for), with the identity it merges as. It reports success or the
  reason, never the token.
- :func:`reconcile` (nightly, and ``ai-audit merge-enforcement reconcile``): every PR merged into ``dev`` in the
  last ``days`` days, by who GitHub says merged it (``merged_by``), set against the merge route's log by merge
  commit sha (:data:`CATEGORY_MEANING`). The merge identity (``AI_AUDIT_MERGE_IDENTITY``) must be in the log, else
  its credential was used outside the route; the owner (``AI_AUDIT_MERGE_OWNER``) is a person's merge, counted and
  never an alert; anyone else bypassed the route. With no merge identity configured yet, a merge outside the log
  is "a person's or unattributed" and nothing alerts. Where ``dev`` isn't restricted, an out-of-band merge is at
  least caught the next morning. The route's share of merges is the metric that judges the change.
  ``reports/merge_reconciliation.json``.

The watchdog reads the reconciliation (``watchdog.check_merges``): a merge by the merge identity the log doesn't
hold is a failure; one by anyone but the identity and the owner, or one whose merger couldn't be read, a notice.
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
    out["apps"] = None  # the Apps that may update dev: ruleset Integration ids and classic restriction slugs
    code, branch = hub.get(f"/repos/{slug}/branches/{BRANCH}")
    if code != 200 or not isinstance(branch, dict):
        out["detail"] = f"the {BRANCH} branch couldn't be read (HTTP {code or 'error'})"
        return out
    out["protected"] = bool(branch.get("protected"))
    restricted, who, requires_pr, unread = False, [], False, []
    apps: list[str] = []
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
                apps += [f"id:{a.get('actor_id')}" for a in actors
                         if isinstance(a, dict) and a.get("actor_type") == "Integration"]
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
                apps += [f"slug:{a.get('slug')}" for a in rest.get("apps") or [] if isinstance(a, dict)]
        else:
            unread.append(f"classic branch protection (HTTP {c or 'error'}; needs admin read)")
    out["requires_pr"] = requires_pr
    out["apps"] = None if unread else sorted(set(apps))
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


def _app_rows(rows: list[dict[str, Any]], app: Any) -> dict[str, Any]:
    """Each row's ``app_installed`` and ``app_bypass`` for the merge App *app* (``merge_app.AppTokens``)."""
    from auditor import merge_app

    try:
        ident = app.identity()
    except merge_app.MintError as exc:
        ident, problem = "", f"[{exc.reason}] {exc}"
    else:
        problem = ""
    app_id = app.app_id_number()
    marks = {f"id:{app_id}"} if app_id is not None else set()
    if ident:
        marks.add(f"slug:{ident.removesuffix('[bot]')}")
    for r in rows:
        r["app_installed"] = app.installed_on(r["slug"])
        listed = r.get("apps")
        r["app_bypass"] = None if listed is None or not marks else bool(marks & set(listed))
    return {"identity": ident or None, "app_id": app_id, "problem": problem or None}


def check(repos: list[str] | None = None, *, hub: ReadHub | None = None, output_dir: str | Path | None = None,
          targets: list[tuple[str, str]] | None = None, app: Any = None) -> dict[str, Any]:
    """Every suite repo's ``dev`` (or *repos*'). Reads only; writes ``merge_enforcement.json``. With a GitHub App
    as the merge credential (or *app*, a ``merge_app.AppTokens``), whether it is installed on each repo and on its
    bypass list."""
    from auditor import github_auth, merge_app

    hub = hub or GitHubReadHub()
    rows = [check_repo(n, s, hub) for n, s in (targets if targets is not None else _targets(repos))]
    cred = github_auth.merge_credential()
    if app is None and cred.kind == github_auth.APP and (settings := merge_app.settings_from_env()):
        app = merge_app.tokens_for(settings)
    app_info = _app_rows(rows, app) if app is not None else None
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    rep = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "branch": BRANCH, "counts": counts, "repos": rows,
           "credential": cred.as_dict(), "app": app_info}
    try:
        atomic_write_text(_out(output_dir) / CHECK_NAME, json.dumps(rep, indent=1))
    except OSError as exc:
        logger.info("merge enforcement: report not written: %s", exc)
    return rep


def credential(repos: list[str] | None = None, *, app: Any = None,
               targets: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Which merge credential is configured and whether it works: for a GitHub App, one token minted per repo
    (scoped as the route scopes it) and the identity it merges as. Never returns or logs a token."""
    from auditor import github_auth, merge_app

    cred = github_auth.merge_credential()
    out: dict[str, Any] = {"credential": cred.as_dict(), "ok": cred.kind == github_auth.STATIC, "identity": None,
                           "repos": []}
    explicit = os.getenv(github_auth.MERGE_IDENTITY_ENV, "").strip()
    if cred.kind == github_auth.STATIC:
        out["identity"] = explicit or None
        out["note"] = ("a static token: nothing to mint. Set AI_AUDIT_MERGE_IDENTITY to the login it acts as"
                       if not explicit else "a static token: nothing to mint")
        return out
    if cred.kind != github_auth.APP and app is None:
        out["note"] = cred.problem or "no merge credential is configured: nothing merges"
        return out
    settings = merge_app.settings_from_env()
    app = app or (merge_app.tokens_for(settings) if settings else None)
    if app is None:
        out["note"] = "the GitHub App settings couldn't be read"
        return out
    try:
        derived = app.identity()
    except merge_app.MintError as exc:
        out["note"] = f"the App's JWT doesn't work [{exc.reason}]: {exc}"
        return out
    out["identity"] = explicit or derived
    if explicit and explicit.lower() != derived.lower():
        out["warning"] = (f"AI_AUDIT_MERGE_IDENTITY is {explicit} but the App merges as {derived}: the nightly "
                          "reconciliation would flag every route merge")
    rows = []
    for name, slug in (targets if targets is not None else _targets(repos)):
        try:
            app.token(slug)
        except merge_app.MintError as exc:
            rows.append({"repo": name, "slug": slug, "ok": False, "reason": exc.reason, "detail": str(exc)})
        else:
            rows.append({"repo": name, "slug": slug, "ok": True, "reason": None,
                         "detail": "a token minted, scoped to this repo"})
    out["repos"] = rows
    out["permissions"] = dict(merge_app.PERMISSIONS)
    if os.getenv("AI_AUDIT_VALIDATE_FS", "").strip().lower() == "allow":
        out["exposure"] = ("AI_AUDIT_VALIDATE_FS=allow here: validate_patch runs a patch's tests unconfined, so they "
                           "can read the App's key file. Leave it unset (isolate) where the key is mounted")
    out["ok"] = bool(rows) and all(r["ok"] for r in rows) and "warning" not in out
    return out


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


# Who merged each PR into dev, as GitHub says (``merged_by``), against the route's log.
ROUTE, IDENTITY_UNLOGGED, OWNER, OTHER, UNREAD, UNATTRIBUTED = (
    "route", "identity_unlogged", "owner", "other", "unread", "person_or_unattributed")
CATEGORY_MEANING = {
    ROUTE: "merged by the merge identity, and in the route's log: the route's own merge",
    IDENTITY_UNLOGGED: "merged by the merge identity but not in the route's log: its credential was used outside "
                       "the route (alert)",
    OWNER: "merged by the owner (AI_AUDIT_MERGE_OWNER): a person's merge, listed and counted, never an alert",
    OTHER: "merged by anyone else: it bypassed the route (alert)",
    UNREAD: "who merged it couldn't be read (alert, once a merge identity is configured)",
    UNATTRIBUTED: "no merge identity is configured yet (AI_AUDIT_MERGE_IDENTITY), so a merge outside the route's "
                  "log is a person's or unattributed: listed, never an alert",
}
ALERTS = (IDENTITY_UNLOGGED, OTHER, UNREAD)
MAX_LOOKUPS = 150  # single-PR reads per repo per run, for merged_by


def _merged_by(slug: str, number: Any, hub: ReadHub) -> str | None:
    code, pr = hub.get(f"/repos/{slug}/pulls/{number}")
    if code != 200 or not isinstance(pr, dict):
        return None
    login = (pr.get("merged_by") or {}).get("login") if isinstance(pr.get("merged_by"), dict) else None
    return str(login) if login else None


def categorize(merge_sha: str, merged_by: str | None, logged: set[str], identity: str,
               owners: set[str]) -> str:
    """Which of :data:`CATEGORY_MEANING` one merge into dev is. Logins compare case-insensitively."""
    by = (merged_by or "").lower()
    if not identity:
        return ROUTE if merge_sha in logged else UNATTRIBUTED
    if by and by == identity.lower():
        return ROUTE if merge_sha in logged else IDENTITY_UNLOGGED
    if merge_sha in logged:  # in the log but GitHub names someone else: not the route's merge as it says
        return OTHER if by else UNREAD
    if by and by in owners:
        return OWNER
    return OTHER if by else UNREAD


def reconcile(output_dir: str | Path | None = None, *, repos: list[str] | None = None, hub: ReadHub | None = None,
              days: int = DAYS, now: datetime | None = None, targets: list[tuple[str, str]] | None = None,
              identity: str | None = None, owners: set[str] | None = None) -> dict[str, Any]:
    """Every merge into dev in the window, by who GitHub says merged it, against the route's log."""
    from auditor import github_auth, server_merge

    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    hub = hub or GitHubReadHub()
    ident = github_auth.merge_identity() if identity is None else identity
    own = {o.lower() for o in (github_auth.merge_owners() if owners is None else owners)}
    logged = set(server_merge.merged_shas(output_dir))
    per: dict[str, Any] = {}
    counts = {c: 0 for c in CATEGORY_MEANING}
    flagged: list[dict[str, Any]] = []
    total = 0
    for name, slug in (targets if targets is not None else _targets(repos)):
        merges, err = merged_into_dev(slug, hub, since)
        rows = []
        for i, m in enumerate(merges):
            by = _merged_by(slug, m["pr"], hub) if i < MAX_LOOKUPS else None
            cat = categorize(m["merge_sha"], by, logged, ident, own)
            rows.append({**m, "repo": name, "merged_by": by, "category": cat})
        by_cat: dict[str, int] = {}
        for r in rows:
            by_cat[r["category"]] = by_cat.get(r["category"], 0) + 1
            counts[r["category"]] += 1
        per[name] = {"merged": len(rows), "by_category": by_cat, "error": err or None,
                     "outside_route": [r for r in rows if r["category"] != ROUTE]}
        flagged += [r for r in rows if r["category"] in ALERTS]
        total += len(rows)
    by_route = counts[ROUTE]
    rep = {"at": now.isoformat(timespec="seconds"), "since": since.isoformat(timespec="seconds"), "days": days,
           "branch": BRANCH, "merge_identity": ident or None, "owners": sorted(own),
           "merged": total, "by_route": by_route, "share_by_route": round(by_route / total, 4) if total else None,
           "counts": counts, "meaning": CATEGORY_MEANING, "flagged": flagged, "unaccounted": total - by_route,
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
    return {"merged": rep["merged"], "by_route": rep["by_route"], "flagged": len(rep["flagged"]),
            "errors": rep["errors"]}


def load_reconciliation(output_dir: str | Path | None = None) -> dict[str, Any] | None:
    try:
        data = json.loads((_out(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None

