"""Labels on agent PRs (#1456): one vocabulary, what each label means, and the server working out which apply.

Agents used to label their own PRs by hand. They wrote "draft: changes auth" or "waiting on evidence" in the body
and left the label off, and the pack loop's own ``gh pr edit --add-label`` failed silently on every repo. Now the
facts decide. :func:`wanted` reads a PR's diff, title, packs and the validate_patch runs on its exact diff, and
:func:`apply` adds the labels through the REST API. The server does this when an agent registers a PR
(``POST /audit/prs/opened``), and :func:`sweep` does it each night for every open agent PR in the suite.

Two primary labels gate work. A PR with one always gets at least one secondary label that says why:

* ``needs-human``: a person must act before the PR merges, and the merge route holds it (``server_merge.check_holds``).
  Its ``touches-*`` secondaries come from the diff. They match ``autonomy.sensitive_reason`` and more besides
  (workflows, the harness), because a missed sensitive change costs more than a false alarm. The others come from
  the loops: ``fix-attempts-exhausted`` (every try used), ``agent-cant-fix`` (one session said so),
  ``agent-unavailable``, and ``test-failing`` after a re-validation.
* ``needs-evidence``: nothing proves the fix on this head yet. Gardener agents look for this flag and repair the
  PR. Its secondaries (:data:`EVIDENCE_REASONS`) say what is missing. The nightly sweeper
  (``auditor/awaiting_evidence.py``) re-validates every one and takes the labels off a proven PR. One it couldn't clear
  also gets ``sweeper-unblock-failed``, which stays until the PR is proven.

``conflict-in-progress``, ``ci-fix-in-progress`` and ``review-in-progress`` are on while a session works the PR, which
is a draft meanwhile (``auditor/pr_progress.py``). ``validation-in-progress`` is on while a validate_patch run is on a
PR that ``needs-evidence`` (``auditor/validation_progress.py``).

``blocked-by-dev`` is neither: the PR's CI is red for a reason outside it, so no session runs on it until dev has the
fix (``auditor/dev_blocked.py``, which takes the label off again).

``waiting-for-pr`` is the same kind: the PR waits for another PR its description names, until that one merges
(``auditor/waiting_pr.py``).

What this module may take off: only the evidence labels (``sweeper-unblock-failed`` with them), and only once the facts were read whole and show the evidence.
Code never removes ``needs-human`` or a ``touches-*`` label. A person lifts a hold (house rules §3).
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Label:
    name: str
    color: str
    description: str  # GitHub's limit is 100 characters
    group: str        # "human" | "evidence" | "override" | "wait" | "sweep" | "work"
    primary: bool = False


NEEDS_HUMAN = "needs-human"
NEEDS_EVIDENCE = "needs-evidence"
LEGACY_EVIDENCE = "awaiting-evidence"  # the old name: the sweep swaps it for needs-evidence + test-env-error

TOUCHES_AUTH = "touches-auth"
TOUCHES_SECRETS = "touches-secrets"
TOUCHES_SECURITY = "touches-security"
TOUCHES_WORKFLOWS = "touches-workflows"
TOUCHES_HARNESS = "touches-harness"
TOUCHES_MIGRATIONS = "touches-migrations"
TOUCHES_DATA_DELETION = "touches-data-deletion"
TOUCHES_PAYMENTS = "touches-payments"
FIX_ATTEMPTS_EXHAUSTED = "fix-attempts-exhausted"
AGENT_CANT_FIX = "agent-cant-fix"
AGENT_UNAVAILABLE = "agent-unavailable"
BLOCKED_BY_DEV = "blocked-by-dev"
WAITING_FOR_PR = "waiting-for-pr"
HUMAN_ONLY = "human-only"
HOLD_LIFTED = "hold-lifted"
APPROVED_TO_LAND = "approved-to-land"  # a person's, for the landing queue (auditor/landing_queue.py)
SWEEP_FAILED = "sweeper-unblock-failed"
# A session is working the PR right now (auditor/pr_progress.py), by the block it works.
PROGRESS_FOR = {"conflict": "conflict-in-progress", "red": "ci-fix-in-progress", "review": "review-in-progress"}
IN_PROGRESS = frozenset(PROGRESS_FOR.values())
# validate_patch runs on the PR right now (auditor/validation_progress.py). Not in IN_PROGRESS: no session holds it, so
# what ends a session's mark must not end this one.
VALIDATING = "validation-in-progress"
UNDER_WAY = IN_PROGRESS | {VALIDATING}

TEST_MISSING = "test-missing"
TEST_ENV_ERROR = "test-env-error"
TEST_TIMEOUT = "test-timeout"
TEST_FAILING = "test-failing"
EVIDENCE_STALE = "evidence-stale"

_RED, _AMBER, _PINK, _YELLOW = "B60205", "D93F0B", "F9D0C4", "FBCA04"
_BLUE = "1D76DB"  # every *-in-progress label, and no other
LABELS: dict[str, Label] = {lb.name: lb for lb in (
    Label(NEEDS_HUMAN, _RED, "A person must act before this merges; a touches-* or other label says why", "human",
          primary=True),
    Label(TOUCHES_AUTH, _PINK, "Changes authentication or authorization (auth paths, fail-open class, auth words)",
          "human"),
    Label(TOUCHES_SECRETS, _PINK, "Changes secrets, credentials or .env files", "human"),
    Label(TOUCHES_SECURITY, _PINK, "A security finding class or word, or another sensitive rule matched", "human"),
    Label(TOUCHES_WORKFLOWS, _PINK, "Changes .github/workflows or actions: a person merges it", "human"),
    Label(TOUCHES_HARNESS, _PINK, "Changes the merge policy, prompts, guards or agent instructions", "human"),
    Label(TOUCHES_MIGRATIONS, _PINK, "Changes a database migration or SQL", "human"),
    Label(TOUCHES_DATA_DELETION, _PINK, "Deletes, drops, purges or wipes data", "human"),
    Label(TOUCHES_PAYMENTS, _PINK, "Changes payments, billing or checkout", "human"),
    Label(FIX_ATTEMPTS_EXHAUSTED, _PINK, "Agent sessions ran out of tries on red CI, a conflict or the review", "human"),
    Label(AGENT_CANT_FIX, _PINK, "An agent looked and says it can't fix this; its comment on the PR says why", "human"),
    Label(AGENT_UNAVAILABLE, _PINK, "No agent that may work this PR can run unattended", "human"),
    Label(HUMAN_ONLY, _RED, "A person is handling this PR; agents must not push, fix or review it", "human"),
    Label(HOLD_LIFTED, "0E8A16", "A person lifted the hold: needs-human and touches-* stay off, and the server marks a draft ready",
          "override"),
    Label(APPROVED_TO_LAND, "0E8A16", "A person approved this commit: the landing queue tests it on dev and merges it",
          "override"),
    Label(BLOCKED_BY_DEV, "C5DEF5", "Red CI from outside this PR: dev needs the fix first, then dev is merged in here", "wait"),
    Label(WAITING_FOR_PR, "C5DEF5", "Waits for the PR its description names; comes back by itself once that one merges", "wait"),
    Label(NEEDS_EVIDENCE, _YELLOW, "No validate_patch evidence on this head yet; a test-*/evidence-* label says why",
          "evidence", primary=True),
    Label(TEST_MISSING, "FEF2C0", "Tests pass, but none fails on dev and passes with the fix: write one", "evidence"),
    Label(TEST_ENV_ERROR, "FEF2C0", "validate_patch couldn't run the tests (deps, services, no project)", "evidence"),
    Label(TEST_TIMEOUT, "FEF2C0", "A validate_patch test run timed out; the nightly re-validation retries it",
          "evidence"),
    Label(TEST_FAILING, _AMBER, "validate_patch ran the tests and one failed", "evidence"),
    Label(EVIDENCE_STALE, "FEF2C0", "No validate_patch run on this exact diff (never run, or the PR changed since)",
          "evidence"),
    Label(SWEEP_FAILED, _AMBER, "The nightly sweeper tried to clear needs-evidence on this head and couldn't", "sweep"),
    *(Label(n, _BLUE, "An agent session is working this PR; it is a draft until the session ends", "work")
      for n in PROGRESS_FOR.values()),
    Label(VALIDATING, _BLUE, "validate_patch is running on this PR's fix; it is a draft until the run ends", "work"),
)}
EVIDENCE_REASONS = frozenset(n for n, lb in LABELS.items() if lb.group == "evidence" and not lb.primary)
HUMAN_REASONS = frozenset(n for n, lb in LABELS.items() if lb.group == "human" and not lb.primary)
# The handoffs an agent or loop makes over CI, a conflict or a review: they say nothing about the evidence.
LOOP_HANDOFFS = frozenset({FIX_ATTEMPTS_EXHAUSTED, AGENT_CANT_FIX})
# A re-run can change these; test-missing and test-failing need a new commit.
REVALIDATE = frozenset({TEST_ENV_ERROR, TEST_TIMEOUT, EVIDENCE_STALE})
# The reasons a draft PR may give, in a ``Draft:`` line of its body: ``Draft: evidence, sensitive``.
DRAFT_EVIDENCE, DRAFT_SENSITIVE, DRAFT_BLOCKED = "evidence", "sensitive", "blocked"
DRAFT_REASONS = (DRAFT_EVIDENCE, DRAFT_SENSITIVE, DRAFT_BLOCKED)
_DRAFT_LINE = re.compile(r"^[ \t]*\**Draft:\**[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
TOUCHES = frozenset(n for n in HUMAN_REASONS if n.startswith("touches-"))


def handed_off(names: Iterable[str]) -> bool:
    """Whether labels *names* hand the PR to a person: ``human-only`` (a person took it away from agents, even on a
    sensitive PR), or ``needs-human`` on for a reason other than what its diff touches (a loop's handoff, a person's
    own label, or no reason at all). A ``touches-*`` hold alone stops the merge, not the agents that fix the PR's CI,
    resolve its conflicts or review it."""
    have = {str(n).lower() for n in names}
    if HUMAN_ONLY in have:
        return True
    return NEEDS_HUMAN in have and (not have & TOUCHES or bool(have & (HUMAN_REASONS - TOUCHES)))


def draft_reasons(body: str | None) -> frozenset[str] | None:
    """The reasons PR *body*'s ``Draft:`` line gives, lower-cased, unknown words kept (they keep it a draft); None
    when the body has no such line. The first line counts."""
    m = _DRAFT_LINE.search(body or "")
    if m is None:
        return None
    return frozenset(w for w in re.split(r"[\s,;]+", m.group(1).strip().strip("*`").lower()) if w)


def may_ready(reasons: frozenset[str] | None, labels: Iterable[str]) -> bool:
    """Whether a draft whose evidence is proven on its diff may be marked ready by code. Only a draft that waited on
    evidence alone: its ``Draft:`` line says exactly ``evidence``, or it has no line and carries the label agents put
    on before the line existed (``awaiting-evidence``). Never one with a hold on: ``needs-human`` or a reason for it.
    Any other draft waits on something code can't see, so a person or its agent marks it ready."""
    have = {str(n).lower() for n in labels}
    if NEEDS_HUMAN in have or have & HUMAN_REASONS or have & UNDER_WAY:
        return False
    if reasons is None:
        return LEGACY_EVIDENCE in have
    return reasons == {DRAFT_EVIDENCE}


