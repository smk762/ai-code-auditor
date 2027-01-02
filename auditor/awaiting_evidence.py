"""The evidence sweeper: each night, re-validate the open agent PRs labelled ``needs-evidence`` and clear the proven.

An agent that fixes a pack but can't get validate_patch to finish (the validator's test run timed out,
its environment couldn't run the suite) has no evidence to resolve the pack with, so it opens its PR as
a draft (auditor/house_rules.md §2) and moves on. The server labels it ``needs-evidence`` with the reason
(``auditor/pr_labels.py``, #1456; ``awaiting-evidence`` was the old name, still selected). Before this, such a PR
waited for a person to re-run validate_patch by hand once the validator was fixed.

Each night (``run_quietly``, from the nightly pipeline; ``ai-audit awaiting-evidence`` by hand) this:

1. finds the open PRs labelled ``needs-evidence`` in the scanned repos, whatever the reason, except those handed to a
   person (``human-only``, or ``needs-human`` for more than what the diff touches: a ``touches-*`` hold stops the
   merge, not this) and those it already gave up on at this commit (:func:`selected`);
2. takes each PR's change from GitHub (the compare diff from its base branch to its head) and the merge
   base it applies to, and the packs it names (``Pack:`` trailers and pack ids in the body);
3. sends that to ``POST /audit/validate_patch`` with ``base_ref`` = the merge base. The API runs the
   evidence bar as usual and resolves each pack that passes with evidence: nothing here resolves a pack;
4. acts on the result:

   * **proven** (passed, every pack resolved; a readiness pack, which resolves only on ``dev``, counts when its check
     passes on the patched files, :mod:`auditor.readiness_shown`): mark the PR ready for review, drop the evidence labels, then comment
     with each pack's evidence. Ready goes before the label drop, and both go before the comment: a
     comment posted first survives a failed label update, and the next night selects that PR again and
     posts the same verdict; dropping the label before ready leaves a proven draft unselected, still a
     draft, with no comment. A comment that fails after the label change puts the label back (and, on a
     handoff, takes ``needs-human`` off) so that night still selects it; leaving the change in place
     would drop the PR from the selection with the verdict never posted. It never merges: that stays
     with ``/audit/autonomy/decide``.
   * **env** (timed out or skipped again): leave it labelled and try again next night. After
     ``MAX_ENV_FAILURES`` such runs on the same head commit, hand it to a person with the reason: retrying one
     commit on one validator forever changes nothing.
   * **failed** (a test failed), **weak** (passed, but a pack wasn't resolved), **unrunnable** (skipped for a
     reason a retry won't change, such as no project to run), **rejected** (a 4xx other than 409 or 429, which
     retry uncounted like a 5xx other than 504; 408 and 504 count like a timeout), **no_packs**, **no_patch**: hand it
     to a person.

   Giving up adds ``needs-human`` and the reason now known (``test-failing``, ``test-missing``, ``test-timeout``,
   ``test-env-error``, ``evidence-stale``: :func:`verdict_labels`) and ``sweeper-unblock-failed``, and keeps
   ``needs-evidence`` on, so the PR shows all three: a person to act, the evidence still missing, and that the sweeper
   has tried. Two get no ``needs-human``: a **weak** one, because agents work no PR a person holds and what it mostly
   lacks is a test one could write (not one that re-lands a revert: only a person's review clears that), and one with ``hold-lifted``, where a person has said not to put it back.

   Giving up for any reason but a plain **weak** also ends a person's approval for the landing queue:
   ``approved-to-land`` comes off first, in its own call, whatever the labels were when the run began, and is tried
   again after the other labels. Refused twice, the PR is taken again the next night (``approval_stuck``). The comment
   says that the approval ended, a later night's if this one's fails (``approval_ended``). A verdict on a commit the PR
   has moved on from does nothing: the next night validates the new one.

A new commit on the PR resets its count, and a PR the sweeper gave up on is taken again. ``sweeper-unblock-failed``
comes off with the evidence labels once the PR is proven; ``needs-human`` is a person's to take off. A draft is marked ready on proof only when it
waited on evidence alone (``pr_labels.may_ready``: its ``Draft:`` line says ``evidence`` and nothing else, or it has no
line and the old ``awaiting-evidence`` label); any other draft stays one, with its evidence labels cleared.
``awaiting_evidence.json`` keeps each PR's outcome and its count.

The sweeper's other duty, the agent PRs nothing has moved for days, is :mod:`auditor.stale_prs`.
Nothing here writes a pack, a mirror, or anything that gates packs or decides autonomy.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from auditor import http_credential, http_open, limits, pr_labels, pre_escalation, standing_agents
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

AGENT_ID = "evidence-sweeper"  # its job in config/agents.yaml
LABEL = pr_labels.NEEDS_EVIDENCE
LEGACY = pr_labels.LEGACY_EVIDENCE  # the old name, still selected until the label sweep has swapped it
NEEDS_HUMAN = pr_labels.NEEDS_HUMAN
SWEEP_FAILED = pr_labels.SWEEP_FAILED
# Once this pass has given up on a commit, only a new one (a test written, a failure fixed) changes these.
NOT_RERUN = frozenset({pr_labels.TEST_MISSING, pr_labels.TEST_FAILING})
REPORT_NAME = "awaiting_evidence.json"
MAX_ENV_FAILURES = 3
# The nightly service is stopped 8 h after it starts (TimeoutStartSec in contrib/systemd/user/ai-audit-batch-review.service).
# The sweep starts no PR this long into it: the last one, then the trust, autonomy and suspension steps, need the rest.
NIGHT_LAST_START_S = 6.5 * 3600
# 4xx a later night can clear (429: every validation slot busy). 408 is no answer in time and counts like a timeout.
# Any other 4xx is the request itself (an unknown pack, a bad diff).
_RETRYABLE_CLIENT_ERRORS = frozenset({409, 429})
PR_COMMITS_CAP = 250  # GitHub lists no more of a PR's commits than this
MAX_GITHUB_RESPONSE_BYTES = 20 * 1024 * 1024  # one REST answer, a PR's whole diff included
PR_FILES_CAP = 3000  # nor more of its files than this
# GitHub search returns at most 1000 hits. This query asks for 50 a page, so 20 pages is the whole answer.
# hasNextPage after that, or with no cursor, is an incomplete list and must not be returned as finished.
SEARCH_PAGE_CAP = 20
# A pr-summary table row (trailers.summary_markdown) names its pack whatever the id's shape.
_PACK_ROW_RE = re.compile(r"^\|\s*`(pack-[a-z0-9][a-z0-9-]*)`", re.MULTILINE)
# What a retry can fix: the run ran out of time, or the validator host couldn't set up isolation this time. Any
# other skip ("no recognised project type", #405) is the same on every run, so it goes to a person at once.
_ENV_MARKERS = ("timed out", "timeout", "network isolation failed", "isolation is unavailable")
_TIMEOUT_RE = re.compile(r"\b(?:timed\s+out|timeout)\b", re.IGNORECASE)

Poster = Callable[[dict[str, Any]], dict[str, Any]]


class Hub(Protocol):
    """The GitHub calls this needs; ``GitHubHub`` is the real one, tests pass a fake."""

    def open_prs(self, owner: str, label: str, *, query: str = "") -> list[dict[str, Any]]: ...
    def compare(self, slug: str, base: str, head: str) -> tuple[str, str]: ...
    def comment(self, slug: str, number: int, body: str) -> None: ...
    def labels(self, slug: str, number: int, *, add: list[str], remove: list[str]) -> None: ...
    def drop_label(self, slug: str, number: int, name: str) -> bool: ...
    def mark_ready(self, node_id: str) -> None: ...


@dataclass
class Outcome:
    url: str
    repo: str
    number: int
    head: str
    result: str = ""  # proven | env | escalated | failed | weak | rejected | unrunnable | no_packs | no_patch | ended | error | dry_run
    detail: str = ""
    packs: list[str] = field(default_factory=list)
    evidence: dict[str, str] = field(default_factory=dict)
    env_failures: int = 0
    held: dict[str, str] = field(default_factory=dict)  # sensitive labels a proven draft keeps it a draft for
    relands: bool = False  # the change puts back reverted work: no test clears it, only a person's review
    unposted: bool = False  # GitHub refused the labels or the comment: tried again the next night
    approval_ended: bool = False  # approved-to-land came off for a verdict on this head nobody may have been told yet
    approval_stuck: bool = False  # GitHub refused to take approved-to-land off: this commit isn't given up on yet
    kept_draft: bool = False  # a proven draft left a draft: its Draft: line waits on more than evidence


def pack_ids(pr: dict[str, Any]) -> list[str]:
    """The packs a PR says it fixes: its commits' ``Pack:`` trailers, then the rows of its pr-summary table. Only a PR
    with neither is read for finding ids (``pack-<repo>-<10 hex>``) in its prose: beside them, prose names the packs a
    PR does *not* fix ("not in this PR", "wontfix"), and one read as its own can never resolve (argus-ci #177). Any
    other ``pack-`` word ("pack-loop") is no id."""
    from auditor.trailers import PACK_ID_RE
    from auditor.trailers import pack_ids as trailer_ids

    found: list[str] = []
    for msg in pr.get("messages") or []:
        found += trailer_ids(msg)
    body = pr.get("body") or ""
    found += _PACK_ROW_RE.findall(body)
    found = found or PACK_ID_RE.findall(body)
    seen: list[str] = []
    for pid in found:
        if pid not in seen:
            seen.append(pid)
    return seen


def _ready_on_patch(row: Any) -> bool:
    """Whether a validate_patch row is a readiness pack whose check passes on the patched files."""
    ready = row.get("readiness_on_patch") if isinstance(row, dict) else None
    return (isinstance(ready, dict) and ready.get("status") == "pass"
            and (row.get("status") == "in_progress" or row.get("stays") == "resolved"))  # stays: dev passes already


def _unproven(row: dict[str, Any]) -> str:
    """Why validate_patch left a pack unproven, in its own words."""
    ready = row.get("readiness_on_patch")
    if isinstance(ready, dict) and ready.get("status") != "pass":  # passing, something else held the pack
        return f"readiness check {ready.get('check')} is {ready.get('status')} on this change: {ready.get('why')}"
    return str(row.get("reason") or "not resolved")


def classify(body: dict[str, Any], packs: list[str]) -> tuple[str, str, dict[str, str]]:
    """``(result, detail, {pack: evidence})`` for one validate_patch response."""
    rows = body.get("packs") or ([body["pack"]] if body.get("pack") else [])
    evidence = {str(p.get("id")): str(p.get("evidence") or "") for p in rows
                if isinstance(p, dict) and p.get("status") == "resolved"}
    evidence |= {str(p.get("id")): f"readiness: {p['readiness_on_patch'].get('check')} passes on this change"
                 for p in rows if _ready_on_patch(p)}
    if not body.get("patch_applied", True):
        return "no_patch", "the PR's diff didn't apply to its merge base: " + str(body.get("patch_error") or "")[:200], {}
    if body.get("passed"):
        missing = [p for p in packs if p not in evidence]
        if missing:
            why = "; ".join(f"{p.get('id')}: {_unproven(p)}" for p in rows
                            if isinstance(p, dict) and p.get("id") in missing)
            return "weak", (why or f"not resolved: {', '.join(missing)}")[:500], evidence
        return "proven", "; ".join(f"{p}: {e}" for p, e in evidence.items()), evidence
    errors = " ".join(str(e) for e in body.get("errors") or [])
    skipped = str(body.get("skipped_reason") or "")
    if any(m in f"{errors} {skipped}".lower() for m in _ENV_MARKERS):
        return "env", (errors or skipped)[:300], {}
    if body.get("skipped"):
        return "unrunnable", f"validate_patch skipped it, and would again: {skipped or 'no reason given'}"[:500], {}
    summary = "; ".join(str(s) for s in (body.get("failure_summary") or [])[:3])
    return "failed", (summary or errors or "validation did not pass")[:500], {}


_HANDOFF_REASON = {"failed": pr_labels.TEST_FAILING, "weak": pr_labels.TEST_MISSING,
                   "unrunnable": pr_labels.TEST_ENV_ERROR, "no_patch": pr_labels.EVIDENCE_STALE,
                   "rejected": pr_labels.EVIDENCE_STALE, "no_packs": pr_labels.EVIDENCE_STALE}


def _to_person(o: Outcome, have_lower: set[str]) -> bool:
    """Whether giving up on a PR puts ``needs-human`` on: not when it only lacks proof (``weak``), which would stop the
    agents who could write the test, unless it re-lands a revert, which only a person can clear; and never after a
    person's ``hold-lifted`` (house rules §8). ``approved-to-land`` doesn't stop it: whoever approved didn't know this
    verdict (:func:`_ends_approval`)."""
    return _ends_approval(o) and pr_labels.HOLD_LIFTED not in have_lower


def _ends_approval(o: Outcome) -> bool:
    """Whether giving up on a PR takes ``approved-to-land`` off, so the landing queue can't merge it on an approval given
    before the verdict. A hold alone wouldn't do: one that was on already gets no new date. Not when it only lacks proof."""
    return o.result not in ("proven", "weak") or (o.result == "weak" and o.relands)


def verdict_labels(o: Outcome, current: list[str]) -> tuple[list[str], list[str]]:
    """``(add, remove)`` for a verdict on a PR carrying *current*. Proven: every evidence label off, and respects
    ``hold-lifted`` so a person's lifted hold is never re-added. Otherwise ``needs-human`` when :func:`_to_person` says
    so, ``sweeper-unblock-failed``, and ``needs-evidence`` with the
    reason now known, in place of the reasons a re-run could have cleared (#1456). ``approved-to-land`` isn't here:
    :func:`process` takes it off in a call of its own."""
    have_lower = {str(c).lower() for c in current}
    if o.result == "proven":
        # a sensitive diff the labels missed: proof clears the evidence flags, never the hold (#1456),
        # unless a person explicitly added hold-lifted.
        lifted = pr_labels.answered(have_lower)
        held = [] if lifted else [x for x in ((NEEDS_HUMAN, *o.held) if o.held else ()) if x.lower() not in have_lower]
        return held, [x for x in (LABEL, LEGACY, *sorted(pr_labels.EVIDENCE_REASONS), SWEEP_FAILED) if x.lower() in have_lower]
    reason = _HANDOFF_REASON.get(o.result) or (
        pr_labels.TEST_TIMEOUT if _TIMEOUT_RE.search(o.detail)
        else pr_labels.TEST_ENV_ERROR)
    hold = (NEEDS_HUMAN,) if _to_person(o, have_lower) else ()
    add = [x for x in (*hold, LABEL, reason, SWEEP_FAILED) if x.lower() not in have_lower]
    remove = [x for x in (LEGACY, *sorted(pr_labels.REVALIDATE)) if x.lower() in have_lower and x != reason]
    return add, remove


def _comment(o: Outcome, *, hold_lifted: bool = False, draft: bool = True, on_hold: bool = False,
             to_person: bool = True, senior_diagnosis: str = "") -> str:
    if o.result == "proven":
        rows = "\n".join(f"| `{p}` | {o.evidence.get(p, '')} |" for p in o.packs)
        if o.held:
            note = (f"`{pr_labels.HOLD_LIFTED}` respected, `{NEEDS_HUMAN}` not re-added"
                    if hold_lifted else f"`{NEEDS_HUMAN}` added")
            then = f"it {'stays a draft' if draft else 'waits'} for a person: {next(iter(o.held.values()))} ({note})"
        elif on_hold:  # an earlier failed try's needs-human, say: only a person takes it off, so say it is there
            then = f"it {'stays a draft' if draft else 'waits'}: `{NEEDS_HUMAN}` is still on, and a person takes it off"
        elif o.kept_draft:
            then = "it stays a draft: its `Draft:` line waits on more than evidence, or it has none"
        else:
            then = "marked ready for review" if draft else "it was already ready for review"
        return (f"validate_patch passed on this PR's diff (head `{o.head[:12]}`), so it is no longer waiting for "
                f"evidence: label `{LABEL}` removed, {then}.\n\n| Pack | Evidence |\n|---|---|\n{rows}\n\n"
                "Merging still follows `/audit/autonomy/decide`.")
    why = {"escalated": f"validate_patch couldn't finish {o.env_failures} times on head `{o.head[:12]}`",
           "failed": "validate_patch ran and a test failed",
           "weak": "validate_patch passed but did not resolve every pack",
           "no_packs": "this PR names no pack (no `Pack:` trailer and no pack id in its body)",
           "no_patch": "this PR's diff couldn't be validated",
           "rejected": "the audit API refused the validation request",
           "unrunnable": "validate_patch can't run this PR's checks, and retrying won't change that"}.get(o.result, o.result)
    from auditor import secret_screen

    safe_diag = (
        secret_screen.redact(senior_diagnosis, where=f"awaiting-evidence senior diagnosis {o.url}")
        if senior_diagnosis else ""
    )
    diag_block = f"\n\n**Senior diagnosis:** {safe_diag}" if safe_diag else ""
    if not to_person:
        held = f" `{NEEDS_HUMAN}` was already on, and a person takes it off." if on_hold else ""
        return (f"{SWEEP_FAILED}: {why}, so the nightly sweeper (`ai-audit awaiting-evidence`) has labelled this PR "
                f"`{SWEEP_FAILED}` and leaves this commit alone.{held}\n\n{o.detail}{diag_block}\n\nThe way past: fix the cause and "
                "push (the next night re-validates a new head), or re-run validate_patch by hand.")
    if o.relands and o.result == "weak":
        return (f"{NEEDS_HUMAN}: this PR puts back reverted work, so the nightly sweeper (`ai-audit awaiting-evidence`) "
                f"has handed it to a person and labelled it `{SWEEP_FAILED}`.\n\n{o.detail}{diag_block}\n\nThe way past: a person "
                "reviews the change against the reason for the revert, then re-runs validate_patch with "
                f"`reland_reviewed` and takes `{NEEDS_HUMAN}` off; or drop the reverted part and push.")
    return (f"{NEEDS_HUMAN}: {why}, so the nightly sweeper (`ai-audit awaiting-evidence`) has handed this "
            f"PR to a person and labelled it `{SWEEP_FAILED}`.\n\n{o.detail}{diag_block}\n\nThe way past: fix the cause and push (the next night re-validates "
            f"a new head), or re-run validate_patch by hand; a person takes `{NEEDS_HUMAN}` off.")


def _client_timeout(exc: BaseException) -> bool:
    """Whether a POST failed by waiting too long for the answer (the server may still be running it)."""
    if isinstance(exc, urllib.error.HTTPError):
        # 504: a proxy timed out waiting for the upstream, so the run may still be going.
        # 408: no complete answer; counted the same way so this commit is not retried forever.
        return exc.code in (504, 408)
    reason = getattr(exc, "reason", None)
    return isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError) or "timed out" in str(exc).lower()


