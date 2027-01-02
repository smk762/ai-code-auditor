"""Unblock agent PRs: the open PRs an agent can move on, who should take each, and a lease so only one does at once.

An agent PR is blocked when its CI is red, it conflicts with ``dev``, or its only red check is the house rules'
``pre-merge review`` status (:func:`auditor.pack_loop.review_only`). One selection serves everyone who unblocks:

* :func:`selection` lists them. Its PRs are the ones an agent opened: the pack loop's own (``pack_loop/prs.json``,
  read through :func:`auditor.pack_loop._load_prs`) and those an agent registered with its own token
  (``POST /audit/prs/opened``, :mod:`auditor.opened_prs`). A person's PR is in neither, so it is never listed. Nor is
  one labelled ``needs-human`` for a handoff (a person has it; a ``touches-*`` hold alone holds only the merge), a
  draft (it waits on something its body names) unless :mod:`auditor.stale_prs` found it stale, or one merged or closed. The forge is read once per PR (:func:`gh_view`: the GitHub API, else ``gh``); the answer is kept for
  :data:`CACHE_S` so a page or an agent asking again doesn't ask GitHub again.
* A PR's CI fixes and conflicts are its author's: only the agent that opened it takes those, compared as canonical
  agent ids the way suspensions compare them (:func:`may_take`). Its review is anyone's (owner, 2026-12-20: review is
  measured as its own record, #713, so who reviews needs no longer be the author): any agent may take a PR whose only
  red check is the pre-merge review, though never the session that wrote what it reviews (house rules §2). An agent's
  list holds its own blocked PRs and every PR waiting on a review. Unattended, the pack loop still runs a session only as the author
  (:func:`auditor.pr_lease.unattended_model`), never as another model. A PR an IDE agent opened and registered waits
  for that agent to take it interactively, unless its model also runs unattended (a Claude Code model, or
  ``pr_lease.SAME_MODEL``), when the PR scanner takes it on after half an hour blocked.
* :func:`auditor.pr_lease.claim` and ``release`` are the per-PR lease (``pack_loop/pr_leases.json``): compare-and-set under a file
  lock, so two agents told the same PR can't both hold it. A lease nobody releases expires after ``pr_lease.LEASE_S``.
  The pack loop's CI pass takes the same lease around each session it starts, so an interactive agent and the loop
  never work one PR at once.

Served as ``GET /audit/work/unblock`` (``format=text`` for the instructions alone), the MCP tools ``unblock_list`` and
``unblock_claim``, and the pack-loop page's form, which copies a line fetching the instructions from that route: one
text everywhere (:func:`instructions`). Every fix is pushed to the PR's own head branch, never to a second PR.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote


from auditor import (
    agent_tokens, check_runs, dev_blocked, pr_fixes, pr_labels, pr_progress, pr_read, pre_merge_review,
    stale_grants, untrusted, waiting_pr, work,
)
from auditor.pr_lease import leases, locked, read_map
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

STATES = ("red", "conflict", "test_missing", "review")  # what blocks a PR: the states an agent can act on
_COMMIT_STATES = frozenset({"red", "conflict", "test_missing"})  # states that push commits: strictly in-family
CACHE_NAME = "unblock.json"
DONE_NAME = "unblock_done.json"  # registered PRs the forge showed merged or closed: never read again
CACHE_S = 60
VIEW_WORKERS = 8
NEEDS_HUMAN = "needs-human"
_PR_URL = re.compile(r"\Ahttps://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d{1,9})\Z")
_FIELDS = "state,mergeable,headRefName,headRefOid,statusCheckRollup,labels,isDraft,isCrossRepository,commits,body"
# A head branch name that is safe in the shell lines the steps give agents to run: no quoting, no option.
_BRANCH = re.compile(r"\A[A-Za-z0-9._/][A-Za-z0-9._/-]{0,199}\Z")


# ── who opened what ──────────────────────────────────────────────────────────

def pr_url(repo: str, number: int) -> str:
    """The forge URL of PR *number* of scanned repo *repo*, or "" when the repo has no GitHub mirror."""
    from auditor.merge_trust import github_slug

    return _pull_url(github_slug(repo), number)


def _pull_url(slug: str, number: int) -> str:
    return f"https://github.com/{slug}/pull/{int(number)}" if slug else ""


def url_for(output_dir: str | Path, repo: str, number: int) -> str:
    """The URL *repo*#*number* is tracked under (claim and release key the lease by it alike), else its forge URL."""
    for url, p in tracked(output_dir).items():
        if p["repo"] == repo and p["number"] == int(number):
            return url
    return pr_url(repo, number)


def _number(url: str) -> int:
    m = _PR_URL.match(url)
    return int(m.group(3)) if m else 0


