"""The evidence sweeper's second duty: each night, the open agent PRs into ``dev`` that nothing has moved for days.

On 2027-01-02 a person went through 83 open PRs by hand. 14 conflicted, two fixed a pack another PR had already fixed on
``dev``, two fixed the same pack, and most of the red ones had lost their review marker to a later merge of ``dev``.
Nothing looked at a PR again once its first session was over: one that touches something sensitive stays a draft until
a person merges it, and no bot takes a draft.

**Which.** An agent's PR (``pr_labeller.is_agent_pr``) that is idle for ``nightly.stale_pr_days``: no commit, no review
or review marker, no comment (:func:`last_progress`). What the server posts itself doesn't count (:data:`SERVER_SAID`),
nor do labels, the card or a bot's comment. An agent comments with its owner's login, so its words count as a person's:
that only makes a PR stale later. At most ``nightly.stale_prs`` PRs are acted on a night, the oldest first.

**What** (:func:`plan`), the first that fits:

1. *Already done*: GitHub's own test merge of its head with ``dev`` leaves ``dev`` as it is. That alone closes a PR, and
   not one a person wants: reopened, approved, held by a person, or not shown to be an agent's (:func:`_kept_for`). Where
   ``dev`` has commits for its packs since the PR was begun (:class:`DevLog`), it is told once which, and stays open: a
   pack's commit says nothing of what else the PR holds, and a pack is ``resolved`` before its fix is merged.
2. *Two PRs for one pack*: where both name just that pack, each is told of the other. Nobody picks here.
3. *Behind and it merges*: GitHub merges ``dev`` into the branch (``update-branch``), pinned to the head that was read.
   Never a PR whose review marker names its head: a new head would void it. :mod:`auditor.dev_blocked` asks the same of
   a paid conflict session, which a clean merge doesn't need.
4. *Blocked* (a conflict, red CI, a missing review): it is listed for the cleanup crew (:mod:`auditor.stale_grants`) for as
   long again, unless a person or a loop's handoff holds it (:func:`held_by`). The crew's caps, leases and retry limits
   are unchanged, and it takes these last (:mod:`auditor.pr_scanner`).
5. *Still stuck*: as long again without progress after step 3 or 4, or after it was first found waiting on a person, it
   is told once what it needs. It is never closed for its age.

**Whose ``needs-human``** (:func:`server_hold`). The server and the owner use one GitHub login, so the actor says nothing.
The server puts ``needs-human`` on in one request with the ``touches-*`` label that says why, and GitHub dates both alike.
One that went on alone, or that can't be found in the PR's history, is taken for a person's.

**Never**: a PR with ``approved-to-land``, queued to land, ``human-only``, an ``*-in-progress`` label or a live lease
(:func:`protected`, asked again under the PR's own lease just before a write). Nothing here merges into ``dev``, takes a
label off or puts one on, or sets a pack's status. Each comment carries a key (:data:`MARK`) and is posted once per key.

``stale_prs.json`` keeps each PR's record and the night's report. ``ai-audit stale-prs --dry-run`` says what a night would do.
No model is called. Suite-only (``profile.refuse``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from auditor import limits, pr_labels, pr_lease, pre_merge_review, stale_grants, unblock
from auditor.awaiting_evidence import GitHubHub, pack_ids
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME = "stale_prs.json"
HOLDER = "ai-audit:stale-prs"  # who its short lease on a PR names
LEASE_S = 300
MARK = "<!-- stale-pr: {key} -->"
_MARK_RE = re.compile(r"\A\s*<!-- stale-pr: ([^\n]*?) -->")
# How the comments the server and the loops post under the owner's login begin.
SERVER_SAID = re.compile(
    r"\A\s*(?:<!-- stale-pr: |\**(?:needs-human|sweeper-unblock-failed|blocked-by-dev|waiting-for-pr)\**\s*[:(]"
    r"|validate_patch passed on this PR's diff|Marked ready for review: this draft waited on evidence"
    r"|This PR left the landing queue|\*\*(?:Pre-escalation tier-up|Senior pre-escalation diagnosis)\*\*)")
# The merge of dev made here may be dated a little after the record of it. Only then: after a listing any push is progress.
_SAME_TIME = timedelta(hours=1)
_ONE_REQUEST = timedelta(seconds=2)  # two labels put on by one request
PARKED = frozenset({pr_labels.BLOCKED_BY_DEV, pr_labels.WAITING_FOR_PR})
_TOLD = ("landed", "partial", "duplicate", "stuck")
_ACTS = ("closed", *_TOLD, "updated", "listed")  # what counts towards the night's cap
_BOT_FOR = {"conflict": "conflict bot", "red": "red-CI bot", "test_missing": "red-CI bot", "review": "review bot"}


# ── what the forge says ──────────────────────────────────────────────────────

@dataclass
class Activity:
    """What one PR's history shows. *comments* and *reviews* are GitHub's newest 100, in REST's shape."""
    head: str
    created: datetime
    committed: datetime | None  # its last commit
    begun: datetime | None  # its first commit
    commits: frozenset[str]
    all_commits: bool  # whether *commits* is every one of them
    comments: list[dict[str, Any]]
    all_comments: bool
    reviews: list[dict[str, Any]]
    labelled: list[tuple[str, datetime, str]]  # (label, when, by), oldest first
    reopened: datetime | None
    base_tip: str  # dev's head now
    adds_nothing: bool  # GitHub's test merge with that head has dev's own files