def _http_detail(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", errors="replace")[:300]
    except Exception:  # the code alone is enough to report
        logger.warning("awaiting-evidence: the error body of a %s is unreadable", getattr(exc, "code", None),
                       exc_info=True)
        return str(exc.reason)


Held = Callable[[str], dict[str, str]]


def labels_hold(pr: dict[str, Any]) -> Held:
    """The fallback *held* for a caller that passes none: the PR's own hold labels, without reading its diff."""
    on = sorted(set(pr.get("labels") or []) & pr_labels.HUMAN_REASONS)
    return lambda diff: {x: f"labelled {x}" for x in on}


def _pr_author_and_model(pr: Mapping[str, Any], output_dir: Path | None) -> tuple[str, str]:
    """Identify ``(author, model)`` for *pr* from ``pack_loop/prs.json``, explicit PR fields, or commit trailers.

    When not tracked in ``prs.json``, only attributes a PR to a hosted agent from commit trailers when the opening
    commit (``messages[0]``) itself carries a hosted-agent trailer and every commit in ``messages`` agrees, so a
    human-opened PR with a follow-up agent commit is never misattributed and closed by Option A.
    """
    from auditor import trailers

    model = str(pr.get("model") or "").strip()
    tracked = pre_escalation.read_tracked_pr(output_dir, str(pr.get("url") or ""))
    if tracked is not None:
        author = str(tracked.get("author") or "").strip()
        model = model or str(tracked.get("model") or "").strip()
        if not author and model:
            try:
                author = trailers.session_agent(model)
            except ValueError:
                author = ""
        if author or model:
            return author, model

    explicit_author = str(pr.get("author") or "").strip()
    if explicit_author:
        return explicit_author, model

    messages = [str(m or "") for m in (pr.get("messages") or [])]
    if not messages:
        return "", model
    opening_hosted = [a for a in trailers.agents(messages[0]) if pre_escalation.is_hosted_agent(a)]
    if not opening_hosted:
        return "", model
    opening_agent = opening_hosted[0]
    for msg in messages[1:]:
        commit_agents = trailers.agents(msg)
        if opening_agent not in commit_agents:
            return "", model
    return opening_agent, model


def _end_approval(o: Outcome, hub: Hub, slug: str, had_lower: set[str]) -> None:
    """Take ``approved-to-land`` off, in a call of its own, and note in *o* whether it ended or is stuck."""
    try:
        was_on = hub.drop_label(slug, o.number, pr_labels.APPROVED_TO_LAND)
    except Exception as exc:
        logger.warning("awaiting-evidence: could not end the approval of %s#%s: %s", slug, o.number, exc, exc_info=True)
        o.approval_stuck = True
        return
    # gone on the second try: the first one worked and only its answer was lost
    lost_answer = o.approval_stuck and pr_labels.APPROVED_TO_LAND in had_lower
    o.approval_ended = o.approval_ended or was_on or lost_answer
    o.approval_stuck = False


def process(pr: dict[str, Any], hub: Hub, post: Poster, state: dict[str, Any], *,
            timeout_s: int | None = None, dry_run: bool = False, held: Held | None = None,
            output_dir: Path | None = None,
            senior_llm_fn: pre_escalation.SeniorLlmFn | None = None,
            routing_cfg: Any = None) -> Outcome:
    """Re-validate one labelled PR and act on the result. *state* is its saved record (count, head). *timeout_s* is
    per test run (default ``validate.test_timeout_s``). *held* (``pr_labeller.held_for``) gives the ``touches-*``
    labels a diff earns: a proven draft with any stays a draft, with ``needs-human`` added."""
    from auditor.validate_client import test_timeout_s

    timeout_s = timeout_s or test_timeout_s()
    o = Outcome(pr["url"], pr["repo"], int(pr["number"]), pr.get("head") or "")
    o.packs = pack_ids(pr)
    prev = state if state.get("head") == o.head else {}
    o.env_failures = int(prev.get("env_failures") or 0)
    o.approval_ended = bool(prev.get("approval_ended"))
    diff = ""
    if not o.packs:
        o.result = "no_packs"
    else:
        try:
            base, diff = hub.compare(pr["slug"], pr["base_branch"], o.head)
        except Exception as exc:  # a GitHub hiccup retries next night
            logger.warning("awaiting-evidence: %s compare failed: %s", pr.get("slug"), exc, exc_info=True)
            o.result, o.detail = "error", f"compare failed: {exc}"[:300]
            return o
        o.held = (held or labels_hold(pr))(diff)
        if not diff.strip() or not base:
            o.result, o.detail = "no_patch", "GitHub returned no diff or no merge base for this PR"
        elif dry_run:
            o.result, o.detail = "dry_run", f"would validate {len(diff)} bytes of diff on {base[:12]}"
            return o
        else:
            try:
                body = post({"repo": pr["repo"], "patch": diff, "pack_ids": o.packs, "base_ref": base,
                             "timeout_s": timeout_s, "agent": "ai-audit:awaiting-evidence"})
            except Exception as exc:  # noqa: BLE001 — the API being down retries next night, uncounted
                code = exc.code if isinstance(exc, urllib.error.HTTPError) else None
                if _client_timeout(exc):
                    # no answer in time (a client timeout, a 408, or a proxy 504): counted like a run that
                    # timed out, so it can't retry this commit every night
                    o.result, o.detail = "env", f"validate_patch timed out (didn't answer in time): {exc}"[:300]
                    o.env_failures += 1
                    if o.env_failures >= MAX_ENV_FAILURES:
                        o.result = "escalated"
                elif (isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500
                      and exc.code not in _RETRYABLE_CLIENT_ERRORS):
                    # the request itself is wrong (an unknown pack, a bad diff): resending won't help
                    o.result, o.detail = "rejected", f"validate_patch answered {exc.code}: {_http_detail(exc)}"[:500]
                else:
                    # 409/429, a 5xx other than 504, or the API down: resending next night can succeed
                    o.result = "error"
                    o.detail = f"validate_patch answered {code}" if code else f"validate_patch failed: {exc}"[:300]
                    return o
            else:
                o.result, o.detail, o.evidence = classify(body, o.packs)
                o.relands = bool(body.get("reland_hold"))
                if o.result == "env":
                    o.env_failures += 1
                    if o.env_failures >= MAX_ENV_FAILURES:
                        o.result = "escalated"
    if dry_run or o.result in ("env", "error"):
        return o
    slug, n = pr["slug"], o.number
    had_lower = {str(x).lower() for x in (pr.get("labels") or [])}
    read_state, read_head = getattr(hub, "pr_state", None), getattr(hub, "pr_head", None)
    if callable(read_state):  # the list is from the start of the run, hours ago: the PR may have merged since
        try:
            now_state = read_state(slug, n)
            now_head = read_head(slug, n) if callable(read_head) else o.head
        except Exception as exc:  # nobody can say, so only the approval ends, to be safe: the next night retries
            if _ends_approval(o):
                _end_approval(o, hub, slug, had_lower)
            logger.warning("awaiting-evidence: could not read %s#%s: %s", slug, n, exc, exc_info=True)
            o.result, o.detail = "error", f"the PR's state could not be read: {exc}"[:300]
            return o
        if now_state != "open":
            o.result, o.detail = "ended", f"the PR is {now_state or 'in an unknown state'} by now"
            return o
        if now_head != o.head:  # the verdict says nothing about it, nor about an approval of it
            o.result, o.detail = "ended", "the PR has a newer commit by now: the next night validates that one"
            return o
    if _ends_approval(o):
        _end_approval(o, hub, slug, had_lower)
    senior_diagnosis = ""
    # One a person approved goes back to that person, never to another session or a closed PR.
    if (output_dir is not None and o.result not in ("proven", "weak") and _to_person(o, had_lower)
            and not (o.approval_stuck or o.approval_ended) and pr_labels.APPROVED_TO_LAND not in had_lower):
        author, model = _pr_author_and_model(pr, output_dir)
        hub_close = getattr(hub, "close_pr", None)

        def _close_with_comment(comment_body: str) -> bool:
            if not callable(hub_close):
                return False
            try:
                hub.comment(slug, n, comment_body)
                hub_close(slug, n)
                return True
            except Exception as exc:
                logger.warning("awaiting-evidence: could not close %s#%s for tier-up: %s", slug, n, exc, exc_info=True)
                return False

        decision = pre_escalation.evaluate_pre_escalation(
            output_dir,
            pr_url=o.url,
            head=o.head,
            state=o.result,
            reason=o.detail or o.result,
            author=author,
            model=model,
            pack_ids=o.packs,
            labels=pr.get("labels") or (),
            held=o.held,
            relands=o.relands,
            diff_excerpt=diff,
            failure_detail=o.detail,
            close_pr_fn=_close_with_comment if callable(hub_close) else None,
            pr_state_fn=(lambda: read_state(slug, n)) if callable(read_state) else None,
            routing_cfg=routing_cfg,
            senior_llm_fn=senior_llm_fn,
        )
        if decision.action == "none":  # merged or closed during the run, or nobody can say
            o.result, o.detail = "ended", decision.reason
            return o
        if decision.action == "tier_up":
            o.result = "tier_up"
            o.detail = f"{o.detail} ({decision.reason})"[:500] if o.detail else decision.reason
            return o
        if decision.action == "retry_in_family" and o.result == "failed":
            retry_add = [x for x in (LABEL, pr_labels.TEST_FAILING) if x.lower() not in had_lower]
            retry_remove = [
                x for x in (LEGACY, *sorted(pr_labels.REVALIDATE))
                if x.lower() in had_lower and x != pr_labels.TEST_FAILING
            ]
            try:
                hub.labels(slug, n, add=retry_add, remove=retry_remove)
            except Exception as exc:
                logger.warning("awaiting-evidence: PR update failed: %s", exc, exc_info=True)
                o.detail, o.unposted = f"{o.detail} (PR update failed: {exc})"[:500], True
                return o
            try:
                hub.comment(slug, n, decision.comment)
            except Exception as exc:
                logger.warning("awaiting-evidence: PR update failed: %s", exc, exc_info=True)
                o.detail, o.unposted = f"{o.detail} (PR update failed: {exc})"[:500], True
                try:
                    had = set(pr.get("labels") or [])
                    hub.labels(slug, n, add=retry_remove, remove=[a for a in retry_add if a not in had])
                except Exception:
                    logger.warning("awaiting-evidence: could not restore labels on %s#%s", slug, n, exc_info=True)
                return o
            o.result = "retry_in_family"
            o.detail = (
                f"{o.detail} | senior counsel granted 1 in-family retry"[:500]
                if o.detail
                else f"senior counsel granted 1 in-family retry: {decision.diagnosis}"[:500]
            )
            return o
        senior_diagnosis = decision.diagnosis
    try:
        # Comment last, and (for a draft) ready before the label drop. A comment posted first survives a
        # failed label update, and the PR still carries LABEL, so the next night re-validates and posts
        # the same verdict again. Dropping LABEL before mark_ready does the opposite: ready is a second
        # call, and if it fails the draft is unlabelled, still a draft, uncommented, and never selected.
        add, remove = verdict_labels(o, pr.get("labels") or [])
        if o.result == "proven" and pr.get("draft") and pr.get("node_id") and not o.held:
            if pr_labels.may_ready(pr_labels.draft_reasons(pr.get("body")), pr.get("labels") or []):
                hub.mark_ready(pr["node_id"])
            else:
                o.kept_draft = True  # its Draft: line names something besides evidence, or it has none
        try:
            hub.labels(slug, n, add=add, remove=remove)
        finally:  # after the labels, so a hold newer than the approval is on if this is refused too
            if o.approval_stuck:
                _end_approval(o, hub, slug, had_lower)
        if o.approval_stuck:
            raise RuntimeError(f"{pr_labels.APPROVED_TO_LAND} could not be taken off")
    except Exception as exc:  # a failure before the label change leaves the PR selected, so the next night retries it
        logger.warning("awaiting-evidence: PR update failed: %s", exc, exc_info=True)
        o.detail, o.unposted = f"{o.detail} (PR update failed: {exc})"[:500], True
        return o
    try:
        said = _comment(o, hold_lifted=pr_labels.HOLD_LIFTED in had_lower, draft=bool(pr.get("draft")),
                        on_hold=NEEDS_HUMAN in had_lower, to_person=_to_person(o, had_lower),
                        senior_diagnosis=senior_diagnosis)
        # not when a person has put it on again since and this verdict keeps it
        if o.approval_ended and (_ends_approval(o) or pr_labels.APPROVED_TO_LAND not in had_lower):
            said += (f"\n\nThe approval came before the sweeper gave up on this commit, so `{pr_labels.APPROVED_TO_LAND}` was "
                     "taken off. The landing queue takes the PR again once this change is proven and a person approves it "
                     "again; a person who wants it as it is merges it on GitHub.")
        hub.comment(slug, n, said)
    except Exception as exc:
        # The label change stuck and the comment did not. Put the selection back: what came off back on, and what
        # went on (needs-human) off, or the next night skips the PR (run ignores needs-human) and the verdict is never
        # posted. A label the PR already had stays.
        logger.warning("awaiting-evidence: PR update failed: %s", exc, exc_info=True)
        o.detail, o.unposted = f"{o.detail} (PR update failed: {exc})"[:500], True
        try:
            had = set(pr.get("labels") or [])
            hub.labels(slug, n, add=remove, remove=[a for a in add if a not in had])
        except Exception:
            logger.warning("awaiting-evidence: could not restore labels on %s#%s", slug, n, exc_info=True)
    return o


def run(output_dir: str | Path, *, hub: Hub | None = None, post: Poster | None = None, owner: str = "smk762",
        repos: set[str] | None = None, limit: int = 0, minutes: float = 0, stop_at: float | None = None,
        timeout_s: int | None = None, dry_run: bool = False, held: Held | None = None,
        senior_llm_fn: pre_escalation.SeniorLlmFn | None = None,
        routing_cfg: Any = None) -> dict[str, Any]:
    from auditor.validate_client import test_timeout_s

    timeout_s = timeout_s or test_timeout_s()
    out = Path(output_dir)
    try:
        saved = dict(json.loads((out / REPORT_NAME).read_text(encoding="utf-8")).get("prs") or {})
    except (OSError, ValueError):
        saved = {}
    if hub is None:
        hub = GitHubHub()
    if repos is None:
        from auditor.repo_paths import MirrorsUnreadable, suite_repos

        try:
            repos = suite_repos()
        except MirrorsUnreadable as exc:  # skip, said why: never re-validate every labelled PR under the owner (#921)
            logger.warning("awaiting-evidence skipped: %s", exc)
            return {"at": datetime.now(UTC).isoformat(), "dry_run": dry_run, "prs": saved, "counts": {},
                    "outcomes": [], "skipped": str(exc)}
    if post is None:
        from auditor.validate_client import api_poster, request_timeout_s

        post = api_poster(timeout_s=request_timeout_s(timeout_s), origin="awaiting-evidence")
    found: dict[str, dict[str, Any]] = {}
    search_errors: dict[tuple[str, str], Outcome] = {}
    blind = True  # no label's search answered
    for name in (LABEL, LEGACY):
        batch = (
            hub.open_prs(owner, name, repos=repos, tolerate_errors=True)
            if isinstance(hub, GitHubHub)
            else hub.open_prs(owner, name)
        )
        blind = blind and bool(batch) and all(p.get("error") for p in batch)
        for p in batch:
            if p.get("error"):
                url = str(p.get("url") or "")
                detail = str(p["error"])[:300]
                search_errors.setdefault(
                    (url, detail),
                    Outcome(url=url, repo=str(p.get("repo") or ""), number=0, head="", result="error", detail=detail),
                )
            else:
                found[p["url"]] = p
    prs = [p for p in found.values() if p.get("repo") in repos]
    prs = [p for p in prs if selected(p, saved)]
    prs.sort(key=_turn)
    eligible = len(prs)
    if limit:
        prs = prs[:limit]
    outcomes: list[Outcome] = []
    started = time.monotonic()
    for p in prs:
        if stop_at is not None and time.monotonic() >= stop_at:  # even the first: the steps after this come before it
            logger.warning("awaiting-evidence: too late in the night to start another PR, after %s", len(outcomes))
            break
        if minutes and outcomes and time.monotonic() - started >= minutes * 60:
            logger.info("awaiting-evidence: %s minutes used after %s PRs; the rest wait", minutes, len(outcomes))
            break
        outcomes.append(process(p, hub, post, saved.get(p["url"]) or {}, timeout_s=timeout_s, dry_run=dry_run,
                                held=held, output_dir=out, senior_llm_fn=senior_llm_fn, routing_cfg=routing_cfg))
        if not dry_run:
            # After each PR, not once at the end: the record alone says a commit was given up on, so a run stopped
            # half way must keep it, or the next one validates that PR again and posts the same handoff twice.
            _remember(saved, outcomes[-1])
            _write_report(out, saved, outcomes)
    not_reached = eligible - len(outcomes)
    outcomes.extend(search_errors.values())
    return {**_write_report(out, saved, outcomes, dry_run=dry_run), "blind": blind, "not_reached": not_reached}


def _turn(pr: dict[str, Any]) -> tuple[int, str]:
    """Where *pr* stands in the night's queue: first the PRs no person holds, which could merge on the answer, then those
    held for what the diff touches, then those an agent gave up on. Within each, the one that has carried the label
    longest: a PR proven and stale again goes to the back, so no PR is passed over every night for newer ones."""
    labels = {str(x).lower() for x in pr.get("labels") or []}
    held = 2 if labels & pr_labels.LOOP_HANDOFFS else 1 if NEEDS_HUMAN in labels else 0
    return held, str(pr.get("waiting_since") or "9999")  # unknown: after the known


def _waiting_since(node: dict[str, Any]) -> str:
    """When a searched PR last got its evidence label, else when it was opened (ISO 8601, UTC)."""
    got = [str(e.get("createdAt") or "") for e in (node.get("timelineItems") or {}).get("nodes") or []
           if e and (e.get("label") or {}).get("name") in (LABEL, LEGACY)]
    return max(got, default="") or str(node.get("createdAt") or "")


def _remember(saved: dict[str, Any], o: Outcome) -> None:
    """Update the record of each PR (*saved*) with one outcome."""
    now = datetime.now(UTC).isoformat()
    if o.result == "env":
        # keep a handoff's result only for a timed-out retry of that same commit: without it, that retry ends
        # its retries for good. A new head never earned the old result, so drop it and re-validate.
        prev = saved.get(o.url) or {}
        kept = {"result": prev["result"]} if prev.get("result") and prev.get("head") == o.head else {}
        saved[o.url] = {"head": o.head, "env_failures": o.env_failures, "at": now, **kept}
    elif o.result in ("proven", "ended"):
        saved.pop(o.url, None)
    elif o.result != "error" and not o.unposted:  # unposted: nobody was told, so this commit isn't given up on
        # handed to a person: remembered by head, so a new commit is re-validated (selected)
        saved[o.url] = {"head": o.head, "result": o.result, "at": now}
        return
    if o.result != "env" and o.result != "error" and not o.unposted:
        return
    prev = saved.get(o.url) or {}
    rec = dict(prev) if prev.get("head") == o.head else {"head": o.head, "at": now}
    if o.approval_stuck:
        rec.pop("result", None)  # with it, `selected` would call this commit given up on, and the approval stay
    if o.approval_ended:
        rec["approval_ended"] = True  # nobody was told yet: a later night's comment says it
    if o.approval_stuck or o.approval_ended:
        saved[o.url] = rec


def _write_report(out: Path, saved: dict[str, Any], outcomes: list[Outcome], *, dry_run: bool = False) -> dict[str, Any]:
    """The run's report so far, written to ``awaiting_evidence.json`` unless *dry_run*."""
    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o.result] = counts.get(o.result, 0) + 1
    report = {"at": datetime.now(UTC).isoformat(), "dry_run": dry_run, "prs": saved, "counts": counts,
              "outcomes": [asdict(o) for o in outcomes]}
    if not dry_run:
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1))
    return report


