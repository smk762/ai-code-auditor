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
  whether it is on the bypass list of a rule restricting updates to ``dev`` (``app_bypass``, :func:`app_bypass`: a
  ruleset's ``Integration`` actor whose id is the App's numeric id). The rulesets and classic protection are read
  apart: classic protection needs admin read, and its 403 says so on its own without making a ruleset-derived
  answer unknown. Each repo lists who else may update ``dev`` (``bypass``, in words) and warns when no person or
  role is on it (``person_can_merge`` False): then only the route merges into ``dev``, and a PR it refuses waits for
  a person to edit the ruleset. Repos are read concurrently (:data:`WORKERS`). Each repo with a live tag grant
  (``--all-tags``: every repo) also says whether its ``nightly-*`` and ``v*`` tags are restricted (:func:`check_tags`,
  #608): an active ruleset with target ``tag`` covering both, with creation, update and deletion rules, and who is on
  its bypass list (the merge App, by its Integration id, and the Repository admin role are the ones expected). The
  tag route refuses (``tags_not_restricted``) where they aren't, as it refuses an unrestricted ``dev``.
- :func:`credential` (``ai-audit merge-enforcement credential``): which merge credential is configured and, for an
  App, one mint per repo (or the one asked for), with the identity it merges as. It reports success or the
  reason, never the token.
- :func:`reconcile` (nightly, and ``ai-audit merge-enforcement reconcile``): every PR merged into ``dev`` in the
  last ``days`` days, by who GitHub says merged it (``merged_by``), set against the merge route's log by merge
  commit sha (:data:`CATEGORY_MEANING`). The merge identity (``AI_AUDIT_MERGE_IDENTITY``) must be in the log, else
  its credential was used outside the route; the owner (``AI_AUDIT_MERGE_OWNER``) is a person's merge, counted and
  never an alert; anyone else bypassed the route. With no merge identity configured yet, a merge outside the log
  is "a person's or unattributed" and nothing alerts; one whose merge-route call ended in error is also listed in
  ``unproven`` (:func:`unproven`), since who merged it can't be told until the identity is configured. ``unproven`` is
  null when an identity is configured but couldn't be read that run (the GitHub App's login). Where ``dev`` isn't restricted, an out-of-band merge is at
  least caught the next morning. The route's share of merges is the metric that judges the change.
  ``reports/merge_reconciliation.json``.

The watchdog reads the reconciliation (``watchdog.check_merges``): a merge by the merge identity the log doesn't
hold is a failure; one by anyone but the identity and the owner, or one whose merger couldn't be read, a notice; so is each
``unproven`` merge, once per PR.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from argus_cortex.limits import read_response

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME = "merge_reconciliation.json"
CHECK_NAME = "merge_enforcement.json"
BRANCH = "dev"
DAYS = 14
# Pages of 100 closed PRs read per repo. 2026-12-18: ai-code-auditor had 627 closed into dev in 14 days (the pack
# loop's PRs), past the old 5, so ~120 of its merges went unreconciled. 20 leaves three times that.
MAX_PAGES = 20
API = "https://api.github.com"
MAX_GITHUB_RESPONSE_BYTES = 4 * 1024 * 1024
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

        from auditor import http_credential, http_open

        url = self.api + path
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("the GitHub API base must be http(s)")
        req = http_credential.request(url, bearer=self._token or "", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "ai-code-auditor-merge-enforcement"})
        try:
            with http_open.urlopen(req, timeout=30) as resp:
                raw = read_response(resp, MAX_GITHUB_RESPONSE_BYTES, deadline=30,
                                    what="GitHub enforcement response").decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            # GitHub says why it refused in a JSON body ("Branch not protected"): keep it, size-capped
            try:
                raw = read_response(exc, MAX_GITHUB_RESPONSE_BYTES, deadline=30,
                                    what="GitHub enforcement error").decode("utf-8", errors="replace")
                body = json.loads(raw) if raw.strip() else {}
            except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
                body = {}
            return exc.code, body if isinstance(body, dict) else {}
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            logger.info("merge enforcement: GET %s failed: %s", path, type(exc).__name__)
            return 0, {}


def _targets(repos: list[str] | None) -> list[tuple[str, str]]:
    from auditor.merge_poll import list_poll_targets

    got = list_poll_targets()
    return [(n, s) for n, s in got if not repos or n in repos]


# ── the check ────────────────────────────────────────────────────────────────