class Hub(Protocol):
    """The GitHub calls this needs; :class:`StaleHub` is the real one, tests pass a fake."""

    def open_prs(self, owner: str, label: str, *, query: str = "", repos: set[str] | None = None,
                 tolerate_errors: bool = False) -> list[dict[str, Any]]: ...
    def view(self, url: str) -> dict[str, Any]: ...
    def activity(self, slug: str, number: int) -> Activity: ...
    def behind(self, slug: str, head: str) -> int: ...
    def messages_since(self, slug: str, sha: str) -> list[str] | None: ...
    def now(self, slug: str, number: int) -> tuple[str, str, set[str]]: ...
    def update_branch(self, slug: str, number: int, head: str) -> None: ...
    def comment(self, slug: str, number: int, body: str) -> None: ...
    def close_pr(self, slug: str, number: int) -> None: ...


_ACTIVITY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    createdAt headRefOid baseRef { target { oid } }
    potentialMergeCommit { tree { oid } parents(first: 2) { nodes { oid tree { oid } } } }
    first: commits(first: 100) { totalCount nodes { commit { oid authoredDate } } }
    last: commits(last: 1) { nodes { commit { oid committedDate } } }
    comments(last: 100) { totalCount nodes { createdAt body authorAssociation author { login __typename } } }
    reviews(last: 100) { nodes { submittedAt state commit { oid } author { login __typename } } }
    labelled: timelineItems(last: 100, itemTypes: [LABELED_EVENT]) {
      nodes { ... on LabeledEvent { createdAt label { name } actor { login } } } }
    reopened: timelineItems(last: 1, itemTypes: [REOPENED_EVENT]) { nodes { ... on ReopenedEvent { createdAt } } }
  } }
}"""


# A whole ``Pack:`` line in any paragraph: git reads trailers from the last one only, and a blank line before
# ``Co-Authored-By`` puts the packs in the one above it (about one pack commit in eight on ``dev``).
PACK_LINE = re.compile(r"^Pack:[ \t]*(pack-[a-z0-9][a-z0-9-]*)[ \t]*$", re.MULTILINE)


def _at(value: Any) -> datetime | None:
    try:
        got = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return got if got.tzinfo else got.replace(tzinfo=UTC)


def _nodes(pr: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    return [n for n in (pr.get(key) or {}).get("nodes") or [] if isinstance(n, dict)]


def _user(author: Any) -> dict[str, str]:
    """GraphQL's author as REST's ``user``: an App's login ends in ``[bot]`` there."""
    who = author if isinstance(author, dict) else {}
    bot = who.get("__typename") == "Bot"
    return {"login": str(who.get("login") or "") + ("[bot]" if bot else ""), "type": "Bot" if bot else "User"}


def read_activity(pr: Mapping[str, Any]) -> Activity:
    """:data:`_ACTIVITY`'s answer. Raises when it lacks the PR's head or date: nothing is decided on a guess."""
    head, created = str(pr.get("headRefOid") or ""), _at(pr.get("createdAt"))
    if not head or created is None:
        raise LookupError("GitHub's answer has no head or no date")
    first, last = [n["commit"] for n in _nodes(pr, "first")], [n["commit"] for n in _nodes(pr, "last")]
    tip = str(((pr.get("baseRef") or {}).get("target") or {}).get("oid") or "")
    merge = pr.get("potentialMergeCommit") or {}
    parents = _nodes(merge, "parents")
    tree = (merge.get("tree") or {}).get("oid")
    return Activity(
        head=head, created=created, committed=_at(last[0].get("committedDate")) if last else None,
        begun=min((t for c in first if (t := _at(c.get("authoredDate")))), default=None),
        commits=frozenset(str(c.get("oid")) for c in first),
        all_commits=int((pr.get("first") or {}).get("totalCount") or 0) == len(first) > 0,
        comments=[{"body": str(c.get("body") or ""), "created_at": c.get("createdAt"), "user": _user(c.get("author")),
                   "author_association": str(c.get("authorAssociation") or "")} for c in _nodes(pr, "comments")],
        all_comments=int((pr.get("comments") or {}).get("totalCount") or 0) <= 100,
        reviews=[{"at": r.get("submittedAt"), "user": _user(r.get("author")), "state": str(r.get("state") or ""),
                  "head": str((r.get("commit") or {}).get("oid") or "")} for r in _nodes(pr, "reviews")],
        labelled=[(str((n.get("label") or {}).get("name") or "").lower(), at, str((n.get("actor") or {}).get("login") or ""))
                  for n in _nodes(pr, "labelled") if (at := _at(n.get("createdAt")))],
        reopened=max((t for n in _nodes(pr, "reopened") if (t := _at(n.get("createdAt")))), default=None), base_tip=tip,
        # the test merge is this head's with dev as it is now, or it says nothing
        adds_nothing=bool(tree and tip and len(parents) == 2 and parents[0].get("oid") == tip
                          and parents[1].get("oid") == head and (parents[0].get("tree") or {}).get("oid") == tree))


