"""The landing queue (#2660, stage 1): PRs a person approved land in batches, each tested together on current ``dev``.

A PR's CI runs on the ``dev`` of that moment. Merged hours later, it lands on a ``dev`` nothing tested it with, and a
burst of merges reports too late to stop the next one. Here a person approves a PR with the :data:`LABEL` label instead
of pressing merge, and the server does the rest, one :func:`run` at a time (``ai-audit landing-queue``, a timer):

1. **Pick.** Up to ``max_batch`` approved PRs, oldest approval first (:func:`_judge`).
2. **Build.** They are merged one after another onto ``dev``'s tip, on a branch no workflow runs on. The result then
   gets the name ``landing/<id>``, which starts CI once.
3. **Land**, when every workflow in the config passed on that commit and ``dev`` hasn't moved: each PR is merged with
   GitHub's own merge call, in the tested order, pinned to its approved head. ``dev`` then holds the tested tree, which is
   compared. The merge stops at the first PR that fails or lands on anything but the PR before it.
4. **Red**: the batch is halved and each half built again, until one PR is left. It is tried once more, for a flaky
   test, and then leaves the queue with the reason. CI that doesn't finish twice counts as red. A failure ``dev`` has
   as well blames nobody: a PR that holds the broken commit and is green on its own is the fix and goes first, alone. The
   others of the batch wait until ``dev`` passes or they are approved again; PRs approved since go on. ``dev`` moved:
   the batch is built again. A PR GitHub won't merge :data:`REFUSALS` times leaves.

**What an approval is.** The newest :data:`LABEL` event is by a login in ``approvers`` that GitHub calls a user, and it
came after the PR's newest push and its newest change of base branch. The push is dated by GitHub: when the ``Tests`` run
it started was made, never a commit's own date, and a force-push by its own event too, as one back to an older commit may
start no run. A later push takes the approval away, whoever made it, and so does a validation that fails
(``awaiting_evidence``).

**Blocking labels.** A PR that carried one of :data:`BLOCKING` when it was approved (a hold such as ``needs-human``, a wait
such as ``waiting-for-pr``, or evidence that is missing) is turned down: the approval label comes off, a comment names the
label in the way, and the log has a line. Approving doesn't answer a hold: take that label off first. One put on after the
approval makes the PR wait, with its approval kept, until it is off.

**By merge rank.** With ``by_rank`` on, the merge route hands a PR it would merge to this queue instead
(``server_merge._hand_over``, the only caller of ``landing_entries.enter``): an entry for one commit and the agent decide
credits, in ``reports/landing_by_rank.json``. That file has a lock of its own, held for a write only, so the route never
waits for a pass. No person approved such a PR, so the route's own conditions are asked again (``server_merge.recheck``)
before each build and just before it is merged (:meth:`_Pass.stopped`: one refused there ends the batch, as what was
tested had it in), and every hold counts whenever it was put on. An entry the route would now refuse is dropped, one whose
commit changed is void, and one that only waits (its CI, a red ``dev``) is kept for :data:`RANK_WAIT` from when that wait
began. A commit that left for a reason a second try won't change (:data:`FOR_GOOD`) isn't taken again. A person's approval
of the same PR counts before its entry. No label is put on or taken off. Two PRs that change one file don't share a batch where the later came by
rank: the route compares the lines around a change with ``dev``, not with a PR ahead of it.

**What it never lands.** A change to a file with a code owner, workflows among them: the owner merges those on GitHub.
The merge App can't bypass that rule, and must not be able to: anyone holding the owner's login can set a label, so a
label alone never moves the merge policy. Nor a draft, a fork's PR, one whose own CI isn't green, or one a reviewer holds
(:func:`auditor.server_merge.check_holds`). While autonomy is suspended nothing lands.

State is ``reports/landing_queue.json``; what happened is appended to ``reports/landing_queue.jsonl``, which
:func:`summary` reads for the trial's bar. Each landed PR is also in the merge route's log, so the nightly
reconciliation knows the merge. This file is merge policy (``protected_paths.MERGE_POLICY``).
"""
from __future__ import annotations

import fcntl
import json
import logging
import statistics
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from auditor import blast_radius, check_runs, fsutil, landing_entries, landing_submissions, limits, pr_labels, server_merge
from auditor.landing_entries import BLOCKING, NOT_BY_RANK, PARKED, UNPROVEN, Config, load_config, owned, when
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

LABEL = pr_labels.APPROVED_TO_LAND
STATE_NAME, LOG_NAME, LOCK_NAME = "landing_queue.json", "landing_queue.jsonl", "landing_queue.lock"
BRANCH, BUILD_BRANCH = "landing/", "landing-build/"  # CI runs on a push to the first; the second is work in progress
PUSH_WORKFLOW = "Tests"  # runs on every push to a PR and on no label or edit, so its newest run dates the push
MERGE_TRIES, MERGE_WAIT_S = 6, 3.0  # GitHub works out mergeability again after each merge
REFUSALS = 3  # merges GitHub may refuse one commit before its PR leaves, so it can't hold up the others for good
OUTAGE = (401, 403, 429)  # with every 5xx: GitHub or the token, not the PR
UNFINISHED = "CI that never finished"
STEPS = 3  # what one pass does at most for a repo: land a batch, build the next
MAX_ANSWER_BYTES = 10 * 1024 * 1024
ASK_TIMEOUT_S = 900  # a pass that lands ten PRs waits for GitHub between them
_WAITS, _LEAVES = "waits", "leaves"
# Why a PR may wait for a moment though nothing about it changed: a tested batch is kept until GitHub says.
_PASSING = frozenset({"mergeable_unknown", "ci_not_green", "pr_unreadable", "holds_unreadable", "files_unreadable",
                      "diff_unreadable", "no_ci", "dev_unreadable", "dev_ci_unreadable", "internal_error"})
# The same for a PR queued by rank that isn't in a batch (in one, it would hold up the others).
_SOON = _PASSING | {"dev_red", "no_merge_signal"}
RANK_WAIT = timedelta(hours=24)  # for one wait, from the pass that first saw it
FOR_GOOD = frozenset({"fails_ci", "conflict", "needs_pr", "code_owned", "too_many_files", "empty", "github_refuses"})

QUEUE_QUERY = """
query($owner: String!, $name: String!, $label: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, states: OPEN, baseRefName: "dev", labels: [$label]) {
      pageInfo { hasNextPage }
      nodes {
        number title isCrossRepository headRefOid headRefName
        labels(first: 100) { nodes { name } }
        timelineItems(last: 100, itemTypes: [LABELED_EVENT]) {
          nodes { ... on LabeledEvent { createdAt actor { __typename login } label { name } } }
        }
        retargets: timelineItems(last: 1, itemTypes: [BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT]) {
          nodes { ... on BaseRefChangedEvent { createdAt } ... on AutomaticBaseChangeSucceededEvent { createdAt } }
        }
        forced: timelineItems(last: 1, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {
          nodes { ... on HeadRefForcePushedEvent { createdAt } }
        }
        commits(last: 1) { nodes { commit { oid checkSuites(last: 100) {
          nodes { createdAt branch { name } workflowRun { event workflow { name } } }
        } } } }
      }
    }
  }
}
"""


