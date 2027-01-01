"""The server-side merge (#546 task 5): ``POST /audit/autonomy/merge {repo, pr}`` merges a PR itself, or refuses why.

Before this, an agent asked ``/audit/autonomy/decide`` and ran its own ``gh pr merge``: every merge showed as the
owner's GitHub user, and nothing on the forge refused one decide hadn't allowed. Now the server merges with its own
identity (``github_auth.merge_credential``: a static ``AI_AUDIT_MERGE_TOKEN``, or a GitHub App whose installation
token it mints for the one repo it merges, ``auditor/merge_app.py``; never the read token) and only when every one
of these holds, all checked at call time on the PR's current head:

1. **The caller is an agent**: the request carries a per-agent token (``action_log.agent()``). The shared token, an
   auth code or a JWT is a person, who merges on GitHub, not here.
2. **The merge credential is set, one kind only, and works.** Without it nothing merges; with both the static token
   and the App configured, or the App half-configured, nothing merges; with an App whose token can't be minted for
   this repo (bad key, not installed there, GitHub down, clock skew), nothing merges. No fallback, ever.
3. **Decide allows it**, and the change touches nothing under ``.github/workflows/`` (the App has no Workflows
   permission, so GitHub would refuse it: ``workflow_change``, a person merges it). Decide
   (``autonomy.decide_pr``, not repeated here): the credited agent's rank is ``merge`` in the
   PR's tier, under the ceiling, the change isn't sensitive, touches no policy path, no suspension covers it, a
   validate_patch run by that agent's token resolved packs on this exact diff, and it isn't a draft. Or a live
   **grant** (``auditor/merge_grants.py``) covers the agent and repo in every tier present where the rank is
   ``pr`` (decide takes the lowest rank over every tier the change touches) and no config override pins any of them:
   then decide is asked again with the grants as overrides for those units, so every other rule above still applies.
4. **The caller is the agent decide credits**: the agent whose token validated the diff is the one asking.
5. **The PR, as GitHub has it now** (read with the merge identity): open, not a draft, based on ``dev`` (never
   ``main``), ``mergeable`` true (not false, not still computing), and its head the same commit decide judged (decide
   reads the head and the diff in parallel, so a push while it read shows here as a different head, or below).
   And the diff and file list decide judged are that head's: read again pinned to the sha (``compare
   dev...sha``), they make the same change (the same fingerprint, the same blob for a binary file).
   And they make it in the same place on ``dev`` as it is now (:func:`_on_dev`): a PR's diff is against the commit it
   branched from, so it doesn't show what ``dev`` changed next to it since. Where ``dev`` changed none of the PR's
   files there is nothing to compare; otherwise GitHub's test merge onto ``dev`` must make the change decide judged,
   with the same lines around it. The merge call can't pin ``dev``, so a push to it in the seconds after isn't seen.
6. **CI is green on that head**: the check rollup for that exact sha reads ``SUCCESS`` (``repo_readiness
   .rollup_result``). Pending, missing, failing or unreadable is not green.
   And ``dev`` isn't red (:func:`_dev_ci`): of the checks that passed on the PR, none fails in its newest finished run
   on ``dev``. A PR that holds the commit it fails on and passes it has the fix, and merges. ``dev``'s tip is often
   still running, so its older commits are read until one is finished. A failed run being rerun is still a failure
   until the rerun ends, and after one that was cancelled. A check the PR didn't run holds nothing.
7. **The repo's CI counts as a merge signal** (``repo_readiness.ci_merge_signal``): CI runs the tests and is green
   on dev in a fresh readiness report.
8. **No person holds it** (#1156): the PR carries no ``needs-human`` label (whoever put it there), no person's latest
   review requests changes (a dismissed one doesn't count), and no review thread a person started is unresolved and
   not outdated. Read last, in one query, just before the merge call, so a hold put on while the route checks the
   rest still counts. A bot's review or thread holds nothing: pre-merge review has its own status check. An author
   GitHub no longer names counts as a person. A list GitHub cut short, or any answer not read whole, refuses.

Where the landing queue takes a repo's PRs by rank (``landing_entries.takes``), a PR every condition holds for is handed to
it instead of being merged (:func:`_hand_over`, outcome ``queued``): it is tested with the others on current ``dev``, and
the queue asks these conditions again (:func:`recheck`) before the test and just before it merges it.

Otherwise the merge is GitHub's merge-commit method with ``sha`` set to the checked head, so a push after the checks
makes GitHub refuse the merge (409) instead of merging unchecked commits. Anything not established is a refusal with
its reason: an exception at any step refuses, and a merge call that errors is recorded as ``error`` (it may or may
not have merged; the nightly reconciliation in ``auditor/merge_enforcement.py`` settles it by its repo and PR).

Every call, merged or refused, is written twice: onto the request's action-log line (``action_log.note``: repo, pr,
head, outcome, refusal codes, grant, merge sha; labels only) and as one line of ``reports/server_merges.jsonl`` with
the reasons in words, which the reconciliation reads.

:func:`preview` answers ahead of time for ``GET /audit/autonomy/decide``'s ``route`` block, by the same steps
(the credential from its settings, :func:`_decide` with any grant, the merge signal) for the agent decide credits,
on decide's own read of the PR: it merges, mints and logs nothing, and lists what only the route reads on GitHub
(steps 5, 6 and 8, and the App's mint) as not checked (:data:`NOT_PREVIEWED`). Decide's own ``may_merge`` stays the
rank's: a grant lets the route merge, and the route is the only way an agent merges (the house rules). Neither holds a token; any reason text is scrubbed of the
read token, the static merge token and every App token minted in this process before it is kept or returned. This file is merge policy (``autonomy.POLICY_PATHS``).
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from auditor import check_runs, landing_entries
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

LOG_NAME = "server_merges.jsonl"
BASE_BRANCH = "dev"
MERGE_METHOD = "merge"  # a merge commit, as the house rules merge
API = "https://api.github.com"
MAX_GITHUB_RESPONSE_BYTES = 20 * 1024 * 1024
REASON_MAX = 400
WORKFLOWS_DIR = ".github/workflows/"  # the App has no Workflows permission: a change here is a person's to merge
HOLD_LABEL = "needs-human"
CUT_SHORT = frozenset({"CANCELLED", "ACTION_REQUIRED", "STALE"})  # should have tested the commit, and didn't
_TESTED_NOTHING = CUT_SHORT | {"SKIPPED", "NEUTRAL"}
DEV_COMMITS = 30  # how far back dev is read for a commit whose checks all finished; a burst of merges is shorter
COMPARE_FILES_CAP = 300  # GitHub's compare lists at most this many files: a list that reaches it may be cut

# Every refusal the route gives, by its code (the action log keeps the codes; the policy page lists these).
# test_server_merge checks each code the route can give is here.
CONDITIONS: dict[str, str] = {
    "no_agent_token": "The caller sends an agent's own token: a person merges on GitHub, not here.",
    "no_merge_credential": "The server has its own merge identity (AI_AUDIT_MERGE_TOKEN, or a GitHub App: "
                           "AI_AUDIT_MERGE_APP_ID and AI_AUDIT_MERGE_APP_KEY_FILE); never the read token.",
    "merge_credential_misconfigured": "One kind of merge credential is configured, whole: not the static token and "
                                      "the GitHub App together, not an App missing its ID or key file.",
    "merge_credential_failed": "The GitHub App's installation token for this repo is minted (the key reads and "
                               "signs, the App is installed on the repo with the permissions the route needs, "
                               "GitHub answers); a failed mint never falls back to another token.",
    "no_github_mirror": "The repo has a GitHub mirror in the mirror config.",
    "pr_unreadable": "The PR can be read from GitHub, by decide and by the merge identity.",
    "no_credited_agent": "Decide credits one agent: a validate_patch run by that agent's own token resolved packs on "
                         "this exact diff.",
    "agent_mismatch": "The caller is the agent decide credits.",
    "decide": "Decide answers may_merge (rank merge in the PR's tier, under the ceiling, not sensitive, no policy "
              "path, not suspended, not a draft), or a live merge grant covers the agent, repo and tier and decide "
              "asked again with it allows the merge.",
    "workflow_change": "The PR changes no file under .github/workflows/: the merge App has no Workflows permission, "
                       "so GitHub would refuse it; a person merges it.",
    "not_open": "The PR is open (not closed or already merged).",
    "draft": "The PR is not a draft.",
    "base_not_dev": "The PR is based on dev, never main.",
    "head_moved": "The PR's head on GitHub is the commit decide judged.",
    "diff_not_head": "The diff and file list decide judged are that head's: read again pinned to the head sha, they "
                     "make the same change.",
    "diff_unreadable": "The PR's change can be read from GitHub again, pinned to the head sha.",
    "dev_moved_here": "The lines around the PR's changes are the same on dev now as where they were validated.",
    "dev_unreadable": "What dev changed since the PR branched can be read from GitHub, and where it changed the PR's "
                      "files, so can an up-to-date test merge.",
    "not_mergeable": "GitHub says the PR merges cleanly (mergeable true).",
    "mergeable_unknown": "GitHub has worked out whether it merges (mergeable not still null).",
    "ci_not_green": "The check rollup on that exact head sha reads SUCCESS; pending, missing or unreadable is not "
                    "green.",
    "dev_red": "No check that passed on the PR fails in its newest finished run on dev, unless the PR holds the dev "
               "commit it fails on: then the PR has the fix.",
    "dev_ci_unreadable": "What CI says about dev can be read from GitHub.",
    "no_merge_signal": "The repo's CI counts as a merge signal (repo_readiness.ci_merge_signal: CI runs the tests and "
                       "is green on dev, in a fresh readiness report).",
    "needs_human": "The PR doesn't carry the needs-human label.",
    "changes_requested": "No person's latest review requests changes (a dismissed review and a bot's don't count).",
    "open_thread": "No review thread a person started is unresolved, unless it is outdated (a bot's doesn't count).",
    "holds_unreadable": "The PR's labels, reviews and review threads are read whole just before the merge; a failed "
                        "read or a list cut short refuses.",
    "parked": "Where the landing queue lands the repo's PRs: the PR doesn't carry a label that says it waits (human-only, "
              "test-failing, waiting-for-pr, blocked-by-dev).",
    "left_queue": "Where the landing queue lands the repo's PRs: this commit hasn't left the queue before for failing its "
                  "test, a conflict or a file its code owner merges. A new commit is judged anew.",
    "merge_refused": "GitHub accepts the merge pinned to the checked head (a push after the checks is a 409).",
    "merge_error": "The merge call answers; one that fails is recorded as error and settled nightly by its repo and PR.",
    "policy_untracked": "The merge policy loads from the checkout's config/autonomy.yaml (in a profile, the "
                        "profile's own): an AI_AUDIT_AUTONOMY_CONFIG naming any other file refuses every merge.",
    "internal_error": "Nothing unexpected happens on the way; anything that does refuses.",
}


HOLDS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      labels(first: 100) { pageInfo { hasNextPage } nodes { name } }
      latestOpinionatedReviews(first: 100) { pageInfo { hasNextPage } nodes { state author { __typename login } } }
      reviewThreads(first: 100) {
        pageInfo { hasNextPage }
        nodes { isResolved isOutdated comments(first: 1) { nodes { author { __typename login } } } }
      }
    }
  }
}
"""