class StaleHub(GitHubHub):
    """The real forge, with the host's token (:class:`auditor.awaiting_evidence.GitHubHub`)."""

    def view(self, url: str) -> dict[str, Any]:
        return unblock.gh_view(url)

    def activity(self, slug: str, number: int) -> Activity:
        owner, _, name = slug.partition("/")
        got = self._graphql(_ACTIVITY, {"owner": owner, "name": name, "number": int(number)})
        return read_activity((got.get("repository") or {}).get("pullRequest") or {})

    def behind(self, slug: str, head: str) -> int:
        return int(self._call("GET", f"/repos/{slug}/compare/dev...{head}?per_page=1")["behind_by"])

    def messages_since(self, slug: str, sha: str) -> list[str] | None:
        """The messages of ``dev``'s commits after *sha*; None when GitHub doesn't list them all."""
        got = self._call("GET", f"/repos/{slug}/compare/{urllib.parse.quote(sha)}...dev?per_page=100")
        rows = got.get("commits") or []
        if got.get("status") not in ("ahead", "identical") or int(got.get("total_commits") or 0) != len(rows):
            return None
        return [str((c.get("commit") or {}).get("message") or "") for c in rows]

    def now(self, slug: str, number: int) -> tuple[str, str, set[str]]:
        """The PR's state, head and labels at this moment."""
        got = self._call("GET", f"/repos/{slug}/pulls/{int(number)}")
        return (str(got["state"]), str(got["head"]["sha"]), {str(x["name"]).lower() for x in got.get("labels") or []})

    def update_branch(self, slug: str, number: int, head: str) -> None:
        """Merge ``dev`` into the PR's branch. GitHub refuses (422) when the branch is no longer at *head* or conflicts."""
        self._call("PUT", f"/repos/{slug}/pulls/{int(number)}/update-branch", {"expected_head_sha": head})


# ── what dev already has ─────────────────────────────────────────────────────

class DevLog:
    """One mirror's ``dev``: the commit that fixed a pack there. A stale mirror only misses fixes, and a revert since its
    last fetch is read from the forge (*since*: :meth:`Hub.messages_since`)."""

    def __init__(self, path: Path, since: Callable[[str], list[str] | None]) -> None:
        self.path, self._since = Path(path), since
        self._newer: list[str] | None = None
        self._asked = False
        self._line: list[str] | None = None  # dev's own commits, newest first
        self.tip = self._git("rev-parse", "--verify", "origin/dev^{commit}").strip()

    def _git(self, *args: str) -> str:
        """stdout; raises on any failure, which leaves the PR open."""
        return subprocess.run(["git", "--no-optional-locks", *args], cwd=self.path, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=120, check=True).stdout

    def _newer_messages(self) -> list[str] | None:
        if not self._asked:
            self._newer, self._asked = self._since(self.tip), True
        return self._newer

    def _merged_by(self, sha: str) -> tuple[str, datetime, str]:
        """The commit that brought *sha* onto ``dev``'s own line, when, and its message."""
        if self._line is None:
            self._line = self._git("rev-list", "--first-parent", self.tip).split()
        via = sha
        if sha not in self._line:
            above = set(self._git("rev-list", "--ancestry-path", f"{sha}..{self.tip}").split())
            via = [c for c in self._line if c in above][-1]  # the oldest of the line that holds it
        when, _, message = self._git("show", "-s", "--format=%cI%x1f%B", via).partition("\x1f")
        at = _at(when)
        if at is None:
            raise ValueError(f"{via}: no commit date")
        return via, at, message

    def fixed_by(self, pack: str, *, after: datetime, own: frozenset[str]) -> str:
        """The commit that fixed *pack* on ``dev`` since *after*, when the PR was begun, or "". Its ``Pack:`` trailer names
        the pack, it isn't one of the PR's *own*, and no later commit reverts it. A fix from before the PR is no sign
        the PR is done: it may have been written because that one didn't hold."""
        for rec in self._git("log", self.tip, "--no-merges", "--fixed-strings", f"--grep={pack}",
                             "--format=%H%x1f%B%x1e").split("\x1e"):
            sha, _, message = rec.strip("\n").partition("\x1f")
            if not sha or sha in own or pack not in PACK_LINE.findall(message) \
                    or message.lstrip().lower().startswith("revert"):
                continue
            via, at, merge = self._merged_by(sha)
            if at > after and not self._reverted(pack, sha, via, merge):
                return sha
        return ""

    def _reverted(self, pack: str, sha: str, via: str, merge: str) -> bool:
        """Whether a later commit may have taken the fix out again: one that says "revert" and names the fix, its
        merge, its PR, its pack, or the title of either. GitHub's own revert names no more than the PR's title, and its
        number in the branch (``revert-<n>-…``). Also when the newest commits can't be read."""
        newer = self._newer_messages()
        if newer is None:
            return True
        later = self._git("log", f"{sha}..{self.tip}", "--regexp-ignore-case", "--grep=revert", "--format=%B%x1e")
        first, *rest = merge.strip().splitlines() or [""]
        names = [sha[:7], via[:7], re.escape(pack[-10:])]
        # the number of a merged PR, or of a squashed one
        if m := re.match(r"Merge pull request #(\d+) ", first) or re.search(r"\(#(\d+)\)$", first):
            names += [rf"#{m.group(1)}\b", rf"\brevert-{m.group(1)}-"]
        titles = [self._git("show", "-s", "--format=%s", sha).strip(), next((x.strip() for x in rest if x.strip()), "")]
        # the start is enough: GitHub cuts a long title short, and a squash adds the number to it
        names += [re.escape(t) for x in titles if (t := re.sub(r"\s*\(#\d+\)$", "", x)[:40].strip())]
        named = re.compile("|".join(names))
        return any(re.search(r"\brevert(?:s|ed)?\b", m, re.IGNORECASE) and named.search(m)
                   for m in [*later.split("\x1e"), *newer])