# A ruleset bypass actor's type that is a person or a role people hold (so a person can still update dev past the
# rule); an Integration (a GitHub App) or a DeployKey is not.
PERSON_TYPES = frozenset({"User", "Team", "RepositoryRole", "OrganizationAdmin", "EnterpriseOwner"})
# The built-in repository roles by the id a ruleset's bypass list names them with. A custom role's id isn't here:
# it shows as "repository role #<id>".
REPOSITORY_ROLES = {5: "Repository admin role", 4: "Write role", 2: "Maintain role"}
_MODES = {"always": "always", "pull_request": "pull requests only", "exempt": "exempt"}
WORKERS = 8  # repos read at once: each read opens its own connection, and a slow resolver costs seconds apiece
NO_PERSON = ("no person or role is on {branch}'s bypass list: only the merge route can merge into {branch}, so a PR "
             "it refuses (a sensitive change, a merge-policy path, a PR no agent validated such as Dependabot's) "
             "can't be merged until a person edits the ruleset")


def _actor(a: dict[str, Any]) -> str:
    mode = f" ({a['bypass_mode']})" if a.get("bypass_mode") else ""
    return f"{a.get('actor_type') or '?'}:{a.get('actor_id')}{mode}"


def _actor_text(kind: str, aid: Any) -> str:
    """A bypass actor in words a person reads: the role's name where the id says which, else its kind and id."""
    if kind == "RepositoryRole":
        return REPOSITORY_ROLES.get(aid, f"repository role #{aid}") if isinstance(aid, int) else "repository role"
    return {"OrganizationAdmin": "Organization admins", "EnterpriseOwner": "Enterprise owners",
            "DeployKey": "Deploy keys", "Integration": f"GitHub App #{aid}", "Team": f"team #{aid}",
            "User": f"user #{aid}"}.get(kind, f"{kind or '?'} #{aid}")


def _ruleset_actor(a: dict[str, Any], rid: Any) -> dict[str, Any]:
    kind, aid = str(a.get("actor_type") or ""), a.get("actor_id")
    mode = _MODES.get(str(a.get("bypass_mode") or ""), str(a.get("bypass_mode") or ""))
    return {"source": f"ruleset {rid}", "type": kind, "id": aid, "person": kind in PERSON_TYPES,
            "mode": mode, "text": _with_mode(_actor_text(kind, aid), mode)}


def _with_mode(text: str, mode: str) -> str:
    return text + (f" ({mode})" if mode else "")