DEV_CI_QUERY = """
query($owner: String!, $name: String!, $sha: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    object(oid: $sha) { ... on Commit { parents(first: 1) { nodes { oid } } statusCheckRollup { state
      contexts(first: 100) { pageInfo { hasNextPage } nodes {
        __typename
        ... on CheckRun { name conclusion status checkSuite { databaseId } """ + check_runs.RUN_FIELDS + """ }
        ... on StatusContext { context state }
      } }
    } } }
  }
}
"""


class MergeHub(Protocol):
    """The GitHub calls the merge route makes with its own identity; :class:`GitHubMergeHub` is the real one."""

    def pull_state(self, slug: str, number: int) -> dict[str, Any]: ...
    def rollup(self, slug: str, sha: str) -> Any: ...
    def dev_ci(self, slug: str, sha: str) -> Any: ...
    def finished_checks(self, slug: str, sha: str) -> list[dict[str, Any]]: ...
    def contains(self, slug: str, commit: str, head: str) -> bool: ...
    def change_at(self, slug: str, base: str, sha: str) -> dict[str, Any]: ...
    def tip(self, slug: str, branch: str) -> str: ...
    def changed_between(self, slug: str, old: str, new: str) -> set[str] | None: ...
    def test_merge(self, slug: str, number: int) -> tuple[str, list[str]]: ...
    def holds(self, slug: str, number: int) -> Any: ...
    def merge(self, slug: str, number: int, *, sha: str, message: str) -> dict[str, Any]: ...


class TokenSource(Protocol):
    """Where the hub gets its token: a static one, or an App's minted per repo (``merge_app.AppTokenSource``)."""
    refreshable: bool

    def get(self) -> str: ...
    def invalidate(self, stale: str) -> None: ...


class StaticToken:
    """``AI_AUDIT_MERGE_TOKEN``: one token, nothing to refresh, so a 401 is final."""
    refreshable = False

    def __init__(self, token: str) -> None:
        self._token = token

    def get(self) -> str:
        return self._token

    def invalidate(self, stale: str) -> None:
        return None