class Conflict(Exception):
    """GitHub couldn't merge a commit into the branch."""


class NeedsPr(Conflict):
    """Direct landing can't edit a file as ``dev`` has it, whatever the patch (:class:`landing_submissions.NeedsPr`)."""


class GitHubQueueHub(server_merge.GitHubMergeHub):
    """The merge route's calls plus the queue's own, all with the merge identity's token."""

    def approved(self, slug: str) -> dict[str, Any]:
        return self._repository(QUEUE_QUERY, slug, label=LABEL).get("pullRequests") or {}

    def code_owners(self, slug: str) -> str:
        """``.github/CODEOWNERS`` as ``dev`` has it; "" when there is none."""
        try:
            return str(self._call("GET", f"/repos/{slug}/contents/.github/CODEOWNERS?ref={server_merge.BASE_BRANCH}",
                                  accept="application/vnd.github.raw+json"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return ""
            raise

    def create_branch(self, slug: str, branch: str, sha: str) -> None:
        self._call("POST", f"/repos/{slug}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})

    def delete_branch(self, slug: str, branch: str) -> None:
        self._call("DELETE", f"/repos/{slug}/git/refs/heads/{quote(branch)}")

    def merge_into(self, slug: str, branch: str, sha: str, message: str) -> str:
        """The merge commit of *sha* into *branch*, or "" when the branch already holds it."""
        try:
            got = self._call("POST", f"/repos/{slug}/merges", {"base": branch, "head": sha, "commit_message": message})
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                raise Conflict(sha) from exc
            raise
        return str((got or {}).get("sha") or "")

    def commit(self, slug: str, sha: str) -> tuple[str, list[str]]:
        """A commit's tree and its parents."""
        got = self._call("GET", f"/repos/{slug}/git/commits/{quote(sha, safe='')}")
        return str(got["tree"]["sha"]), [str(p["sha"]) for p in got["parents"]]

    def file_at(self, slug: str, path: str, ref: str) -> str | None:
        """UTF-8 text of *path* at *ref*, or ``None`` when absent."""
        encoded_path = "/".join(quote(part, safe="") for part in path.split("/"))
        try:
            raw = self._call(
                "GET",
                f"/repos/{slug}/contents/{encoded_path}?ref={quote(ref, safe='')}",
                accept="application/vnd.github.raw+json",
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return "" if raw is None else str(raw)

    def file_mode_at(self, slug: str, path: str, ref: str) -> str | None:
        """Git mode/type of *path* in *ref*'s tree (``'100644'``, ``'100755'``, ``'120000'``, ``'tree'``, …), or ``None``."""
        cur_tree, _ = self.commit(slug, ref)
        parts = [p for p in path.split("/") if p]
        for idx, part in enumerate(parts):
            tree_doc = self._call("GET", f"/repos/{slug}/git/trees/{quote(cur_tree, safe='')}")
            entries = tree_doc.get("tree") if isinstance(tree_doc, dict) else None
            if not isinstance(entries, list) or tree_doc.get("truncated") is True:
                raise ValueError(f"directory tree for {path!r} at {ref[:12]} could not be read whole")
            hit = next((e for e in entries if isinstance(e, dict) and e.get("path") == part), None)
            if hit is None:
                return None
            etype = str(hit.get("type") or "")
            emode = str(hit.get("mode") or "")
            if idx == len(parts) - 1:
                return emode if etype == "blob" else (etype or emode)
            if etype != "tree":
                return etype or emode
            cur_tree = str(hit.get("sha") or "")
        return None

    def create_tree_commit(self, slug: str, tree_sha: str, parent_sha: str, message: str) -> str:
        """Create a fresh standalone commit object at the current timestamp pointing to *tree_sha* on *parent_sha*."""
        commit_obj = self._call(
            "POST",
            f"/repos/{slug}/git/commits",
            {"message": message, "tree": tree_sha, "parents": [parent_sha]},
        )
        return str(commit_obj["sha"])

    def create_patch_commit(self, slug: str, parent_sha: str, patch: str, message: str) -> str:
        """Apply *patch* onto *parent_sha*'s tree as one standalone commit (no branch ref touched yet)."""
        try:
            fpatches = landing_submissions.parse_text_patch(patch)
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        base_tree, _ = self.commit(slug, parent_sha)
        tree_entries: list[dict[str, Any]] = []
        for fp in fpatches:
            mode = self.file_mode_at(slug, fp.path, parent_sha)
            if fp.is_new:
                if mode is not None:
                    raise Conflict(f"{fp.path} already exists on target tree ({mode})")
                cur = None
            else:
                if mode is None:
                    raise Conflict(f"{fp.path} does not exist on target tree")
                if mode != "100644":
                    raise NeedsPr(f"{fp.path} has git mode {mode!r}; direct landing supports 100644 files only")
                cur = self.file_at(slug, fp.path, parent_sha)
            try:
                updated = landing_submissions.apply_file_patch(cur, fp)
            except landing_submissions.NeedsPr as exc:
                raise NeedsPr(str(exc)) from exc
            except landing_submissions.PatchConflict as exc:
                raise Conflict(str(exc)) from exc
            if updated is None:
                tree_entries.append({"path": fp.path, "mode": "100644", "type": "blob", "sha": None})
            else:
                blob = self._call("POST", f"/repos/{slug}/git/blobs", {"content": updated, "encoding": "utf-8"})
                tree_entries.append({"path": fp.path, "mode": "100644", "type": "blob", "sha": str(blob["sha"])})
        new_tree = self._call("POST", f"/repos/{slug}/git/trees", {"base_tree": base_tree, "tree": tree_entries})
        return self.create_tree_commit(slug, str(new_tree["sha"]), parent_sha, message)

    def advance_branch(self, slug: str, branch: str, sha: str) -> None:
        """Fast-forward *branch* to *sha* (``force: false`` so GitHub refuses 422 if the branch moved)."""
        self._call("PATCH", f"/repos/{slug}/git/refs/heads/{quote(branch)}", {"sha": sha, "force": False})

    def commit_patch(self, slug: str, branch: str, parent_sha: str, patch: str, message: str) -> str:
        """Create one standalone commit for *patch* on *parent_sha* and fast-forward *branch* to it."""
        sha = self.create_patch_commit(slug, parent_sha, patch, message)
        self.advance_branch(slug, branch, sha)
        return sha


@dataclass
class _Pr:
    """An open PR with the label, one queued by rank (*agent* is whose), or a Stage 2 PR-free submission.
    *verdict* is "" for one that may land, else ``waits`` or ``leaves`` with *why*."""
    number: int
    head: str
    title: str
    approved_at: str = ""
    by: str = ""
    verdict: str = ""
    code: str = ""
    why: str = ""
    agent: str = ""
    files: frozenset[str] = frozenset()
    checked: server_merge.Outcome | None = None  # what the merge route's conditions answered, by rank
    submission: dict[str, Any] | None = None

    @property
    def is_submission(self) -> bool:
        return self.submission is not None

    @property
    def key(self) -> int | str:
        return str(self.submission["id"]) if self.submission is not None else self.number

    @property
    def by_rank(self) -> bool:
        return bool(self.agent)

    def row(self) -> dict[str, Any]:
        return {
            "pr": self.key,
            "head": self.head,
            "title": self.title,
            "approved_at": self.approved_at,
            "by": self.by,
            **({"by_rank": True} if self.by_rank else {}),
            **({"direct": True, "submission": str(self.submission["id"])} if self.submission is not None else {}),
        }


# What gets a PR past a blocking label, for the comment that turns its approval down.
_WAY_PAST = (
    (UNPROVEN, "The evidence labels go by themselves once validate_patch proves this change. Taken off by hand they come "
               "back, so a person who wants it without that proof merges it on GitHub"),
    (frozenset({pr_labels.NEEDS_HUMAN}), f"A person lifts the hold first: takes `{pr_labels.NEEDS_HUMAN}` and "
                                         f"any touches-* label off and adds `{pr_labels.HOLD_LIFTED}`, or they come "
                                         "back. Approve it once it is green: a bot's push cancels the approval"),
)


def _approval(node: dict[str, Any], cfg: Config) -> _Pr:
    """The PR and whether its label is an approval of the commit it has now."""
    p = _Pr(int(node["number"]), str(node["headRefOid"]), str(node["title"]))
    events = sorted((e for e in node["timelineItems"]["nodes"] if e), key=lambda e: when(e["createdAt"]))
    newest, by_approver = landing_entries.put_on(events, LABEL, cfg)
    if newest is None:
        p.verdict, p.code, p.why = _WAITS, "unreadable", "GitHub doesn't show who put the label on"
        return p
    p.approved_at, p.by = str(newest["createdAt"]), str((newest.get("actor") or {}).get("login") or "")
    at = when(p.approved_at)
    if not by_approver:
        p.verdict, p.code, p.why = _LEAVES, "not_an_approver", "the label was put on by someone whose approval doesn't count"
        return p
    if node.get("isCrossRepository") is not False:
        p.verdict, p.code, p.why = _LEAVES, "fork", "it comes from a fork"
        return p
    if any(when(e["createdAt"]) >= at for e in node["retargets"]["nodes"]):
        p.verdict, p.code, p.why = _LEAVES, "retargeted", "its base branch changed after it was approved"
        return p
    if any(when(e["createdAt"]) >= at for e in node["forced"]["nodes"]):
        p.verdict, p.code, p.why = _LEAVES, "pushed_since", "it changed after it was approved"
        return p
    blocking = BLOCKING & {str(x["name"]).lower() for x in node["labels"]["nodes"]}
    since = {(e.get("label") or {}).get("name", "").lower(): when(e["createdAt"]) for e in events}  # its newest time on
    if before := sorted(x for x in blocking if x not in since or since[x] <= at):
        p.verdict, p.code, p.why = _LEAVES, "blocked", (
            f"it was labelled {', '.join(before)} when it was approved" + "".join(
                f". {say}" for names, say in _WAY_PAST if not names.isdisjoint(before)))
        return p
    commit = node["commits"]["nodes"][0]["commit"]
    runs = [when(s["createdAt"]) for s in commit["checkSuites"]["nodes"]
            if (s.get("branch") or {}).get("name") == node["headRefName"]
            and (s.get("workflowRun") or {}).get("event") == "pull_request"
            and ((s["workflowRun"].get("workflow") or {}).get("name")) == PUSH_WORKFLOW] \
        if commit["oid"] == p.head else []
    if not runs:
        p.verdict, p.code, p.why = _WAITS, "no_ci", "CI hasn't started on its newest commit"
    elif max(runs) >= at:
        p.verdict, p.code, p.why = _LEAVES, "pushed_since", "it changed after it was approved"
    elif held := sorted(blocking - PARKED):
        p.verdict, p.code, p.why = _WAITS, "held", f"it was labelled {', '.join(held)} after it was approved"
    elif parked := sorted(blocking):
        p.verdict, p.code, p.why = _WAITS, "parked", (
            f"it is labelled {parked[0]}: it goes on once that label is off, or needs a new approval if dev was merged into it")
    return p


def _judge(p: _Pr, repo: str, slug: str, hub: Any, owners: str) -> None:
    """Whether an approved PR may land as GitHub has it now: the merge route's own checks of the PR and its holds, and
    no file with a code owner."""
    o = server_merge.Outcome(repo=repo, pr=p.number, head=p.head)
    server_merge.check_pull(o, hub, slug, p.number)
    server_merge.check_holds(o, hub, slug, p.number)
    if "not_mergeable" in o.codes:
        p.verdict, p.code, p.why = _LEAVES, "conflict", "it conflicts with dev"
        return
    if o.codes:
        p.verdict, p.code, p.why = _WAITS, o.codes[0], "; ".join(o.reasons)
        return
    _judge_files(p, slug, hub, owners)


def _judge_rank(p: _Pr, repo: str, slug: str, hub: Any, owners: str, *, out: Path, now: datetime) -> None:
    """Whether a PR queued by rank may land now: the merge route's conditions asked again, for this commit only."""
    p.checked = o = server_merge.recheck(repo, p.number, agent=p.agent, hub=hub, slug=slug, output_dir=out, now=now)
    held = sorted(o.labels & NOT_BY_RANK)
    if "not_open" in o.codes:
        p.verdict, p.code = _LEAVES, "not_open"
    elif o.head and o.head != p.head or "head_moved" in o.codes:
        p.verdict, p.code, p.why = _LEAVES, "pushed_since", "it changed after the merge route checked it"
    elif late := [c for c in o.codes if c not in _SOON]:
        p.verdict, p.code, p.why = _LEAVES, late[0], "; ".join(o.reasons)
    elif held:
        p.verdict, p.code, p.why = _LEAVES, "parked", f"it is labelled {held[0]}"
    elif o.codes:
        p.verdict, p.code, p.why = _WAITS, next((c for c in o.codes if c not in _PASSING), o.codes[0]), "; ".join(o.reasons)
    else:
        _judge_files(p, slug, hub, owners)


def _judge_files(p: _Pr, slug: str, hub: Any, owners: str) -> None:
    """No file with a code owner."""
    try:
        paths = hub.changed_between(slug, server_merge.BASE_BRANCH, p.head)
    except (OSError, ValueError) as exc:  # one PR GitHub can't compare doesn't stop the others
        p.verdict, p.code, p.why = _WAITS, "files_unreadable", f"its files couldn't be read ({type(exc).__name__})"
        return
    p.files = frozenset(paths or ())
    if paths is None:
        p.verdict, p.code, p.why = _LEAVES, "too_many_files", "it changes too many files to check"
    elif mine := sorted(f for f in paths if f.startswith(server_merge.WORKFLOWS_DIR) or owned(owners, f)):
        p.verdict, p.code, p.why = _LEAVES, "code_owned", f"it changes {mine[0]}, which its code owner merges"


def _ci(hub: Any, slug: str, sha: str, cfg: Config) -> tuple[str, list[str]]:
    """``green``, ``pending`` or ``red`` with the failed checks: every workflow of the config passed on *sha*, and no
    check of it is running, failed or cut short."""
    rows = server_merge.commit_checks(hub.dev_ci(slug, sha))
    red = sorted({check_runs.label(c) for c in rows if not check_runs.pending(c)
                  and (check_runs.is_red(c) or check_runs.outcome(c) in server_merge.CUT_SHORT)})
    passed = {(((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {}).get("name")
              for c in rows if check_runs.outcome(c) == "SUCCESS"}
    if any(check_runs.pending(c) for c in rows):
        return "pending", red
    if red:
        return "red", red
    return ("green" if cfg.workflows <= passed else "pending"), []


def read_state(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Every repo's state; {} before the first pass. Raises when the file is there and can't be read."""
    try:
        text = (landing_entries.out_dir(output_dir) / STATE_NAME).read_bytes()
    except FileNotFoundError:
        return {}
    return dict(json.loads(text))


def read_log(output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    try:
        lines = read_text_lenient(landing_entries.out_dir(output_dir) / LOG_NAME).splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in filter(str.strip, lines):
        try:
            rows.append(dict(json.loads(line)))
        except (TypeError, ValueError):  # a line a crash cut short: the numbers do without it
            logger.warning("landing queue: a line of %s can't be read", LOG_NAME)
    return rows


class _Pass:
    """One pass over one repo. *st* is its state: ``batch`` (being tested), ``groups`` (halves still to test, each a
    list of PR numbers), ``retried`` (heads that failed alone once), ``landed`` (heads merged lately, which GitHub may
    still list as open), ``left`` (PR → the approval that was turned down), ``refused`` (head → merges GitHub refused), ``timed_out`` (heads of the last batch CI didn't finish), ``waits`` (head queued by rank → when its wait began) and
    ``waiting`` (each the ``checks`` ``dev`` fails too and the ``approvals``, a head and its time, that wait for them)."""

    def __init__(self, repo: str, slug: str, st: dict[str, Any], *, cfg: Config, hub: Any, notify: Callable[..., None],
                 save: Callable[[], None], out: Path, now: datetime, sleep: Callable[[float], None],
                 mirror_dirs: Mapping[str, Path] | None = None) -> None:
        self.repo, self.slug, self.st, self.cfg, self.hub = repo, slug, st, cfg, hub
        self.notify, self.save, self.out, self.now, self.sleep = notify, save, out, now, sleep
        self.began = time.monotonic()
        self.did: list[str] = []
        self.was_read = False
        self.prs: dict[int | str, _Pr] = {}
        self.owners = ""  # CODEOWNERS, as :meth:`read` read it
        self._br = blast_radius.BlastRadiusTracker(
            out, mirror_dirs=mirror_dirs, hub_importers=limits.blast_radius_hub_importers()
        )

    def at(self) -> datetime:
        """The time now. *now* is when the pass began: a pass can last minutes, and a grant may end during it."""
        return self.now + timedelta(seconds=time.monotonic() - self.began)

    def log(self, event: str, **facts: Any) -> None:
        fsutil.append_line(self.out / LOG_NAME, json.dumps(
            {"at": self.now.isoformat(timespec="seconds"), "repo": self.repo, "event": event, **facts}, sort_keys=True))
        self.did.append(event)

    def leave(self, p: _Pr, code: str, why: str) -> None:
        """Take *p* out of the queue: recorded first, so a label that can't be taken off doesn't bring it back."""
        p.verdict, p.code, p.why = _LEAVES, code, why
        if p.is_submission:
            sid = str(p.key)
            if not landing_submissions.mark_left(
                # the time now, not when the pass began: a validation made during the pass is older than the conflict
                sid, code=code, why=why, for_good=code in FOR_GOOD, output_dir=self.out, now=self.at()
            ):
                return  # held, replaced or landed meanwhile
            self.log("left", pr=sid, submission=sid, code=code, why=why, by_rank=True, direct=True)
            logger.warning("landing queue: %s %s left (%s): %s", self.slug, sid, code, why)
            return
        if self.cfg.by_rank and (p.by_rank or code in FOR_GOOD):  # or its agent would bring a PR a person queued back
            landing_entries.drop(self.repo, p.number, p.head, output_dir=self.out, now=self.now,
                                 for_good=why if code in FOR_GOOD else "")
        if p.by_rank and code == "not_open":  # merged or closed: nobody needs telling
            return
        if not p.by_rank:
            self.st["left"][str(p.number)] = p.approved_at
            self.save()
        self.log("left", pr=p.number, code=code, why=why, **({"by_rank": True} if p.by_rank else {"by": p.by}))
        logger.warning("landing queue: %s#%s left (%s): %s", self.slug, p.number, code, why)
        if p.by_rank and code == "pushed_since" and str(p.number) in landing_entries.read_entries(self.out).get(self.repo, {}):
            return  # the route queued the new commit meanwhile
        try:
            if p.by_rank:  # the route's reasons can quote a person's words, and the PR is public: the log has them
                say = why if code in FOR_GOOD | {"pushed_since"} else f"the merge route would refuse it now ({code})"
                self.notify(self.slug, p.number, say, by_rank=True)
            else:
                self.notify(self.slug, p.number, why)
        except Exception:  # the PR is out either way; the page and the log say why
            logger.exception("landing queue: couldn't tell %s#%s it left", self.slug, p.number)

    def read(self) -> None:
        """The approved PRs and those queued by rank, oldest first. Those of the batch and the next ones are judged, no
        more: each costs several reads."""
        self.was_read = True
        waiting = {(h, at) for w in self.st["waiting"] for h, at in w["approvals"]}
        nodes = [n for n in self.hub.approved(self.slug)["nodes"] if n["headRefOid"] not in self.st["landed"]]
        found = sorted((_approval(n, self.cfg) for n in nodes), key=lambda p: (p.approved_at, p.number))
        open_now = {str(p.number) for p in found}
        self.st["left"] = {k: v for k, v in self.st["left"].items() if k in open_now}
        self.prs = {p.number: p for p in found if self.st["left"].get(str(p.number)) != p.approved_at or not p.approved_at}
        for p in self.ranked() if self.cfg.by_rank else []:
            self.prs.setdefault(p.number, p)  # a person's approval counts before the entry
        for p in self.submitted() if self.cfg.direct_enabled else []:
            self.prs.setdefault(p.key, p)
        self.prs = dict(
            sorted(
                self.prs.items(),
                key=lambda x: (x[1].approved_at, (1, str(x[0])) if x[1].is_submission else (0, f"{int(x[0]):012d}")),
            )
        )
        owners = self.owners = self.hub.code_owners(self.slug)
        waits = self.st["waits"]
        self.st["waits"] = {}
        first = {m["pr"] for m in (self.st["batch"] or {}).get("members", [])} | {n for g in self.st["groups"] for n in g}
        ready = 0
        for p in sorted(self.prs.values(), key=lambda p: p.key not in first):
            if not p.verdict and (p.head, p.approved_at) in waiting:
                p.verdict, p.code, p.why = _WAITS, "dev_red", "dev fails the same check" if p.by_rank else (
                    "dev fails the same check. If this PR is the fix, merge dev into it and approve it again, which proves it")
            elif not p.verdict and (p.key in first or ready < self.cfg.max_batch):
                if p.is_submission and p.submission is not None:
                    ok, code, why = landing_submissions.recheck_submission(
                        p.submission, owners=owners, output_dir=self.out, cfg=self.cfg, now=self.at()
                    )
                    if not ok:
                        p.verdict = _WAITS if (code == "held" or code in _SOON) else _LEAVES
                        p.code, p.why = code, why
                elif p.by_rank:
                    _judge_rank(p, self.repo, self.slug, self.hub, owners, out=self.out, now=self.at())
                else:
                    _judge(p, self.repo, self.slug, self.hub, owners)
                ready += not p.verdict
            elif not p.verdict:
                p.verdict, p.code, p.why = _WAITS, "next", "its turn comes after this batch"
            if p.by_rank and p.verdict == _WAITS and p.code not in ("next", "held"):
                since = self.st["waits"][p.head] = waits.get(p.head) or self.now.isoformat(timespec="seconds")
                if self.now - when(since) > RANK_WAIT:
                    p.verdict = _LEAVES
        for p in list(self.prs.values()):
            if p.verdict == _LEAVES:
                self.leave(p, p.code, p.why)

    def submitted(self) -> list[_Pr]:
        """Unheld Stage 2 PR-free submissions queued for this repo (#2660)."""
        out: list[_Pr] = []
        for sub in landing_submissions.queued_raw(self.repo, output_dir=self.out):
            fp = str(sub.get("fingerprint") or "")
            if fp in self.st["landed"]:
                continue
            raw_stages = sub.get("stages")
            stages: dict[str, Any] = raw_stages if isinstance(raw_stages, dict) else {}
            out.append(
                _Pr(
                    number=0,
                    head=fp,
                    title=str(sub.get("title") or ""),
                    approved_at=str(stages.get("queued") or ""),
                    by=str(sub.get("agent") or ""),
                    agent=str(sub.get("agent") or ""),
                    files=frozenset(str(x) for x in (sub.get("paths") or [])),
                    submission=sub,
                )
            )
        return out

    def ranked(self) -> list[_Pr]:
        """The PRs the merge route queued that this repo's state doesn't say landed."""
        found = [_Pr(int(n), e["head"], e["title"], e["at"], e["agent"], agent=e["agent"])
                 for n, e in landing_entries.read_entries(self.out).get(self.repo, {}).items()]
        for p in found:
            if p.head in self.st["landed"]:
                landing_entries.drop(self.repo, p.number, p.head, output_dir=self.out, now=self.now)
        return [p for p in found if p.head not in self.st["landed"]]

    def discard(self, event: str, *, again: bool, **facts: Any) -> None:
        """Throw the batch away. *again*: its PRs are the next group, so a half stays a half."""
        batch = self.st["batch"]
        members = [m["pr"] for m in batch["members"]]
        if event != "batch_landed":
            for m in batch["members"]:
                if m.get("submission"):
                    landing_submissions.reset_queued(str(m["submission"]), output_dir=self.out)
        if again and batch.get("part"):
            self.st["groups"].insert(0, members)
        self.st["batch"] = None
        self.save()
        self.log(event, batch=batch["id"], prs=members, **facts)
        self.delete(BRANCH + batch["id"])

    def delete(self, branch: str) -> None:
        try:
            self.hub.delete_branch(self.slug, branch)
        except (OSError, ValueError):  # a branch left behind starts nothing
            logger.warning("landing queue: couldn't delete %s in %s", branch, self.slug, exc_info=True)

    def step(self) -> bool:
        """One move. True when another may follow at once."""
        tip = self.hub.tip(self.slug, server_merge.BASE_BRANCH)
        if not tip:
            raise ValueError("GitHub named no dev commit")
        return self.check(tip) if self.st["batch"] else self.build(tip)

    def check(self, tip: str) -> bool:
        batch = self.st["batch"]
        if tip != batch["base"]:
            self.discard("dev_moved", again=True)
            return True
        verdict, red = _ci(self.hub, self.slug, batch["sha"], self.cfg)
        late = self.now - when(batch["at"]) > self.cfg.ci_timeout
        if verdict == "pending" and not late:
            return False
        self.read()
        gone = [m["pr"] for m in batch["members"] if (p := self.prs.get(m["pr"])) is None or p.head != m["head"]
                or p.verdict and p.code not in _PASSING]
        if gone:
            self.discard("changed", again=True, gone=gone)
            return True
        if verdict == "red":
            return self.blame(batch, red)
        if verdict == "green" and not any(self.prs[m["pr"]].verdict for m in batch["members"]):
            return self.land(batch)
        if not late:
            return False
        heads = [m["head"] for m in batch["members"]]
        if verdict == "pending" and set(heads) & set(self.st["timed_out"]):
            return self.blame(batch, [UNFINISHED])
        self.st["timed_out"] = heads if verdict == "pending" else []
        self.discard("ci_timeout", again=True)
        return True

    def blame(self, batch: dict[str, Any], red: list[str]) -> bool:
        members = [m["pr"] for m in batch["members"]]
        on_dev = server_merge.failing_on_dev(self.hub, self.slug, set(red))
        devs = set(red) <= on_dev.keys()
        if devs and len(members) > 1:
            fixes = [m["pr"] for m in batch["members"] if not m.get("direct") and self.fixes(m["head"], {c: on_dev[c] for c in red})]
            self.discard("dev_red", again=False, checks=red, fixes=fixes)
            self.park(red, [m for m in batch["members"] if m["pr"] not in fixes])
            self.st["groups"][:0] = [[n] for n in fixes]
            self.save()
            return True
        if len(members) > 1:
            half = (len(members) + 1) // 2
            self.discard("red", again=False, checks=red)
            self.st["groups"][:0] = [members[:half], members[half:]]
            self.save()
            return True
        head = batch["members"][0]["head"]
        is_direct = bool(batch["members"][0].get("direct"))
        if head in self.st["retried"]:
            self.st["retried"].remove(head)
            if devs and (is_direct or not self.fixes(head, {c: on_dev[c] for c in red})):
                self.discard("dev_red", again=False, checks=red, fixes=[])
                self.park(red, batch["members"])
                return True
            self.discard("red", again=False, checks=red)
            self.leave(self.prs[members[0]], "fails_ci", f"it fails CI on current dev: {', '.join(red[:5])}")
        else:
            self.st["retried"] = [*self.st["retried"], head][-100:]
            self.discard("red", again=False, checks=red)
            self.st["groups"].insert(0, members)
            self.save()
        return True

    def fixes(self, head: str, broken: dict[str, str]) -> bool:
        """Whether *head* is the fix for the *broken* checks of ``dev`` (check → the commit it fails on), as the merge
        route tells one: it holds those commits and passed those checks. One it never ran proves nothing."""
        rows = server_merge.commit_checks(self.hub.rollup(self.slug, head))
        passed = {check_runs.label(c) for c in rows if check_runs.outcome(c) == "SUCCESS"}
        return broken.keys() <= passed and all(self.hub.contains(self.slug, at, head) for at in set(broken.values()))

    def park(self, checks: list[str], members: list[dict[str, Any]]) -> None:
        """Let *members* wait until ``dev`` passes one of *checks* again, or they are approved again."""
        if members:
            self.st["waiting"].append({"checks": checks, "approvals": [[m["head"], m["approved_at"]] for m in members]})
        self.save()

    def group(self) -> tuple[list[_Pr], bool]:
        """The PRs/submissions to test next, and whether they are part of a batch that failed."""
        ready = {p.key: p for p in self.prs.values() if not p.verdict}
        while self.st["groups"]:
            if any(n in self.prs and self.prs[n].code == "mergeable_unknown" for n in self.st["groups"][0]):
                return [], True  # GitHub works it out in seconds; without that PR the half would be another one
            if got := [ready[n] for n in self.st["groups"].pop(0) if n in ready]:
                return got, True
        return list(ready.values())[:self.cfg.max_batch], False

    def refused(self, p: _Pr, why: str) -> None:
        """GitHub wouldn't merge *p*: once more is noted, and after :data:`REFUSALS` it leaves."""
        times = self.st["refused"].pop(p.head, 0) + 1
        self.st["refused"] = dict([*self.st["refused"].items(), (p.head, times)][-100:])
        self.save()
        self.log("refused", pr=p.key, times=times, why=why)
        if times >= REFUSALS:
            self.leave(p, "github_refuses", f"GitHub refused to merge it {times} times ({why})")

    def build(self, tip: str) -> bool:
        self.st["waiting"] = [w for w in self.st["waiting"]
                              if server_merge.failing_on_dev(self.hub, self.slug, set(w["checks"]))]
        self.read()
        prs, part = self.group()
        if not prs:
            return False
        bid = f"{self.now:%Y%m%d-%H%M%S}-{prs[0].key}"
        work, sha = BUILD_BRANCH + bid, tip
        members: list[dict[str, Any]] = []
        files: set[str] = set()
        batch_br = blast_radius.BlastRadius.empty(self.repo)
        refused = False
        self.hub.create_branch(self.slug, work, tip)
        try:
            for p in prs:
                p_br = self._br.for_file_lines(self.repo, {f: () for f in p.files})
                if p.by_rank and (files & p.files or (members and blast_radius.overlaps_open_pr(p_br, batch_br))):
                    continue  # a later batch's: it is compared again with the dev this one makes
                prev_sha = sha
                try:
                    if p.is_submission and p.submission is not None:
                        merged = self.hub.commit_patch(
                            self.slug,
                            work,
                            sha,
                            str(p.submission["patch"]),
                            str(p.submission["commit_message"]),
                        )
                    else:
                        merged = self.hub.merge_into(self.slug, work, p.head, f"Test #{p.number} for landing")
                except Conflict as exc:
                    if not members and isinstance(exc, NeedsPr):
                        self.leave(p, "needs_pr", f"it can't land without a PR: {exc}. Open a PR for it")
                    elif not members:
                        self.leave(p, "conflict", f"it conflicts with dev ({exc})" if p.is_submission else "it conflicts with dev")
                    continue  # it conflicts with a PR before it: it stays approved, for a later batch
                except urllib.error.HTTPError as exc:
                    if exc.code >= 500 or exc.code in OUTAGE:  # GitHub or the token, not this PR
                        raise
                    self.refused(p, f"it answered {exc.code}")
                    refused = True
                    continue
                if merged:
                    sha = merged
                    row = p.row()
                    if p.is_submission:
                        row["batch_commit"] = merged
                        row["batch_parent"] = prev_sha
                        landing_submissions.mark_testing(
                            str(p.key), batch_id=bid, tested_sha=merged, output_dir=self.out
                        )
                    members.append(row)
                    files |= p.files
                    batch_br = batch_br.union(p_br)
                elif not members:  # else a PR before it holds it: once that one lands, GitHub closes this one
                    self.leave(p, "empty", "dev already has everything in it")
            if members:
                self.hub.create_branch(self.slug, BRANCH + bid, sha)
        finally:
            self.delete(work)
        if not members:
            self.save()
            return not refused  # the next try is the next pass's
        self.st["batch"] = {"id": bid, "at": self.now.isoformat(timespec="seconds"), "base": tip, "sha": sha,
                            "members": members, "part": part}
        self.save()
        self.log("built", batch=bid, base=tip, sha=sha, prs=[m["pr"] for m in members], part=part)
        return False

    def merge_one(self, m: dict[str, Any]) -> tuple[str, str, str]:
        """``(outcome, merge sha, why)``, the outcome as the merge route's log has it. ``error``: GitHub or the token
        failed, not this PR, and it may have merged.
        Tried again while GitHub still works out whether it can be merged."""
        title = m["title"].replace("[", "(").replace("]", ")")  # GitHub runs no CI on a commit that says [skip ci]
        by = f"approved by {self.prs[m['pr']].by}"
        if (o := self.prs[m["pr"]].checked) is not None:
            by = f"for {o.agent}, on " + (f"grant {o.grant}" if o.grant else f"rank {o.rank} ({o.unit})")
        message = (f"{title}\n\nLanded by the ai-code-auditor landing queue (#2660), {by}; "
                   f"tested with its batch at {self.st['batch']['sha']}, checked head {m['head']}.")
        for left in range(MERGE_TRIES - 1, -1, -1):
            try:
                got = self.hub.merge(self.slug, m["pr"], sha=m["head"], message=message)
            except urllib.error.HTTPError as exc:
                if exc.code != 405 or not left:
                    return "error" if exc.code >= 500 or exc.code in OUTAGE else "refused", "", f"GitHub answered {exc.code}"
            except (OSError, ValueError) as exc:
                return "error", "", f"the merge call failed ({type(exc).__name__})"
            else:
                merged = got.get("merged") and got.get("sha")
                return ("merged", str(got["sha"]), "") if merged else ("refused", "", "GitHub didn't merge it")
            self.sleep(MERGE_WAIT_S)
        raise AssertionError("unreachable: the last try returns")

    def stopped(self, p: _Pr) -> bool:
        """Whether *p*, queued by rank/direct and about to be merged, may not be any more: a hold, a suspension or a lost rank
        counts up to its own merge, not only when the batch was read. It leaves, or waits for the next pass."""
        if p.is_submission and p.submission is not None:
            ok, code, why = landing_submissions.recheck_submission(
                p.submission, owners=self.owners, output_dir=self.out, cfg=self.cfg, now=self.at()
            )
            p.verdict = "" if ok else (_WAITS if (code == "held" or code in _SOON) else _LEAVES)
            p.code, p.why = ("" if ok else code), ("" if ok else why)
            if p.verdict == _LEAVES:
                self.leave(p, p.code, p.why)
            return bool(p.verdict)
        _judge_rank(p, self.repo, self.slug, self.hub, self.owners, out=self.out, now=self.at())
        if p.checked is not None and p.checked.codes == ["mergeable_unknown"] and p.verdict == _WAITS:
            # GitHub works that out again after each merge of the batch, and :meth:`merge_one` waits for it
            p.verdict = p.code = p.why = ""
            p.checked.codes, p.checked.reasons = [], []
        if p.verdict == _LEAVES:
            self.leave(p, p.code, p.why)
        return bool(p.verdict)

    def land_submission(self, p: _Pr, m: dict[str, Any], expect: str) -> tuple[str, str, str]:
        """Fast-forward ``dev`` by one fresh standalone commit (stamped at landing time) for Stage 2 submission *p*."""
        assert p.submission is not None
        try:
            target_sha = ""
            if m.get("batch_parent") and m.get("batch_commit"):
                parent_tree, _ = self.hub.commit(self.slug, str(m["batch_parent"]))
                expect_tree, _ = self.hub.commit(self.slug, expect)
                if parent_tree == expect_tree:
                    tested_tree, _ = self.hub.commit(self.slug, str(m["batch_commit"]))
                    target_sha = self.hub.create_tree_commit(
                        self.slug,
                        tested_tree,
                        expect,
                        str(p.submission["commit_message"]),
                    )
            if not target_sha:
                target_sha = self.hub.create_patch_commit(
                    self.slug,
                    expect,
                    str(p.submission["patch"]),
                    str(p.submission["commit_message"]),
                )
            self.hub.advance_branch(self.slug, server_merge.BASE_BRANCH, target_sha)
            return "merged", target_sha, ""
        except Conflict as exc:
            return "refused", "", f"patch conflict on dev ({exc})"
        except urllib.error.HTTPError as exc:
            return ("error" if exc.code >= 500 or exc.code in OUTAGE else "refused"), "", f"GitHub answered {exc.code}"
        except (OSError, ValueError) as exc:
            return "error", "", f"the ref advance failed ({type(exc).__name__})"

    def land(self, batch: dict[str, Any]) -> bool:
        """Merge the batch's PRs/submissions in the tested order. After a pass killed half way ``dev`` has moved, so the next one
        builds a batch of what is still open. ``dev`` is read once more just before the first merge, and before that of each
        PR queued by rank, once the route's conditions were asked again: GitHub's call can't pin it, so a
        push in the second after isn't seen until that merge is checked."""
        expect, problem, tree, outcome = batch["base"], "", "", ""
        landed: list[int | str] = []
        tested = self.hub.commit(self.slug, batch["sha"])[0]
        if self.hub.tip(self.slug, server_merge.BASE_BRANCH) != batch["base"]:
            self.discard("dev_moved", again=True)
            return True
        self.st["timed_out"] = []
        for m in batch["members"]:
            p = self.prs[m["pr"]]
            if p.by_rank and self.stopped(p):
                if not landed and p.code in _PASSING:
                    return False  # nothing moved: the tested batch is kept until GitHub says
                if not landed:
                    self.discard("changed", again=True, gone=[p.key])
                    return True
                outcome, problem = "stopped", f"{p.key} may not land any more ({p.code})"
                break
            if p.by_rank and self.hub.tip(self.slug, server_merge.BASE_BRANCH) != expect:  # asking again took a while
                if not landed:
                    self.discard("dev_moved", again=True)
                    return True
                outcome, problem = "stopped", "someone else's change reached dev between two of its PRs"
                break
            if p.is_submission and p.submission is not None:
                landing_submissions.mark_tested(str(p.key), output_dir=self.out, now=self.now)
                outcome, sha, problem = self.land_submission(p, m, expect)
                o = server_merge.Outcome(
                    repo=self.repo,
                    pr=0,
                    head=sha or p.head,
                    agent=str(p.submission.get("agent") or ""),
                    rank="merge",
                    unit=str(p.submission.get("unit") or "landing-direct"),
                    grant=str(p.submission.get("grant") or ""),
                )
            else:
                outcome, sha, problem = self.merge_one(m)
                o = p.checked or server_merge.Outcome(repo=self.repo, pr=m["pr"], head=m["head"], unit="landing-queue")
            o.outcome, o.merge_sha = outcome, sha
            if problem:
                o.refuse("merge_error" if outcome == "error" else "merge_refused", f"the landing queue: {problem}")
            server_merge.record_call(o, self.out, self.now)
            if not sha:
                if outcome == "refused":
                    self.refused(p, problem)
                break
            self.st["landed"] = [*self.st["landed"], m["head"]][-100:]
            self.save()
            if p.is_submission:
                landing_submissions.mark_landed(
                    str(p.key), slug=self.slug, commit_sha=sha, batch_id=batch["id"], output_dir=self.out, now=self.now
                )
            self.log(
                "landed",
                batch=batch["id"],
                pr=m["pr"],
                merge_sha=sha,
                approved_at=p.approved_at,
                minutes=round((self.now - when(p.approved_at)).total_seconds() / 60, 1),
                by_rank=p.by_rank,
                **({"direct": True, "submission": str(p.key)} if p.is_submission else {}),
            )
            if self.cfg.by_rank and not p.is_submission:
                landing_entries.drop(self.repo, p.number, p.head, output_dir=self.out, now=self.now)
            landed.append(m["pr"])
            tree, parents = self.hub.commit(self.slug, sha)
            if parents[:1] != [expect]:
                problem = "someone else's change reached dev between two of its PRs"
                break
            expect = sha
        whole = len(landed) == len(batch["members"]) and not problem
        self.discard("batch_landed" if whole else "batch_stopped", again=True, landed=landed, problem=problem,
                     as_tested=whole and tree == tested)
        if outcome == "error":
            raise OSError(f"a merge failed: {problem}")  # the pass fails, so the timer shows it
        return True


def _tell(slug: str, number: int, why: str, *, by_rank: bool = False) -> None:
    """Take the label off and say why, as the server's own labels are changed (never with the merge identity). A PR
    queued by rank gets the comment only."""
    from auditor.awaiting_evidence import GitHubHub

    hub = GitHubHub()
    if by_rank:
        hub.comment(slug, number, f"This PR left the landing queue, where the merge route had put it: {why}. Once that is "
                                  "settled, its agent asks the route again.")
        return
    try:
        hub.comment(slug, number, f"This PR left the landing queue: {why}. To queue it again, take `{LABEL}` off if it is "
                                  "still there and put it back on once that is settled.")
    finally:
        pr_labels.apply(hub, slug, number, add=[], remove=[LABEL])


def _new() -> dict[str, Any]:
    return {"batch": None, "groups": [], "retried": [], "landed": [], "left": {}, "refused": {}, "timed_out": [],
            "waits": {}, "waiting": [], "queue": []}


def _repo(repo: str, state: dict[str, Any], *, cfg: Config, hub: Any, notify: Callable[..., None], save: Callable[[], None],
          out: Path, now: datetime, sleep: Callable[[float], None],
          mirror_dirs: Mapping[str, Path] | None = None) -> dict[str, Any]:
    from auditor import suspension

    if held := suspension.covering(repo=repo, output_dir=out):
        return {"stopped": f"autonomy is suspended: {held['reason']}"}
    o = server_merge.Outcome(repo=repo, pr=0)
    if (got := server_merge.repo_credential(o, repo)) is None:
        return {"failed": "; ".join(o.reasons)}
    cred, slug = got
    if hub is None:
        if (token := server_merge.token_source(o, cred, slug)) is None:
            return {"failed": "; ".join(o.reasons)}
        hub = GitHubQueueHub(token)
    st = state[repo] = {**_new(), **state.get(repo, {})}  # one saved by an older version may lack a key
    step = _Pass(repo, slug, st, cfg=cfg, hub=hub, notify=notify, save=save, out=out, now=now, sleep=sleep,
                 mirror_dirs=mirror_dirs)
    for _ in range(STEPS):
        if not step.step():
            break
    if step.was_read:  # a pass that only waits for CI doesn't read them
        st["queue"] = [{**p.row(), "state": p.verdict or "ready", "code": p.code, "why": p.why}
                       for p in step.prs.values() if p.verdict != _LEAVES and p.head not in st["landed"]]
        save()
    return {"did": step.did, "batch": st["batch"]}


def run(output_dir: str | Path | None = None, *, cfg: Config | None = None, hub: Any = None,
        notify: Callable[..., None] = _tell, now: datetime | None = None,
        sleep: Callable[[float], None] = time.sleep,
        mirror_dirs: Mapping[str, Path] | None = None) -> dict[str, Any]:
    """One pass over every repo of the config. Only one runs at a time. A repo that fails is reported and left as it
    was: nothing lands on an answer that couldn't be read."""
    from auditor import profile

    profile.refuse("the landing queue (it merges the suite's PRs on GitHub)")
    cfg, now, out = cfg or load_config(), now or datetime.now(UTC), landing_entries.out_dir(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    with (out / LOCK_NAME).open("w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"stopped": "another pass is still running", "repos": {}}
        try:
            for rec in landing_submissions.send_to_prs(cfg, output_dir=out, now=now):
                fsutil.append_line(out / LOG_NAME, json.dumps({
                    "at": now.isoformat(timespec="seconds"), "repo": rec["repo"], "event": "left", "pr": rec["id"],
                    "submission": rec["id"], "code": "direct_off", "why": "landing without a PR was switched off",
                    "by_rank": True, "direct": True}, sort_keys=True))
        except (OSError, ValueError):  # the PRs in the queue don't wait for it: the next pass tries again
            logger.exception("landing queue: couldn't send the queued fixes to PRs")
        try:
            landing_submissions.record_landed(output_dir=out)
        except (OSError, ValueError):
            logger.exception("landing queue: couldn't record a landed fix for trust")
        if not cfg.enabled:
            return {"stopped": "the landing queue is off (config/landing_queue.yaml)", "repos": {}}
        state = read_state(out)

        def save() -> None:
            fsutil.atomic_write_text(out / STATE_NAME, json.dumps(state, indent=1, sort_keys=True))

        repos: dict[str, Any] = {}
        began = time.monotonic()
        for repo in cfg.repos:
            try:
                repos[repo] = _repo(repo, state, cfg=cfg, hub=hub, notify=notify, save=save, out=out, sleep=sleep,
                                    now=now + timedelta(seconds=time.monotonic() - began), mirror_dirs=mirror_dirs)
            except Exception as exc:  # the next pass starts from the state saved last
                logger.exception("landing queue: %s", repo)
                repos[repo] = {"failed": type(exc).__name__}
                state = {**state, repo: read_state(out).get(repo, _new())}  # another repo's save mustn't keep half a move
    return {"stopped": "", "repos": repos}


def summary(rows: Iterable[dict[str, Any]], *, now: datetime | None = None, days: int = 14) -> dict[str, Any]:
    """The trial's numbers over the last *days* (#2660): PRs landed, the median minutes from approval to landing, the
    batches that landed, failed or were built again, and why PRs left. ``by_label`` and ``by_rank`` split the landings by
    who queued them: a person, or the merge route."""
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    rows = [r for r in rows if when(r["at"]) >= since]
    count = {e: sum(r["event"] == e for r in rows) for e in
             ("built", "batch_landed", "batch_stopped", "refused", "red", "dev_red", "dev_moved", "changed", "ci_timeout")}
    landed = [r for r in rows if r["event"] == "landed"]
    left: dict[str, int] = {}
    for r in rows:
        if r["event"] == "left":
            left[r["code"]] = left.get(r["code"], 0) + 1

    def numbers(of: list[dict[str, Any]]) -> dict[str, Any]:
        return {"landed_prs": len(of), "median_minutes": statistics.median(r["minutes"] for r in of) if of else None}

    return {"days": days, **numbers(landed), "by_label": numbers([r for r in landed if not r.get("by_rank")]),
            "by_rank": numbers([r for r in landed if r.get("by_rank") and not r.get("direct")]),
            "by_direct": numbers([r for r in landed if r.get("direct")]),
            "batches": count, "left": left,
            "not_as_tested": [r["batch"] for r in rows if r["event"] == "batch_landed" and not r["as_tested"]]}


def status(output_dir: str | Path | None = None) -> dict[str, Any]:
    """What is queued, what is being tested, and the trial's numbers, as the last pass left them."""
    cfg = load_config()
    return {"enabled": cfg.enabled, "label": LABEL, "by_rank": cfg.by_rank, "direct_enabled": cfg.direct_enabled,
            "queued_by_rank": landing_entries.read_entries(output_dir),
            "direct_submissions": landing_submissions.list_submissions(output_dir=output_dir),
            "repos": read_state(output_dir),
            "summary": summary(read_log(output_dir))}


def ask_server(base: str, *, status: bool = False) -> dict[str, Any]:
    """The audit API's answer to one pass, or to :func:`status`. The merge identity is the server's alone, so the host's
    timer asks it, with the host jobs' token."""
    from argus_cortex.limits import read_response

    from auditor import action_log, agent_tokens, http_credential, http_open

    url = base.rstrip("/") + ("/audit/landing.json" if status else "/audit/landing/run")
    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("the audit API base must be http(s)")
    if status:
        req = urllib.request.Request(url)
    else:
        req = http_credential.request(url, method="POST", data=b"{}", credential=("X-API-Token", agent_tokens.job_token()),
                                      what="the audit API token",
                                      headers={"Content-Type": "application/json", **action_log.origin_headers("landing-queue")})
    with http_open.urlopen(req, timeout=ASK_TIMEOUT_S) as resp:
        raw = read_response(resp, MAX_ANSWER_BYTES, deadline=ASK_TIMEOUT_S, what="audit API response")
    return dict(json.loads(raw.decode("utf-8", errors="replace")))