def check_repo(name: str, slug: str, hub: ReadHub) -> dict[str, Any]:
    """One repo's ``dev``: protected, restricted to whom, or unknown with why.

    The rulesets and classic branch protection are read apart, and each says whether it was read:
    ``rulesets_read`` (the rules on dev, and the bypass list of every ruleset restricting updates) and
    ``classic_read`` (None where dev isn't protected, so there is nothing to read). ``bypass`` lists who may still
    update dev, in words; ``person_can_merge`` is False when a rule restricting updates was read and no person or
    role is on its bypass list (``warning`` says what that means), None where that couldn't be read."""
    out: dict[str, Any] = {"repo": name, "slug": slug, "branch": BRANCH, "protected": None, "restricted": None,
                           "requires_pr": None, "who": None, "status": UNKNOWN, "detail": "",
                           "rulesets_read": False, "classic_read": None, "bypass": None, "person_can_merge": None,
                           "warning": None}
    # The Apps that may update dev: a ruleset's Integration ids (None where the rulesets weren't all read), and
    # classic restriction slugs (None where classic protection wasn't read or doesn't restrict).
    out["ruleset_apps"], out["classic_apps"], out["ruleset_restricts"] = None, None, False
    code, branch = hub.get(f"/repos/{slug}/branches/{BRANCH}")
    if code != 200 or not isinstance(branch, dict):
        out["detail"] = f"the {BRANCH} branch couldn't be read (HTTP {code or 'error'})"
        return out
    out["protected"] = bool(branch.get("protected"))
    restricted, who, requires_pr, unread = False, [], False, []
    rules_read = False  # the rules on dev were read; without them requires_pr is unknown, not False
    actors: list[dict[str, Any]] = []
    lists_without_person = 0  # restricting rules whose bypass list was read and names no person or role
    lists_unread = False
    code, rules = hub.get(f"/repos/{slug}/rules/branches/{BRANCH}")
    if code == 200 and isinstance(rules, list):
        rules_read = True
        ids, nameless = set(), False
        for r in rules:
            if not isinstance(r, dict):
                continue
            if r.get("type") == "update":
                restricted = out["ruleset_restricts"] = True
                if r.get("ruleset_id"):
                    ids.add(r["ruleset_id"])
                else:
                    nameless = True
            requires_pr |= r.get("type") == "pull_request"
        ruleset_apps: list[int] | None = []
        if nameless:
            unread.append(f"the bypass list of a rule restricting updates to {BRANCH} that names no ruleset")
            ruleset_apps, lists_unread = None, True
        for rid in sorted(ids):
            c, rs = hub.get(f"/repos/{slug}/rulesets/{rid}")
            listed = rs.get("bypass_actors") if c == 200 and isinstance(rs, dict) else None
            if isinstance(listed, list):
                got = [_ruleset_actor(a, rid) for a in listed if isinstance(a, dict)]
                actors += got
                who += [_actor(a) for a in listed if isinstance(a, dict)]
                lists_without_person += not any(a["person"] for a in got)
                if ruleset_apps is not None:
                    ruleset_apps += [a["id"] for a in got if a["type"] == "Integration" and isinstance(a["id"], int)]
            else:
                unread.append(f"ruleset {rid}'s bypass list (HTTP {c or 'error'}; needs admin read)")
                ruleset_apps, lists_unread = None, True
        out["rulesets_read"] = ruleset_apps is not None
        out["ruleset_apps"] = sorted(set(ruleset_apps)) if ruleset_apps is not None else None
    else:
        unread.append(f"the rules on {BRANCH} (HTTP {code or 'error'})")
        lists_unread = True
    if out["protected"]:
        c, prot = hub.get(f"/repos/{slug}/branches/{BRANCH}/protection")
        if c == 200 and isinstance(prot, dict):
            out["classic_read"] = True
            requires_pr |= bool(prot.get("required_pull_request_reviews"))
            rest = prot.get("restrictions")
            if isinstance(rest, dict):
                restricted = True
                users = [u.get("login") for u in rest.get("users") or [] if isinstance(u, dict)]
                teams = [t.get("slug") for t in rest.get("teams") or [] if isinstance(t, dict)]
                apps = [a.get("slug") for a in rest.get("apps") or [] if isinstance(a, dict)]
                who += [f"User:{u}" for u in users] + [f"Team:{t}" for t in teams] + [f"App:{a}" for a in apps]
                actors += ([{"source": "classic", "type": "User", "id": u, "person": True, "text": f"user {u}"}
                            for u in users]
                           + [{"source": "classic", "type": "Team", "id": t, "person": True, "text": f"team {t}"}
                              for t in teams]
                           + [{"source": "classic", "type": "App", "id": a, "person": False, "text": f"GitHub App {a}"}
                              for a in apps])
                # classic push restrictions do not bind repository admins unless enforce_admins is on
                admins = prot.get("enforce_admins")
                admins_bound = isinstance(admins, dict) and bool(admins.get("enabled"))
                if not admins_bound:
                    who.append("Admin:repository")
                    actors.append({"source": "classic", "type": "Admin", "id": "admins", "person": True,
                                   "text": "repository admins (enforce_admins is off)"})
                lists_without_person += not (users or teams or not admins_bound)
                out["classic_apps"] = sorted({str(a) for a in apps if a})
        elif c == 404 and isinstance(prot, dict) and prot.get("message") == "Branch not protected":
            out["classic_read"] = True  # a dev protected only by rulesets has no classic protection to read
        else:
            out["classic_read"] = False
            unread.append(f"classic branch protection (HTTP {c or 'error'}; needs admin read)")
    # False is only known where the rules and, on a protected dev, the classic protection were both read
    known_no_pr = rules_read and (not out["protected"] or out["classic_read"] is True)
    out["requires_pr"] = requires_pr if requires_pr or known_no_pr else None
    out["bypass"] = [{"mode": "", **a} for a in actors]
    if lists_without_person:
        out["person_can_merge"] = False
        out["warning"] = NO_PERSON.format(branch=BRANCH)
    elif restricted and not lists_unread and out["classic_read"] is not False:
        out["person_can_merge"] = True
    elif not restricted and not unread:
        out["person_can_merge"] = True  # open: any writer can merge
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


# ── the tags (#608 task 3) ───────────────────────────────────────────────────

# The tags only the tag route (``auditor/server_tag.py``) makes, as GitHub's ruleset patterns name them, and a tag
# name of each kind the rulesets are matched against.
TAG_PATTERNS = ("nightly-*", "v*")
TAG_SAMPLES = {"nightly-*": ("nightly-2026-01-01",), "v*": ("v1.2.3", "v1.2.3-rc.1")}
TAG_RULES = ("creation", "update", "deletion")  # each restricts the tag to the bypass list
TAG_RULE_WORDS = {"creation": "creating", "update": "moving", "deletion": "deleting"}
ADMIN_ROLE = 5  # REPOSITORY_ROLES: the Repository admin role, the one person-held actor a tag ruleset may name
NO_RULESET_PAGES = 3