# ── evidence ─────────────────────────────────────────────────────────────────

_TIMEOUT = re.compile(r"\btimed? ?out\b|\btimeout\b", re.I)
# words of a run the environment stopped (an install, an import, a service), never of a weak but finished run
_ENV = re.compile(r"\b(install\w*|no recognised project|could not run|couldn't run|can't run|no module named|"
                  r"connection refused|blocked_by_env)\b", re.I)


def _part(d: Mapping[str, Any], key: str) -> dict[str, Any]:
    v = d.get(key)
    return v if isinstance(v, dict) else {}


@dataclass(frozen=True)
class PackEvidence:
    """What a pack's own file says about its evidence."""
    id: str
    found: bool = True
    status: str = ""
    kind: str = ""
    last_outcome: str = ""
    last_reason: str = ""
    last_tool: str = ""
    last_change: str = ""  # the fingerprint of the change the last attempt ran on; "" on one from before it was kept
    finding_class: str = ""
    title: str = ""

    @classmethod
    def load(cls, output_dir: str | Path, pack_id: str) -> PackEvidence:
        from auditor.agent_pack import load_pack

        try:
            pk = load_pack(output_dir, pack_id)
        except (OSError, ValueError) as exc:
            logger.info("pr labels: pack %s unreadable: %s", pack_id, exc)
            pk = None
        if not isinstance(pk, dict):
            return cls(pack_id, found=False)
        ver, gov, nar = _part(pk, "verification"), _part(pk, "governance"), _part(pk, "narrative")
        ev = _part(ver, "evidence")
        att = [a for a in ver.get("attempts") or [] if isinstance(a, dict)]
        last: dict[str, Any] = att[-1] if att else {}
        fc = gov.get("finding_class")
        return cls(pack_id, status=str(pk.get("status") or ""), kind=str(ev.get("kind") or ""),
                   last_outcome=str(last.get("outcome") or ""), last_reason=str(last.get("reason") or ""),
                   last_tool=str(last.get("tool") or ""), last_change=str(last.get("change") or ""),
                   finding_class=str(fc.get("id") or "") if isinstance(fc, dict) else str(fc or ""),
                   title=str(nar.get("title") or ""))

    def proven(self) -> bool:
        """What the evidence bar says (``evidence.decide``), never a stricter rule of this module's: a pack it resolved
        is proven, ``test_only`` included (a finding about a test is fixed by changing that test)."""
        return self.status == "resolved"

    def missing(self, change: str = "") -> tuple[str, str]:
        """``(evidence label, why)`` for a pack that isn't proven. *change* is the PR's own fingerprint
        (``merge_trust.attempt_fingerprint``): a failure on another change says nothing about this one, and calling it
        failing would start a fix session on a PR that was fixed since."""
        last = f"{self.last_outcome}: {self.last_reason}"[:200]
        if not self.found:
            return EVIDENCE_STALE, f"{self.id}: no such pack on the server"
        if not self.last_outcome and self.status != "resolved":
            return EVIDENCE_STALE, f"{self.id}: never validated"
        if _TIMEOUT.search(self.last_reason):
            return TEST_TIMEOUT, f"{self.id}: {last}"
        if self.last_outcome == "not_applied":
            return EVIDENCE_STALE, f"{self.id}: the patch didn't apply to dev: {self.last_reason[:150]}"
        if self.last_outcome == "failed" and change and self.last_change and self.last_change != change:
            return EVIDENCE_STALE, f"{self.id}: failed on another change than this PR's: {self.last_reason[:150]}"
        if self.last_outcome == "failed":
            return TEST_FAILING, f"{self.id}: {last}"
        if self.last_outcome == "skipped" or self.last_tool == "skipped" or (
                self.last_outcome != "resolved" and _ENV.search(self.last_reason)):
            return TEST_ENV_ERROR, f"{self.id}: {last}"
        return TEST_MISSING, f"{self.id}: {self.status or 'not resolved'}: {self.last_reason[:150] or 'no evidence'}"