# ── reading one PR ───────────────────────────────────────────────────────────

def protected(labels: Iterable[str]) -> str:
    """The label that keeps this duty off a PR altogether, or ""."""
    have = {str(n).lower() for n in labels}
    return next(iter(sorted(have & {pr_labels.APPROVED_TO_LAND, pr_labels.HUMAN_ONLY, *pr_labels.UNDER_WAY})), "")


def last_progress(a: Activity) -> datetime:
    """When something last moved the PR: it was opened or reopened, a commit, a review, a review marker, or a comment
    that is neither a bot's nor one the server posts (module docstring)."""
    times = [a.created, a.committed, a.reopened]
    times += [_at(r["at"]) for r in a.reviews if r["user"]["type"] != "Bot"]
    times += [_at(c["created_at"]) for c in a.comments
              if pre_merge_review.MARKER_RE.search(c["body"])
              or (c["user"]["type"] != "Bot" and not SERVER_SAID.match(c["body"]))]
    return max(t for t in times if t)


def reviewed(a: Activity) -> bool:
    """Whether a review marker, or a person's approving review, names the PR's head. An App's counts although CI may
    not take it, and so does a history too long to read whole: here "reviewed" only keeps the head as it is."""
    if any(r["state"] == "APPROVED" and r["head"] == a.head and r["user"]["type"] != "Bot" for r in a.reviews):
        return True
    return not a.all_comments or any(
        (m := pre_merge_review.MARKER_RE.search(c["body"])) and m.group(1) == a.head
        and (c["user"]["type"] == "Bot" or c["author_association"].upper() in pre_merge_review.TRUSTED_ASSOCIATIONS)
        for c in a.comments)


def server_hold(labelled: Iterable[tuple[str, datetime, str]]) -> bool:
    """Whether the server put the PR's ``needs-human`` on, for what the diff touches: the last time it went on, a
    ``touches-*`` label went on with it, by the same login in one request. Anything else is taken for a person's."""
    rows = list(labelled)
    last = next(((at, by) for name, at, by in reversed(rows) if name == pr_labels.NEEDS_HUMAN), None)
    return last is not None and any(name in pr_labels.TOUCHES and by == last[1] and abs(at - last[0]) <= _ONE_REQUEST
                                    for name, at, by in rows)


def held_by(labels: set[str], labelled: Iterable[tuple[str, datetime, str]]) -> str:
    """Who holds the PR against a bot's session, in a few words, or "" when nobody does."""
    if pr_labels.HUMAN_ONLY in labels:
        return f"`{pr_labels.HUMAN_ONLY}` is on"
    if pr_labels.NEEDS_HUMAN not in labels:
        return ""
    if why := sorted(labels & (pr_labels.HUMAN_REASONS - pr_labels.TOUCHES)):
        return f"`{why[0]}` is on"
    if not labels & pr_labels.TOUCHES or not server_hold(labelled):
        return f"a person put `{pr_labels.NEEDS_HUMAN}` on, or nothing shows who did"
    return ""


def named_packs(pr: Mapping[str, Any]) -> list[str]:
    """The packs a PR says it fixes, by its commits' trailers or its pr-summary table: never an id its prose mentions."""
    bare = {"messages": pr.get("messages"), "body": "\n".join(
        ln for ln in str(pr.get("body") or "").splitlines() if re.match(r"\|\s*`pack-", ln))}
    lines = [p for m in pr.get("messages") or [] for p in PACK_LINE.findall(str(m))]
    return list(dict.fromkeys([*pack_ids(bare), *lines]))


# ── what to do with it ───────────────────────────────────────────────────────

@dataclass
class Outcome:
    url: str
    repo: str
    number: int
    head: str = ""
    idle_days: float = 0.0
    result: str = ""  # one of _ACTS, or waits (for a person: noted, and told once it is stuck) | kept (nothing new tonight) | parked | protected | over_cap | error
    detail: str = ""
    needs: str = ""  # what it waits for, once it is stuck or for a person
    block: str = ""  # the block it was listed for
    would: str = ""  # over_cap: what it would have got
    related: list[str] = field(default_factory=list)


@dataclass
class Night:
    """What one run knows before it looks at a PR."""
    out: Path
    hub: Hub
    now: datetime
    days: float
    dry_run: bool
    saved: dict[str, dict[str, Any]]
    tracked: dict[str, dict[str, Any]]
    queued: dict[str, dict[str, Any]]
    same_pack: dict[str, list[dict[str, Any]]]
    log_of: Callable[[str, str], DevLog | None]
    followed: set[str]  # the PRs a loop opened or an agent registered

    @property
    def span(self) -> timedelta:
        return timedelta(days=self.days)