def selected(pr: dict[str, Any], saved: dict[str, Any]) -> bool:
    """Whether the sweeper takes *pr* tonight. Never one a person holds: ``human-only``, or ``needs-human`` for more than
    what the diff touches, unless this pass put it on (``sweeper-unblock-failed`` says so) or an agent did over CI, a
    conflict or a review (:data:`pr_labels.LOOP_HANDOFFS`): that says nothing about the evidence, and skipped, the PR
    comes back from the person with it stale. ``needs-human`` stays on. One it gave up on, or with a reason only a new
    commit clears (:data:`NOT_RERUN`), gets one try per commit."""
    labels = {str(x).lower() for x in (pr.get("labels") or [])}
    reasons = labels & (pr_labels.HUMAN_REASONS - pr_labels.TOUCHES)
    ours = reasons <= pr_labels.LOOP_HANDOFFS if reasons else SWEEP_FAILED in labels
    if pr_labels.handed_off(labels) and not ours:
        return False
    prev = saved.get(pr["url"]) or {}
    # a timeout after a handoff keeps the old result beside its count: that commit is still being tried
    gave_up = bool(prev.get("result")) and "env_failures" not in prev and prev.get("head") == pr.get("head")
    return not (gave_up and labels & {SWEEP_FAILED, *NOT_RERUN})