def evidence(packs: Sequence[PackEvidence], matched: Iterable[str], shown: Iterable[str] = (), *,
             change: str = "") -> dict[str, str]:
    """``{evidence label: why}`` for a pack PR, ``{}`` when every pack it names is proven on its exact diff.
    *matched* are the packs a validate_patch run resolved on that diff (``merge_trust.derive``), *shown* the readiness
    packs whose check passed on it (``readiness_shown.shown``): those resolve only once ``dev`` passes. *change* is that
    diff's fingerprint."""
    got: dict[str, str] = {}
    shown = set(shown)
    resolved = {*matched, *shown}
    for p in packs:
        if not p.proven() and p.id not in shown:
            label, why = p.missing(change)
            got.setdefault(label, why)
    if not got and (stale := [p for p in packs if p.id not in resolved]):
        for p in stale:
            # Resolved on an earlier diff, and the newest run was on this one: a run that proves nothing leaves the pack
            # resolved, so only its attempt says what is wrong (the evidence sweeper's test-failing and test-missing)
            if change and p.last_change == change and p.last_outcome in ("failed", "passed", "skipped"):
                label, why = p.missing(change)
                got.setdefault(label, why)
        if not got:
            got[EVIDENCE_STALE] = (f"{', '.join(p.id for p in stale[:3])} resolved, but no validate_patch run on this "
                                   "PR's exact diff: merge dev in if needed and validate the diff the PR carries")
    if got:
        got = {NEEDS_EVIDENCE: next(iter(got.values())), **got}
    return got