def _told(a: Activity, rec: Mapping[str, Any]) -> set[str]:
    """The keys of the comments the PR already has from here."""
    return {m.group(1) for c in a.comments if (m := _MARK_RE.match(c["body"]))} | {str(k) for k in rec.get("told") or []}


def _kept_for(url: str, a: Activity, labels: set[str], night: Night) -> str:
    """Why a PR that would change nothing is left for a person to close, or ""."""
    if a.reopened:
        return "it was reopened"
    if any(r["state"] == "APPROVED" for r in a.reviews):
        return "a review approved it"
    if held := held_by(labels, a.labelled):
        return held
    return "" if url in night.followed else "no agent registered it, so a person may have opened it"


def _landed(pr: Mapping[str, Any], a: Activity, night: Night, packs: list[str]) -> tuple[str, str, str]:
    """``(landed | partial | "", what to say, key)``: whether other commits fixed the PR's packs on ``dev`` since."""
    from auditor.pr_labels import PackEvidence

    if not packs or not a.all_commits or a.begun is None:
        return "", "", ""
    log = night.log_of(str(pr["repo"]), str(pr["slug"]))
    if log is None:
        return "", "", ""
    # only a resolved pack: a class pack is worked off bit by bit, by many PRs, and one that can't be read says nothing
    fixed = {p: sha for p in packs if PackEvidence.load(night.out, p).status == "resolved"
             and (sha := log.fixed_by(p, after=a.begun, own=a.commits))}
    if not fixed:
        return "", "", ""
    by = ", ".join(f"`{p}` by {sha[:12]}" for p, sha in fixed.items())
    if len(fixed) == len(packs):
        what = "the pack this PR names was" if len(packs) == 1 else "every pack this PR names was"
        return "landed", (f"{what} fixed on `dev` since: {by}. This PR stays open, as it may hold more than that: keep what "
                          "`dev` lacks, or close it."), "landed"
    left = ", ".join(f"`{p}`" for p in packs if p not in fixed)
    return "partial", (f"some of this PR's packs are already fixed on `dev`: {by}. Not there yet: {left}. Merge `dev` in and "
                       "keep only what is missing."), "partial " + " ".join(sorted(fixed))


def _crew_refuses(url: str, v: Mapping[str, Any], a: Activity, labels: set[str], night: Night) -> str:
    """Why no bot may work this PR, or ""."""
    if why := held_by(labels, a.labelled):
        return why
    if v.get("isDraft") and (why := stale_grants.draft_blocks(str(v.get("body") or ""), labels)):
        return why
    if v.get("isCrossRepository"):
        return "it comes from a fork"
    item = night.tracked.get(url)
    if item is None:
        return "the loop handed it to a person, or no agent registered it, so no bot sees it"
    return pr_lease.unattended_model(item)[1]


def plan(pr: Mapping[str, Any], v: Mapping[str, Any], a: Activity, night: Night) -> tuple[Outcome, str]:
    """What PR *pr*, stale, gets tonight, and the key of the comment that goes with it ("" for none)."""
    url, slug = str(pr["url"]), str(pr["slug"])
    o = Outcome(url, str(pr["repo"]), int(pr["number"]), a.head,
                round((night.now - last_progress(a)).total_seconds() / 86400, 1))
    labels = {str((lb or {}).get("name") or "").lower() for lb in v.get("labels") or []}
    rec = night.saved.get(url) or {}
    told = _told(a, rec)
    packs = named_packs(pr)

    mergeable = str(v.get("mergeable") or "").upper()
    if a.adds_nothing:
        o.detail = f"merging this PR would change nothing: `dev` ({a.base_tip[:12]}) already has all of it"
        if not (keep := _kept_for(url, a, labels, night)):
            o.result = "closed"
            return o, "closed"
        o.needs = "a person to close it, or to say what it is for"
        o.detail += f". It stays open because {keep}: it needs {o.needs}"
        o.result = "kept" if told & {"landed", "closed"} else "landed"
        return o, "" if o.result == "kept" else "landed"
    if mergeable not in ("MERGEABLE", "CONFLICTING"):  # nor is it known, then, whether it would change anything
        o.result, o.detail = "kept", "GitHub hasn't said whether it merges: looked at again the next night"
        return o, ""

    o.result, o.detail, key = landed = _landed(pr, a, night, packs)
    if o.result and key not in told:
        return o, key
    o.result = o.detail = ""

    if len(packs) == 1 and (others := [p for p in night.same_pack.get(packs[0], []) if p["url"] != url]):
        o.related = [str(p["url"]) for p in others]
        names = ", ".join(f"#{p['number']}" for p in others)
        o.detail = f"{names} {'fixes' if len(others) == 1 else 'fix'} the same pack (`{packs[0]}`)"
        o.needs = "a person, or the PRs' author, keeps one and closes the other"
        key = "duplicate " + packs[0]
        o.result = "kept" if key in told else "duplicate"
        return o, "" if key in told else key

    if on := sorted(labels & PARKED):  # let go, or given to a person, by auditor/dev_blocked.py and waiting_pr.py
        o.result, o.detail = "parked", f"`{on[0]}` is on, and the dependency sweeper lets it go"
        return o, ""

    acted = _at(rec.get("acted_at"))
    if acted and last_progress(a) > acted + (_SAME_TIME if rec.get("merged_dev") else timedelta()):
        acted = None  # it moved since: a new wait begins
    over = acted is not None and night.now - acted >= night.span
    ready = {**v, "isDraft": False}
    state = unblock.state_of(ready) if not pr_labels.handed_off(labels) else unblock.state_of(
        {**ready, "labels": [x for x in v.get("labels") or [] if str((x or {}).get("name")).lower() in pr_labels.TOUCHES]})
    refused = _crew_refuses(url, v, a, labels, night)
    if landed[0] == "landed":  # a session could be paid to redo it
        refused = refused or "other commits on `dev` name all its packs"
    marked = reviewed(a)

    if not over and mergeable == "MERGEABLE" and not marked and not v.get("isCrossRepository") \
            and (behind := night.hub.behind(slug, a.head)):
        o.result = "updated"
        o.detail = f"{behind} commits behind `dev` and merges cleanly: `dev` merged in"
        o.detail += f"; no bot may work it: {refused}" if refused else "; a bot may work what its checks then show"
        o.block = "" if refused else "any"
        return o, ""
    if state in unblock.STATES and not refused and not (acted and rec.get("block") in (state, "any") and over):
        o.block = state
        if acted and rec.get("block") in (state, "any"):
            o.result, o.detail = "kept", f"listed for the {_BOT_FOR[state]} since {acted.date()}"
        else:
            o.result, o.detail = "listed", f"{_says(state)}: the {_BOT_FOR[state]} may take it"
        return o, ""

    o.needs = _needs(state, refused, marked)
    if not acted:
        o.result, o.detail = "waits", o.needs
    elif not over:
        o.result, o.detail = "kept", o.needs
    else:
        key = f"stuck {a.head[:12]}"
        o.detail = f"idle for {o.idle_days:.0f} days, and nothing here moved it. It needs {o.needs}."
        o.result = "kept" if key in told else "stuck"
        return o, "" if key in told else key
    return o, ""