class GitHubRest:
    """REST and GraphQL with one token source, which nothing else here ever sees. A 401 on a token the source can
    refresh (an App's, minted and cached) mints once more and retries the call once; never twice. A 401 means GitHub
    didn't act, so a retried write can't act twice. The merge route's hub (:class:`GitHubMergeHub`) and the tag
    route's (``server_tag.GitHubTagHub``) each add only their own calls."""

    USER_AGENT = "ai-code-auditor-merge-route"

    def __init__(self, token: str | TokenSource, api: str = API) -> None:
        source = StaticToken(token) if isinstance(token, str) else token
        if isinstance(token, str) and not token:
            raise ValueError("the merge route needs its own credential (AI_AUDIT_MERGE_TOKEN or a GitHub App)")
        self._source = source
        self.api = api

    def _authed(self, fn: Callable[[str], Any]) -> Any:
        tok = self._source.get()
        try:
            return fn(tok)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code != 401 or not self._source.refreshable:
                raise
            logger.info("merge route: GitHub answered 401 to a cached App token; minting once more")
            self._source.invalidate(tok)
            try:
                return fn(self._source.get())
            except urllib.error.HTTPError as retry_exc:
                retry_exc.close()
                raise

    def _call(self, method: str, path: str, body: Any = None, *, accept: str = "application/vnd.github+json") -> Any:
        return self._authed(lambda tok: self._send(tok, method, path, body, accept))

    def _send(self, token: str, method: str, path: str, body: Any, accept: str) -> Any:
        from urllib.parse import urlsplit

        from argus_cortex.limits import read_response

        from auditor import http_credential, http_open

        url = self.api + path
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("the GitHub API base must be http(s)")
        req = http_credential.request(url, bearer=token, method=method,
                                      data=None if body is None else json.dumps(body).encode(),
                                      headers={"Accept": accept, "Content-Type": "application/json",
                                               "User-Agent": self.USER_AGENT})
        with http_open.urlopen(req, timeout=60) as resp:
            raw = read_response(resp, MAX_GITHUB_RESPONSE_BYTES, deadline=60,
                                what="GitHub API response").decode("utf-8", errors="replace")
        if accept != "application/vnd.github+json":
            return raw
        try:
            return json.loads(raw) if raw.strip() else {}
        # ValueError covers JSONDecodeError and UnicodeDecodeError; a deeply nested body raises RecursionError.
        except (ValueError, RecursionError):
            return {}

    def _repository(self, query: str, slug: str, **variables: Any) -> dict[str, Any]:
        """What GraphQL *query* answers under ``repository`` for *slug* ({} for nothing)."""
        from auditor.pr_intel import github_graphql

        owner, name = slug.split("/", 1)
        data = self._authed(lambda tok: github_graphql(tok)(query, {"owner": owner, "name": name, **variables}))
        return (data or {}).get("repository") or {}

    def rollup(self, slug: str, sha: str) -> Any:
        from auditor.repo_readiness import ROLLUP_QUERY

        return self._repository(ROLLUP_QUERY, slug, sha=sha).get("object")


class GitHubMergeHub(GitHubRest):
    """The merge route's calls, with the merge identity's token (:class:`GitHubRest`)."""

    def pull_state(self, slug: str, number: int) -> dict[str, Any]:
        meta = self._call("GET", f"/repos/{slug}/pulls/{int(number)}") or {}
        return {"state": str(meta.get("state") or ""), "merged": bool(meta.get("merged")),
                "draft": bool(meta.get("draft")), "base": str((meta.get("base") or {}).get("ref") or ""),
                "head": str((meta.get("head") or {}).get("sha") or ""), "mergeable": meta.get("mergeable"),
                "mergeable_state": str(meta.get("mergeable_state") or ""), "title": str(meta.get("title") or "")}

    def dev_ci(self, slug: str, sha: str) -> Any:
        """A commit's check rollup and its first parent, as :data:`DEV_CI_QUERY` reads them."""
        return self._repository(DEV_CI_QUERY, slug, sha=sha).get("object")

    def finished_checks(self, slug: str, sha: str) -> list[dict[str, Any]]:
        """Every finished check run of a commit, those a rerun replaced included: the rollup has only the newest."""
        rows: list[dict[str, Any]] = []
        page = 1
        while True:
            got = self._call("GET", f"/repos/{slug}/commits/{quote(sha, safe='')}/check-runs"
                                    f"?filter=all&status=completed&per_page=100&page={page}")
            rows += got["check_runs"]
            if not got["check_runs"] or len(rows) >= int(got["total_count"]):
                return rows
            page += 1

    def contains(self, slug: str, commit: str, head: str) -> bool:
        """Whether *head* has *commit* in its history."""
        meta = self._call("GET", f"/repos/{slug}/compare/{quote(commit, safe='')}...{quote(head, safe='')}?per_page=1")
        return (meta or {}).get("status") in ("ahead", "identical")

    def change_at(self, slug: str, base: str, sha: str) -> dict[str, Any]:
        """The change *sha* makes against *base* (three dots: from their merge base, as a PR shows it), pinned to
        that commit: its diff and ``files`` (``[{filename, status, sha}]``, None when GitHub cut the list). *base* is
        a branch name, so it is resolved to its commit once: both reads compare against the same commit even when the
        branch moves between them."""
        try:
            base = self.tip(slug, base) or base  # *base* may already be a commit sha (a test merge's parent)
        except (OSError, ValueError):  # a base GitHub names no branch for is compared as it was given
            logger.debug("merge route: %r names no branch for %s; comparing it as given", base, slug)
        path = f"/repos/{slug}/compare/{quote(base, safe='')}...{quote(sha, safe='')}"
        diff = self._call("GET", path, accept="application/vnd.github.diff")
        # per_page paginates commits only; GitHub returns the full files list (up to COMPARE_FILES_CAP) on page 1.
        meta = self._call("GET", path + "?per_page=1") or {}
        got = meta.get("files")
        files = None if not isinstance(got, list) or len(got) >= COMPARE_FILES_CAP else [
            {"filename": str(f.get("filename") or ""), "status": str(f.get("status") or ""),
             "sha": str(f.get("sha") or "")} for f in got if isinstance(f, dict)]
        return {"diff": str(diff or ""), "files": files}

    def tip(self, slug: str, branch: str) -> str:
        meta = self._call("GET", f"/repos/{slug}/branches/{quote(branch, safe='')}") or {}
        return str((meta.get("commit") or {}).get("sha") or "")

    def changed_between(self, slug: str, old: str, new: str) -> set[str] | None:
        """Every path (both sides of a rename) *new* changed since its merge base with *old*, or None when GitHub's
        list is missing or cut short."""
        # per_page paginates commits only; GitHub returns the full files list (up to COMPARE_FILES_CAP) on page 1.
        meta = self._call("GET", f"/repos/{slug}/compare/{quote(old, safe='')}...{quote(new, safe='')}?per_page=1")
        got = (meta or {}).get("files")
        if not isinstance(got, list) or len(got) >= COMPARE_FILES_CAP or not all(isinstance(f, dict) for f in got):
            return None
        return {str(f[k]) for f in got for k in ("filename", "previous_filename") if f.get(k)}

    def test_merge(self, slug: str, number: int) -> tuple[str, list[str]]:
        """GitHub's test merge of the PR and its parents (the base commit it was made on, the PR's head); ("", [])
        when there is none. GitHub makes it again in its own time, so its base can be an older ``dev``."""
        meta = self._call("GET", f"/repos/{slug}/pulls/{int(number)}") or {}
        sha = str(meta.get("merge_commit_sha") or "")
        if not sha:
            return "", []
        commit = self._call("GET", f"/repos/{slug}/git/commits/{quote(sha, safe='')}") or {}
        return sha, [str(p.get("sha") or "") for p in commit.get("parents") or [] if isinstance(p, dict)]

    def holds(self, slug: str, number: int) -> Any:
        """The PR's labels, each reviewer's latest review and the review threads, as :data:`HOLDS_QUERY` reads them."""
        return self._repository(HOLDS_QUERY, slug, number=int(number)).get("pullRequest")

    def merge(self, slug: str, number: int, *, sha: str, message: str) -> dict[str, Any]:
        got = self._call("PUT", f"/repos/{slug}/pulls/{int(number)}/merge",
                         {"merge_method": MERGE_METHOD, "sha": sha, "commit_message": message}) or {}
        return {"merged": bool(got.get("merged")), "sha": str(got.get("sha") or ""),
                "message": str(got.get("message") or "")}