def tracked(output_dir: str | Path, *, handed: bool = False) -> dict[str, dict[str, Any]]:
    """``{url: {repo, number, author, model, source}}`` of the open PRs an agent opened: the pack loop's (its model
    recorded) and those registered through ``POST /audit/prs/opened`` (the agent its token named). The loop's record
    comes first: it names the model the PR's sessions run on. A registered PR is only a claim of authorship until
    :func:`selection` checks it against the PR's commits (:func:`authored`). One the forge showed merged or closed
    (``unblock_done.json``) is left out, so the forge reads don't grow with every PR ever registered. A pack-loop PR
    the loop already has merged, closed, or ``needs_human`` is left out too, even when the same URL was registered.
    *handed* keeps the ``needs_human`` ones, marked ``handed``: for a list a person reads, never to work them.
    The mirror config is read once per registered repo, afresh on every call."""
    from auditor import merge_trust, opened_prs, pack_loop
    from auditor.trailers import parse_agent, session_agent

    out = Path(output_dir)
    done = read_map(out / pack_loop.REPORT_DIR / DONE_NAME)
    got: dict[str, dict[str, Any]] = {}
    # Never entered ``got``, so ``url in got`` would not drop a registration of the same URL. Without this set a
    # needs_human PR is put back into unblocking, and one the loop already knows is merged or closed is read again.
    skipped: set[str] = set()
    for url, p in pack_loop._load_prs(out).items():
        if p.get("state") in ("merged", "closed") or (p.get("needs_human") and not handed):
            skipped.add(str(url))
            continue
        if not _PR_URL.match(str(url)) or url in done:
            continue
        model = str(p.get("model") or "") or pack_loop.UNRECORDED_MODEL
        # one the scanner took on (pr_scanner.adopt) keeps the author and source it was registered with
        got[url] = {"repo": str(p.get("repo") or ""), "number": _number(url),
                    "author": str(p.get("author") or "") or session_agent(model), "model": model,
                    "source": str(p.get("source") or "") or "pack_loop", **({"handed": True} if p.get("needs_human") else {})}
    # Each lookup parses the mirror config. Kept for this call only, so the next one sees a changed config, and asked
    # inside the loop, so one that raises skips its record and not the whole list.
    slug_of = lru_cache(maxsize=None)(merge_trust.github_slug)
    for rec in opened_prs.records(out):
        agent = parse_agent(str(rec.get("agent") or ""))
        try:
            number = int(rec.get("pr") or 0)
            url = _pull_url(slug_of(str(rec.get("repo") or "")), number)
        except (TypeError, ValueError):
            continue
        # A missing or non-positive pr is not a PR. Re-indexing rec["pr"] KeyErrors when the key is absent
        # and aborts the whole call, so one malformed registration must be skipped, not fatal.
        if not agent or number < 1 or not url or url in got or url in done or url in skipped:
            continue
        got[url] = {"repo": str(rec.get("repo")), "number": number, "author": agent, "model": "",
                    "source": "registered"}
    return got


# ── what blocks it ───────────────────────────────────────────────────────────