# ── one PR ───────────────────────────────────────────────────────────────────

@dataclass
class Verdict:
    """The labels a PR should carry, each with why, and whether its evidence was read whole."""
    want: dict[str, str] = field(default_factory=dict)
    evidence_known: bool = False
    problem: str = ""
    draft: bool = False
    reasons: frozenset[str] | None = None  # its body's Draft: line (``draft_reasons``)
    node_id: str = ""
    readable: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {"want": self.want, "evidence_known": self.evidence_known, "problem": self.problem}

    def ready(self, current: Iterable[str]) -> bool:
        """Whether this draft, carrying labels *current*, is proven on its diff and may be marked ready now."""
        return (self.readable and self.draft and bool(self.node_id) and self.evidence_known
                and NEEDS_EVIDENCE not in self.want and may_ready(self.reasons, [*current, *self.want]))


def answered(have: Iterable[str]) -> bool:
    """Whether a person answered the PR's hold: they lifted it, or approved the PR for the landing queue."""
    return not {HOLD_LIFTED, APPROVED_TO_LAND}.isdisjoint(have)


def plan(current: Iterable[str], v: Verdict) -> tuple[list[str], list[str]]:
    """``(add, remove)`` to bring labels *current* to verdict *v*. Changes nothing when the PR couldn't be read.
    Respects ``hold-lifted`` and ``approved-to-land`` by not re-adding ``needs-human`` or ``touches-*``: a person answered. Removes only evidence labels, and
    only when the evidence was read whole; the old ``awaiting-evidence`` goes once its replacement is on (on a draft,
    once proven). Whether a proven draft is marked ready is ``may_ready``'s call, and ``pr_labeller.after_lifting``'s once
    a person lifted its hold, not this one's."""
    if not v.readable:
        return [], []
    have = {c.lower() for c in current}
    lifted = answered(have)
    add = [
        n for n in v.want
        if n.lower() not in have and not (lifted and (n == NEEDS_HUMAN or n in TOUCHES))
    ]
    remove: list[str] = []
    if LEGACY_EVIDENCE in have:
        if not v.evidence_known:
            add += [n for n in (NEEDS_EVIDENCE, TEST_ENV_ERROR) if n not in have and n not in add]
        if not v.draft or (v.evidence_known and NEEDS_EVIDENCE not in v.want):
            # a draft keeps it until proven: it is the only sign a draft from before the Draft: line waits on evidence
            # alone (``may_ready``)
            remove.append(LEGACY_EVIDENCE)
    if v.evidence_known:
        remove += [n for n in (NEEDS_EVIDENCE, *sorted(EVIDENCE_REASONS)) if n in have and n not in v.want]
        if SWEEP_FAILED in have and NEEDS_EVIDENCE not in v.want:  # proven since the sweeper gave up
            remove.append(SWEEP_FAILED)
    return add, remove