@dataclass
class Outcome:
    """One call of the merge route: what was checked and what happened."""
    repo: str
    pr: int
    agent: str = ""  # the caller's token's agent ("" for none)
    credited: str = ""  # the agent decide credits
    head: str = ""
    outcome: str = "refused"  # merged | queued (handed to the landing queue) | refused | error
    merge_sha: str = ""
    codes: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    rank: str = ""
    unit: str = ""
    grant: str | None = None
    decision: dict[str, Any] | None = None
    record_error: str = ""
    labels: frozenset[str] = frozenset()  # the PR's, as :func:`check_holds` read them
    red_on_dev: dict[str, str] = field(default_factory=dict)  # why ``dev_red`` refused: check -> the dev commit it fails on

    @property
    def merged(self) -> bool:
        return self.outcome == "merged"

    def refuse(self, code: str, reason: str) -> None:
        self.codes.append(code)
        self.reasons.append(_scrub(reason)[:REASON_MAX])

    def note_record_error(self, reason: str) -> None:
        cleaned = _scrub(reason)[:REASON_MAX]
        self.record_error = f"{self.record_error}; {cleaned}"[:REASON_MAX] if self.record_error else cleaned

    def as_dict(self) -> dict[str, Any]:
        return {"merged": self.merged, "outcome": self.outcome, "repo": self.repo, "pr": self.pr,
                "agent": self.agent or None, "credited_agent": self.credited or None, "head": self.head or None,
                "merge_sha": self.merge_sha or None, "codes": list(self.codes), "reasons": list(self.reasons),
                "rank": self.rank or None, "unit": self.unit or None, "grant": self.grant,
                "red_on_dev": dict(self.red_on_dev), "decision": self.decision, "record_error": self.record_error or None}


def _scrub(text: str) -> str:
    """*text* with any GitHub token (the read token, the static merge token, an App token minted here), should one
    ever appear in it, replaced."""
    from auditor import merge_app
    from auditor.github_auth import github_token, merge_token

    out = str(text)
    for secret in (merge_token(), github_token(), *merge_app.live_tokens()):
        if secret and len(secret) >= 8:
            out = out.replace(secret, "[redacted]")
    return out


def _canon(agent: str) -> str:
    from auditor.trailers import parse_agent

    return parse_agent(agent) if agent else ""


def _with_grants(cfg: Any, agent: str, repo: str, grants: dict[str, dict[str, Any]]) -> Any:
    """*cfg* with each grant in *grants* (by tier) as the most specific override (this agent, that tier and repo at
    ``merge``), for this one decision. The ceiling stays as it is: a pin is honoured above it, and raising it
    would lift every other tier and repo in the decision. Nothing else in the config changes."""
    pins = tuple({"agent": agent, "tier": tier, "repo": repo, "rank": "merge",
                  "reason": f"merge grant {g['id']} by {g.get('by')} until {g.get('expires')}: {g.get('reason')}"}
                 for tier, g in grants.items())
    # Pins are the grant. Raising the config ceiling would lift every other tier and repo
    # in this decision, including when grants is empty. _unit_rank honours a pin above the ceiling.
    return dataclasses.replace(cfg, overrides=(*cfg.overrides, *pins))


def _grants_for(d: Any, cfg: Any, agent: str, repo: str, output_dir: str | Path | None,
                now: datetime) -> dict[str, dict[str, Any]] | None:
    """The grant for every tier present in the change where decide's rank is ``pr`` (decide takes the lowest rank
    over every tier present, so each needs one), or None when one of them has none, is pinned by a config override
    (a pin beats a grant) or sits at ``report`` (a grant lifts ``pr``, never a lower rank)."""
    from auditor import autonomy, merge_grants

    tiers = dict(d.tiers) or {d.unit.rsplit("/", 1)[-1]: d.rank}
    out: dict[str, dict[str, Any]] = {}
    for tier, rank in tiers.items():
        if rank == "merge":
            continue
        if rank != "pr" or autonomy._override(cfg, agent, tier, repo) is not None:
            return None
        g = merge_grants.covering(agent, repo, tier, output_dir=output_dir, now=now)
        if not g:
            return None
        out[tier] = g
    return out or None


def _decide(o: Outcome, repo: str, pr: int, *, output_dir: str | Path | None, cfg: Any,
            fetch: Callable[[str, int], dict[str, Any]], now: datetime, as_credited: bool = False) -> bool:
    """Steps 3 and 4: decide's answer (with a grant where one applies) for this PR. Fills *o*; True when it allows
    the merge. *as_credited* (:func:`preview`, which has no caller): the caller is taken to be the agent decide
    credits, the only one the route would merge for."""
    from auditor import autonomy

    d, got = autonomy.decide_pr(repo, pr, output_dir=output_dir, cfg=cfg, fetch=fetch)
    o.head, o.credited = got.head, _canon(got.agent)
    if as_credited:
        o.agent = o.credited
    if got.paths is not None and o.credited and o.credited == o.agent and not d.may_merge and d.rank == "pr":
        grants = _grants_for(d, cfg, o.credited, repo, output_dir, now)
        if grants:
            d2, got2 = autonomy.decide_pr(repo, pr, output_dir=output_dir,
                                          cfg=_with_grants(cfg, o.credited, repo, grants), fetch=fetch)
            if got2.head == got.head and _canon(got2.agent) == o.credited:
                o.grant = ",".join(dict.fromkeys(str(g["id"]) for g in grants.values()))
                d = d2
    o.rank, o.unit, o.decision = d.rank, d.unit, d.as_dict()
    allowed = True
    if got.paths is None:
        o.refuse("pr_unreadable", f"decide couldn't read the PR: {got.problem}")
        return False
    if not o.credited:
        o.refuse("no_credited_agent", f"decide credits no agent for this PR's diff: {got.problem}")
        allowed = False
    elif o.credited != o.agent:
        o.refuse("agent_mismatch", f"decide credits {o.credited} (whose token validated this diff), not the caller "
                                   f"{o.agent}: only that agent's own token may ask the server to merge it")
        allowed = False
    workflows = [p for p in got.paths if str(p).strip().removeprefix("./").startswith(WORKFLOWS_DIR)]
    if workflows:
        o.refuse("workflow_change", f"the PR changes {workflows[0]}: the merge App has no Workflows permission, so "
                                    "GitHub refuses its merge; a person merges this PR")
        allowed = False
    if not d.may_merge:
        why = d.reason if not o.grant else f"even with grant {o.grant}: {d.reason}"
        o.refuse("decide", f"decide answers rank {d.rank} for {d.unit}, not merge: {why}")
        allowed = False
    return allowed