_VIEW_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    state mergeable headRefName headRefOid isDraft isCrossRepository body
    labels(first: 50) { nodes { name } }
    commits(last: 100) { nodes { commit { messageHeadline messageBody
      statusCheckRollup { contexts(first: 100) { nodes { __typename
        ... on CheckRun { name status conclusion """ + check_runs.RUN_FIELDS + """ }
        ... on StatusContext { context state } } } } } } }
  } }
}"""


def _graphql_view(url: str, call: Callable[[str, dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """``gh pr view --json`` :data:`_FIELDS`'s shape, from one GraphQL read: the checks are the head commit's."""
    m = _PR_URL.match(url)
    if not m:
        raise ValueError(f"not a PR URL: {url[:200]}")
    data = call(_VIEW_QUERY, {"owner": m.group(1), "name": m.group(2), "number": int(m.group(3))})
    pr = ((data or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(pr, dict):
        raise LookupError(f"no pull request {url[:200]}")
    commits = [(n or {}).get("commit") or {} for n in (pr.get("commits") or {}).get("nodes") or []]
    head = (commits[-1].get("statusCheckRollup") or {}) if commits else {}
    return {"state": pr.get("state"), "mergeable": pr.get("mergeable"), "headRefName": pr.get("headRefName"),
            "headRefOid": str(pr.get("headRefOid") or ""), "isDraft": bool(pr.get("isDraft")),
            "isCrossRepository": bool(pr.get("isCrossRepository")), "body": str(pr.get("body") or ""),
            "labels": [{"name": str((lb or {}).get("name") or "")} for lb in (pr.get("labels") or {}).get("nodes") or []],
            "commits": [{"messageHeadline": c.get("messageHeadline") or "", "messageBody": c.get("messageBody") or ""}
                        for c in commits],
            "statusCheckRollup": [c for c in (head.get("contexts") or {}).get("nodes") or [] if isinstance(c, dict)]}


def _read_view(url: str) -> dict[str, Any]:
    """One read of PR *url*."""
    from auditor.github_auth import github_token

    if token := github_token():
        from auditor.pr_intel import github_graphql

        try:
            return _graphql_view(url, github_graphql(token))
        except RuntimeError as exc:
            # a fine-grained token reads no check runs of a private repo; the agent App may
            if "not accessible by" not in str(exc) or not (app := pr_read.app_read_token(url)):
                raise
            return _graphql_view(url, github_graphql(app))
    out = subprocess.run(["gh", "pr", "view", url, "--json", _FIELDS], capture_output=True, encoding="utf-8",
                         errors="replace", timeout=60, check=True).stdout
    return json.loads(out or "{}")


def gh_view(url: str) -> dict[str, Any]:
    """One PR as ``gh pr view --json`` :data:`_FIELDS` gives it. GitHub works out ``mergeable`` only once asked, so an
    open PR it doesn't know yet is read again: a pass an hour apart would otherwise miss its conflict. Through the GitHub API with the process's token
    (the API's image has no ``gh``), else through ``gh`` (a host with no token in its env but a gh login)."""
    return pr_read.settled(url, _read_view)


def state_of(view: Mapping[str, Any]) -> str:
    """red, conflict, test_missing, review, pending, green, merged, closed, draft or needs_human: what the PR waits on."""
    from auditor import pack_loop

    st = pack_loop.ci_state(dict(view))
    if st in ("merged", "closed"):
        return st
    if pr_labels.handed_off(str((lb or {}).get("name") or "") for lb in view.get("labels") or []):
        return "needs_human"  # a touches-* hold alone holds the merge, not the crew (#1456)
    names = {str((lb or {}).get("name") or "").lower() for lb in view.get("labels") or []}
    if pr_labels.WAITING_FOR_PR in names:
        return waiting_pr.STATE
    if pr_labels.BLOCKED_BY_DEV in names:
        return dev_blocked.STATE
    wants_test = (
        pr_labels.TEST_MISSING in names
        and pr_labels.NEEDS_HUMAN not in names
        and pr_labels.HUMAN_ONLY not in names
    )
    test_failing = (
        pr_labels.TEST_FAILING in names
        and pr_labels.NEEDS_HUMAN not in names
        and pr_labels.HUMAN_ONLY not in names
    )
    if view.get("isDraft") and not pr_progress.marked(view):  # a marked draft is one a session drafted
        reasons = pr_labels.draft_reasons(str(view.get("body") or ""))
        if not ((wants_test or test_failing) and (not reasons or reasons == {pr_labels.DRAFT_EVIDENCE})):
            return "draft"
    if st == "conflict":
        return "conflict"
    is_review_only = st == "red" and pack_loop.review_only(dict(view))
    if (st == "red" and not is_review_only) or test_failing:
        return "red"
    if wants_test:
        return "test_missing"
    if is_review_only:
        return "pending" if any(check_runs.pending(c) for c in view.get("statusCheckRollup") or []) else "review"
    return st


TAKE_WHY = "the agent that opened the PR fixes it, so its cost and track record are its own"
REVIEW_WHY = ("any listed model may review it (read-only external oversight when not the author family; commits stay "
              "in-family), never the session that wrote what it reviews; the author's model reviews it unattended")


def requires_in_family_commit(state: str) -> bool:
    """Whether *state* requires code commits on the PR branch (strictly in-family: author agent only)."""
    return state in _COMMIT_STATES


def may_push_commits(agent: str, author: str) -> bool:
    """Whether *agent* may push commits to a PR opened by *author*: strictly in-family (same canonical agent id)."""
    from auditor.trailers import parse_agent

    who = parse_agent(agent)
    owner = parse_agent(author)
    return bool(who and owner and who == owner)


def may_take(caller: str, item: Mapping[str, Any]) -> bool:
    """Whether agent *caller* may take *item*: its author, compared as canonical agent ids (as suspensions compare
    them), in any state; any listed model (``agent_tokens.LISTED_MODELS``) for read-only external review oversight.
    A CI fix, conflict, or missing evidence test never goes to another agent."""
    from auditor.agent_tokens import LISTED_MODELS
    from auditor.trailers import parse_agent

    who = parse_agent(caller)
    if not who:
        return False
    if may_push_commits(who, str(item.get("author") or "")):
        return True
    state = str(item.get("state") or "")
    return (
        state == "review"
        and not requires_in_family_commit(state)
        and who in {parse_agent(a) for _, a, _ in LISTED_MODELS}
    )


# ── the selection ────────────────────────────────────────────────────────────

def _views(urls: list[str], view: Callable[[str], dict[str, Any]]) -> dict[str, dict[str, Any]]:
    def one(url: str) -> tuple[str, dict[str, Any]]:
        try:
            return url, view(url)
        except (subprocess.SubprocessError, OSError, ValueError, RuntimeError, LookupError) as exc:
            # a forge that can't be read lists nothing for the PR: say so in the log, not only by its absence
            logger.warning("unblock: couldn't read %s: %s: %s", url, type(exc).__name__, str(exc)[:200])
            return url, {"error": f"{type(exc).__name__}: {exc}"[:200]}

    if not urls:
        return {}
    with ThreadPoolExecutor(max_workers=min(VIEW_WORKERS, len(urls))) as pool:
        return dict(pool.map(one, urls))


def _pr_key(url: str) -> tuple[str, int] | None:
    m = _PR_URL.match(url)
    return (f"{m.group(1)}/{m.group(2)}".lower(), int(m.group(3))) if m else None


def _waits_for(v: Mapping[str, Any], url: str) -> list[list[Any]]:
    body = str(v.get("body") or "")
    if not body:
        return []
    m = _PR_URL.match(url)
    if not m:
        return []
    owner, gh_repo, num = m.group(1), m.group(2), int(m.group(3))
    self_key = (f"{owner}/{gh_repo}".lower(), num)
    return [[slug, int(n)] for slug, n in waiting_pr.waits_for(body, owner=owner, repo=gh_repo)
            if (slug.lower(), int(n)) != self_key]


def forge_row(v: Mapping[str, Any], *, url: str = "", stale: bool = False, held: bool = False) -> dict[str, Any]:
    """What the selection keeps of one ``gh pr view``: its state, branch, whether it comes from a fork, the
    agents its commits name (``Agent:`` trailers, else known ``Co-Authored-By`` lines), and any PRs its body
    says it waits for. A *stale* draft (:mod:`auditor.stale_grants`) shows the block it would have if it were ready; one
    with none to work stays ``draft``, so the merge bot never asks for it. A view that failed to read is the same shape (empty branch, not a fork, no agents) with
    ``state`` ``unknown`` and an ``error``."""
    from auditor.trailers import agents

    if "error" in v:
        # same keys as a read row: a consumer of branch, fork or agents must not KeyError on a failed lookup
        return {"state": "unknown", "branch": "", "head": "", "fork": False, "agents": [], "marked": False,
                "merge_unknown": False, "waits_for": [], "error": v["error"]}
    branch = str(v.get("headRefName") or "")
    named: list[str] = []
    for c in v.get("commits") or []:
        if isinstance(c, Mapping):
            named += agents(f"{c.get('messageHeadline') or ''}\n\n{c.get('messageBody') or ''}")
    st = state_of(v)
    if stale and st == "draft" and (ready := stale_grants.worked_as(v, held=held)) is not None:
        st = block if (block := state_of(ready)) in (*STATES, "pending") else st
    if st in STATES and not _BRANCH.match(branch):  # never put into a shell line an agent runs
        st = "bad_branch"
    return {"state": st, "branch": branch if _BRANCH.match(branch) else "", "head": str(v.get("headRefOid") or ""),
            "fork": bool(v.get("isCrossRepository")),
            "agents": sorted(set(named)), "marked": pr_progress.marked(v),
            "merge_unknown": pr_read.merge_unknown(v), "waits_for": _waits_for(v, url)}


def _fresh(cached: Mapping[str, Any], prs: Mapping[str, Any], now: datetime, max_age_s: int) -> bool:
    """Whether the cache covers every PR and is younger than *max_age_s* at *now*. A stamp an older version wrote, or
    ``datetime.utcnow().isoformat()``, has no UTC offset: it is UTC here like every other stamp in the repo, and a
    naive one against the aware *now* raises ``TypeError``, which ``except ValueError`` would miss (:func:`pr_lease._live`
    guards the same way). A ``_meta`` that isn't a mapping is stale too."""
    try:
        at = datetime.fromisoformat(str((cached.get("_meta") or {}).get("at")))
    except (ValueError, TypeError, AttributeError):
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    rows = set(cached) - {"_meta"}
    return max_age_s > 0 and (now - at).total_seconds() < max_age_s and set(prs) <= rows


def _ended_registered(rows: Mapping[str, Any], prs: Mapping[str, Any]) -> dict[str, str]:
    """Registered PRs in *rows* the forge showed merged or closed: ``{url: state}``."""
    ended: dict[str, str] = {}
    for url, row in rows.items():
        if url == "_meta" or not isinstance(row, Mapping):
            continue
        state = row.get("state")
        if state in ("merged", "closed") and (prs.get(url) or {}).get("source") == "registered":
            ended[url] = str(state)
    return ended


def _record_done(output_dir: Path, ended: Mapping[str, str]) -> None:
    """Write merged or closed registered PRs to ``DONE_NAME``. A later call repairs a write that didn't land:
    the fresh-cache path calls this too, so a cache that already says merged is not the end of the attempt."""
    if not ended:
        return
    from auditor.pack_loop import REPORT_DIR

    done_file = output_dir / REPORT_DIR / DONE_NAME
    with locked(done_file):
        current = read_map(done_file)
        extra = {url: {"state": state} for url, state in ended.items() if current.get(url) != {"state": state}}
        if not extra:
            return
        atomic_write_text(done_file, json.dumps({**current, **extra}, indent=1, sort_keys=True))


def _read_cache(file: Path) -> dict[str, dict[str, Any]]:
    try:
        return read_map(file)
    except ValueError as exc:
        logger.warning("unblock: corrupt cache %s; refreshing: %s", file, exc)
        return {}


def _states(output_dir: Path, prs: dict[str, dict[str, Any]], view: Callable[[str], dict[str, Any]],
            now: datetime, max_age_s: int) -> dict[str, dict[str, Any]]:
    """``{url: {state, branch, fork, agents}}``, from the cache when it is fresh and covers every PR, else from the
    forge. Each change of state is logged (:func:`pr_fixes.note_states`). One refresh at a time (a file lock): a
    caller that waited for another's refresh uses its answer, so pages and agents polling at once ask the forge once.
    A registered PR seen merged or closed goes in ``DONE_NAME``, including when the cache was already fresh and an
    earlier DONE write never landed."""
    from auditor.pack_loop import REPORT_DIR

    file = output_dir / REPORT_DIR / CACHE_NAME
    cached = _read_cache(file)
    if _fresh(cached, prs, now, max_age_s):
        _record_done(output_dir, _ended_registered(cached, prs))
        return {u: v for u, v in cached.items() if u != "_meta"}
    with locked(file):
        cached = _read_cache(file)
        if _fresh(cached, prs, now, max_age_s):
            _record_done(output_dir, _ended_registered(cached, prs))
            return {u: v for u, v in cached.items() if u != "_meta"}
        stale = stale_grants.active(output_dir, now)
        rows = {url: forge_row(v, url=url, stale=url in stale, held=stale.get(url, False))
                for url, v in _views(sorted(prs), view).items()}
        # The state log, then DONE, then the cache: a PR in DONE is never read again, so its last state is logged first,
        # and a crash before the cache is written only means the next call reads the forge again.
        pr_fixes.note_states(output_dir, rows, now)
        _record_done(output_dir, _ended_registered(rows, prs))
        atomic_write_text(file, json.dumps({"_meta": {"at": now.isoformat(timespec="seconds")}, **rows}, indent=1,
                                           sort_keys=True))
    return rows


def authored(p: Mapping[str, Any], st: Mapping[str, Any]) -> bool:
    """Whether the PR is the agent's it is tracked as: never a fork's, and a registered one only when its commits
    name that agent. Registering takes any open PR into dev, a person's included, and the forge's author is the
    owner's login on every agent PR, so the commits are what tells an agent's PR from anyone else's."""
    from auditor.trailers import parse_agent

    if st.get("fork"):
        return False
    if p["source"] != "registered":
        return True
    return parse_agent(p["author"]) in {parse_agent(a) for a in st.get("agents") or []}


def _reverse_deps(prs: Mapping[str, Mapping[str, Any]],
                  shown: Mapping[str, Mapping[str, Any]]) -> dict[tuple[str, int], list[str]]:
    """Map ``(slug_lower, number)`` to sorted canonical ``"<repo>#<num>"`` refs of open PRs waiting on it."""
    blocked_by: dict[tuple[str, int], dict[str, tuple[str, int]]] = {}
    for wait_url, wait_p in prs.items():
        st = shown.get(wait_url) or {}
        if st.get("state") in ("merged", "closed", "unknown") or st.get("fork"):
            continue
        wait_key = _pr_key(wait_url)
        wait_repo = str(wait_p.get("repo") or "")
        wait_num_raw = wait_p.get("number")
        ref = f"{wait_repo}#{wait_num_raw}"
        try:
            sort_num = int(wait_num_raw) if wait_num_raw is not None else 0
        except (TypeError, ValueError):
            sort_num = 0
        for dep in st.get("waits_for") or []:
            if not isinstance(dep, (list, tuple)) or len(dep) != 2:
                continue
            try:
                target = (str(dep[0]).lower(), int(dep[1]))
            except (TypeError, ValueError):
                continue
            if wait_key is not None and target == wait_key:
                continue
            blocked_by.setdefault(target, {})[ref] = (wait_repo, sort_num)
    return {
        target: [ref for ref, _ in sorted(refs.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[0]))]
        for target, refs in blocked_by.items()
    }