def ensure(hub: Any, slug: str, names: Iterable[str]) -> None:
    """Create or correct each label's colour and description on *slug*, two writes for one that exists: what
    :func:`add_labels` and :func:`repair` fall back on. A failure of any kind is logged, never raised: GitHub creates
    a missing label on first use anyway, only without its description."""
    for name in names:
        lb = LABELS.get(name)
        if lb is None:
            continue
        body = {"name": lb.name, "color": lb.color, "description": lb.description}
        try:
            hub._call("POST", f"/repos/{slug}/labels", body)
        except Exception as exc:  # an HTTPError 422: it exists, so make it match
            if getattr(exc, "code", None) != 422:
                logger.warning("pr labels: couldn't create %s on %s", name, slug, exc_info=True)
                continue
            _correct(hub, slug, lb)


def _correct(hub: Any, slug: str, lb: Label) -> None:
    from urllib.parse import quote

    try:
        hub._call("PATCH", f"/repos/{slug}/labels/{quote(lb.name, safe='')}",
                  {"color": lb.color, "description": lb.description})
    except Exception:  # IncompleteRead is neither an OSError nor a ValueError
        logger.warning("pr labels: couldn't update %s on %s", lb.name, slug, exc_info=True)


def add_labels(hub: Any, slug: str, number: int, names: Sequence[str]) -> Any:
    """Put *names* on one PR, and return GitHub's answer (the PR's labels, each with its definition) for
    :func:`repair`. GitHub creates a label the repo lacks. Should it refuse the add (4xx), the definitions are made
    first and the add tried once more. Raises when the labels didn't go on."""
    path, body = f"/repos/{slug}/issues/{int(number)}/labels", {"labels": list(names)}
    try:
        return hub._call("POST", path, body)
    except Exception as exc:
        if not 400 <= (getattr(exc, "code", None) or 0) < 500:
            raise
        logger.warning("pr labels: %s#%s refused %s (%s); defining them, then trying once more",
                       slug, number, list(names), exc)
    ensure(hub, slug, names)
    return hub._call("POST", path, body)