def _says(state: str) -> str:
    return {"conflict": "it conflicts with `dev`", "red": "its CI is red", "test_missing": "its evidence test is missing",
            "review": "its head has no review"}.get(state, f"its checks are {state}")


def _needs(state: str, refused: str, marked: bool) -> str:
    if state in unblock.STATES:
        why = refused or f"the {_BOT_FOR[state]} had its chance"
        return f"a person: {_says(state)}, and no agent session can take that on ({why})"
    if state == "pending":
        return "a person: its checks never finished"
    return f"a person to merge or close it: {'its head is reviewed and ' if marked else ''}{_says(state)}"


# ── doing it ─────────────────────────────────────────────────────────────────

_CLOSING = " Closed by the nightly stale-PR duty; one a person reopens stays open."


def _say(night: Night, slug: str, number: int, key: str, text: str) -> None:
    night.hub.comment(slug, number, f"{MARK.format(key=key)}\n{text}")


class _Moved(Exception):
    """The PR isn't what the plan was made for any more."""


def _write(night: Night, url: str, slug: str, repo: str, number: int, head: str, do: Callable[[], None]) -> None:
    """Run *do* on a PR under its lease, once it is seen to be open, at *head* ("" for any) and nobody's."""
    lease = pr_lease.claim(night.out, url, HOLDER, seconds=LEASE_S)
    try:
        state, at, labels = night.hub.now(slug, number)
        if state != "open" or (head and at != head):
            raise _Moved("it was closed or got a new commit meanwhile")
        if on := protected(labels):
            raise _Moved(f"`{on}` went on meanwhile")
        if str(number) in (night.queued.get(repo) or {}):
            raise _Moved("it is queued to land")
        do()
    finally:
        pr_lease.release(night.out, url, HOLDER, lease["token"])


def carry_out(o: Outcome, key: str, pr: Mapping[str, Any], a: Activity, night: Night) -> None:
    """Do what :func:`plan` decided, and remember it. Raises on a forge error, which leaves the PR for the next night."""
    slug, hub = str(pr["slug"]), night.hub
    rec = dict(night.saved.get(o.url) or {})
    told = _told(a, rec)

    def act() -> None:
        if key and key not in told:
            text = o.detail[:1].upper() + o.detail[1:] + ("." if o.detail[-1:] not in ".!" else "")
            if o.result == "duplicate":
                text += f" Two open PRs for one pack: {o.needs}."
            _say(night, slug, o.number, key, text + (_CLOSING if o.result == "closed" else ""))
            told.add(key)
            night.saved[o.url] = {**rec, "told": sorted(told)}  # before the next call, which may fail
        if o.result == "closed":
            hub.close_pr(slug, o.number)
        elif o.result == "updated":
            hub.update_branch(slug, o.number, a.head)

    if o.result == "duplicate":
        _tell_the_others(o, key, pr, night)  # first: a failure leaves this one untold, so the next night tries both
    if o.result in (*_TOLD, "closed", "updated"):
        _write(night, o.url, slug, o.repo, o.number, a.head, act)
    if o.result == "closed":
        night.saved.pop(o.url, None)
        return
    if o.result in ("updated", "listed") and o.block:
        stale_grants.grant(night.out, o.url, now=night.now, until=night.now + night.span,
                           held=pr_labels.NEEDS_HUMAN in {str(x).lower() for x in pr.get("labels") or []})
    rec = {**rec, "told": sorted(told), "result": o.result}
    if o.result in ("updated", "listed", "waits"):
        rec |= {"acted_at": night.now.isoformat(timespec="seconds"), "block": o.block, "merged_dev": o.result == "updated"}
    night.saved[o.url] = rec