def selection(output_dir: str | Path, *, view: Callable[[str], dict[str, Any]] | None = None,
              now: datetime | None = None, max_age_s: int = CACHE_S,
              states: Sequence[str] = STATES, with_head: bool = False) -> list[dict[str, Any]]:
    """The blocked agent PRs (or those in *states*: merge_bot's are ``green``), prioritized by reverse-dependency
    impact (``blocks_count`` descending, then oldest-numbered first within a repo): each with its state, author, the
    agent that should take it and why, ``blocks_count`` / ``blocks_prs``, and its live lease (or None); with
    *with_head*, its head commit too, and whether it is marked in progress (:mod:`auditor.pr_progress`). A green PR
    the merge route refused until dev is merged in is ``conflict`` (:mod:`auditor.dev_moved`), and so is a red one
    dev has the fix for. The ones the nightly duty found stale (``stale``, :mod:`auditor.stale_prs`) come after all the
    others."""
    from auditor import dev_moved

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    prs = tracked(out)
    shown = _states(out, prs, view or gh_view, now, max_age_s)
    held = leases(out, now=now)
    stale = stale_grants.active(out, now)
    rev_deps = _reverse_deps(prs, shown)
    items = []
    for url, p in prs.items():
        st = shown.get(url) or {}
        state = st.get("state")
        state = dev_moved.shown(out, url, str(st.get("head") or ""), str(state or ""))
        if state not in states or not authored(p, st):
            continue
        key = _pr_key(url)
        blocks_prs = list(rev_deps.get(key, ())) if key is not None else []
        items.append({"url": url, "repo": p["repo"], "number": p["number"], "state": state,
                      "branch": st.get("branch") or "", "author": p["author"], "source": p["source"],
                      "model": p["model"], "take": p["author"],
                      "why": REVIEW_WHY if st["state"] == "review" else TAKE_WHY, "lease": held.get(url),
                      "stale": url in stale, "blocks_count": len(blocks_prs), "blocks_prs": blocks_prs,
                      **({"head": str(st.get("head") or ""), "marked": bool(st.get("marked"))} if with_head else {})})
    return sorted(items, key=lambda i: (i["stale"], -i["blocks_count"], i["repo"], i["number"]))