def check_pull(o: Outcome, hub: MergeHub, slug: str, pr: int) -> Any:
    """Steps 5 and 6: the PR as GitHub has it now, and CI on the head decide judged. The rollup it read, or None."""
    from auditor import repo_readiness

    try:
        st = hub.pull_state(slug, pr)
    except Exception as exc:  # noqa: BLE001 — anything that stops the read refuses: nothing is established
        o.refuse("pr_unreadable", f"GitHub: the PR couldn't be read: {type(exc).__name__}: {exc}")
        return None
    if st.get("merged") or st.get("state") != "open":
        o.refuse("not_open", f"the PR is {'merged' if st.get('merged') else st.get('state') or 'not open'}")
    if st.get("draft"):
        o.refuse("draft", "the PR is a draft")
    base = str(st.get("base") or "")
    if base != BASE_BRANCH:
        o.refuse("base_not_dev", f"the PR is based on {base or 'an unknown branch'!r}: the merge route merges only "
                                 f"into {BASE_BRANCH}, never main")
    head = str(st.get("head") or "")
    if not head or head != o.head:
        o.refuse("head_moved", f"the PR's head is {head[:12] or 'unknown'} but decide judged "
                               f"{o.head[:12] or 'no head'}: ask again once it settles")
        return None
    m = st.get("mergeable")
    if m is not True:
        o.refuse("not_mergeable" if m is False else "mergeable_unknown",
                 "GitHub says the PR can't be merged (a conflict with dev)" if m is False else
                 "GitHub hasn't worked out whether the PR can be merged yet: ask again in a minute")
    try:
        got = hub.rollup(slug, head)
        ci = repo_readiness.rollup_result(got, head, where="the PR head")
    except Exception as exc:  # noqa: BLE001 — CI that can't be read is not green
        o.refuse("ci_not_green", f"CI on {head[:12]} couldn't be read: {type(exc).__name__}: {exc}")
        return None
    if ci.status != repo_readiness.PASS:
        o.refuse("ci_not_green", f"CI on the head is not green: {ci.detail}")
    return got


def commit_checks(commit: Any) -> list[dict[str, Any]]:
    """The checks of a commit GitHub answered with its rollup, without the cancelled runs a later one replaced; [] when
    none started. ValueError when the list was cut short or isn't the shape asked for."""
    if not isinstance(commit, dict):
        raise ValueError("GitHub doesn't have the commit")
    rollup = commit.get("statusCheckRollup")
    return check_runs.current(_whole(rollup, "contexts")) if rollup is not None else []


def _suite(check: dict[str, Any]) -> dict[str, Any]:
    got = check.get("checkSuite")
    return got if isinstance(got, dict) else {}


def _before_rerun(hub: MergeHub, slug: str, sha: str, unanswered: list[dict[str, Any]]) -> list[tuple[str, bool]]:
    """``(check, red)`` for each of the *unanswered* checks (still running, or cut short) that is a rerun: how the run it
    replaced ended. A rerun keeps its check suite, so that is where the replaced run is found."""
    wanted = {(_suite(c).get("databaseId"), check_runs.label(c)) for c in unanswered if _suite(c).get("databaseId")}
    if not wanted:
        return []
    last: dict[tuple[Any, str], dict[str, Any]] = {}
    for r in sorted(hub.finished_checks(slug, sha), key=lambda r: int(r["id"])):  # ids only go up
        key = ((r.get("check_suite") or {}).get("id"), check_runs.label(r))
        if key in wanted and check_runs.outcome(r) not in _TESTED_NOTHING:
            last[key] = r
    return [(name, check_runs.is_red(r)) for (_, name), r in last.items()]


def failing_on_dev(hub: MergeHub, slug: str, names: set[str]) -> dict[str, str]:
    """``{check: dev commit}`` for each check of *names* whose newest finished run on ``dev`` failed. Read back from the
    tip, along first parents, to the first commit with every check finished and none of *names* still without an answer
    for being cancelled (:data:`DEV_COMMITS` at most): a cancelled run tested nothing, so the one before it stands. A
    run being rerun counts as it ended until a rerun ends with an answer: a cancelled one gives none."""
    newest: dict[str, tuple[str, bool]] = {}
    sha = hub.tip(slug, BASE_BRANCH)
    if not sha:
        raise ValueError("GitHub named no dev commit")
    for _ in range(DEV_COMMITS):
        commit = hub.dev_ci(slug, sha)
        rows = commit_checks(commit)
        running = [c for c in rows if check_runs.pending(c)]
        ended = [(check_runs.label(c), check_runs.is_red(c)) for c in rows
                 if not check_runs.pending(c) and check_runs.outcome(c) not in _TESTED_NOTHING]
        unanswered = [*running, *(c for c in rows if check_runs.outcome(c) in CUT_SHORT)]
        ended += _before_rerun(hub, slug, sha, [c for c in unanswered if check_runs.label(c) in names - newest.keys()])
        here: dict[str, bool] = {}
        for name, red in ended:
            here[name] = here.get(name, False) or red
        for name, red in here.items():
            newest.setdefault(name, (sha, red))
        cut_short = {check_runs.label(c) for c in rows if check_runs.outcome(c) in CUT_SHORT} & names - newest.keys()
        if here and not running and not cut_short:
            break
        parents = (commit.get("parents") or {}).get("nodes") or []
        if not parents:
            break
        sha = str(parents[0]["oid"])
    return {name: at for name, (at, red) in newest.items() if red and name in names}


def _dev_ci(o: Outcome, hub: MergeHub, slug: str, rollup: Any) -> None:
    """Step 6b: nothing merges onto a red ``dev`` but its fix. *rollup* is the PR head's own, read green: a check that
    passed there on a branch holding the commit it fails on passes because of the PR."""
    try:
        passed = {check_runs.label(c) for c in commit_checks(rollup) if check_runs.outcome(c) == "SUCCESS"}
        red = failing_on_dev(hub, slug, passed)
        held = {at: hub.contains(slug, at, o.head) for at in sorted(set(red.values()))}
    except Exception as exc:  # a dev whose CI can't be read isn't known to be green
        logger.exception("merge route: dev's CI couldn't be read for %s#%s", o.repo, o.pr)
        o.refuse("dev_ci_unreadable", f"CI on dev couldn't be read: {type(exc).__name__}: {exc}")
        return
    o.red_on_dev = {name: at for name, at in sorted(red.items()) if not held[at]}
    if o.red_on_dev:
        o.refuse("dev_red", "dev is red (" + ", ".join(f"{n} at {at[:12]}" for n, at in list(o.red_on_dev.items())[:5])
                 + "): nothing merges until it passes there; ask again then. If this PR is the fix, merge origin/dev "
                   "into it: green CI with that commit in the branch proves it")


def _pinned(o: Outcome, hub: MergeHub, slug: str, judged: dict[str, Any]) -> None:
    """Step 5b: the diff and file list decide judged belong to the head it merges. GitHub's PR read takes the head,
    the diff and the files in parallel (``GitHubHub.pull``), so a push between them can pair one head with another's
    change; the change read again pinned to that sha (``compare dev...sha``) must make the same change."""
    from auditor import merge_trust

    try:
        now = hub.change_at(slug, BASE_BRANCH, o.head)
    except Exception as exc:  # noqa: BLE001 — a change that can't be pinned to the head isn't established
        o.refuse("diff_unreadable", f"the change at {o.head[:12]} couldn't be read: {type(exc).__name__}: {exc}")
        return
    then, pinned = str(judged.get("diff") or ""), str(now.get("diff") or "")
    try:
        prints = (merge_trust.fingerprint, merge_trust.context_fingerprint, merge_trust.binary_fingerprint)
        same = bool(pinned) and all(p(then) == p(pinned) for p in prints)
        if same and merge_trust.binary_fingerprint(then):  # a binary file: its blob must be the head's as well
            blobs = merge_trust.pr_binary_blobs(then, judged.get("files"))
            same = blobs is not None and blobs == merge_trust.pr_binary_blobs(pinned, now.get("files"))
    except merge_trust.DiffError:
        same = False
    if not same:
        o.refuse("diff_not_head", f"the diff decide judged isn't the change at {o.head[:12]} (a push landed while "
                                  "the PR was read): ask again once it settles")