def ref_matches(pattern: str, ref: str) -> bool:
    """A ruleset's ``ref_name`` pattern against a full ref (``refs/heads/...`` or ``refs/tags/...``): fnmatch as
    GitHub matches ruleset ref names — ``*`` and ``?`` never cross a ``/``, ``**`` matches zero or more characters
    including ``/`` (so ``refs/heads/**`` covers a nested branch) and ``**/`` matches zero or more directories (so
    ``refs/tags/**/v*`` covers ``refs/tags/v1``); ``[...]`` is a character class (``[!...]`` negated) that never
    matches ``/``; ``~ALL`` matches every ref."""
    if pattern == "~ALL":
        return True
    # ``**`` is its own token (``.*``, crosses ``/``). Translate it before a lone ``*`` (``[^/]*``), or ``**``
    # collapses into two single stars and a nested ref never matches.
    parts: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            parts.append("(?:.*/)?")  # zero or more directories: ``**/v*`` also covers a top-level ``v1``
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        # A class's first member may be ``]`` (``[]a]``, ``[!]a]``), so it closes at a later one: the search starts
        # past the negation mark too, or ``[!]a]`` closed with an empty body, ``[^]`` to re, which doesn't compile.
        elif pattern[i] == "[" and (j := pattern.find("]", i + 2 + (pattern[i + 1:i + 2] in ("!", "^")))) != -1:
            body = pattern[i + 1:j]
            neg = body[:1] in ("!", "^")
            body = "".join("\\" + c if c in "\\[]^" else c for c in (body[1:] if neg else body))
            # The ``/`` a class never matches is a lookahead, not a member: written into a negated class
            # (``[^/...]``) it made a range with a body's leading ``-``, so ``[!-z]`` excluded ``/`` to ``z``.
            parts.append(f"(?!/)[^{body}]" if neg else f"(?!/)[{body}]")
            i = j + 1
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.fullmatch("".join(parts), ref) is not None


def _covers(conditions: Any, tag: str) -> bool:
    ref = (conditions or {}).get("ref_name") if isinstance(conditions, dict) else None
    if not isinstance(ref, dict):
        return False
    full = f"refs/tags/{tag}"
    inc = [str(p) for p in ref.get("include") or []]
    exc = [str(p) for p in ref.get("exclude") or []]
    return any(ref_matches(p, full) for p in inc) and not any(ref_matches(p, full) for p in exc)


def check_tags(name: str, slug: str, hub: ReadHub) -> dict[str, Any]:
    """Whether the tags the tag route makes (:data:`TAG_PATTERNS`) are restricted on the forge: an active ruleset
    with target ``tag`` covers each, with creation, update and deletion rules, so only its bypass list can create,
    move or delete one. Reads only: the repo's tag rulesets (``GET rulesets?targets=tag``) and each active one.

    ``status`` is ``restricted`` (every pattern has all three rules), ``open`` (a pattern lacks one; ``missing``
    says which) or ``unknown`` (a ruleset couldn't be read and what was read doesn't restrict them). ``bypass`` lists
    who may still create those tags, in words; ``ruleset_apps`` the Integration ids on it (None where a bypass list
    wasn't read), for :func:`tag_app_bypass`; ``others`` anyone on it but an App and the Repository admin role, and
    ``warning`` says so."""
    out: dict[str, Any] = {"repo": name, "slug": slug, "target": "tag", "patterns": list(TAG_PATTERNS),
                           "status": UNKNOWN, "detail": "", "rulesets": [], "missing": [], "bypass": None,
                           "ruleset_apps": None, "others": None, "warning": None}
    listed: list[dict[str, Any]] = []
    for page in range(1, NO_RULESET_PAGES + 1):
        code, got = hub.get(f"/repos/{slug}/rulesets?targets=tag&includes_parents=true&per_page=100&page={page}")
        if code != 200 or not isinstance(got, list):
            out["detail"] = f"the tag rulesets couldn't be read (HTTP {code or 'error'}): whether tags are restricted " \
                            "is unknown"
            return out
        listed += [r for r in got if isinstance(r, dict)]
        if len(got) < 100:
            break
    rules: dict[str, set[str]] = {t: set() for p in TAG_PATTERNS for t in TAG_SAMPLES[p]}
    actors: list[dict[str, Any]] = []
    apps: list[int] | None = []
    unread: list[str] = []
    for r in listed:
        if str(r.get("target") or "tag") != "tag":
            continue
        rid = r.get("id")
        if r.get("enforcement") != "active":
            out["rulesets"].append({"id": rid, "name": r.get("name"), "enforcement": r.get("enforcement"),
                                    "counted": False})
            continue
        c, rs = hub.get(f"/repos/{slug}/rulesets/{rid}?includes_parents=true")
        if c != 200 or not isinstance(rs, dict):
            unread.append(f"ruleset {rid} (HTTP {c or 'error'})")
            apps = None
            continue
        types = {str(x.get("type")) for x in rs.get("rules") or [] if isinstance(x, dict)}
        hit = [t for t in rules if _covers(rs.get("conditions"), t)]
        out["rulesets"].append({"id": rid, "name": rs.get("name"), "enforcement": "active", "counted": bool(hit),
                                "rules": sorted(types)})
        if not hit or not types & set(TAG_RULES):
            continue
        for t in hit:
            rules[t] |= types
        listed_actors = rs.get("bypass_actors")
        if isinstance(listed_actors, list):
            got_actors = [_ruleset_actor(a, rid) for a in listed_actors if isinstance(a, dict)]
            actors += got_actors
            if apps is not None:
                apps += [a["id"] for a in got_actors if a["type"] == "Integration" and isinstance(a["id"], int)]
        else:
            unread.append(f"ruleset {rid}'s bypass list (needs admin read)")
            apps = None
    for p in TAG_PATTERNS:
        lacking = sorted({r for t in TAG_SAMPLES[p] for r in TAG_RULES if r not in rules[t]},
                         key=TAG_RULES.index)
        if lacking:
            out["missing"].append({"pattern": p, "rules": lacking,
                                   "text": f"{p} tags: nothing restricts "
                                           + ", ".join(TAG_RULE_WORDS[r] for r in lacking) + " them"})
    out["bypass"] = [{"mode": "", **a} for a in actors]
    out["ruleset_apps"] = sorted(set(apps)) if apps is not None else None
    others = [a["text"] for a in actors if a["type"] != "Integration"
              and not (a["type"] == "RepositoryRole" and a["id"] == ADMIN_ROLE)]
    out["others"] = others
    if others:
        out["warning"] = ("besides the merge App and the Repository admin role, these may create, move or delete "
                          f"nightly-* and v* tags: {'; '.join(others)}")
    if not out["missing"]:
        out.update(status=RESTRICTED, detail="creating, moving and deleting nightly-* and v* tags are restricted"
                   + (f"; not read: {'; '.join(unread)}" if unread else ""))
    elif unread:
        out.update(detail=f"not read: {'; '.join(unread)}; of what was read, "
                          + "; ".join(m["text"] for m in out["missing"]) + ": whether tags are restricted is unknown")
    else:
        out.update(status=OPEN, detail="; ".join(m["text"] for m in out["missing"])
                   + " (any identity with write access can)" + ("" if listed else ": the repo has no tag ruleset"))
    return out