# ── the instructions ─────────────────────────────────────────────────────────

def _claim_path(repo: str, number: int | str) -> str:
    """One claim/release path. ``<``, ``>`` and ``/`` are percent-encoded; ``.`` and ``..`` are refused.

    Quoting leaves a dot-segment as itself (``.`` is unreserved), and a client normalises
    ``/audit/work/unblock/../<number>`` or ``.../demo/..`` onto another route. Reject those names before
    the path is built. *number* is int | str (the instructions pass ``<number>``): quote it like the repo,
    or a ``/``, ``?`` or ``#`` in it rewrites the claim path or query an agent is told to curl. Each
    placeholder stays literal on its own; a real name is encoded.
    """
    name, num = str(repo), str(number)
    # the generic instructions name the slots; they are not a repo or a PR number from the forge.
    # each stays literal on its own, so a real repo can be paired with <number> (and the reverse)
    if name in {".", ".."}:
        raise ValueError(f"not a repo name: {name!r}")
    if num in {".", ".."}:
        raise ValueError(f"not a PR number: {num!r}")
    name_seg = name if name == "<repo>" else quote(name, safe='')
    num_seg = num if num == "<number>" else quote(num, safe='')
    return f"/audit/work/unblock/{name_seg}/{num_seg}"


def steps(base: str, item: Mapping[str, Any] | None = None) -> list[str]:
    """What to do with one PR, unnumbered: claim, the work its state asks for, push to its own branch, release."""
    auth = work.WRITE_HEADERS
    repo, number = (item["repo"], item["number"]) if item else ("<repo>", "<number>")
    url, branch = (item["url"], item["branch"] or "<head branch>") if item else ("<url>", "<head branch>")
    claim_url = f"{base}{_claim_path(repo, number)}"
    state = item["state"] if item else ""
    fix = ("Red CI: read the failed checks (`gh pr checks " + url + "`, then "
           "`gh api repos/<owner>/<repo>/actions/jobs/<job>/logs | tail -200`, both from the check's URL, "
           "never a whole log uncapped). If the failure is unrelated or intermittent, rerun it once "
           "(`gh run rerun <run> --failed`) and stop. If its cause is outside the PR (the same check fails on dev or on "
           "PRs that share nothing with this one, or a dependency's new release broke it), change nothing: add "
           f"{pr_labels.BLOCKED_BY_DEV} through REST (`gh api repos/<owner>/<repo>/issues/{number}/labels "
           f"-f 'labels[]={pr_labels.BLOCKED_BY_DEV}'`) with a comment naming the check and the cause, and release "
           f"(house rules §3). If an open PR already has the fix, name it instead: write `Waiting for #<that PR>` in this PR's "
           f"description, then add {pr_labels.WAITING_FOR_PR} the same way. If it is real, fix it on the branch.")
    conflict = ("Conflict with dev: `git fetch origin && git merge origin/dev` (never rebase, never merge main), and "
                "resolve it keeping both sides' intent (house rules §4).")
    test_missing = (
        "Missing evidence test (`test-missing`, in-family only — the PR's author agent): add a test that fails on "
        "`origin/dev` and passes on this PR branch, run `POST " + base + "/audit/validate_patch` (or MCP "
        "`validate_patch`) against the PR's diff with your own agent token to prove the pack resolves, and push the "
        "commit to the PR's head branch."
    )
    review = ("Review: review the PR's diff against dev as its reviewer, not its author: don't take its description's "
              "word for what it does (in Claude Code, run the code-review skill through the Skill tool: `" +
              pre_merge_review.review_command(url) + "`; elsewhere read `gh pr diff " + url + "` file by file for "
              "bugs, missed cases and broken house rules). "
              "Re-check each finding's severity against the code, and leave LOWs to the nightly scan. "
              "In-family commit rule: only the PR's author agent family may push commits to the branch; if you are "
              "the author family, fix what stays MEDIUM or above on the branch. If you are an external reviewer (not "
              "the author family), your review is strictly read-only external oversight — never push commits to "
              "another family's PR branch; if MEDIUM or above findings require code changes, record them as PR "
              "comments without pushing commits or recording the passing marker so the author family fixes them. "
              + pre_merge_review.NIT_RULE + " The marker, below, covers only a head you did not write.")
    # a placeholder number stays a bare slot, as it is in the claim path; a real one is a JSON number
    reviewed = shlex.quote(json.dumps({"repo": repo, "pr": number, "head": "<the commit you read>", "level": "high"})
                           .replace('"<number>"', "<number>"))
    marker = (f"if you changed nothing, record the review on the head you reviewed, from its worktree: "
              f"`gh pr comment {url} --body \"<!-- pre-merge-review head=$(git rev-parse HEAD) level=high -->\n"
              "<one line: the findings, which you left and why>\"`, with the marker alone on the first line (the check "
              "ignores it otherwise) and no exploit detail in the second (the PR may be public). "
              + pre_merge_review.CAP_RULE + " "
              "If you pushed fix commits, do not record the marker on that new head: a "
              "second reviewer, not the session that wrote the fixes, reviews those commits and records it. Hand it "
              "to a subagent with a fresh context, or leave it to a later session: if this PR comes back on your "
              "list, pass over it. Last, marker or not, record who reviewed: "
              f"`curl -s -X POST {base}/audit/prs/reviewed {auth} -H 'Content-Type: application/json' -d {reviewed}` (add "
              "\"fix_head\" if you pushed fixes). If that fails, carry on: the marker decides. Never use the shared API "
              "token for it.")
    work_step = {"red": fix, "conflict": conflict, "test_missing": test_missing, "review": review}.get(
        state, " ".join([f"Do what its state asks. {fix}", conflict, test_missing, review]))
    # the marker names the head it reviewed, so it comes after the push: a push after it would leave it stale.
    # follow work_step: a review always records it; red, conflict and test_missing never do; any other state
    # (the combined fallback, whether or not there is an item) records it only if this session reviewed the PR.
    # parentheses: a bare chain is ``A if review else ("" if item else C)`` and drops the marker for every
    # real item whose state is not review, even though work_step still includes the review.
    after_push = (
        (" Then " + marker) if state == "review"
        else ("" if state in ("red", "conflict", "test_missing") else (" If you reviewed it, " + marker))
    )
    return [
        f"Claim it: curl -s -X POST {claim_url}/claim {auth}. Keep the answer's `token`: only it releases the lease. "
        "A 409 means another session holds it (the pack loop, "
        "or another session of yours): take the next. A 403 that names " + agent_tokens.AGENT_HEADER + " means "
        "your token is another model's (or the header names no agent: fill it in): load your own line, then list again from step 1. Any other 403 means it isn't yours: only the agent that opened a PR "
        "fixes its CI, conflicts or missing evidence tests (strictly in-family commits); a review is anyone's "
        "(read-only external oversight when not the author family).",
        f"Work on the PR's own head branch, in a worktree of your own, at the branch's tip on origin (never a stale "
        f"local copy): `git fetch origin {branch} && git worktree add -B {branch} ../{repo}-pr{number} "
        f"origin/{branch}`.",
        work_step,
        "Never make CI pass by skipping, xfailing or deleting a test, loosening a guard or lint rule, editing a guard "
        "seed, or --no-verify. Run only the tests of the files you changed, once: CI runs the rest.",
        (f"Check `gh pr view {url} --json labels` before pushing: if `{pr_labels.HUMAN_ONLY}` was added meanwhile, stop "
         f"without pushing or commenting and release. Otherwise commit (TZ=UTC) and push to {branch} (in-family only — "
         f"never push commits to another agent family's PR branch): the PR's own "
         f"branch, never a new PR. Don't wait for CI.{after_push}"),
        f"Release it: curl -s -X POST {claim_url}/release {auth} -H 'Content-Type: application/json' "
        "-d '{\"token\": \"<the claim's token>\"}' (MCP: unblock_claim with release=true and lease_token). "
        f"If you labelled it {pr_labels.WAITING_FOR_PR} or {pr_labels.BLOCKED_BY_DEV}, only release: a needs-human label would keep it from coming back. "
        "If you couldn't move it for any other reason, add both "
        f"{NEEDS_HUMAN} and {pr_labels.AGENT_CANT_FIX} through REST "
        f"(`gh api repos/<owner>/<repo>/issues/{number}/labels -f 'labels[]={NEEDS_HUMAN}' "
        f"-f 'labels[]={pr_labels.AGENT_CANT_FIX}'`, so sensitive PRs stop getting sessions too; house rules §3) "
        "with a comment saying why and what would unblock it, then release.",
    ]


