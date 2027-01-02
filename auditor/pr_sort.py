"""Open PRs into ``dev``, sorted by who can move each one: an agent now, a person, or the owner's approval alone.

One reading serves two users: the cap on PRs agents can finish (:mod:`auditor.pr_cap`) and the owner's approval list
(:mod:`auditor.approval_list`). :func:`snapshot` reads a repo's open PRs from GitHub in one query a page, and keeps
what it read in ``reports/pr_sort/<repo>.json`` for :data:`MAX_AGE_S`, a failed read included (:data:`RETRY_S`), so
claims and pages asking at once cost one read. :func:`rows` sorts a snapshot with what this host knows at that moment:
the live leases, the landing queue's entries and the PRs agents opened (:func:`auditor.unblock.tracked`).

**Groups** (:data:`GROUPS`):

* ``agent``: an agent's PR that somebody may work now. Red CI, a conflict or a missing test is its author's
  (:func:`auditor.unblock.may_take`); a pre-merge review is any listed model's; a green one the merge route would
  merge is its credited agent's, to ask the route for. One whose author has no session here and isn't a listed model
  is nobody's, so it is a person's.
* ``ready``: held for a person with nothing else missing. Only the owner's word is.
* ``person``: waits for a person, or is held and misses something too (``missing``).
* ``moving``: no one need act: CI or a session is running, it is approved or queued to land, or it waits for another
  PR, for ``dev``, or for the nightly evidence sweep.
* ``other``: not an agent's PR, and not held.

``needs-human`` or ``human-only`` always wins over what an agent could do: a held PR is never agent work here, though
the fix loop may still repair one held only for what it touches, and the cleanup bots one that went stale
(:mod:`auditor.stale_grants`). A stale draft nobody holds is agent work while that list names it.

Read-only: no label, comment or approval is written from here.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import time
import urllib.error
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_name

from auditor import (
    awaiting_evidence, check_runs, dev_moved, landing_entries, pr_labels, pr_lease, pr_read, pre_merge_review, stale_grants, unblock,
)
from auditor.fsutil import atomic_write_text
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

DIR = "pr_sort"
MAX_AGE_S = 90
RETRY_S = 60  # after a read that failed
PAGE, MAX_PAGES = 25, 12  # 300 open PRs in a repo; more is a failed read, never a short list
# An MCP tool has 60 seconds for its whole answer (mcp_server.CALL_TIMEOUT_S), and a read is only the start of one.
READ_BUDGET_S = 35.0  # every call of a read, its retries included; one that takes longer counts as GitHub not answering
CALL_S = 20.0  # one call of it at most
ROUTE_BUDGET_S = 12.0  # the merge route's answers after it: a PR whose answer isn't in by then isn't known yet
RETRY_WAIT_S = 1.0  # before the one retry of a call GitHub answered with a 5xx
ROUTE_AGE_S = 600  # how long the merge route's answer for one commit is kept
ROUTE_ASKS = 8  # asked of the route in one read: each is a few GitHub reads
GROUPS = ("agent", "ready", "person", "moving", "other")
HELD = frozenset({pr_labels.NEEDS_HUMAN, pr_labels.HUMAN_ONLY})
WORKFLOWS_DIR = ".github/workflows/"
MERGE = "merge"  # the one need beside unblock's states
# The route's refusals that say nothing about the PR: its answer isn't known, so the PR isn't counted as agent work.
_NO_ANSWER = frozenset({"no_merge_credential", "merge_credential_misconfigured", "policy_untracked", "internal_error",
                        "pr_unreadable", "no_github_mirror"})
# What a held PR can miss beside the owner's word, in the order a person would fix them.
MISSING = {
    "conflict": "a conflict with dev",
    "ci": "green CI on its newest commit",
    "review": "the pre-merge review of its newest commit",
    "evidence": "proof from validate_patch",
    "changes": "an answer to a reviewer's request or open thread",
    "waits": "another PR, or a fix on dev",
    "draft": "what it is a draft for: its description says it waits on something, or gives no reason",
    "working": "the session working on it",
    "unknown": "GitHub's answer on whether it merges",
}

DEV_BACK = 10  # commits of dev looked at for the newest whose CI finished


def _dev_ci(back: int) -> str:
    """The CI state of a commit and of its *back* first parents: ``dev``'s own line, not the commits a merge brought."""
    older = f" parents(first: 1) {{ nodes {{ {_dev_ci(back - 1)} }} }}" if back else ""
    return f"statusCheckRollup {{ state }}{older}"