def _whole(pr: Any, key: str) -> list[dict[str, Any]]:
    """Every node of the list *key* of :data:`HOLDS_QUERY`'s answer; ValueError when GitHub cut it short or it isn't
    the shape asked for."""
    got = pr.get(key) if isinstance(pr, dict) else None
    nodes = got.get("nodes") if isinstance(got, dict) else None
    if not isinstance(got, dict) or not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        raise ValueError(f"GitHub gave no readable {key}")
    page = got.get("pageInfo")
    if not isinstance(page, dict) or page.get("hasNextPage") is not False:
        raise ValueError(f"GitHub didn't give all of the PR's {key}")
    return nodes


def _is_bot(author: Any) -> bool:
    """Whether GitHub says *author* is an app. No author (a deleted account) isn't known to be one."""
    return isinstance(author, dict) and author.get("__typename") == "Bot"


def check_holds(o: Outcome, hub: MergeHub, slug: str, pr: int) -> None:
    """Step 8: nobody asked for the PR to wait. Reasons never quote a review or a thread: their text is the
    reviewer's, and agents repeat these reasons."""
    try:
        got = hub.holds(slug, pr)
        labels = [n["name"].casefold() for n in _whole(got, "labels")]
        reviewers = [n["author"] for n in _whole(got, "latestOpinionatedReviews") if n["state"] == "CHANGES_REQUESTED"]
        threads = []
        for t in _whole(got, "reviewThreads"):
            if not isinstance(t["isResolved"], bool) or not isinstance(t["isOutdated"], bool):
                raise ValueError("GitHub didn't say whether a review thread is resolved")
            if not t["isResolved"] and not t["isOutdated"]:
                first = t["comments"]["nodes"]
                threads.append(first[0]["author"] if first else None)
    except Exception as exc:  # a hold that can't be ruled out holds
        logger.exception("merge route: the holds of %s#%s couldn't be read", slug, pr)
        o.refuse("holds_unreadable", "whether a person holds the PR (label, reviews, review threads) couldn't be "
                                     f"read: {type(exc).__name__}: {exc}")
        return
    o.labels = frozenset(labels)
    if HOLD_LABEL in labels:
        o.refuse("needs_human", f"the PR is labelled {HOLD_LABEL}: a person decides it")
    elif "human-only" in labels:
        o.refuse("needs_human", "the PR is labelled human-only: a person is handling it")
    people = [str((a or {}).get("login") or "a deleted account") for a in reviewers if not _is_bot(a)]
    if people:
        o.refuse("changes_requested", f"{', '.join(people)} requested changes: it waits until they approve it or the "
                                      "review is dismissed")
    if n := sum(not _is_bot(a) for a in threads):
        o.refuse("open_thread", f"{n} review thread{'' if n == 1 else 's'} a person started "
                                f"{'is' if n == 1 else 'are'} unresolved")


def _on_dev(o: Outcome, hub: MergeHub, slug: str, pr: int, judged: dict[str, Any]) -> None:
    """Step 5c: the change decide judged sits among the same lines on ``dev`` as it is now."""
    from auditor import merge_trust

    def unreadable(why: str) -> None:
        o.refuse("dev_unreadable", f"whether dev changed the lines around this change couldn't be told: {why}")

    diff = str(judged.get("diff") or "")
    try:
        paths = set(merge_trust.diff_paths(diff))
        tip = hub.tip(slug, BASE_BRANCH)
        if not tip:
            return unreadable("GitHub named no dev commit")
        since = hub.changed_between(slug, o.head, tip)
        if since is not None and not since & paths:
            return None
        sha, parents = hub.test_merge(slug, pr)
        if not sha or len(parents) != 2 or parents[1] != o.head:
            return unreadable("GitHub has no test merge of this head yet; ask again in a few minutes")
        if parents[0] != tip:  # made on an older dev: as good as one made now if dev left the PR's files alone since
            later = hub.changed_between(slug, parents[0], tip)
            if later is None or later & paths:
                return unreadable("dev changed this PR's files and GitHub's test merge is older than that; ask again "
                                  "in a few minutes, or merge dev into the branch and validate again")
        merged = str(hub.change_at(slug, parents[0], sha).get("diff") or "")
        same = bool(merged) and all(p(diff) == p(merged) for p in (merge_trust.fingerprint, merge_trust.context_fingerprint))
    except Exception as exc:  # a dev that can't be read isn't known to be the one validated on
        logger.exception("merge route: couldn't compare %s#%s with dev", o.repo, pr)
        return unreadable(f"{type(exc).__name__}: {exc}")
    if not same:
        o.refuse("dev_moved_here", "dev changed the lines next to this PR's changes since they were validated: merge dev "
                                   "into the branch, then validate the diff again")
    return None


def _message(o: Outcome, title: str) -> str:
    how = f"grant {o.grant}" if o.grant else f"rank {o.rank} ({o.unit})"
    return (f"{title}\n\nMerged by the ai-code-auditor merge route (#546) for {o.agent}, on {how}; "
            f"checked head {o.head}.")


def _pr_number(pr: object) -> int:
    """*pr* as a PR number (a whole number of at least 1), or ValueError/TypeError: a bool, a fractional float or a
    number below 1 never stands for another PR."""
    if isinstance(pr, bool) or not isinstance(pr, int | float | str) or (isinstance(pr, float) and not pr.is_integer()):
        raise TypeError(f"a PR number is a whole number, not {type(pr).__name__}")
    n = int(pr)
    if n < 1:
        raise ValueError("a PR number is at least 1")
    return n


def merge(repo: str, pr: int, *, agent: str, output_dir: str | Path | None = None, hub: MergeHub | None = None,
          fetch: Callable[[str, int], dict[str, Any]] | None = None, cfg: Any = None,
          now: datetime | None = None) -> Outcome:
    """Merge PR *pr* of *repo* for the agent *agent* (the caller's token's), hand it to the landing queue, or refuse why. Records every call."""
    now = now or datetime.now(UTC)
    # pr is coerced inside the guard so a bad one refuses and is recorded; pr=0 stands in until it is a PR number.
    o = Outcome(repo=repo, pr=0, agent=_canon(agent))
    try:
        o.pr = _pr_number(pr)
        _run(o, repo, o.pr, output_dir=output_dir, hub=hub, fetch=fetch, cfg=cfg, now=now)
    except Exception as exc:  # fail closed: an unexpected error refuses, with its type
        logger.exception("merge route: %s#%s", repo, pr)
        if o.outcome != "error":
            o.outcome = "refused"
        o.refuse("internal_error", f"the merge route hit an internal error ({type(exc).__name__}): nothing merged")
    try:
        record_call(o, output_dir, now)
    except Exception as exc:  # never let a record failure escape after a possible merge
        logger.exception("merge route: could not record %s#%s", repo, pr)
        o.note_record_error(f"could not record call ({type(exc).__name__}): {exc}")
    return o