def instructions(base_url: str) -> dict[str, Any]:
    """The unblock loop's text, served alike by the route (``format=text``), the MCP tools and the work page."""
    base = base_url.rstrip("/")
    url = f"{base}/audit/work/unblock"
    lines = [
        "Unblock agent PRs: open PRs an agent opened whose CI is red, that conflict with dev, that are missing "
        "evidence tests (`test-missing`), or whose only red check is the pre-merge review. PRs that unblock other "
        "open PRs (`blocks_count > 0`) are listed first. One at a time, each to a push on its own head branch "
        "(or read-only external review oversight).",
        "",
        work.api_note(base) + " unblock_list and unblock_claim are the MCP tools for the list and the claim.",
        "",
        f"1. List what you may take: MCP unblock_list(), or curl -s \"{url}\" {work.AUTH_HEADER}. With your agent "
        "token it answers `items`: the blocked PRs you opened yourself (their CI fixes, conflicts and missing "
        "evidence tests are yours alone — all code commits run strictly in-family) and every agent PR waiting on its "
        "pre-merge review, whoever opened it (external agents review read-only and never push commits to another "
        "family's PR branch), each with its state, `blocks_count`, `blocks_prs`, its `lease`, and its own `steps`. "
        "Pass over an item whose `lease` another session holds. If the answer's `mine` is false, your request "
        "carried no agent token and the list is everyone's: stop and say so.",
        *[f"{i}. {s}" for i, s in enumerate(steps(base), start=2)],
        f"{len(steps(base)) + 2}. Then the next item, from step 1, until the list holds nothing but PRs you pushed "
        "review fixes to: those wait for a second reviewer, so don't take them again.",
        "",
        "Stop when nothing else is left on the list, when a claim made with your own model's line answers 401, 403 naming " + agent_tokens.AGENT_HEADER + ", or names "
        "another agent in `attribution`, or after two "
        "PRs in a row you couldn't move. End with a tally: pushed, reviewed, labelled needs-human (URLs).",
        "",
        untrusted.NOTE,
    ]
    return {"prompt": "\n".join(lines), "url": url,
            "instruction": f"Fetch your instructions from the ai-code-auditor and follow them: curl -s \"{url}?format=text\""}