def tag_app_bypass(row: dict[str, Any], app_id: int | None) -> bool | None:
    """Whether the merge App is on the bypass list of the tag rulesets in *row* (:func:`check_tags`): None when a
    list wasn't read or the App's id isn't known, or when no ruleset restricts the tags (nothing to bypass)."""
    if app_id is None or row.get("ruleset_apps") is None:
        return None
    if app_id in row["ruleset_apps"]:
        return True
    return False if row.get("bypass") or row.get("status") == RESTRICTED else None


def app_bypass(row: dict[str, Any], app_id: int | None, app_slug: str) -> bool | None:
    """Whether the merge App is on the bypass list of what restricts updates to dev in *row*.

    True only when the App is on every layer that restricts updates: a ruleset names it (an Integration with the
    App's numeric id) and, where classic protection also restricts, its slug is on that list too. One layer listing
    it does not bypass a layer that omits it. False: a restricting layer was read and omits it, or nothing restricts
    and classic protection was read or isn't there. None only when the rulesets couldn't be read, or nothing but an
    unread classic protection could hold it."""
    in_rulesets = app_id is not None and app_id in (row.get("ruleset_apps") or [])
    in_classic = bool(app_slug) and app_slug in (row.get("classic_apps") or [])
    ruleset_restricts = bool(row.get("ruleset_restricts"))
    classic_restricts = row.get("classic_read") is True and row.get("classic_apps") is not None
    # a layer is judged only where its list was read and the App's id (rulesets) or slug (classic) is known
    ruleset_layer = ruleset_restricts and bool(row.get("rulesets_read")) and app_id is not None
    classic_layer = classic_restricts and bool(app_slug)
    if (ruleset_layer and not in_rulesets) or (classic_layer and not in_classic):
        return False
    if in_rulesets or in_classic:
        # a restricting layer that couldn't be judged may still omit it: unknown, not a bypass. Rules that weren't
        # read say nothing of whether a ruleset restricts dev, so they are such a layer too.
        if (not row.get("rulesets_read") or (ruleset_restricts and not ruleset_layer)
                or (classic_restricts and not classic_layer)):
            return None
        return True
    if not row.get("rulesets_read") or app_id is None:
        return None
    if row.get("ruleset_restricts") or row.get("classic_read") is not False:
        return False
    return None


