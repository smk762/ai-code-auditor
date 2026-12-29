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
start no run. A later push takes the approval away, whoever made it. ``needs-human`` doesn't hold an approved PR, as the
approval is the person's answer to it, unless it was put on after the approval and is still there (:data:`HOLDS`, with
``human-only`` and ``test-failing``); a validation that fails takes the label off
(``awaiting_evidence``). A PR that waits for another one or for ``dev`` (:data:`PARKED`) waits here too, whenever it was
labelled.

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
import os
import statistics
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import yaml

from auditor import check_runs, fsutil, pr_labels, server_merge
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

LABEL = pr_labels.APPROVED_TO_LAND
HOLDS = frozenset({pr_labels.NEEDS_HUMAN, pr_labels.HUMAN_ONLY, pr_labels.TEST_FAILING})  # put on after the approval
PARKED = frozenset({pr_labels.WAITING_FOR_PR, pr_labels.BLOCKED_BY_DEV})  # whenever put on, until they are off
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "landing_queue.yaml"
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
                      "no_ci"})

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


@dataclass(frozen=True)
class Config:
    enabled: bool
    repos: tuple[str, ...]
    approvers: frozenset[str]  # lowercased
    max_batch: int
    ci_timeout: timedelta
    workflows: frozenset[str]


def load_config(path: Path = CONFIG_PATH) -> Config:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg = Config(enabled=raw["enabled"] is True, repos=tuple(map(str, raw["repos"])),
                 approvers=frozenset(str(a).lower() for a in raw["approvers"]), max_batch=int(raw["max_batch"]),
                 ci_timeout=timedelta(minutes=float(raw["ci_timeout_minutes"])),
                 workflows=frozenset(map(str, raw["workflows"])))
    if not cfg.workflows or cfg.max_batch < 1:
        raise ValueError(f"{path.name}: a batch needs at least one PR and one workflow that tests it")
    return cfg


class Conflict(Exception):
    """GitHub couldn't merge a commit into the branch."""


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


def owned(codeowners: str, path: str) -> bool:
    """Whether CODEOWNERS text gives *path* an owner. The last matching rule decides, as on GitHub. A pattern of a
    shape not read here (a wildcard, an unrooted directory) counts as a match: such a file isn't landed."""
    hit = False
    for line in codeowners.splitlines():
        words = line.split("#", 1)[0].split()
        if not words:
            continue
        pattern, owners = words[0], words[1:]
        if set(pattern) & set("*?[\\") or ("/" in pattern and not pattern.startswith("/")):
            hit = hit or bool(owners)
        elif "/" not in pattern:
            hit = bool(owners) if pattern in path.split("/") else hit
        elif f"/{path}" == pattern or f"/{path}".startswith(pattern.rstrip("/") + "/"):
            hit = bool(owners)
    return hit