def repair(hub: Any, slug: str, names: Iterable[str], answer: Any) -> None:
    """Correct the definitions of the labels just added that differ from :data:`LABELS` in *answer*, what
    :func:`add_labels` returned: no call when all are right, the usual case. One *answer* doesn't show goes through
    :func:`ensure`. Never raises: the labels are on, and a wrong colour must not undo that or stop the caller."""
    try:
        shown = {str(x.get("name") or "").lower(): x for x in answer if isinstance(x, dict)} \
            if isinstance(answer, list) else {}
        for name in dict.fromkeys(names):
            lb = LABELS.get(name)
            if lb is None:
                continue
            got = shown.get(name.lower())
            if got is None:
                ensure(hub, slug, [name])
            elif (str(got.get("color") or "").lower() != lb.color.lower()
                  or (got.get("description") or "") != lb.description):
                _correct(hub, slug, lb)
    except Exception:
        logger.warning("pr labels: couldn't check the label definitions on %s", slug, exc_info=True)


def apply(hub: Any, slug: str, number: int, *, add: Sequence[str], remove: Sequence[str] = ()) -> None:
    """Add then remove labels on one PR through the REST API (``gh pr edit --add-label`` fails on these repos).
    Never removes ``needs-human``, ``hold-lifted`` or a human reason label, whatever *remove* says."""
    from urllib.parse import quote

    protected = {NEEDS_HUMAN, HOLD_LIFTED, *HUMAN_REASONS}
    remove = [r for r in remove if r.lower() not in protected]
    if add:
        repair(hub, slug, add, add_labels(hub, slug, number, add))
    for name in remove:
        try:
            hub._call("DELETE", f"/repos/{slug}/issues/{int(number)}/labels/{quote(name, safe='')}")
        except Exception as exc:  # 404: already gone
            if getattr(exc, "code", None) != 404:
                raise


def enabled() -> bool:
    return os.getenv("AI_AUDIT_PR_LABELS", "1").strip().lower() not in ("0", "false", "no", "off")