def _app_rows(rows: list[dict[str, Any]], app: Any) -> dict[str, Any]:
    """Each row's ``app_installed`` and ``app_bypass`` for the merge App *app* (``merge_app.AppTokens``); a ruleset
    bypass actor that is the App is named as the merge App."""
    from concurrent.futures import ThreadPoolExecutor

    from auditor import merge_app

    try:
        ident = app.identity()
    except merge_app.MintError as exc:
        ident, problem = "", f"[{exc.reason}] {exc}"
    except Exception as exc:  # noqa: BLE001 — a transport or parse failure is a problem, not an abort: the type only
        ident, problem = "", f"the App's identity couldn't be read [{type(exc).__name__}]"
    else:
        problem = ""
    app_id = app.app_id_number()
    app_slug = ident.removesuffix("[bot]")

    def installed_on(slug: str) -> bool | None:
        try:
            return app.installed_on(slug)
        except Exception as exc:  # noqa: BLE001 — one repo unread is None (couldn't be read), not an aborted check
            logger.warning("merge enforcement: App installation on %s unread: %s", slug, type(exc).__name__)
            return None

    with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="merge-check-app") as ex:
        installed = list(ex.map(lambda r: installed_on(r["slug"]), rows))
    for r, inst in zip(rows, installed, strict=True):
        r["app_installed"] = inst
        r["app_bypass"] = app_bypass(r, app_id, app_slug)
        if r.get("tags"):
            r["tags"]["app_bypass"] = tag_app_bypass(r["tags"], app_id)
            for a in r["tags"].get("bypass") or []:
                if a["type"] == "Integration" and app_id is not None and a["id"] == app_id:
                    a["text"] = _with_mode(f"the merge App ({ident or app_id})", a.get("mode") or "")
        for a in r.get("bypass") or []:
            if (a["type"] == "Integration" and app_id is not None and a["id"] == app_id) or (
                    a["type"] == "App" and app_slug and a["id"] == app_slug):
                a["text"] = _with_mode(f"the merge App ({ident or app_id})", a.get("mode") or "")
    return {"identity": ident or None, "app_id": app_id, "problem": problem or None}


def check(repos: list[str] | None = None, *, hub: ReadHub | None = None, output_dir: str | Path | None = None,
          targets: list[tuple[str, str]] | None = None, app: Any = None, all_tags: bool = False) -> dict[str, Any]:
    """Every suite repo's ``dev`` (or *repos*'). Reads only; writes ``merge_enforcement.json``. With a GitHub App
    as the merge credential (or *app*, a ``merge_app.AppTokens``), whether it is installed on each repo and on its
    bypass list. Each repo with a live tag grant (``tag_grants.live``; every repo with *all_tags*) also gets
    ``tags``: whether its ``nightly-*`` and ``v*`` tags are restricted (:func:`check_tags`), else None. The repos are
    read :data:`WORKERS` at a time."""
    from concurrent.futures import ThreadPoolExecutor

    from auditor import github_auth, merge_app, tag_grants

    hub = hub or GitHubReadHub()
    todo = targets if targets is not None else _targets(repos)
    granted = {str(g["repo"]) for g in tag_grants.live(output_dir)}

    def one(t: tuple[str, str]) -> dict[str, Any]:
        row = check_repo(t[0], t[1], hub)
        row["tags"] = check_tags(t[0], t[1], hub) if all_tags or t[0] in granted else None
        return row

    with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="merge-check") as ex:
        rows = list(ex.map(one, todo))
    cred = github_auth.merge_credential()
    if app is None and cred.kind == github_auth.APP and (settings := merge_app.settings_from_env()):
        app = merge_app.tokens_for(settings)
    app_info = _app_rows(rows, app) if app is not None else None
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    tag_counts: dict[str, int] = {}
    for r in rows:
        if r.get("tags"):
            tag_counts[r["tags"]["status"]] = tag_counts.get(r["tags"]["status"], 0) + 1
    rep = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "branch": BRANCH, "counts": counts, "repos": rows,
           "credential": cred.as_dict(), "app": app_info, "tag_counts": tag_counts,
           "tags_for": "every repo" if all_tags else "repos with a live tag grant"}
    try:
        atomic_write_text(_out(output_dir) / CHECK_NAME, json.dumps(rep, indent=1))
    except OSError as exc:
        logger.warning("merge enforcement: report not written: %s", exc)
        rep["write_error"] = str(exc) or type(exc).__name__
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
    except Exception as exc:  # noqa: BLE001 — a transport or parse failure is a note, not an abort: the type only
        out["note"] = f"the App's identity couldn't be read [{type(exc).__name__}]"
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
        except Exception as exc:  # noqa: BLE001 — one repo's failure is its own row; the type only (text may quote a secret)
            logger.warning("merge app: minting for %s failed unexpectedly: %s", slug, type(exc).__name__)
            rows.append({"repo": name, "slug": slug, "ok": False, "reason": "unexpected",
                         "detail": f"the mint failed unexpectedly [{type(exc).__name__}]"})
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
    shas: set[str] = set()  # a PR updated mid-read moves to the top and pushes a row already read onto the next page
    for page in range(1, MAX_PAGES + 1):
        code, got = hub.get(f"/repos/{slug}/pulls?state=closed&base={BRANCH}&sort=updated&direction=desc"
                            f"&per_page=100&page={page}")
        if code != 200 or not isinstance(got, list):
            return out, f"closed PRs couldn't be listed (HTTP {code or 'error'})"
        for p in got:
            if not isinstance(p, dict):
                continue
            merged = _when(p.get("merged_at"))
            if merged and merged >= since and p.get("merge_commit_sha") and str(p["merge_commit_sha"]) not in shas:
                shas.add(str(p["merge_commit_sha"]))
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
# A merge counted UNATTRIBUTED though the route was asked to merge its PR and that call ended in error: named on its
# own, so the missing setting gets configured. The category stays as it is.
UNPROVEN_WHY = "the merge route's call ended in error, so who merged (the route or a person) is unproven"
UNPROVEN_FIX = ("Configure the merge identity (AI_AUDIT_MERGE_IDENTITY, docs/deployment.md): the next reconciliation "
                "then settles it by who GitHub says merged it")