def listing(output_dir: str | Path, base_url: str, *, caller: str = "",
            view: Callable[[str], dict[str, Any]] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The route's answer. For an agent (*caller*): the blocked PRs it opened and every PR waiting on a review, always;
    an agent never gets the whole list, and a caller that doesn't parse as an agent gets none. With no caller (a person's page, the shared
    token) every blocked PR, read-only: a claim needs the author's own token. Each item comes with its steps;
    ``others`` counts the ones left out."""
    from auditor.trailers import parse_agent

    base = base_url.rstrip("/")
    # which are stale only orders them (pr_scanner reads it): not part of the route's answer
    items = [{k: v for k, v in i.items() if k != "stale"} for i in selection(output_dir, view=view, now=now)]
    who = parse_agent(caller)
    mine = bool(str(caller or "").strip())  # a caller was named: never the whole list, even one that doesn't parse
    shown = [i for i in items if who and may_take(who, i)] if mine else items
    listed = []
    for i in shown:
        try:
            listed.append({**i, "steps": steps(base, i)})
        except ValueError as exc:
            # a dot-segment repo is not a path segment: leave it off the list rather than hand out a claim URL
            logger.warning("unblock: not listing %s#%s: %s", i.get("repo"), i.get("number"), exc)
    return {"agent": who, "mine": mine, "items": listed,
            # a ValueError drop is off the list too: count every omission, not only the caller's filter
            "others": len(items) - len(listed), **instructions(base)}