def token_source(o: Outcome, cred: Any, slug: str) -> str | TokenSource | None:
    """The hub's credential: the static token, or the App's token source for *slug* with a token minted now (so a
    mint that fails refuses before anything reads GitHub). None, refused, when the App's mint fails."""
    from auditor import github_auth, merge_app

    if cred.kind == github_auth.STATIC:
        return github_auth.merge_token()
    settings = merge_app.settings_from_env()
    if settings is None:  # the settings changed between the two reads
        o.refuse("merge_credential_misconfigured", "the GitHub App settings vanished while the call read them")
        return None
    source = merge_app.AppTokenSource(merge_app.tokens_for(settings), slug)
    try:
        source.get()
    except merge_app.MintError as exc:
        o.refuse("merge_credential_failed", f"the GitHub App's token for {slug} couldn't be minted "
                                            f"[{exc.reason}]: {exc}; nothing merges and no other token is tried")
        return None
    return source


def repo_credential(o: Outcome, repo: str) -> tuple[Any, str] | None:
    """Step 2 from the settings alone (nothing minted) and the repo's GitHub slug: ``(credential, slug)``, or None
    with the refusal on *o*."""
    from auditor import github_auth, merge_trust

    cred = github_auth.merge_credential()
    if cred.kind == github_auth.MISCONFIGURED:
        o.refuse("merge_credential_misconfigured", f"the merge credential is misconfigured: {cred.problem}; "
                                                   "nothing merges: a person merges this PR")
        return None
    if cred.kind == github_auth.NONE:
        o.refuse("no_merge_credential", "the server has no merge identity (neither AI_AUDIT_MERGE_TOKEN nor a "
                                        "GitHub App is set), so nothing merges: a person merges this PR")
        return None
    slug = merge_trust.github_slug(repo)
    if not slug:
        o.refuse("no_github_mirror", f"{repo} has no GitHub mirror in the mirror config")
        return None
    return cred, slug