# Single-PR reads per repo per run, for merged_by. 250 (2026-12-18, was 150): reading 20 pages finds ~170 merges
# the cache lacks on ai-code-auditor, and a merge left unread shows as one outside the route until the next night.
MAX_LOOKUPS = 250
# Who merged each merge commit, as read before (#638). A merged PR's merged_by never changes, so a night reads only
# the merges it hasn't seen: re-reading 14 days of them (1,355 on 2026-12-10) took 70 minutes and held up the pack
# loop. An unread one isn't kept, so the next night tries it again. Entries older than the window are dropped.
# The reads run WORKERS at once (2026-12-11: 1,274 one after another, with timeouts, took 80 minutes).
# The categories aren't cached: the route's log and the identity are read fresh each run.
CACHE_NAME = "merge_reconciliation_merged_by.json"


def _load_merged_by(output_dir: str | Path | None) -> dict[str, dict[str, str]]:
    try:
        data = json.loads((_out(output_dir) / CACHE_NAME).read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict) and v.get("by")} if isinstance(data, dict) else {}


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
    from concurrent.futures import ThreadPoolExecutor

    from auditor import github_auth, server_merge

    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    hub = hub or GitHubReadHub()
    ident = github_auth.merge_identity() if identity is None else identity
    # A GitHub App is an identity though its login couldn't be read this run: nothing is missing to configure.
    ident_unread = identity is None and not ident and github_auth.merge_credential().kind == github_auth.APP
    own = {o.lower() for o in (github_auth.merge_owners() if owners is None else owners)}
    logged = set(server_merge.merged_shas(output_dir))
    # A merge call that ended in error (it may have merged) has no merge sha in the log: it is settled here, by the
    # repo and PR it was for, as the route's own merge when GitHub names the merge identity.
    errored = {(str(r.get("repo")), r.get("pr")) for r in server_merge.read_log(output_dir)
               if r.get("outcome") == "error"}
    known = _load_merged_by(output_dir)
    # kept while in the window, whether or not this run reads its repo (a --repo run mustn't drop the others)
    seen = {k: v for k, v in known.items() if (t := _when(v.get("merged_at"))) is not None and t >= since}
    lookups = hits = 0
    per: dict[str, Any] = {}
    counts = {c: 0 for c in CATEGORY_MEANING}
    flagged: list[dict[str, Any]] = []
    unproven_rows: list[dict[str, Any]] = []
    total = 0
    want = targets if targets is not None else _targets(repos)
    # Every repo's merges, then every merger not cached yet (MAX_LOOKUPS a repo), each read :data:`WORKERS` at once:
    # one slow or failing read (30 s to time out) doesn't hold up the rest.
    with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="merge-reconcile") as ex:
        listed = list(ex.map(lambda t: merged_into_dev(t[1], hub, since), want))
        asks = [(slug, m) for (_name, slug), (merges, _err) in zip(want, listed, strict=True)
                for m in [m for m in merges if m["merge_sha"] not in known][:MAX_LOOKUPS]]
        read = dict(zip([m["merge_sha"] for _slug, m in asks],
                        ex.map(lambda a: _merged_by(a[0], a[1]["pr"], hub), asks), strict=True))
    for (name, _slug), (merges, err) in zip(want, listed, strict=True):
        rows = []
        read_here = 0
        for m in merges:
            if (hit := known.get(m["merge_sha"])) is not None:
                by: str | None = hit["by"]
                hits += 1
            elif m["merge_sha"] in read:
                by = read[m["merge_sha"]]
                read_here += 1
            else:
                by = None
            if by:
                seen[m["merge_sha"]] = {"by": by, "merged_at": str(m["merged_at"])}
            # only the identity's merge is settled (#1600): anyone else's is sorted as if the call was never made
            settled = bool(ident) and (by or "").lower() == ident.lower() and (name, m["pr"]) in errored
            cat = categorize(m["merge_sha"], by, logged | {m["merge_sha"]} if settled else logged, ident, own)
            row = {**m, "repo": name, "merged_by": by, "category": cat}
            if cat == UNATTRIBUTED and not ident_unread and (name, m["pr"]) in errored:
                row["route_call_errored"] = True
            rows.append(row)
        by_cat: dict[str, int] = {}
        for r in rows:
            by_cat[r["category"]] = by_cat.get(r["category"], 0) + 1
            counts[r["category"]] += 1
        per[name] = {"merged": len(rows), "by_category": by_cat, "error": err or None,
                     "outside_route": [r for r in rows if r["category"] != ROUTE]}
        flagged += [r for r in rows if r["category"] in ALERTS]
        unproven_rows += [r for r in rows if r.get("route_call_errored")]
        total += len(rows)
        lookups += read_here
    by_route = counts[ROUTE]
    rep = {"at": now.isoformat(timespec="seconds"), "since": since.isoformat(timespec="seconds"), "days": days,
           "branch": BRANCH, "merge_identity": ident or None, "owners": sorted(own),
           "merged": total, "by_route": by_route, "share_by_route": round(by_route / total, 4) if total else None,
           "counts": counts, "meaning": CATEGORY_MEANING, "flagged": flagged, "unaccounted": total - by_route,
           "unproven": None if ident_unread else unproven_rows,
           "errors": sorted(n for n, r in per.items() if r["error"]), "repos": per,
           "lookups": lookups, "cached": hits}
    atomic_write_text(_out(output_dir) / REPORT_NAME, json.dumps(rep, indent=1))
    # a merge that left the window drops out
    atomic_write_text(_out(output_dir) / CACHE_NAME, json.dumps(seen, indent=0, sort_keys=True))
    return rep