def _tell_the_others(o: Outcome, key: str, pr: Mapping[str, Any], night: Night) -> None:
    """Name this PR on the others for its pack, each once. One in somebody's hands is passed over."""
    for other in night.same_pack.get(key.removeprefix("duplicate "), []):
        url, slug, number = str(other["url"]), str(other["slug"]), int(other["number"])
        if url == o.url:
            continue
        rec = dict(night.saved.get(url) or {})
        try:
            if protected(other.get("labels") or []) or key in _told(night.hub.activity(slug, number), rec):
                continue
            said = (f"#{pr['number']} fixes the same pack (`{key.removeprefix('duplicate ')}`). Two open PRs for one pack: "
                    f"{o.needs}.")
            _write(night, url, slug, str(other["repo"]), number, "", partial(_say, night, slug, number, key, said))
            night.saved[url] = {**rec, "told": sorted({*(rec.get("told") or []), key})}
        except (pr_lease.Held, _Moved) as exc:
            logger.info("stale PRs: %s not told of %s: %s", url, o.url, exc)


# ── a night ──────────────────────────────────────────────────────────────────

def _logs(hub: Hub) -> Callable[[str, str], DevLog | None]:
    """Each repo's :class:`DevLog`, read once; None for a repo whose mirror can't be read: nothing is closed on it."""
    from auditor.repo_paths import mirror_paths

    paths = mirror_paths()
    seen: dict[str, DevLog | None] = {}

    def of(repo: str, slug: str) -> DevLog | None:
        if repo not in seen:
            try:
                seen[repo] = DevLog(paths[repo], lambda sha: hub.messages_since(slug, sha))
            except (KeyError, OSError, subprocess.SubprocessError) as exc:
                logger.warning("stale PRs: no dev history of %s: %s", repo, exc)
                seen[repo] = None
        return seen[repo]

    return of


def _load(out: Path) -> dict[str, dict[str, Any]]:
    try:
        got = json.loads((out / REPORT_NAME).read_text(encoding="utf-8")).get("prs")
    except (OSError, ValueError, AttributeError):  # lost: what was told is still read from the PRs' own comments
        return {}
    return {str(u): r for u, r in got.items() if isinstance(r, dict)} if isinstance(got, dict) else {}


def run(output_dir: str | Path, *, hub: Hub | None = None, owner: str = "smk762", repos: set[str] | None = None,
        limit: int | None = None, days: float | None = None, dry_run: bool = False, now: datetime | None = None,
        log_of: Callable[[str, str], DevLog | None] | None = None) -> dict[str, Any]:
    """One night. ``{stale, counts, outcomes, prs, ...}``, or ``skipped`` with why. *limit* and *days* default to
    ``nightly.stale_prs`` and ``nightly.stale_pr_days``."""
    from auditor import landing_entries, pr_labeller, profile

    profile.refuse("the stale-PR duty (it updates, comments on and closes PRs on GitHub)")
    out, now = Path(output_dir), now or datetime.now(UTC)
    limit = limits.count("nightly.stale_prs") if limit is None else limit
    days = limits.number("nightly.stale_pr_days") if days is None else days
    if repos is None:
        from auditor.repo_paths import MirrorsUnreadable, suite_repos

        try:
            repos = suite_repos()
        except MirrorsUnreadable as exc:  # never every repo under the owner (#921)
            return {"skipped": str(exc), "outcomes": [], "counts": {}}
    try:
        pr_lease.leases(out, now=now)
        queued = landing_entries.read_entries(out)
    except (OSError, ValueError, KeyError) as exc:  # nobody can say which PRs are in somebody's hands
        return {"skipped": f"the PR leases or the landing queue can't be read: {type(exc).__name__}", "outcomes": [],
                "counts": {}}
    hub = hub or StaleHub()
    followed = pr_labeller.tracked_urls(out, owner)
    found = hub.open_prs(owner, "", query="base:dev", repos=repos, tolerate_errors=True)
    outcomes = [Outcome(str(p.get("url") or ""), str(p.get("repo") or ""), 0, result="error", detail=str(p["error"])[:300])
                for p in found if p.get("error")]
    prs = [p for p in found if not p.get("error") and p.get("repo") in repos and p.get("base_branch", "dev") == "dev"
           and pr_labeller.is_agent_pr(p, followed)]
    same_pack: dict[str, list[dict[str, Any]]] = {}
    for p in prs:
        if len(packs := named_packs(p)) == 1:
            same_pack.setdefault(packs[0], []).append(p)
    open_now = {str(p["url"]) for p in prs}
    saved = {u: r for u, r in _load(out).items() if outcomes or u in open_now}  # a cut-off search forgets nothing
    night = Night(out, hub, now, days, dry_run, saved, unblock.tracked(out), queued, same_pack, log_of or _logs(hub),
                  followed)
    stale = acted = 0
    for p in sorted(prs, key=lambda p: (str(p.get("created") or ""), int(p["number"]))):
        try:
            got = _one(p, night, room=acted < limit)
        except Exception as exc:  # one PR's failure leaves the rest to their turn
            logger.warning("stale PRs: %s failed: %s", p.get("url"), exc, exc_info=True)
            got = Outcome(str(p["url"]), str(p["repo"]), int(p["number"]), result="error",
                          detail=f"{type(exc).__name__}: {exc}"[:300])
        if got is None:
            continue
        outcomes.append(got)
        stale += got.idle_days >= days
        if got.result in _ACTS:  # not an error: a PR that fails every night must not use up the others' turns
            acted += 1
            if not dry_run:  # after each one: a run stopped half way keeps what it did
                _report(night, outcomes, stale, len(prs))
    return _report(night, outcomes, stale, len(prs))