def merge_signal(
    repo: str,
    output_dir: str | Path | None = None,
    *,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Step 7 check shared by the merge route and Stage 2 direct landing: ``(ok, reason)`` from ``repo_readiness``."""
    from auditor import repo_readiness

    signal = repo_readiness.ci_merge_signal(repo, output_dir, now=now)
    return bool(signal), str(signal.reason)


def _signal(o: Outcome, repo: str, output_dir: str | Path | None, now: datetime) -> None:
    """Step 7: the repo's CI counts as a merge signal (a local readiness report: no GitHub read)."""
    ok, reason = merge_signal(repo, output_dir, now=now)
    if not ok:
        o.refuse("no_merge_signal", f"{repo}'s CI doesn't count as a merge signal: {reason}")


def cached_fetch(fetch: Callable[[str, int], dict[str, Any]] | None) -> Callable[[str, int], dict[str, Any]]:
    """*fetch* (default ``merge_trust.fetch_pr``) reading each PR from GitHub once, however often decide asks; a
    read that failed fails the same way again, unread."""
    from auditor import merge_trust

    cache: dict[tuple[str, int], dict[str, Any] | Exception] = {}

    def once(r: str, n: int) -> dict[str, Any]:
        if (r, n) not in cache:
            try:
                cache[(r, n)] = (fetch or merge_trust.fetch_pr)(r, n)
            except merge_trust.PrUnavailable as exc:
                cache[(r, n)] = exc
        got = cache[(r, n)]
        if isinstance(got, Exception):
            raise got
        return got

    return once


# What :func:`preview` leaves to the route itself: read on GitHub with the merge identity at call time, so decide
# would need a token minted and nine or more reads (PR state, the pinned compare twice, dev and what it changed, the CI
# rollup, dev's own CI, the holds) to say them.
NOT_PREVIEWED: dict[str, str] = {
    code: CONDITIONS[code] for code in ("merge_credential_failed", "not_open", "base_not_dev", "head_moved",
                                        "diff_not_head", "diff_unreadable", "dev_moved_here", "dev_unreadable", "not_mergeable", "mergeable_unknown", "ci_not_green",
                                        "dev_red", "dev_ci_unreadable",
                                        "needs_human", "changes_requested", "open_thread", "holds_unreadable", "parked")}


def _policy(o: Outcome, cfg: Any) -> Any:
    """*cfg*, else the autonomy config the server runs from; None, with *o* refused ``policy_untracked``, when
    ``AI_AUDIT_AUTONOMY_CONFIG`` names a file the loader refuses (``autonomy.config_file``)."""
    from auditor import autonomy

    if cfg is not None:
        return cfg
    try:
        return autonomy.load_config()
    except autonomy.ConfigRefused as exc:  # the full text names server paths: the log, not a reason a no-auth read returns
        logger.warning("%s: %s", __name__, exc)
        o.refuse("policy_untracked", CONDITIONS["policy_untracked"])
        return None


def preview(repo: str, pr: int, *, output_dir: str | Path | None = None, cfg: Any = None,
            fetch: Callable[[str, int], dict[str, Any]] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Whether the merge route would merge PR *pr* now, or hand it to the landing queue, by the route's own steps (:func:`repo_credential`,
    :func:`_decide` with its grants, :func:`_signal`), without merging, minting or reading GitHub beyond decide's
    own read of the PR (pass decide's *fetch* and it isn't read again). For ``/audit/autonomy/decide``'s ``route``
    block, which takes no token: the answer is for the agent decide credits (``agent``), the only one whose own
    token the route merges for. What only the route checks, on GitHub at call time, is listed in ``not_checked``
    (:data:`NOT_PREVIEWED`): ``would_merge`` true means every other condition holds, and the route still checks
    those. ``lands`` is ``queue`` where the route hands the PR to the landing queue, else ``merge``. Nothing is logged: it
    is a read. Never raises."""
    o, lands = Outcome(repo=repo, pr=0), "merge"
    try:
        now = now or datetime.now(UTC)
        o.pr = int(pr)
        if (cfg := _policy(o, cfg)) is not None and repo_credential(o, repo) is not None:
            _decide(o, repo, o.pr, output_dir=output_dir, cfg=cfg, fetch=cached_fetch(fetch), now=now, as_credited=True)
            if "pr_unreadable" not in o.codes:
                _signal(o, repo, output_dir, now)
            if not o.codes and landing_entries.takes(repo):
                lands = "queue"
                _left_queue(o, landing_entries.turned_away(repo, o.head, output_dir))
    except Exception as exc:  # a preview that can't be worked out says it wouldn't merge
        logger.exception("merge route preview: %s#%s", repo, pr)
        o.refuse("internal_error", f"the merge route's answer couldn't be worked out ({type(exc).__name__})")
    return {"would_merge": not o.codes, "lands": lands if not o.codes else None, "agent": o.agent or None, "grant": o.grant, "rank": o.rank or None,
            "codes": list(o.codes), "reasons": list(o.reasons), "not_checked": dict(NOT_PREVIEWED),
            "how": "would_merge true: the agent named here asks the route (POST /audit/autonomy/merge, MCP merge_pr) "
                   "with its own token; the route merges as the server and checks the not_checked conditions "
                   "itself, or hands the PR to the landing queue, which lands it (lands: queue). Otherwise the PR waits for a person: say why from reasons. The route is the only way an "
                   "agent merges, whatever may_merge says."}


def _run(o: Outcome, repo: str, pr: int, *, output_dir: str | Path | None, hub: MergeHub | None,
         fetch: Callable[[str, int], dict[str, Any]] | None, cfg: Any, now: datetime) -> None:
    if not o.agent:
        o.refuse("no_agent_token", "the merge route merges for an agent: send your own AI_AUDIT_AGENT_TOKEN as "
                                   "X-API-Token (a person merges on GitHub, not here)")
        return
    if (cfg := _policy(o, cfg)) is None:
        return  # no policy to judge by: nothing is minted or read
    checked = repo_credential(o, repo)
    if checked is None:
        return
    cred, slug = checked
    credential = token_source(o, cred, slug)
    if credential is None:
        return
    once = cached_fetch(fetch)  # one GitHub read of the PR for every decide this call makes
    hub = hub or GitHubMergeHub(credential)
    _conditions(o, hub, slug, once, output_dir=output_dir, cfg=cfg, now=now)
    if o.codes:
        return
    title = str(once(repo, pr).get("title") or f"PR #{pr}")
    if landing_entries.takes(repo):
        _hand_over(o, title, output_dir, now)
    else:
        _merge_now(o, hub, slug, title)


def _conditions(o: Outcome, hub: MergeHub, slug: str, once: Callable[[str, int], dict[str, Any]], *,
                output_dir: str | Path | None, cfg: Any, now: datetime) -> None:
    """Steps 3 to 8 for the agent and PR on *o*: *o* carries no code when every one holds."""
    repo, pr = o.repo, o.pr
    _decide(o, repo, pr, output_dir=output_dir, cfg=cfg, fetch=once, now=now)
    if "pr_unreadable" in o.codes:
        return
    rollup = check_pull(o, hub, slug, pr)
    if not o.codes:
        _pinned(o, hub, slug, once(repo, pr))
    if not o.codes:
        _on_dev(o, hub, slug, pr, once(repo, pr))
    if not o.codes:
        _dev_ci(o, hub, slug, rollup)
    _signal(o, repo, output_dir, now)
    check_holds(o, hub, slug, pr)  # the last read before the merge, and made on a refusal too: every reason is said at once


def recheck(repo: str, pr: int, *, agent: str, hub: MergeHub, slug: str, output_dir: str | Path | None,
            now: datetime) -> Outcome:
    """The route's conditions asked again, now, for a PR it handed to the landing queue: no code on the answer when it
    would hand it over again. Merges and records nothing; never raises."""
    o = Outcome(repo=repo, pr=pr, agent=_canon(agent))
    try:
        if (cfg := _policy(o, None)) is not None:
            _conditions(o, hub, slug, cached_fetch(None), output_dir=output_dir, cfg=cfg, now=now)
    except Exception as exc:  # fail closed, as :func:`merge` does
        logger.exception("merge route: asking again for %s#%s", repo, pr)
        o.refuse("internal_error", f"the merge route hit an internal error ({type(exc).__name__})")
    return o


def _left_queue(o: Outcome, why: str) -> None:
    if why:
        o.refuse("left_queue", f"this commit left the landing queue: {why}. Push a fix and validate it, or a person "
                               "decides it")


def _hand_over(o: Outcome, title: str, output_dir: str | Path | None, now: datetime) -> None:
    """Give the PR, at the head just checked, to the landing queue. Nothing merges here."""
    if held := sorted(o.labels & landing_entries.NOT_BY_RANK):
        o.refuse("parked", f"the PR is labelled {held[0]}: it isn't queued until that label is off")
        return
    _left_queue(o, landing_entries.enter(o.repo, o.pr, o.head, title=title, agent=o.agent, output_dir=output_dir, now=now))
    if not o.codes:
        o.outcome = "queued"
        o.reasons.append("handed to the landing queue: the server tests this commit with other PRs on current dev, checks "
                         "the same conditions again and merges it. Don't push to it; GET /audit/landing.json says where it "
                         "stands")


def _merge_now(o: Outcome, hub: MergeHub, slug: str, title: str) -> None:
    pr = o.pr
    try:
        got = hub.merge(slug, pr, sha=o.head, message=_message(o, title))
    except urllib.error.HTTPError as exc:
        if exc.code >= 500:  # a gateway or server error after the PUT: GitHub may have merged it all the same
            o.outcome = "error"
            o.refuse("merge_error", f"the merge call failed (GitHub answered {exc.code}): whether it merged is "
                                    "unknown; the nightly reconciliation settles it")
            return
        o.refuse("merge_refused", f"GitHub refused the merge ({exc.code}): "
                 + ("the head moved after the checks" if exc.code == 409 else
                    "it isn't mergeable as it stands" if exc.code == 405 else str(exc.reason)))
        return
    except Exception as exc:  # noqa: BLE001 — unknown whether it merged: recorded as error, settled nightly
        o.outcome = "error"
        o.refuse("merge_error", f"the merge call failed ({type(exc).__name__}): whether it merged is unknown; "
                                "the nightly reconciliation settles it by its repo and PR")
        return
    if got.get("merged") and got.get("sha"):
        o.outcome, o.merge_sha = "merged", str(got["sha"])
    else:
        o.refuse("merge_refused", f"GitHub didn't merge it: {got.get('message') or 'no reason given'}")


def record_call(o: Outcome, output_dir: str | Path | None, now: datetime) -> None:
    """The call onto its action-log line (labels only) and into the merge route's own log (reasons in words)."""
    from auditor import action_log

    req_id: str | None = None
    try:
        req_id = action_log.request_id() or None
    except Exception:  # never block recording the merge log on a missing request id
        logger.exception("merge route: could not read request id for %s#%s", o.repo, o.pr)
    p: Path | None = None
    try:
        row = {"at": now.isoformat(timespec="seconds"), "request": req_id, **o.as_dict()}
        row.pop("decision", None)
        row.pop("record_error", None)
        p = log_path(output_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True, default=str) + "\n")
    except Exception as exc:  # log and surface on Outcome instead of escaping after a merge
        logger.exception("merge route: could not append to %s", p or output_dir)
        o.note_record_error(f"could not append merge log ({type(exc).__name__}): {exc}")
    try:
        action_log.note(repo=o.repo, pr=o.pr, head=o.head[:40] or None, outcome=o.outcome, codes=o.codes,
                        credited=o.credited or None, grant=o.grant, merge_sha=o.merge_sha or None,
                        rank=o.rank or None, record_error=bool(o.record_error) or None)
    except Exception as exc:  # log and surface on Outcome instead of escaping after a merge
        logger.exception("merge route: could not note action log for %s#%s", o.repo, o.pr)
        o.note_record_error(f"could not note action log ({type(exc).__name__}): {exc}")


def log_path(output_dir: str | Path | None = None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / LOG_NAME


def read_log(output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    try:
        lines = read_text_lenient(log_path(output_dir)).splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        # a pathologically nested row raises RecursionError, which is not a ValueError: one such line must not
        # abort every other row's load.
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def merged_shas(output_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """``{merge sha: log row}`` for every merge the route made."""
    return {str(r["merge_sha"]): r for r in read_log(output_dir) if r.get("outcome") == "merged" and r.get("merge_sha")}