QUERY = """query($owner: String!, $name: String!, $after: String, $first: Boolean!) {
  repository(owner: $owner, name: $name) {
    dev: ref(qualifiedName: "refs/heads/dev") @include(if: $first) { target { ... on Commit { %s } } }
    owners: object(expression: "dev:.github/CODEOWNERS") @include(if: $first) { ... on Blob { text } }
    workflows: object(expression: "dev:.github/workflows") @include(if: $first) {
      ... on Tree { entries { name object { ... on Blob { text } } } } }
    pullRequests(states: OPEN, baseRefName: "dev", first: %d, after: $after,
                 orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { id number title url isDraft isCrossRepository createdAt body additions deletions changedFiles mergeable
        headRefName headRefOid
        labels(first: 50) { nodes { name } }
        latestOpinionatedReviews(first: 20) { nodes { state author { __typename } } }
        reviewThreads(last: 30) { nodes { isResolved isOutdated comments(first: 1) { nodes { author { __typename } } } } }
        files(first: 100) { pageInfo { hasNextPage } nodes { path } }
        commits(last: 40) { nodes { commit { message } } }
        tip: commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: 100) {
          pageInfo { hasNextPage }
          nodes { __typename
            ... on CheckRun { name conclusion status %s }
            ... on StatusContext { context state description } } } } } } }
      }
    }
  }
}""" % (_dev_ci(DEV_BACK - 1), PAGE, check_runs.RUN_FIELDS)

_MERGEABLE = "query($ids: [ID!]!) { nodes(ids: $ids) { ... on PullRequest { number mergeable } } }"
SETTLE_TRIES, SETTLE_WAIT_S = 2, 2.0

_REVIEW_JOB = re.compile(r"pre[-_ ]merge[-_ ]review", re.IGNORECASE)  # the workflow that sets the review status, or calls one
_GH_5XX = re.compile(r"\bHTTP 5\d\d\b")

Call = Callable[[str, dict[str, Any], float], dict[str, Any]]  # (query, variables, seconds it may take)


class Unreadable(Exception):
    """The repo's open PRs can't be told: GitHub didn't answer, or there is no GitHub repo to ask."""


# ── reading GitHub ───────────────────────────────────────────────────────────