def _one(pr: Mapping[str, Any], night: Night, *, room: bool) -> Outcome | None:
    """One PR; None when it isn't stale."""
    url, number = str(pr["url"]), int(pr["number"])
    opened = _at(pr.get("created"))
    if opened and night.now - opened < night.span:
        return None
    a = night.hub.activity(str(pr["slug"]), number)
    idle = night.now - last_progress(a)
    if idle < night.span:
        return None
    o = Outcome(url, str(pr["repo"]), number, a.head, round(idle.total_seconds() / 86400, 1), "protected")
    if on := protected(pr.get("labels") or []):
        o.detail = f"`{on}` is on"
    elif url in pr_lease.leases(night.out, now=night.now):
        o.detail = "a session holds it"
    elif str(number) in (night.queued.get(o.repo) or {}):
        o.detail = "it is queued to land"
    if o.detail:
        return o
    v = night.hub.view(url)
    if str(v.get("headRefOid") or "") != a.head or str(v.get("state") or "").upper() != "OPEN":
        o.result, o.detail = "kept", "it changed while it was read: looked at again the next night"
        return o
    if on := protected(str((lb or {}).get("name") or "") for lb in v.get("labels") or []):
        o.detail = f"`{on}` is on"
        return o
    o, key = plan(pr, v, a, night)
    if o.result in _ACTS and not room:
        o.result, o.would = "over_cap", o.result
    elif o.result in (*_ACTS, "waits") and not night.dry_run:
        try:
            carry_out(o, key, pr, a, night)
        except (_Moved, pr_lease.Held) as exc:
            o.result, o.detail = "kept", str(exc)[:300]
    if o.result == "closed":  # the next one for its pack is no duplicate of it
        for p, rows in night.same_pack.items():
            night.same_pack[p] = [r for r in rows if r["url"] != url]
    return o


def _report(night: Night, outcomes: list[Outcome], stale: int, looked_at: int) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o.result] = counts.get(o.result, 0) + 1
    rep = {"at": night.now.isoformat(timespec="seconds"), "dry_run": night.dry_run, "days": night.days,
           "agent_prs": looked_at, "stale": stale, "counts": counts, "outcomes": [asdict(o) for o in outcomes],
           # for a person: what is stuck, told tonight or on an earlier night, and the PRs that fix one pack twice
           "needs_a_person": [{"url": o.url, "needs": o.needs, "idle_days": o.idle_days} for o in outcomes if o.needs],
           "prs": night.saved}
    if not night.dry_run:
        atomic_write_text(night.out / REPORT_NAME, json.dumps(rep, indent=1))
    return rep


def run_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """The evidence sweeper's call, each night. Never raises. ``{stale, <result>: n}``, or ``skipped`` or ``error`` when the
    pass itself failed: PRs that did are counted as ``failed_prs``. With ``nightly.stale_prs`` at 0 it is off."""
    from auditor import profile

    try:
        if profile.active() is not None:
            return {"off": "suite-only"}
        if not limits.count("nightly.stale_prs"):
            return {"off": "nightly.stale_prs is 0"}
        rep = run(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
        if rep.get("skipped"):
            return {"skipped": rep["skipped"]}
        return {"stale": rep["stale"], **{"failed_prs" if k == "error" else k: n for k, n in rep["counts"].items()}}
    except Exception as exc:  # pipeline step: the error is in the result
        logger.warning("stale PRs: the pass failed: %s", exc, exc_info=True)
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}


def render(rep: Mapping[str, Any]) -> str:
    """Plain text for ``ai-audit stale-prs``."""
    if rep.get("skipped"):
        return f"stale-prs skipped: {rep['skipped']}"
    does = "would be " if rep["dry_run"] else ""
    lines = [f"{rep['stale']} of {rep['agent_prs']} open agent PRs idle for {rep['days']:g} days or more"]
    for o in rep["outcomes"]:
        what = f"over the night's cap ({o['would']})" if o["result"] == "over_cap" else (
            does if o["result"] in _ACTS else "") + o["result"]
        lines.append(f"  {what:<18} {o['url']}  idle {o['idle_days']:g} d  {o['detail']}"[:400])
    return "\n".join(lines)