def _when(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


@dataclass
class _Pr:
    """An open PR with the label. *verdict* is "" for one that may land, else ``waits`` or ``leaves`` with *why*."""
    number: int
    head: str
    title: str
    approved_at: str = ""
    by: str = ""
    verdict: str = ""
    code: str = ""
    why: str = ""

    def row(self) -> dict[str, Any]:
        return {"pr": self.number, "head": self.head, "title": self.title, "approved_at": self.approved_at, "by": self.by}


def _approval(node: dict[str, Any], cfg: Config) -> _Pr:
    """The PR and whether its label is an approval of the commit it has now."""
    p = _Pr(int(node["number"]), str(node["headRefOid"]), str(node["title"]))
    events = sorted((e for e in node["timelineItems"]["nodes"] if e), key=lambda e: _when(e["createdAt"]))
    mine = [e for e in events if (e.get("label") or {}).get("name", "").lower() == LABEL]
    if not mine:
        p.verdict, p.code, p.why = _WAITS, "unreadable", "GitHub doesn't show who put the label on"
        return p
    actor = mine[-1].get("actor") or {}
    p.approved_at, p.by = str(mine[-1]["createdAt"]), str(actor.get("login") or "")
    at = _when(p.approved_at)
    if actor.get("__typename") != "User" or p.by.lower() not in cfg.approvers:
        p.verdict, p.code, p.why = _LEAVES, "not_an_approver", "the label was put on by someone whose approval doesn't count"
        return p
    if node.get("isCrossRepository") is not False:
        p.verdict, p.code, p.why = _LEAVES, "fork", "it comes from a fork"
        return p
    if any(_when(e["createdAt"]) >= at for e in node["retargets"]["nodes"]):
        p.verdict, p.code, p.why = _LEAVES, "retargeted", "its base branch changed after it was approved"
        return p
    if any(_when(e["createdAt"]) >= at for e in node["forced"]["nodes"]):
        p.verdict, p.code, p.why = _LEAVES, "pushed_since", "it changed after it was approved"
        return p
    on_now = {str(x["name"]).lower() for x in node["labels"]["nodes"]}
    commit = node["commits"]["nodes"][0]["commit"]
    runs = [_when(s["createdAt"]) for s in commit["checkSuites"]["nodes"]
            if (s.get("branch") or {}).get("name") == node["headRefName"]
            and (s.get("workflowRun") or {}).get("event") == "pull_request"
            and ((s["workflowRun"].get("workflow") or {}).get("name")) == PUSH_WORKFLOW] \
        if commit["oid"] == p.head else []
    if not runs:
        p.verdict, p.code, p.why = _WAITS, "no_ci", "CI hasn't started on its newest commit"
    elif max(runs) >= at:
        p.verdict, p.code, p.why = _LEAVES, "pushed_since", "it changed after it was approved"
    elif any((e.get("label") or {}).get("name", "").lower() in HOLDS & on_now and _when(e["createdAt"]) > at for e in events):
        p.verdict, p.code, p.why = _WAITS, "held", "it was marked for a person, or its tests failed, after it was approved"
    elif parked := sorted(PARKED & on_now):
        p.verdict, p.code, p.why = _WAITS, "parked", (
            f"it is labelled {parked[0]}: it goes on once that label is off, or needs a new approval if dev was merged into it")
    return p


def _judge(p: _Pr, repo: str, slug: str, hub: Any, owners: str) -> None:
    """Whether an approved PR may land as GitHub has it now: the merge route's own checks of the PR and its holds, and
    no file with a code owner."""
    o = server_merge.Outcome(repo=repo, pr=p.number, head=p.head)
    server_merge.check_pull(o, hub, slug, p.number)
    server_merge.check_holds(o, hub, slug, p.number)
    left = [(c, r) for c, r in zip(o.codes, o.reasons, strict=True) if c != "needs_human"]  # :func:`_approval` dates it
    if any(c == "not_mergeable" for c, _ in left):
        p.verdict, p.code, p.why = _LEAVES, "conflict", "it conflicts with dev"
        return
    if left:
        p.verdict, p.code, p.why = _WAITS, left[0][0], "; ".join(r for _, r in left)
        return
    try:
        paths = hub.changed_between(slug, server_merge.BASE_BRANCH, p.head)
    except (OSError, ValueError) as exc:  # one PR GitHub can't compare doesn't stop the others
        p.verdict, p.code, p.why = _WAITS, "files_unreadable", f"its files couldn't be read ({type(exc).__name__})"
        return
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


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def read_state(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Every repo's state; {} before the first pass. Raises when the file is there and can't be read."""
    try:
        text = (_out(output_dir) / STATE_NAME).read_bytes()
    except FileNotFoundError:
        return {}
    return dict(json.loads(text))


def read_log(output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    try:
        lines = read_text_lenient(_out(output_dir) / LOG_NAME).splitlines()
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
    still list as open), ``left`` (PR → the approval that was turned down), ``refused`` (head → merges GitHub refused), ``timed_out`` (heads of the last batch CI didn't finish) and
    ``waiting`` (each the ``checks`` ``dev`` fails too and the ``approvals``, a head and its time, that wait for them)."""

    def __init__(self, repo: str, slug: str, st: dict[str, Any], *, cfg: Config, hub: Any, notify: Callable[..., None],
                 save: Callable[[], None], out: Path, now: datetime, sleep: Callable[[float], None]) -> None:
        self.repo, self.slug, self.st, self.cfg, self.hub = repo, slug, st, cfg, hub
        self.notify, self.save, self.out, self.now, self.sleep = notify, save, out, now, sleep
        self.did: list[str] = []
        self.was_read = False
        self.prs: dict[int, _Pr] = {}

    def log(self, event: str, **facts: Any) -> None:
        fsutil.append_line(self.out / LOG_NAME, json.dumps(
            {"at": self.now.isoformat(timespec="seconds"), "repo": self.repo, "event": event, **facts}, sort_keys=True))
        self.did.append(event)

    def leave(self, p: _Pr, code: str, why: str) -> None:
        """Take *p* out of the queue: recorded first, so a label that can't be taken off doesn't bring it back."""
        p.verdict, p.code, p.why = _LEAVES, code, why
        self.st["left"][str(p.number)] = p.approved_at
        self.save()
        self.log("left", pr=p.number, code=code, why=why)
        try:
            self.notify(self.slug, p.number, why)
        except Exception:  # the PR is out either way; the page and the log say why
            logger.exception("landing queue: couldn't tell %s#%s it left", self.slug, p.number)

    def read(self) -> None:
        """The approved PRs, oldest approval first. Those of the batch and the next ones are judged, no more: each
        costs several reads."""
        self.was_read = True
        waiting = {(h, at) for w in self.st["waiting"] for h, at in w["approvals"]}
        nodes = [n for n in self.hub.approved(self.slug)["nodes"] if n["headRefOid"] not in self.st["landed"]]
        found = sorted((_approval(n, self.cfg) for n in nodes), key=lambda p: (p.approved_at, p.number))
        open_now = {str(p.number) for p in found}
        self.st["left"] = {k: v for k, v in self.st["left"].items() if k in open_now}
        self.prs = {p.number: p for p in found if self.st["left"].get(str(p.number)) != p.approved_at or not p.approved_at}
        owners = self.hub.code_owners(self.slug)
        first = {m["pr"] for m in (self.st["batch"] or {}).get("members", [])} | {n for g in self.st["groups"] for n in g}
        ready = 0
        for p in sorted(self.prs.values(), key=lambda p: p.number not in first):
            if not p.verdict and (p.head, p.approved_at) in waiting:
                p.verdict, p.code, p.why = _WAITS, "dev_red", ("dev fails the same check. If this PR is the fix, merge "
                                                               "dev into it and approve it again, which proves it")
            elif not p.verdict and (p.number in first or ready < self.cfg.max_batch):
                _judge(p, self.repo, self.slug, self.hub, owners)
                ready += not p.verdict
            elif not p.verdict:
                p.verdict, p.code, p.why = _WAITS, "next", "its turn comes after this batch"
        for p in list(self.prs.values()):
            if p.verdict == _LEAVES:
                self.leave(p, p.code, p.why)

    def discard(self, event: str, *, again: bool, **facts: Any) -> None:
        """Throw the batch away. *again*: its PRs are the next group, so a half stays a half."""
        batch = self.st["batch"]
        members = [m["pr"] for m in batch["members"]]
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
        late = self.now - _when(batch["at"]) > self.cfg.ci_timeout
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
            fixes = [m["pr"] for m in batch["members"] if self.fixes(m["head"], {c: on_dev[c] for c in red})]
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
        if head in self.st["retried"]:
            self.st["retried"].remove(head)
            if devs and not self.fixes(head, {c: on_dev[c] for c in red}):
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
        """The PRs to test next, and whether they are part of a batch that failed."""
        ready = {n: p for n, p in self.prs.items() if not p.verdict}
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
        self.log("refused", pr=p.number, times=times, why=why)
        if times >= REFUSALS:
            self.leave(p, "github_refuses", f"GitHub refused to merge it {times} times ({why})")

    def build(self, tip: str) -> bool:
        self.st["waiting"] = [w for w in self.st["waiting"]
                              if server_merge.failing_on_dev(self.hub, self.slug, set(w["checks"]))]
        self.read()
        prs, part = self.group()
        if not prs:
            return False
        bid = f"{self.now:%Y%m%d-%H%M%S}-{prs[0].number}"
        work, sha = BUILD_BRANCH + bid, tip
        members: list[dict[str, Any]] = []
        refused = False
        self.hub.create_branch(self.slug, work, tip)
        try:
            for p in prs:
                try:
                    merged = self.hub.merge_into(self.slug, work, p.head, f"Test #{p.number} for landing")
                except Conflict:
                    if not members:
                        self.leave(p, "conflict", "it conflicts with dev")
                    continue  # it conflicts with a PR before it: it stays approved, for a later batch
                except urllib.error.HTTPError as exc:
                    if exc.code >= 500 or exc.code in OUTAGE:  # GitHub or the token, not this PR
                        raise
                    self.refused(p, f"it answered {exc.code}")
                    refused = True
                    continue
                if merged:
                    sha = merged
                    members.append(p.row())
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
        message = (f"{title}\n\nLanded by the ai-code-auditor landing queue (#2660), approved by {m['by']}; "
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

    def land(self, batch: dict[str, Any]) -> bool:
        """Merge the batch's PRs in the tested order. After a pass killed half way ``dev`` has moved, so the next one
        builds a batch of what is still open. ``dev`` is read once more just before the first merge: GitHub's call can't
        pin it, so a push in the second after isn't seen until that merge is checked."""
        expect, problem, tree, outcome, landed = batch["base"], "", "", "", []
        tested = self.hub.commit(self.slug, batch["sha"])[0]
        if self.hub.tip(self.slug, server_merge.BASE_BRANCH) != batch["base"]:
            self.discard("dev_moved", again=True)
            return True
        self.st["timed_out"] = []
        for m in batch["members"]:
            outcome, sha, problem = self.merge_one(m)
            o = server_merge.Outcome(repo=self.repo, pr=m["pr"], head=m["head"], unit="landing-queue",
                                     outcome=outcome, merge_sha=sha)
            if problem:
                o.refuse("merge_error" if outcome == "error" else "merge_refused", f"the landing queue: {problem}")
            server_merge.record_call(o, self.out, self.now)
            if not sha:
                if outcome == "refused":
                    self.refused(self.prs[m["pr"]], problem)
                break
            self.st["landed"] = [*self.st["landed"], m["head"]][-100:]
            self.save()
            self.log("landed", batch=batch["id"], pr=m["pr"], merge_sha=sha, approved_at=m["approved_at"],
                     minutes=round((self.now - _when(m["approved_at"])).total_seconds() / 60, 1))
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


def _tell(slug: str, number: int, why: str) -> None:
    """Take the label off and say why, as the server's own labels are changed (never with the merge identity)."""
    from auditor.awaiting_evidence import GitHubHub

    hub = GitHubHub()
    try:
        hub.comment(slug, number, f"This PR left the landing queue: {why}. To queue it again, take `{LABEL}` off if it is "
                                  "still there and put it back on once that is settled.")
    finally:
        pr_labels.apply(hub, slug, number, add=[], remove=[LABEL])


def _new() -> dict[str, Any]:
    return {"batch": None, "groups": [], "retried": [], "landed": [], "left": {}, "refused": {}, "timed_out": [],
            "waiting": [], "queue": []}


def _repo(repo: str, state: dict[str, Any], *, cfg: Config, hub: Any, notify: Callable[..., None], save: Callable[[], None],
          out: Path, now: datetime, sleep: Callable[[float], None]) -> dict[str, Any]:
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
    st = state.setdefault(repo, _new())
    step = _Pass(repo, slug, st, cfg=cfg, hub=hub, notify=notify, save=save, out=out, now=now, sleep=sleep)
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
        sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """One pass over every repo of the config. Only one runs at a time. A repo that fails is reported and left as it
    was: nothing lands on an answer that couldn't be read."""
    from auditor import profile

    profile.refuse("the landing queue (it merges the suite's PRs on GitHub)")
    cfg, now, out = cfg or load_config(), now or datetime.now(UTC), _out(output_dir)
    if not cfg.enabled:
        return {"stopped": "the landing queue is off (config/landing_queue.yaml)", "repos": {}}
    out.mkdir(parents=True, exist_ok=True)
    with (out / LOCK_NAME).open("w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"stopped": "another pass is still running", "repos": {}}
        state = read_state(out)

        def save() -> None:
            fsutil.atomic_write_text(out / STATE_NAME, json.dumps(state, indent=1, sort_keys=True))

        repos: dict[str, Any] = {}
        for repo in cfg.repos:
            try:
                repos[repo] = _repo(repo, state, cfg=cfg, hub=hub, notify=notify, save=save, out=out, now=now, sleep=sleep)
            except Exception as exc:  # the next pass starts from the state saved last
                logger.exception("landing queue: %s", repo)
                repos[repo] = {"failed": type(exc).__name__}
                state = {**state, repo: read_state(out).get(repo, _new())}  # another repo's save mustn't keep half a move
    return {"stopped": "", "repos": repos}


def summary(rows: Iterable[dict[str, Any]], *, now: datetime | None = None, days: int = 14) -> dict[str, Any]:
    """The trial's numbers over the last *days* (#2660): PRs landed, the median minutes from approval to landing, the
    batches that landed, failed or were built again, and why PRs left."""
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    rows = [r for r in rows if _when(r["at"]) >= since]
    count = {e: sum(r["event"] == e for r in rows) for e in
             ("built", "batch_landed", "batch_stopped", "refused", "red", "dev_red", "dev_moved", "changed", "ci_timeout")}
    landed = [r for r in rows if r["event"] == "landed"]
    left: dict[str, int] = {}
    for r in rows:
        if r["event"] == "left":
            left[r["code"]] = left.get(r["code"], 0) + 1
    return {"days": days, "landed_prs": len(landed),
            "median_minutes": statistics.median(r["minutes"] for r in landed) if landed else None,
            "batches": count, "left": left,
            "not_as_tested": [r["batch"] for r in rows if r["event"] == "batch_landed" and not r["as_tested"]]}


def status(output_dir: str | Path | None = None) -> dict[str, Any]:
    """What is queued, what is being tested, and the trial's numbers, as the last pass left them."""
    cfg = load_config()
    return {"enabled": cfg.enabled, "label": LABEL, "repos": read_state(output_dir), "summary": summary(read_log(output_dir))}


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