def _gh_call(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    """Through ``gh``: a host with no token in its environment but a login."""
    out = subprocess.run(["gh", "api", "graphql", "--input", "-"], capture_output=True, encoding="utf-8",
                         errors="replace", timeout=timeout_s, check=True,
                         input=json.dumps({"query": query, "variables": variables})).stdout
    return dict(json.loads(out).get("data") or {})


def _caller(slug: str) -> Call:
    from auditor.github_auth import github_token
    from auditor.pr_intel import github_graphql

    token = github_token()
    if not token:
        return _gh_call

    def call(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        try:
            return github_graphql(token, timeout_s=timeout_s)(query, variables)
        except RuntimeError as exc:
            # a fine-grained token reads no check runs of a private repo; the agent App may
            if "not accessible by" not in str(exc) or not (app := pr_read.app_read_token_for(slug)):
                raise
            return github_graphql(app, timeout_s=timeout_s)(query, variables)

    return call


def _is_5xx(exc: Exception) -> bool:
    """Whether GitHub failed to answer, which a second try often gets past."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return isinstance(exc, subprocess.CalledProcessError) and bool(_GH_5XX.search(str(exc.stderr or "")))


def _within(call: Call, until: float) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """*call* with what is left until *until*, tried once more after a 5xx while there is time."""
    def left() -> float:
        if (s := until - time.monotonic()) <= 0:
            raise TimeoutError("GitHub took too long")
        return min(s, CALL_S)

    def ask(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        try:
            return call(query, variables, left())
        except (urllib.error.HTTPError, subprocess.CalledProcessError) as exc:
            if not _is_5xx(exc) or until - time.monotonic() <= RETRY_WAIT_S:
                raise
            logger.warning("pr_sort: GitHub answered with a server error, asking once more")
        time.sleep(RETRY_WAIT_S)
        return call(query, variables, left())

    return ask


def _settle(call: Callable[[str, dict[str, Any]], dict[str, Any]], prs: list[dict[str, Any]]) -> None:
    """Ask again for the PRs GitHub hadn't worked out yet: after every move of ``dev`` it says UNKNOWN for each open PR
    until somebody asks, and then a conflict reads as none. One still unknown after that stays so."""
    for _ in range(SETTLE_TRIES):
        open_ = {p["number"]: p for p in prs if str(p.get("mergeable") or "UNKNOWN").upper() == "UNKNOWN"}
        if not open_:
            return
        time.sleep(SETTLE_WAIT_S)
        ids = [p["id"] for p in open_.values()]
        for at in range(0, len(ids), 100):
            for n in (call(_MERGEABLE, {"ids": ids[at:at + 100]}) or {}).get("nodes") or []:
                if n and n.get("number") in open_:
                    open_[n["number"]]["mergeable"] = n.get("mergeable")


def read_github(slug: str, *, call: Call | None = None) -> dict[str, Any]:
    """``{dev_red, reviews_here, owners, prs}`` of the repo ``owner/name``: every open PR into ``dev``, as GitHub gives them."""
    owner, name = slug.split("/", 1)
    ask, after = _within(call or _caller(slug), time.monotonic() + READ_BUDGET_S), None
    prs: list[dict[str, Any]] = []
    head: dict[str, Any] = {}
    for _ in range(MAX_PAGES):
        repo = (ask(QUERY, {"owner": owner, "name": name, "after": after, "first": not head}) or {}).get("repository")
        if not isinstance(repo, dict):
            raise LookupError("GitHub names no such repo")
        head = head or repo
        page = repo["pullRequests"]
        prs += [n for n in page["nodes"] if isinstance(n, dict)]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    else:
        raise LookupError(f"more than {PAGE * MAX_PAGES} open PRs")
    _settle(ask, prs)
    return {"dev_red": _dev_red(head), "reviews_here": _reviews_here(head, prs),
            "owners": str((head.get("owners") or {}).get("text") or ""), "prs": prs}


def _dev_red(repo: Mapping[str, Any]) -> bool:
    """Whether CI failed on ``dev``'s newest commit whose CI finished. While the newest still runs, or none has started
    on it, the one before says it: a ``dev`` that was red is red until a run shows otherwise."""
    at = (repo.get("dev") or {}).get("target") or {}
    while at:
        state = str((at.get("statusCheckRollup") or {}).get("state") or "").upper()
        if state in ("FAILURE", "ERROR", "SUCCESS"):
            return state != "SUCCESS"
        at = (((at.get("parents") or {}).get("nodes")) or [{}])[0] or {}
    return False


def _reviews_here(repo: Mapping[str, Any], prs: Iterable[Mapping[str, Any]]) -> bool:
    """Whether the repo sets the pre-merge review status, so a PR without one misses its review. False only where
    ``dev``'s workflows were all read and none mentions it, and no open PR carries it: not being able to tell is True."""
    if any(c.get("context") == pre_merge_review.STATUS_CONTEXT for n in prs for c in _contexts(n).get("nodes") or [] if c):
        return True
    if not (repo.get("dev") or {}).get("target") or "workflows" not in repo:
        return True
    if (tree := repo["workflows"]) is None:  # dev was read and has no such folder
        return False
    if not isinstance(files := tree.get("entries"), list):
        return True
    for f in files:
        name = str(f.get("name") or "")
        if name.endswith((".yml", ".yaml")):
            text = (f.get("object") or {}).get("text")
            if text is None or _REVIEW_JOB.search(name) or _REVIEW_JOB.search(text):
                return True
    return False


# ── what is kept of a PR ─────────────────────────────────────────────────────

NO_REVIEWS = "no review is recorded in this repo: it has no pre-merge review check"


def _ci(contexts: Mapping[str, Any] | None) -> str:
    """green, red, pending or none: the newest commit's checks but the pre-merge review's own status."""
    nodes = [c for c in (contexts or {}).get("nodes") or [] if isinstance(c, dict)]
    checks = [c for c in check_runs.current(nodes) if c.get("context") != pre_merge_review.STATUS_CONTEXT]
    if any(check_runs.is_red(c) for c in checks):
        return "red"
    if not checks:
        return "none"
    unread = ((contexts or {}).get("pageInfo") or {}).get("hasNextPage") is not False
    return "pending" if unread or any(check_runs.pending(c) for c in checks) else "green"


def _contexts(n: Mapping[str, Any]) -> dict[str, Any]:
    """The checks of a PR's newest commit, {} when those read are another commit's."""
    tip = ((n.get("tip") or {}).get("nodes") or [{}])[-1].get("commit") or {}
    return ((tip.get("statusCheckRollup") or {}).get("contexts") or {}) if tip.get("oid") == n.get("headRefOid") else {}


def _review(contexts: Mapping[str, Any] | None, *, here: bool) -> tuple[str, str]:
    """(passed, not_needed, missing or not_recorded, what the status says) for the newest commit's pre-merge review.
    *here*: the repo sets that status (:func:`_reviews_here`); where none does, its absence says nothing."""
    for c in (contexts or {}).get("nodes") or []:
        if isinstance(c, dict) and c.get("context") == pre_merge_review.STATUS_CONTEXT:
            note = str(c.get("description") or "")[:200]
            if check_runs.outcome(c) != "SUCCESS":
                return "missing", note
            return ("not_needed" if note.startswith("not needed") else "passed"), note
    return ("missing", "") if here else ("not_recorded", NO_REVIEWS)


def _from_bot(author: Any) -> bool:
    return isinstance(author, dict) and author.get("__typename") == "Bot"


def _objections(n: Mapping[str, Any]) -> int:
    """People's open objections: a review asking for changes, an unresolved thread on current code."""
    asked = sum(1 for r in (n.get("latestOpinionatedReviews") or {}).get("nodes") or []
                if r and r.get("state") == "CHANGES_REQUESTED" and not _from_bot(r.get("author")))
    threads = 0
    for t in (n.get("reviewThreads") or {}).get("nodes") or []:
        if t and not t.get("isResolved") and not t.get("isOutdated"):
            first = (t.get("comments") or {}).get("nodes") or [{}]
            threads += not _from_bot((first[0] or {}).get("author"))
    return asked + threads


def _draft_kinds(body: str) -> list[str] | None:
    """Which of ``pr_labels.DRAFT_REASONS`` the body's ``Draft:`` line names; None without the line. Agents write prose
    after the reason ("sensitive. A person ..."), so words are matched without their punctuation."""
    words = pr_labels.draft_reasons(body)
    if words is None:
        return None
    return sorted({w.strip(".:()[]`*'\"\u2013\u2014") for w in words} & set(pr_labels.DRAFT_REASONS))


def facts(n: Mapping[str, Any], owners: str, *, reviews_here: bool) -> dict[str, Any]:
    """What the snapshot keeps of one PR as :data:`QUERY` gives it."""
    head = str(n.get("headRefOid") or "")
    contexts = _contexts(n)
    messages = [str(((c or {}).get("commit") or {}).get("message") or "") for c in (n.get("commits") or {}).get("nodes") or []]
    labels = sorted({str((lb or {}).get("name") or "").lower() for lb in (n.get("labels") or {}).get("nodes") or []})
    body = str(n.get("body") or "")
    view = {
        "state": "OPEN", "mergeable": n.get("mergeable"), "headRefName": n.get("headRefName"), "headRefOid": head,
        "isDraft": bool(n.get("isDraft")), "isCrossRepository": bool(n.get("isCrossRepository")), "body": body,
        "labels": [{"name": name} for name in labels], "statusCheckRollup": contexts.get("nodes") or [],
        "commits": [{"messageHeadline": m.partition("\n")[0], "messageBody": m.partition("\n")[2].lstrip("\n")}
                    for m in messages]}
    url = str(n.get("url") or "")
    seen = unblock.forge_row(view, url=url)
    files = n.get("files") or {}
    paths = [str((f or {}).get("path") or "") for f in files.get("nodes") or []]
    review, note = _review(contexts, here=reviews_here)
    return {
        "number": int(n["number"]), "title": str(n.get("title") or ""), "url": url, "head": head,
        "branch": str(n.get("headRefName") or ""), "draft": bool(n.get("isDraft")), "fork": seen["fork"],
        "created_at": str(n.get("createdAt") or ""), "labels": labels, "state": seen["state"], "agents": seen["agents"],
        "stale_state": unblock.forge_row(view, url=url, stale=True)["state"],  # while the nightly duty lists it
        "mergeable": str(n.get("mergeable") or "UNKNOWN").upper(), "ci": _ci(contexts), "review": review,
        "review_note": note, "objections": _objections(n),
        "draft_reasons": _draft_kinds(body),
        "draft_waits": stale_grants.draft_blocks(body, set(labels)) if n.get("isDraft") else "",
        "packs": awaiting_evidence.pack_ids({"messages": messages, "body": body}),
        "additions": int(n.get("additions") or 0), "deletions": int(n.get("deletions") or 0),
        "files": int(n.get("changedFiles") or 0),
        # more files than were read: one of them may have an owner
        "owned": (files.get("pageInfo") or {}).get("hasNextPage") is not False
        or any(p.startswith(WORKFLOWS_DIR) or landing_entries.owned(owners, p) for p in paths)}


# ── the snapshot ─────────────────────────────────────────────────────────────

def _age(at: Any, now: datetime) -> float:
    try:
        return (now - datetime.fromisoformat(str(at))).total_seconds()
    except (ValueError, TypeError):
        return float("inf")


def _load(file: Path) -> dict[str, Any]:
    try:
        got = json.loads(read_text_lenient(file))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _usable(kept: Mapping[str, Any], now: datetime, max_age_s: float) -> bool:
    limit = RETRY_S if kept.get("error") else max_age_s
    return 0 <= _age(kept.get("at"), now) < limit and (bool(kept.get("error")) or isinstance(kept.get("prs"), list))


def _answer(kept: Mapping[str, Any]) -> dict[str, Any]:
    if kept.get("error"):
        raise Unreadable(str(kept["error"]))
    return dict(kept)


def snapshot(output_dir: str | Path, repo: str, *, max_age_s: float = MAX_AGE_S,
             read: Callable[[str], dict[str, Any]] | None = None,
             route: Callable[[str, int], dict[str, Any]] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """``{at, dev_red, prs, route}`` of *repo*'s open PRs, read again when older than *max_age_s*. One reader at a time
    (a file lock): a caller that waited uses the other's answer. :class:`Unreadable` when GitHub can't be read, and for
    :data:`RETRY_S` after, without asking it again."""
    from auditor.merge_trust import github_slug

    now = now or datetime.now(UTC)
    file = Path(output_dir) / DIR / safe_name(f"{repo}.json")
    if _usable(kept := _load(file), now, max_age_s):
        return _answer(kept)
    if not (slug := github_slug(repo)):
        raise Unreadable(f"the server has no GitHub mirror of {repo}")
    with pr_lease.locked(file):
        if _usable(kept := _load(file), now, max_age_s):
            return _answer(kept)
        stamp = {"at": now.isoformat(timespec="seconds"), "repo": repo}
        try:
            raw = (read or read_github)(slug)
            prs = [facts(n, raw["owners"], reviews_here=raw["reviews_here"]) for n in raw["prs"]]
            new: dict[str, Any] = {**stamp, "dev_red": bool(raw["dev_red"]), "prs": prs}
        except Exception as exc:  # whatever went wrong, the count is unknown and nobody is blocked by it
            logger.exception("pr_sort: couldn't read the open PRs of %s", repo)
            new = {**stamp, "error": f"GitHub couldn't be read ({type(exc).__name__})", "route": kept.get("route") or {}}
        else:
            new["route"] = _route_answers(Path(output_dir), repo, prs, kept.get("route") or {}, now, route)
        atomic_write_text(file, json.dumps(new, indent=1, sort_keys=True))
    return _answer(new)


def _route_answers(out: Path, repo: str, prs: list[dict[str, Any]], kept: Mapping[str, Any], now: datetime,
                   ask: Callable[[str, int], dict[str, Any]] | None) -> dict[str, Any]:
    """``{head: {at, would_merge, agent, codes, reasons}}`` from the merge route, for the unheld green agent PRs. An
    answer is kept for its commit until :data:`ROUTE_AGE_S`, and past it when the route can't be asked."""
    from auditor import server_merge

    known = _tracked(out, repo)
    want = [p for p in prs if p["state"] == "green" and not p["draft"] and not p["objections"] and p["number"] in known
            and not known[p["number"]].get("handed")
            and unblock.authored(known[p["number"]], p)
            and not set(p["labels"]) & (HELD | {pr_labels.APPROVED_TO_LAND} | landing_entries.BLOCKING)]
    got = {p["head"]: kept[p["head"]] for p in want if isinstance(kept.get(p["head"]), dict)}
    due = sorted((p for p in want if not 0 <= _age((got.get(p["head"]) or {}).get("at"), now) < ROUTE_AGE_S),
                 key=lambda p: str((got.get(p["head"]) or {}).get("at") or ""))[:ROUTE_ASKS]

    def one(p: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return p["head"], (ask or (lambda r, n: server_merge.preview(r, n, output_dir=out)))(repo, p["number"])

    if due:
        pool = ThreadPoolExecutor(max_workers=4)
        asked = [pool.submit(one, p) for p in due]
        answered = wait(asked, timeout=ROUTE_BUDGET_S).done
        pool.shutdown(wait=False, cancel_futures=True)  # a late answer is asked for again on the next read
        for head, said in (f.result() for f in asked if f in answered):
            if not _NO_ANSWER & set(said.get("codes") or ()):
                got[head] = {"at": now.isoformat(timespec="seconds"), "would_merge": said.get("would_merge") is True,
                             "agent": str(said.get("agent") or ""), "codes": list(said.get("codes") or []),
                             "reasons": [str(r)[:300] for r in said.get("reasons") or []]}
    return got


# ── the sort ─────────────────────────────────────────────────────────────────

def _tracked(out: Path, repo: str) -> dict[int, dict[str, Any]]:
    """The agents' PRs of *repo*, with those the pack loop gave to a person (``handed``): still an agent's, never its work."""
    return {p["number"]: {**p, "url": url} for url, p in unblock.tracked(out, handed=True).items() if p["repo"] == repo}


def tracked_count(output_dir: str | Path, repo: str) -> int:
    """How many open PRs of *repo* agents are on record as having opened: no fewer than can be agent work."""
    return sum(not p.get("handed") for p in _tracked(Path(output_dir), repo).values())


def _missing(f: Mapping[str, Any], *, working: bool) -> list[str]:
    """What a held PR still misses beside the owner's word: keys of :data:`MISSING`."""
    have, reasons = set(f["labels"]), f["draft_reasons"]
    unproven = bool(have & landing_entries.UNPROVEN)
    checks = {
        "conflict": f["mergeable"] == "CONFLICTING",
        "ci": f["ci"] != "green",
        "review": f["review"] == "missing",
        # a draft that says it waits for evidence, with no pack whose proof could take a label off
        "evidence": unproven or (f["draft"] and pr_labels.DRAFT_EVIDENCE in (reasons or []) and not f["packs"]),
        "changes": bool(f["objections"]),
        "waits": bool(have & landing_entries.PARKED),
        "draft": bool(f["draft_waits"]) and not have & pr_labels.UNDER_WAY,  # read as the nightly stale-PR duty reads it
        "working": working or bool(have & pr_labels.UNDER_WAY),
        "unknown": f["mergeable"] not in ("MERGEABLE", "CONFLICTING"),
    }
    return [k for k in MISSING if checks[k]]


def _someone(item: Mapping[str, Any]) -> bool:
    """Whether anybody may take *item* (an author and a state): a review is any listed model's; the rest only its
    author's, which must be a listed model or one the pack loop can run."""
    from auditor.agent_tokens import LISTED_MODELS

    return any(unblock.may_take(a, item) for _, a, _ in LISTED_MODELS) or bool(pr_lease.unattended_model(item)[0])


def _sweep_next(f: Mapping[str, Any], out: Path, swept: str) -> bool:
    """Whether the test a label asks for seems to be in, so its author has nothing left to do: only the nightly sweep takes
    the label off. So it is once a commit came after *swept*, the one the sweep turned down; where it turned none down,
    once validate_patch resolved every pack the PR names. It tries each commit once (``awaiting_evidence.selected``)."""
    from auditor.agent_pack import load_pack

    if swept:
        return swept != f["head"]
    return bool(f["packs"]) and all((load_pack(out, pid) or {}).get("status") == "resolved" for pid in f["packs"])


def _sort(f: Mapping[str, Any], p: Mapping[str, Any] | None, *, out: Path, leased: bool, queued: bool, stale: bool,
          dev_red: bool, swept: str, route: Mapping[str, Any] | None) -> dict[str, Any]:
    have = set(f["labels"])

    def to(group: str, why: str, **more: Any) -> dict[str, Any]:
        return {"group": group, "why": why, "need": "", "author": p["author"] if p else "", "missing": [], **more}

    if have & HELD:
        missing = _missing(f, working=leased)
        return to("person" if missing else "ready", "held for a person", missing=missing)
    if pr_labels.APPROVED_TO_LAND in have:
        return to("moving", "approved: the landing queue has it")
    if leased or have & pr_labels.UNDER_WAY:
        return to("moving", "a session is working on it")
    if have & landing_entries.PARKED:
        return to("moving", "waits for another PR or a fix on dev")
    if queued:
        return to("moving", "the merge route queued it to land")
    if p is None or not unblock.authored(p, f):
        return to("other", "not an agent's PR")
    if p.get("handed"):
        return to("person", "the pack loop gave it to a person")
    state = dev_moved.shown(out, p["url"], f["head"], f["stale_state"] if stale else f["state"])
    if set(f["labels"]) & awaiting_evidence.NOT_RERUN and f["ci"] != "red" and state in ("test_missing", "red") and _sweep_next(f, out, swept):
        return to("moving", "its test is in: the nightly evidence sweep tries this commit and takes the label off")
    if state in unblock.STATES:
        if _someone({**p, "state": state}):
            return to("agent", "", need=state)
        return to("person", "only its author may fix it, and no session can run as that agent")
    if state == "pending":
        return to("moving", "its CI is running")
    if have & landing_entries.UNPROVEN or f["draft"] and not f["draft_waits"] and f["draft_reasons"] == [pr_labels.DRAFT_EVIDENCE]:
        return to("moving", "waits for the nightly evidence sweep")
    if state == "green" and f["objections"]:
        return to("person", "a person asked for a change, or has an open thread on it")
    if state == "green":
        if route is None:
            return to("person", "whether the merge route would merge it isn't known yet")
        if not route["would_merge"]:
            return to("person", "the merge route leaves it to a person: " + "; ".join(route["reasons"]), refused=True)
        if dev_red:  # the route's answer ahead of time leaves this out (server_merge.NOT_PREVIEWED)
            return to("moving", "waits for dev: the merge route merges nothing while it is red")
        return to("agent", "", need=MERGE, author=route["agent"])
    if state == "draft":
        return to("person", "a draft: what its description waits for isn't done")
    return to("person", "its branch name can't go into an agent's commands" if state == "bad_branch"
              else f"its state is {state}")


def rows(output_dir: str | Path, repo: str, snap: Mapping[str, Any], *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Every PR of *snap*, oldest first: its facts plus ``group``, ``need`` (an unblock state or ``merge``, for agent
    work), ``author`` (who may take it, but for a review), ``why``, ``missing`` and ``days`` open."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    known = _tracked(out, repo)
    held = pr_lease.leases(out, now=now)
    queue = landing_entries.read_entries(out).get(repo, {})
    stale = stale_grants.active(out, now)
    swept = _load(out / awaiting_evidence.REPORT_NAME).get("prs") or {}
    got = []
    for f in snap["prs"]:
        p = known.get(f["number"])
        entry = queue.get(str(f["number"])) or {}
        age = _age(f["created_at"], now)
        got.append({**f, "repo": repo, "days": int(age // 86400) if 0 <= age < float("inf") else 0,
                    **_sort(f, p, out=out, leased=(p["url"] if p else f["url"]) in held,
                            queued=bool(entry) and entry.get("head") == f["head"], stale=f["url"] in stale,
                            dev_red=bool(snap.get("dev_red")), swept=str((swept.get(f["url"]) or {}).get("head") or ""),
                            route=(snap.get("route") or {}).get(f["head"]))})
    return sorted(got, key=lambda r: (r["created_at"], r["number"]))


def group(items: Iterable[Mapping[str, Any]], name: str) -> list[Mapping[str, Any]]:
    return [r for r in items if r["group"] == name]