def enabled() -> bool:
    return os.getenv("AI_AUDIT_AWAITING_EVIDENCE", "1").strip().lower() not in ("0", "false", "no", "off")


def run_quietly(output_dir: str | Path | None = None, *, held: Held | None = None, began: float | None = None,
                stale: Callable[[str | Path], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Pipeline tail: at most ``nightly.awaiting_evidence_prs`` PRs a night, none started after
    ``nightly.awaiting_evidence_minutes`` (config/limits.yaml; each validation can take up to three test runs of
    ``validate.test_timeout_s``), nor :data:`NIGHT_LAST_START_S` after *began*, when the night's run started
    (``time.monotonic()``). Never raises. Recorded as a run of the
    ``evidence-sweeper`` standing agent, failed when no search answered, or every validation it set
    out on errored or timed out. *stale* is the sweeper's other duty (``stale_prs.run_quietly``), run first: a PR it
    closes needs no validation, and one it merges dev into is validated as it is now. The same run records it."""
    out = output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    if not enabled():
        off = "AI_AUDIT_AWAITING_EVIDENCE=0"
        standing_agents.record_quietly(AGENT_ID, out, note=f"switched off: {off}")
        return {"skipped": off}
    late = began is not None and time.monotonic() >= began + NIGHT_LAST_START_S
    others = stale(out) if stale is not None and not late else {}
    try:
        r = run(out, limit=limits.count("nightly.awaiting_evidence_prs"),
                minutes=limits.count("nightly.awaiting_evidence_minutes"), held=held,
                stop_at=None if began is None else began + NIGHT_LAST_START_S)
        got = {"skipped": r["skipped"]} if r.get("skipped") else dict(r["counts"])
        if r.get("not_reached"):
            got["not_reached"] = r["not_reached"]
        said = ", ".join(f"{n} {what}" for what, n in sorted(got.items())) or "no PR to re-validate"
        tried = [o["result"] for o in r["outcomes"] if o["number"]]  # 0: a search or a PR that couldn't be read
        failed = ("skipped" if r.get("skipped") else
                  said if r.get("blind") or (tried and set(tried) <= {"env", "error"}) else "")
    except Exception as exc:  # pipeline tail: never raises, the error is in the result
        logger.warning("awaiting-evidence pass failed: %s", exc, exc_info=True)
        got = {"error": str(exc)[:300]}
        said, failed = "", type(exc).__name__
    if others:
        got["stale_prs"] = others
        broke = [k for k in ("skipped", "error") if k in others]  # its text may name a path: it stays in the log
        said += "; stale PRs: " + (broke[0] if broke else ", ".join(f"{k} {n}" for k, n in others.items()))
        if broke:
            failed = f"{failed}; stale PRs {broke[0]}".removeprefix("; ")
    standing_agents.record_quietly(AGENT_ID, out, failed=failed, note=said)
    return got


# ── GitHub ───────────────────────────────────────────────────────────────────

_SEARCH = """query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: 50, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      id number url isDraft title body headRefOid baseRefName createdAt
      repository { name nameWithOwner }
      labels(first: 30) { nodes { name } }
      timelineItems(last: 50, itemTypes: [LABELED_EVENT]) { nodes { ... on LabeledEvent { createdAt label { name } } } }
      commits(last: 100) { pageInfo { hasPreviousPage } nodes { commit { message } } }
    } }
  }
}"""


class GitHubHub:
    """REST and GraphQL with the API's GitHub token (``auditor.github_auth``)."""

    def __init__(self, token: str = "", api: str = "https://api.github.com") -> None:
        from auditor.github_auth import github_token

        self.token = token or github_token()
        if not self.token:
            raise RuntimeError("GITHUB_TOKEN (or GH_TOKEN) is required to re-validate awaiting-evidence PRs")
        self.api = api

    def _call(self, method: str, path: str, body: Any = None, accept: str = "application/vnd.github+json") -> Any:
        from argus_cortex.limits import read_response

        req = http_credential.request(self.api + path, bearer=self.token, method=method,
                                      data=None if body is None else json.dumps(body).encode(),
                                      headers={"Accept": accept, "Content-Type": "application/json",
                                               "User-Agent": "ai-code-auditor-awaiting-evidence"})
        with http_open.urlopen(req, timeout=60) as resp:
            raw = read_response(resp, MAX_GITHUB_RESPONSE_BYTES, deadline=60,
                                what="GitHub API response").decode("utf-8", errors="replace")
        return raw if "diff" in accept else (json.loads(raw) if raw.strip() else {})

    def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        from auditor.pr_intel import github_graphql

        return github_graphql(self.token)(query, variables)

    def open_prs(
        self,
        owner: str,
        label: str,
        *,
        query: str = "",
        repos: set[str] | None = None,
        tolerate_errors: bool = False,
    ) -> list[dict[str, Any]]:
        """Open PRs under *owner* with *label* (none: any), narrowed by *query* and optionally to *repos*.
        Scoped to ``repo:<owner>/<name>`` batches when *repos* is set so non-suite repos are never queried.
        With *tolerate_errors*, errors reading one PR's commits or one batch are recorded on the returned rows
        rather than aborting the rest. A search that still has another page is not returned as complete: it
        raises, or records an error row when *tolerate_errors*."""
        found: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        base_parts = [x for x in ("is:pr is:open", f'label:"{label}"' if label else "", query) if x]
        base_q = " ".join(base_parts)
        if repos is not None:
            if not repos:
                return []
            scopes: list[str] = []
            batch = ""
            for r in sorted(repos):
                tok = f"repo:{owner}/{r}"
                cand = f"{batch} {tok}".strip()
                if batch and len(base_q) + 1 + len(cand) > 220:
                    scopes.append(batch)
                    batch = tok
                else:
                    batch = cand
            if batch:
                scopes.append(batch)
        else:
            scopes = [f"user:{owner}"]

        for scope in scopes:
            q = f"{scope} {base_q}".strip()
            cursor = None
            info: dict[str, Any] = {}
            search_failed = False
            for _ in range(SEARCH_PAGE_CAP):
                try:
                    data = self._graphql(_SEARCH, {"q": q, "cursor": cursor})
                except Exception as exc:
                    if not tolerate_errors:
                        raise
                    logger.warning("open_prs search failed for %r: %s", scope, exc, exc_info=True)
                    found.append({"url": scope, "repo": "", "error": f"search failed: {exc}"[:300]})
                    search_failed = True
                    break
                search = data.get("search") or {}
                for n in search.get("nodes") or []:
                    if not n or not n.get("number"):
                        continue
                    repo_name = (n.get("repository") or {}).get("name") or ""
                    if repos is not None and repo_name not in repos:
                        continue
                    url = n["url"]
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)
                    try:
                        msgs = self._search_messages(n)
                    except Exception as exc:
                        if not tolerate_errors:
                            raise
                        logger.warning("open_prs commits unreadable for %s: %s", url, exc, exc_info=True)
                        found.append({"url": url, "repo": repo_name, "error": f"commits unreadable: {exc}"[:300]})
                        continue
                    found.append({
                        "url": url, "number": n["number"], "node_id": n.get("id") or "",
                        "draft": bool(n.get("isDraft")), "title": n.get("title") or "", "body": n.get("body") or "",
                        "head": n.get("headRefOid") or "", "base_branch": n.get("baseRefName") or "dev",
                        "repo": repo_name,
                        "slug": (n.get("repository") or {}).get("nameWithOwner") or "",
                        "labels": [x["name"] for x in ((n.get("labels") or {}).get("nodes") or []) if x],
                        "messages": msgs, "waiting_since": _waiting_since(n), "created": n.get("createdAt") or "",
                    })
                info = search.get("pageInfo") or {}
                if not info.get("hasNextPage"):
                    break
                cursor = info.get("endCursor")
                if not cursor:  # hasNextPage with nothing to follow: the next page can never be read
                    break
            # Stopped while GitHub still has another page: do not hand back a cut-off list as the full one.
            if info.get("hasNextPage") and not search_failed:
                msg = (f"open_prs search for {scope!r} still has another page; "
                       "refusing a truncated PR list")
                if not tolerate_errors:
                    raise RuntimeError(msg)
                logger.warning("%s", msg)
                found.append({"url": scope, "repo": "", "error": msg[:300]})
        return found

    def compare(self, slug: str, base: str, head: str) -> tuple[str, str]:
        path = f"/repos/{slug}/compare/{urllib.parse.quote(base)}...{urllib.parse.quote(head)}"  # a branch name may hold # or %
        meta = self._call("GET", path)
        diff = self._call("GET", path, accept="application/vnd.github.diff")
        return str(((meta or {}).get("merge_base_commit") or {}).get("sha") or ""), diff

    def pull(self, slug: str, number: int) -> dict[str, Any]:
        """One PR as GitHub has it: title, draft, state, head sha, its commits' messages, its diff (the
        three-dot diff from its base branch, as the PR page shows it) and ``files``: ``[{filename, status, sha}]``,
        each file's blob at the head, or None when GitHub didn't serve the whole list. For
        ``auditor/merge_trust.py``, which matches a binary file by its blob.

        The four reads go out at once. Each opens its own connection, and where the resolver is slow the lookup
        alone takes seconds, so one after another cost four of them on every ``/audit/autonomy/decide`` (19 s
        measured). Nothing is cached: every call reads the PR as GitHub has it now."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="gh-pull") as ex:
            meta_f = ex.submit(self._call, "GET", f"/repos/{slug}/pulls/{int(number)}")
            commits_f = ex.submit(self._pr_commits, slug, number)
            diff_f = ex.submit(self._call, "GET", f"/repos/{slug}/pulls/{int(number)}",
                               accept="application/vnd.github.diff")
            files_f = ex.submit(self._pr_files, slug, number)
            meta, commits, diff, files = meta_f.result() or {}, commits_f.result(), diff_f.result(), files_f.result()
        return {"title": str(meta.get("title") or ""), "draft": bool(meta.get("draft")),
                "state": str(meta.get("state") or ""), "head": str((meta.get("head") or {}).get("sha") or ""),
                "node_id": str(meta.get("node_id") or ""),
                "body": str(meta.get("body") or ""),
                "author": str((meta.get("user") or {}).get("login") or ""),
                "head_ref": str((meta.get("head") or {}).get("ref") or ""),
                "labels": [str(x.get("name") or "") for x in meta.get("labels") or [] if isinstance(x, dict)],
                "messages": [str((c.get("commit") or {}).get("message") or "") for c in commits
                             if isinstance(c, dict)],
                "diff": str(diff or ""), "files": files}

    def _pr_files(self, slug: str, number: int) -> list[dict[str, str]] | None:
        """Every file of a PR with its blob sha at the head, page by page; None when a page fails or the list
        reaches ``PR_FILES_CAP`` (GitHub cuts it there), so nothing is matched on a partial list."""
        files: list[dict[str, str]] = []
        page = 1
        try:
            while True:
                got = self._call("GET", f"/repos/{slug}/pulls/{int(number)}/files?per_page=100&page={page}") or []
                if not isinstance(got, list):
                    return None
                files += [{"filename": str(f.get("filename") or ""), "status": str(f.get("status") or ""),
                           "sha": str(f.get("sha") or "")} for f in got if isinstance(f, dict)]
                if len(files) >= PR_FILES_CAP:
                    return None
                if len(got) < 100:
                    return files
                page += 1
        except Exception as exc:  # noqa: BLE001 — no file list: a binary change then matches nothing (fails closed)
            logger.info("PR files of %s#%s unavailable: %s", slug, number, exc)
            return None

    def _search_messages(self, node: dict[str, Any]) -> list[str]:
        """Commit messages for one search hit. The query's ``commits(last: 100)`` is the whole list only when
        its page says so; otherwise the REST list (``_pr_commits``), which raises rather than stop at GitHub's cap."""
        conn = node.get("commits") or {}
        nodes = conn.get("nodes") or []
        info = conn.get("pageInfo") or {}
        # No pageInfo: a full page is indistinguishable from a list that stopped at 100.
        cut = bool(info.get("hasPreviousPage")) or ("hasPreviousPage" not in info and len(nodes) >= 100)
        if cut:
            slug = (node.get("repository") or {}).get("nameWithOwner") or ""
            nodes = self._pr_commits(slug, int(node["number"]))
        return [str((c.get("commit") or {}).get("message") or "") for c in nodes
                if isinstance(c, dict) and c.get("commit")]

    def _pr_commits(self, slug: str, number: int) -> list[Any]:
        """Every commit of a PR, page by page. GitHub lists at most ``PR_COMMITS_CAP``; a PR that reaches it
        raises rather than let trust be judged on commit messages that may be cut short."""
        commits: list[Any] = []
        page = 1
        while True:
            got = self._call("GET", f"/repos/{slug}/pulls/{int(number)}/commits?per_page=100&page={page}") or []
            if not isinstance(got, list):
                raise TypeError(f"GitHub's commits page {page} for {slug}#{number} is not a list")
            commits.extend(got)
            if len(commits) >= PR_COMMITS_CAP:
                raise RuntimeError(f"{slug}#{number} lists {PR_COMMITS_CAP}+ commits, GitHub's most: "
                                   "its commit messages can't all be read")
            if len(got) < 100:
                return commits
            page += 1

    def comment(self, slug: str, number: int, body: str) -> None:
        from auditor import secret_screen

        body = secret_screen.redact(body, where=f"comment {slug}#{number}")  # leaves the host (#759 task 3)
        self._call("POST", f"/repos/{slug}/issues/{number}/comments", {"body": body})

    def _delete_label(self, slug: str, number: int, name: str) -> bool:
        try:
            self._call("DELETE", f"/repos/{slug}/issues/{number}/labels/{urllib.parse.quote(name, safe='')}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:  # already gone
                raise
            return False
        return True

    def drop_label(self, slug: str, number: int, name: str) -> bool:
        """Take one label off, in a call of its own. Whether it was on."""
        return self._delete_label(slug, number, name)

    def _issue_label_names(self, slug: str, number: int) -> set[str] | None:
        """Lowercased names on the issue, or None when they can't be read (a caller then can't tell what it added)."""
        try:
            got = self._call("GET", f"/repos/{slug}/issues/{number}/labels?per_page=100")
        except Exception:
            logger.warning("awaiting-evidence: couldn't read labels on %s#%s", slug, number, exc_info=True)
            return None
        if not isinstance(got, list) or len(got) >= 100:  # a full page may be cut: don't guess which names were already there
            return None
        return {str(x.get("name") or "").lower() for x in got if isinstance(x, dict)}

    def labels(self, slug: str, number: int, *, add: list[str], remove: list[str]) -> None:
        # Add and remove are separate calls. needs-human alone takes the PR out of the nightly selection
        # (run skips that label) even if awaiting-evidence is still on. If the remove then fails, undo the
        # add so a failed update leaves the PR selected and the next night can still post the handoff.
        # Only a name this call added: one a person put on during the validation must stay. When the labels couldn't be
        # read first, nobody knows which those are, so none comes off: the sweep-failed label keeps the PR selected.
        already = self._issue_label_names(slug, number) if add else set()
        added, answer = False, None
        try:
            if add:
                answer = pr_labels.add_labels(self, slug, number, add)
                added = True
            for name in remove:
                self._delete_label(slug, number, name)
        except Exception:
            if added and already is None:
                logger.warning("awaiting-evidence: not undoing labels on %s#%s: what it had before is unknown", slug, number)
            # not one a person put there during the validation: deleting it would drop their hold
            undo = [x for x in add if x.lower() not in already] if added and already is not None else []
            for name in undo:
                try:
                    self._delete_label(slug, number, name)
                except Exception:
                    logger.warning("awaiting-evidence: could not undo label %s on %s#%s",
                                   name, slug, number, exc_info=True)
            raise
        if add:  # outside the try: a definition that can't be corrected must not take the labels off again
            pr_labels.repair(self, slug, add, answer)

    def mark_ready(self, node_id: str) -> None:
        self._graphql("mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
                      "{ pullRequest { isDraft } } }", {"id": node_id})

    def mark_draft(self, node_id: str) -> None:
        self._graphql("mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
                      "{ pullRequest { isDraft } } }", {"id": node_id})

    def pr_state(self, slug: str, number: int) -> str:
        """``open``, ``closed`` or ``merged``; "" when GitHub's answer doesn't say. REST calls a merged PR closed."""
        meta = self._call("GET", f"/repos/{slug}/pulls/{int(number)}")
        if not isinstance(meta, dict):
            return ""
        return "merged" if meta.get("merged") else str(meta.get("state") or "")

    def pr_head(self, slug: str, number: int) -> str:
        """The PR's head commit now. An error when GitHub's answer has none."""
        return str(self._call("GET", f"/repos/{slug}/pulls/{int(number)}")["head"]["sha"])

    def close_pr(self, slug: str, number: int) -> None:
        self._call("PATCH", f"/repos/{slug}/pulls/{int(number)}", {"state": "closed"})