def reconcile_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Pipeline tail: never raises."""
    try:
        rep = reconcile(output_dir, **kw)
    except Exception as exc:  # pipeline tail: the error is in the result
        logger.warning("merge reconciliation failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
    return {"merged": rep["merged"], "by_route": rep["by_route"], "flagged": len(rep["flagged"]),
            "unproven": None if rep["unproven"] is None else [f"{u['repo']}#{u['pr']}" for u in rep["unproven"]],
            "errors": rep["errors"], "lookups": rep["lookups"]}


def fix_for(error: str) -> str:
    """What to do about one repo's partial read, from its recorded error."""
    e = error.lower()
    if "more than" in e and "closed prs" in e:
        return ("raise MAX_PAGES in auditor/merge_enforcement.py (a merge-policy file, so a person merges the PR); "
                "the merges past it aren't checked until then")
    if "http 403" in e:  # GitHub answers a rate limit with 403 too, so it may be neither the token nor the repo
        return ("a 403 is GitHub's rate limit or a read token (GITHUB_TOKEN in the API's .env) without access to the "
                "repo: if the next nightly run fails the same way, give the token read access and rebuild audit-api")
    if any(f"http {c}" in e for c in ("401", "404")):
        return ("give the read token (GITHUB_TOKEN in the API's .env) read access to the repo, or replace it if it "
                "expired, then rebuild audit-api; the next nightly run reads it again")
    return "a GitHub error or timeout: the next nightly run retries; if it repeats, check the token and GitHub's status"


def unread(rep: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """The repos the last reconciliation couldn't read every merge into dev of: each with its error and its fix."""
    if not rep:
        return []
    raw_repos, raw_names = rep.get("repos"), rep.get("errors")
    repos: Mapping[str, Any] = raw_repos if isinstance(raw_repos, Mapping) else {}
    names: list[Any] = raw_names if isinstance(raw_names, list) else [raw_names] if raw_names else []
    out = []
    for name in names:
        row = repos.get(str(name))
        err = str((row.get("error") if isinstance(row, Mapping) else None) or "no reason recorded")[:160]
        out.append({"repo": str(name), "error": err, "fix": fix_for(err)})
    return out


def unproven(rep: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The merges whose route call ended in error with no merge identity configured (:data:`UNPROVEN_WHY`)."""
    raw = rep.get("unproven") if rep else None
    return [u for u in raw if isinstance(u, dict)] if isinstance(raw, list) else []


def fixes_text(bad: list[dict[str, str]]) -> str:
    """What to do about :func:`unread`'s repos, one sentence per fix, each naming the repos it is for."""
    by_fix: dict[str, list[str]] = {}
    for u in bad:
        by_fix.setdefault(u["fix"], []).append(u["repo"])
    return " ".join(f"For {', '.join(r[:3])}" + (f" and {len(r) - 3} more" if len(r) > 3 else "") + f": {fix}."
                    for fix, r in by_fix.items())


def load_reconciliation(output_dir: str | Path | None = None) -> dict[str, Any] | None:
    try:
        data = json.loads((_out(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None

