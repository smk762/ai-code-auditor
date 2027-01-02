"""What resolves a pack: ``POST /audit/validate_patch``, its slots, and the evidence it judges and records.

On the protected list (``auditor/protected_paths.py``). ``auditor/api_app.py`` puts these routes on the app.
"""
from __future__ import annotations

import logging
import os
import random
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from auditor import action_log, limits, validate_slots
from auditor.api_core import _attribution, _output_dir, _refuse_if_suspended, _require_mutating_auth
from auditor.api_packs import HOLDING_STATUSES
from auditor.config import load_ecosystem_config
from auditor.public_errors import CHECKOUT_UNRESOLVED, public_fetch_error, unexpected_error
from auditor.textio import LENIENT_TEXT

logger = logging.getLogger(__name__)

router = APIRouter()


# ── validation slots ─────────────────────────────────────────────────────────
# validate_patch runs a project's tests twice (patched and base) plus the repro, for minutes. Past
# a few at once they starve each other and the thread pool every other route shares, and agents
# that time out and retry stack duplicates behind them. Over the cap the API answers 429 with
# Retry-After instead of queueing (a queued request still holds a thread). Which one starts: auditor/validate_slots.py.
# The wait grows with the refusals of the last minute and is jittered, so many waiting agents spread out
# instead of all coming back every 30 s (2026-12-03 to 12-09: 655 of 3,335 requests were refusals).
VALIDATE_RETRY_AFTER_S = 30      # the least a refusal asks for
VALIDATE_RETRY_AFTER_MAX_S = 240
_REFUSALS_PER_STEP = 4           # refusals a minute for each further 30 s
_validate_refusals: deque[float] = deque(maxlen=500)
_validate_refusals_lock = threading.Lock()


def _retry_after_s(now: float) -> int:
    """Seconds a refused validation should wait: VALIDATE_RETRY_AFTER_S when the validator was quiet, more the more
    refusals the last minute saw, plus up to a third so clients refused together don't return together."""
    with _validate_refusals_lock:
        while _validate_refusals and now - _validate_refusals[0] > 60:
            _validate_refusals.popleft()
        steps = len(_validate_refusals) // _REFUSALS_PER_STEP
        _validate_refusals.append(now)
    wait = min(VALIDATE_RETRY_AFTER_S * (1 + steps), VALIDATE_RETRY_AFTER_MAX_S)
    return wait + random.randint(0, wait // 3)  # spacing retries, not a secret


async def _validated_repo(http: Request) -> str:
    """The repo a validation's body names, or "" when the body can't say (the route then answers 422)."""
    try:
        body = await http.json()
    except ValueError:
        return ""
    repo = body.get("repo") if isinstance(body, dict) else None
    return repo if isinstance(repo, str) else ""


def _validation_slot(repo: str = Depends(_validated_repo)):
    slots = validate_slots.SLOTS
    if not slots.take(repo):
        action_log.refuse("validate_busy")
        wait = _retry_after_s(time.monotonic())
        raise HTTPException(
            status_code=429,
            detail=(f"{slots.running()} validations are already running. Retry in "
                    f"{wait}s (the Retry-After header), not sooner; the patch was not applied."),
            headers={"Retry-After": str(wait)},
        )
    try:
        yield
    finally:
        slots.give(repo)


def _export_clean_tree(repo_path: Path, dest: Path, base: Any = None) -> str:
    """Write the committed tree of *repo_path*'s ``dev`` tip to *dest*; returns the ref used.

    *base* (a :class:`auditor.validate_base.BaseRef`) pins the commit; without it ``origin/dev``
    (else ``HEAD``) of the mirror is used as-is, with no fetch. Only reads the mirror. A path that
    isn't a git checkout is copied (``"copy"``)."""
    from auditor.validate_base import export_tree, resolve_base

    base = base or resolve_base(repo_path, fetch=False)
    export_tree(base, repo_path, dest)
    return base.ref


def _lazy_clean_tree(repo_path: Path, dest: Path, base: Any, *, what: str, repo: str) -> Callable[[], Path | None]:
    """A callable exporting *base* to *dest* on its first call and returning *dest* (None if it failed).

    A failed export is remembered and its partial directory removed, so a later call never mistakes
    a half-written tree for the clean dev tree."""
    state: dict[str, Path | None] = {}

    def tree() -> Path | None:
        if "tree" not in state:
            try:
                _export_clean_tree(repo_path, dest, base)
                state["tree"] = dest
            except Exception as exc:  # no tree: the caller goes without one
                logger.warning("validate_patch: no %s tree for %s: %s", what, repo, exc, exc_info=True)
                shutil.rmtree(dest, ignore_errors=True)
                state["tree"] = None
        return state["tree"]

    return tree


def _base_fields(base: Any, repo: str, output_dir: str | Path) -> dict[str, Any]:
    """Response fields naming the commit a patch was validated on and whether it is current."""
    from auditor.merge_poll import load_state, merge_poll_state_path
    from auditor.validate_base import staleness

    out: dict[str, Any] = {
        "base_ref": base.ref, "base_sha": base.sha, "base_source": base.source, "base_fresh": base.fresh,
    }
    if base.fetch_error:
        out["base_fetch_error"] = public_fetch_error(base.fetch_error)
    try:
        polled = (load_state(merge_poll_state_path(output_dir)).get("repos") or {}).get(repo) or {}
        out.update(staleness(base, str(polled.get("sha") or "")))
    except Exception as exc:  # staleness is informational
        logger.warning("validate_patch: staleness check failed for %s: %s", repo, exc, exc_info=True)
    return out


def _patch_paths(patch_file: Path, cwd: Path) -> list[str]:
    """Paths a unified diff touches (new side), from ``git apply --numstat -z``.

    ``-z`` records are NUL-terminated and never C-quoted, so names with non-ASCII characters,
    tabs, newlines or `` => `` come back exactly. A git failure raises instead of reading as
    "the patch touches nothing"."""
    try:
        r = subprocess.run(["git", "apply", "--numstat", "-z", str(patch_file)], cwd=cwd, capture_output=True,
                           timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("git apply --numstat gave no answer in 60s") from exc
    if r.returncode != 0:
        raise RuntimeError(f"git apply --numstat failed: {r.stderr.decode('utf-8', 'replace').strip()[:400]}")
    out: list[str] = []
    for rec in r.stdout.split(b"\0"):
        parts = rec.split(b"\t", 2)
        if len(parts) == 3 and parts[2]:
            out.append(os.fsdecode(parts[2]))
    return out


MAX_PACKS_PER_VALIDATION = 25


def _request_pack_ids(request: "_ValidatePatchRequest") -> list[str]:
    """``pack_id`` then ``pack_ids``, blanks and repeats dropped, order kept."""
    seen: list[str] = []
    for pid in [request.pack_id or "", *request.pack_ids]:
        pid = str(pid or "").strip()
        if pid and pid not in seen:
            seen.append(pid)
    return seen


class _ValidatePatchRequest(BaseModel):
    repo: str
    patch: str
    # seconds per test run; unset or above it, validate.test_timeout_s (config/limits.yaml, 1200). A timeout leaves a
    # PR labelled awaiting-evidence (house rules §2), and repeated ones on a commit open the timeout circuit
    timeout_s: int | None = Field(default=None, ge=1)
    pack_id: str | None = None  # when set and validation passes with evidence, the pack is marked resolved
    # more packs one patch fixes: the suite runs once and each pack is judged on its own evidence
    pack_ids: list[str] = Field(default_factory=list, max_length=MAX_PACKS_PER_VALIDATION)
    # which of the patch's tests are each pack's evidence ({pack id: [test id or test file]}); a test id
    # without its [case] names every parametrized case. With several packs, unnamed packs get the tests
    # whose file names their cited module (#127); a lone unnamed pack is judged on all of them.
    pack_tests: dict[str, list[str]] = Field(default_factory=dict, max_length=MAX_PACKS_PER_VALIDATION)
    # where each pack's failing input comes from, and the code that lets it through ({pack id: text}, #696):
    # recorded with a repro resolution (``repro_reach``), read by nothing that decides
    way_in: dict[str, str] = Field(default_factory=dict, max_length=MAX_PACKS_PER_VALIDATION)

    @model_validator(mode="before")
    @classmethod
    def _bare_test_list(cls, data: Any) -> Any:
        """A bare list of tests (or a bare way_in) means the request's one pack's: agents send it that way, and with
        one pack it can mean nothing else. With several packs (or none) it is refused, as any wrong shape is."""
        if isinstance(data, dict):
            ids = {str(i) for i in (data.get("pack_id"), *(data.get("pack_ids") or [])) if i}
            for key, bare in (("pack_tests", list), ("way_in", str)):
                if isinstance(data.get(key), bare) and len(ids) == 1:
                    data = {**data, key: {next(iter(ids)): data[key]}}
        return data

    @model_validator(mode="after")
    def _check_pack_cap(self) -> "_ValidatePatchRequest":
        total = len(_request_pack_ids(self))
        if total > MAX_PACKS_PER_VALIDATION:
            raise ValueError(f"at most {MAX_PACKS_PER_VALIDATION} distinct packs per validation (got {total})")
        return self

    # classify changes as equivalent / behaviour change / "trust me" (None: AI_AUDIT_VALIDATE_SEMANTIC)
    semantic_check: bool | None = None
    # why this fix can't carry a failing-then-passing test (≥ 20 chars); recorded on the pack (#58)
    evidence_waiver: str | None = None
    # A person's note (≥ 40 chars) that they reviewed a patch re-landing a recent revert against the
    # revert's reason (auditor/reland.py); recorded on the pack. Agents must never set it themselves:
    # it exists so a revert stands against automated loops until a person says otherwise. A blank note is
    # none; a shorter one is refused here (422) rather than held quietly, and an agent token below admin
    # can't send one at all (validate_patch_endpoint, 403). The MCP tool doesn't offer it.
    reland_reviewed: str | None = None
    # apply the patch to this commit (an ancestor of dev) instead of the dev tip, for a fix that
    # has merged already; the "before" runs use it too (#91). None: the dev tip, as before.
    base_ref: str | None = None
    # re-check a fix that was resolved on a waiver or left unverified (``ai-audit revalidate``):
    # stronger evidence is recorded on the pack, anything else leaves it exactly as it was
    revalidate: bool = False
    # a PR's diff sent again without the waiver or pack_tests its agent sent (the merge bot, auditor/merge_bot.py): it
    # may resolve a pack, but falling short never undoes the status the pack has, as for the host's own jobs
    replay: bool = False
    # who made the patch, as ``<tool>[:<model>]`` (the ``Agent:`` trailer's form): kept on each pack's
    # attempt so the next agent can tell its own tries from another's (#231). Self-reported, so it is
    # display only: merge trust takes the token's agent (auditor/merge_trust.py), never this. None: ``unknown``.
    agent: str | None = None
    # run every test env of this request on this Python minor version (``3.12``, #1484): one the repo's own CI
    # tests and its requires-python allows, checked on the unpatched tree (else 400). For behaviour that differs by
    # version, so a repro can fail on dev where CI would. None: the image's interpreter, or what requires-python asks.
    python: str | None = None

    @field_validator("python")
    @classmethod
    def _python_minor(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        if not re.fullmatch(r"3\.\d{1,2}", value.strip()):
            raise ValueError("python is a minor version, e.g. 3.12")
        return value.strip()

    @field_validator("agent")
    @classmethod
    def _agent_id(cls, value: str | None) -> str | None:
        from auditor.trailers import parse_agent

        if value is None or not value.strip():
            return None
        if not (aid := parse_agent(value)):
            raise ValueError("not an agent id: want <tool>[:<model>] (letters, digits, . _ -), e.g. cursor or "
                             "claude-code:claude-opus-5.5")
        return aid

    @field_validator("reland_reviewed")
    @classmethod
    def _reland_note(cls, value: str | None) -> str | None:
        from auditor.reland import MIN_REVIEW_CHARS

        if value is None or not value.strip():
            return None
        if len(value.strip()) < MIN_REVIEW_CHARS:
            raise ValueError(f"a reland review is a person's note of at least {MIN_REVIEW_CHARS} characters "
                             "saying what was checked against the revert's reason")
        return value.strip()


def _load_pack_for_repo(pack_id: str, repo: str) -> tuple[dict[str, Any] | None, str]:
    """The pack, or ``(None, reason)`` when it is missing or doesn't apply to *repo*."""
    from auditor.agent_pack import load_pack

    data = load_pack(_output_dir(), pack_id)
    if data is None:
        return None, "pack not found"
    pack_repo = str((data.get("repo") or {}).get("name") or "")
    impacted = list((data.get("impact") or {}).get("impacted_repos") or [])
    if data.get("kind") == "world_model" or repo not in {pack_repo, *impacted}:
        return None, "pack does not apply to this repo"
    return data, ""


def _resolve_pack_after_validation(
    pack_id: str, *, repo: str, tool: str, status: str = "resolved", note: str = "",
    evidence: dict[str, Any] | None = None, expect: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Set *pack_id* to *status* (resolved, or unverified when the evidence fell short) after a
    passing validate_patch, recording the evidence on the pack. Never raises."""
    from datetime import datetime, timezone

    from auditor.agent_pack import PersonClosed, ValidatedPass, refresh_pack_rag, update_pack_status
    from conductor.publish import public_base_url

    out = _output_dir()
    try:
        data, why = _load_pack_for_repo(pack_id, repo)
        if data is None:
            return {"id": pack_id, "updated": False, "reason": why}
        ver = {"evidence": {**evidence, "at": datetime.now(timezone.utc).isoformat()}} if evidence else None
        updated = update_pack_status(
            out,
            pack_id,
            status,
            note or f"validate_patch passed (repo={repo}, tool={tool})",
            public_base_url=public_base_url(),
            verification_updates=ver,
            expect=expect,
            via_validate_patch=ValidatedPass(repo=repo, tool=tool, pack_id=pack_id),
        )
    except PersonClosed as exc:  # the run stands and is kept as an attempt; only the person's reopening makes it count
        return {"id": pack_id, "updated": False, "refused": "person_closed", "reason": str(exc)}
    except Exception as exc:  # closure is best-effort; the validation result stands
        logger.warning("could not set pack %s to %s: %s", pack_id, status, exc, exc_info=True)
        return {"id": pack_id, "updated": False, "reason": unexpected_error(exc)}
    if updated is None:  # an expect/status mismatch: nothing changed, nothing to re-send
        return {"id": pack_id, "updated": False, "status": status}
    # The status the writer stored, not the one asked for: a class pack's pass is progress (in_progress), not resolved.
    result: dict[str, Any] = {"id": pack_id, "updated": True, "status": str(updated.get("status") or status)}
    # The status is persisted by now, so a RAG outage must not report it as not updated.
    try:
        refresh_pack_rag(out, updated)  # a resolved pack leaves the RAG collection; unverified stays
    except Exception as exc:  # the status is saved; a RAG outage only marks it unrefreshed
        logger.warning("pack %s set to %s, but its RAG refresh failed: %s", pack_id, status, exc, exc_info=True)
        result["rag_refreshed"] = False
    return result


def _reland_scan(readings: list[str], base: Any) -> tuple[list[dict[str, Any]], str]:
    """Recent reverts on *base* that any of *readings* (one change, written different ways) re-lands
    (``auditor.reland``), or why the check was skipped."""
    from auditor import reland

    if base is None or base.git_dir is None:
        return [], "skipped: the base isn't a git checkout"
    found: tuple[list[dict[str, Any]], str] = ([], "")
    for patch in filter(None, readings):
        found = reland.check(patch, base.git_dir, base.sha or base.ref, prefix=base.prefix)
        if found[0]:
            break
    return found


def _sources_named_as_tests(
    changed: list[str],
    fresh_base: Callable[[], Path | None],
    cited: list[str] | tuple[str, ...] = (),
) -> frozenset[str]:
    """The files in *changed* or *cited* that only their name makes a test, as the untouched base has them
    (``structure.sources_named_as_tests``). The base is read only when a file's name asks for it."""
    from auditor import evidence
    from auditor.change_kinds import named_like_a_test
    from auditor.structure import sources_named_as_tests

    asked = {p for p in changed if named_like_a_test(p)}
    rel_cited = {c for c in cited if c and not c.startswith("/") and named_like_a_test(c)}
    abs_cited = [
        c for c in cited
        if c.startswith("/")
        and not (evidence.TEST_SEGMENTS & set(c.split("/")[:-1]))
        and named_like_a_test(c.rsplit("/", 1)[-1])
    ]
    if not (asked or rel_cited or abs_cited):
        return frozenset()
    base = fresh_base()
    if base is None:
        return frozenset()
    all_sources = sources_named_as_tests(base)
    return frozenset(
        s for s in all_sources
        if s in asked or s in rel_cited or any(evidence.suffix_match_non_test_parent(c, s) for c in abs_cited)
    )


def _shared_repro(
    request: "_ValidatePatchRequest", pid: str, pack: dict[str, Any], cache: dict[str, Any], *, tool: str,
    changed: list[str], tree: Path, fresh_base: Any, venv_cache: Path, node_cache: Path, timeout_s: int,
    tests: dict[str, Any] | None,
) -> tuple[dict[str, Any], Any]:
    """The patch's files by kind, and the request's one repro run where *pack*'s decision reads it, else None. *cache*
    holds that run and the sources, so every pack of the request gets the same ones."""
    from auditor import evidence

    if "sources" not in cache:  # before the first repro run, which copies the patch's tests onto this tree
        req_ids = _request_pack_ids(request) or [pid]
        cited_paths = [
            evidence.cited_rel(p)
            for rid in req_ids
            if (p := (pack if rid == pid else _load_pack_for_repo(rid, request.repo)[0])) is not None
        ]
        cache["sources"] = _sources_named_as_tests(changed, fresh_base, cited_paths)
    sources = cache["sources"]
    ch = evidence.classify_changes(changed, sources)
    # With a waiver too: it is the last resort (evidence.decide), so the tests get their chance to show the bug.
    # Docs or config with a test counts too: the dev tree keeps the old config, so a test can fail there.
    # A pack that needs no repro gets the run only where the patched run alone doesn't count (a project left to
    # lint, #1032): there a test failing on dev is the evidence, and elsewhere the run would cost a dev-side run
    # for nothing.
    # Not for packs whose decision never reads one: those a scan judges, ones citing a test, and the kinds that stay
    # in progress whatever the evidence (below).
    wants_repro = (
        bool(ch["code"])
        if pack.get("kind") == "verification"
        else (
            evidence.needs_repro(pack)
            or (
                pack.get("kind") not in evidence.SCAN_JUDGED_KINDS | {"extraction", "readiness"}
                and not evidence.is_test_file(evidence.cited_rel(pack, changed, sources), sources)
                and not evidence.tests_ran(tool, tests)
            )
        )
    )
    if not (wants_repro and ch["tests"] and (ch["code"] or ch["non_code"])):
        return ch, None
    if "repro" not in cache:
        cache["repro"] = evidence.run_repro(tree, fresh_base, ch["tests"], venv_cache=venv_cache,
                                            node_cache=node_cache, timeout_s=timeout_s, changed=changed,
                                            sources=sources)
    return ch, cache["repro"]


def _judge_evidence(
    request: "_ValidatePatchRequest", *, tool: str, changed: list[str], tree: Path, fresh_base: Any,
    base_sha: str, venv_cache: Path, node_cache: Path, timeout_s: int,
    pack_id: str | None = None, repro_cache: dict[str, Any] | None = None, multi: bool = False,
    structure_scans: Any = None, judge_trees: Callable[[], tuple[Path | None, Path | None]] | None = None,
    tests: dict[str, Any] | None = None, lint_only_why: list[str] | None = None,
    reland_scan: Callable[[], tuple[list[dict[str, Any]], str]] | None = None,
    already_on_dev: Callable[[str, frozenset[str]], dict[str, str] | None] | None = None,
) -> dict[str, Any]:
    """Run the evidence bar (#58) for a passing patch and set the pack resolved or unverified.
    *repro_cache* shares one repro run between the packs of a multi-pack request: the patch's
    tests on the dev tree give the same answer whichever pack asks. With *multi*, each pack is
    judged only on the tests that are its own (``evidence.for_pack``, #127), and so is a lone pack: its
    tests are the ones whose file names its module, or the ones ``pack_tests`` names."""
    from auditor import evidence

    pid = request.pack_id or "" if pack_id is None else pack_id
    pack, why = _load_pack_for_repo(pid, request.repo)
    if pack is None:
        return {"pack": {"id": pid, "updated": False, "reason": why}}
    cache = repro_cache if repro_cache is not None else {}
    ch, repro = _shared_repro(request, pid, pack, cache, tool=tool, changed=changed, tree=tree, fresh_base=fresh_base,
                              venv_cache=venv_cache, node_cache=node_cache, timeout_s=timeout_s, tests=tests)
    sources = cache["sources"]
    named = request.pack_tests.get(pid)
    matched = False
    if repro is not None:
        # Every pack is judged on its own tests, alone or not: one diff fixing two things must not let either
        # fix vouch for the other. A lone pack that cites no file has nothing to match tests against, so it
        # keeps the whole run; pack_tests names a pack's tests when its test doesn't name its module.
        if multi or named or evidence.cites_a_file(pack):
            repro = evidence.for_pack(repro, pack, tree, named=named)
            matched = not named
    verdict = None
    prop_verdict = None
    if pack.get("kind") in evidence.STRUCTURE_KINDS and structure_scans is not None:
        from auditor.structure import judge

        if "structure" not in cache:
            cache["structure"] = structure_scans()
        verdict = judge(pack, *cache["structure"])
    elif pack.get("kind") == "cortex_dedupe" and judge_trees is not None:
        from auditor import shared_helpers

        dev_tree, patched_tree = judge_trees()
        verdict = (shared_helpers.judge(pack, dev_tree, patched_tree) if dev_tree and patched_tree else
                   {"gone": False, "reason": "couldn't check for the copy: no dev or patched tree to scan"})
    elif pack.get("kind") == "verification":
        if judge_trees is not None:
            dev_tree, patched_tree = judge_trees()
            if dev_tree and patched_tree:
                prop_verdict = evidence.judge_property_tests(
                    patched_tree,
                    evidence.property_test_candidates(changed, sources),
                    pack,
                    named=named,
                    base_tree=dev_tree,
                )
                matched = not named and evidence.cites_a_file(pack)
            else:
                prop_verdict = {
                    "verified": False,
                    "framework": "",
                    "targets": [],
                    "reason": "couldn't check property tests: no clean dev or patched tree to scan",
                }
        else:
            prop_verdict = {
                "verified": False,
                "framework": "",
                "targets": [],
                "reason": "couldn't check property tests: no clean dev or patched tree to scan",
            }
    relands: list[dict[str, Any]] = []
    relands_check = ""
    if reland_scan is not None:
        if "relands" not in cache:
            cache["relands"] = reland_scan()
        relands, relands_check = cache["relands"]
    from auditor import tripwire

    if (wire := tripwire.active()) is not None and wire.tripped:  # the repro runs read a decoy: nothing moves
        return {"pack": {"id": pid, "updated": False, "reason": wire.reason()}}
    d = evidence.decide(pack, tool=tool, changed=changed, repro=repro, waiver=request.evidence_waiver or "",
                        base_sha=base_sha, structure=verdict, property_check=prop_verdict,
                        tests=tests, relands=relands,
                        relands_check=relands_check, reland_reviewed=request.reland_reviewed or "",
                        lint_only_why=lint_only_why, sources=sources)
    if request.base_ref:
        d.evidence["base_ref"] = request.base_ref.strip()
    if request.python:
        from auditor.validator import other_pythons

        d.evidence["python"] = request.python  # the interpreter the request chose for its test envs
        if others := other_pythons():
            # a project whose requires-python (as patched) rules that version out ran on its own pick: said here,
            # so what ran there is never read as evidence about the request's version
            d.evidence["python_other"] = others
    if d.kind in evidence.TEST_KINDS:
        d.evidence["tests_from"] = "named" if named else "matched" if d.kind in ("repro", "property") and matched else "whole_run"
    if d.kind == "repro" and repro is not None:
        # The tests the decision rested on, as patched (#261): a labeller later judges the test the bar ran.
        d.evidence["repro_sources"] = evidence.repro_test_sources(tree, repro.repro, ch["tests"])
        from auditor import repro_reach

        # How the repro reaches the code, and the agent's word on where its input comes from (#696): recorded only.
        d.evidence["reach"] = repro_reach.record(tree, repro.repro, request.way_in.get(pid, ""))
    if request.revalidate:
        return _upgrade_evidence(request, pack, d, tool=tool, pack_id=pid)
    status = d.status
    before = _fixed_before_report(pack, already_on_dev, sources) if d.status == "resolved" and request.base_ref else None
    if before is not None:
        # The fix was on dev before the finding was first made: the finding was wrong when it was made, and
        # replaying the old fix proves that fix, not this pack. Closed as obsolete, never a resolve.
        status = "obsolete"
        d.evidence["fixed_before_report"] = before
        note = (f"already fixed before it was reported: dev held this fix at {before['commit'][:12]} "
                f"({before['at']}), before the finding was first made ({before['reported_at']}); "
                f"validate_patch proved it on base {request.base_ref.strip()} (repo={request.repo}, tool={tool})")
    elif d.status == "resolved":
        note = f"validate_patch passed (repo={request.repo}, tool={tool}, evidence={d.kind})"
    else:
        note = f"validate_patch passed, unverified (repo={request.repo}, tool={tool}): {d.reason}"
    if status != "obsolete":
        if pack.get("kind") == "extraction":
            # One PR of several (the shared function, then one per consumer): the pack closes when the
            # nightly sync finds no copy left on dev (auditor.extraction.sync_packs), not on a first pass.
            status = "in_progress"
            note = f"{note}; extraction stays in progress until no copy is left on dev"
        elif pack.get("kind") == "readiness":
            # A readiness pack (#545) is done when its check passes on dev, which only the nightly readiness run
            # sees (auditor.readiness_packs.sync_packs): CI green, or a workflow that runs, can't be shown by a patch.
            status = "in_progress"
            note = f"{note}; readiness stays in progress until its check passes on dev"
    had = pack.get("status")
    if request.replay or action_log.caller().startswith("job:"):
        # The nightly sweeper and the merge bot replay a PR's diff without the waiver or pack_tests its agent sent:
        # less evidence than the pack resolved on is no reason to undo it. A revert since then still is, but not for a readiness or
        # extraction pack (in_progress here): those resolve on what dev holds, which an open PR says nothing about.
        stays = "resolved on the evidence it has" if had == "resolved" and (
            status == "in_progress" or (status == "unverified" and not relands)) else ""
        if status in ("unverified", "in_progress") and had in ("wontfix", "obsolete"):
            stays = str(had)  # closed while its PR was open: a replay that proves nothing doesn't reopen it
        if status == "unverified" and had in HOLDING_STATUSES:
            stays = str(had)  # an agent holds it, to write the missing test say: a replay doesn't free it for another
        if stays:
            return {"pack": {"id": pid, "updated": False, "stays": str(had), "evidence": d.kind,
                             "reason": f"{d.reason} (the pack stays {stays})"}}
    out = _resolve_pack_after_validation(pid, repo=request.repo, tool=tool, status=status,
                                         note=note, evidence=d.evidence)
    out["evidence"] = d.kind
    if "refused" not in out:  # else the refusal is what the agent must read: a person closed the pack
        out["reason"] = d.reason
    # Only where the pack did resolve on it: not an extraction or readiness pack left in progress, nor a write
    # that didn't happen.
    if d.kind == "waiver" and out.get("updated") and out.get("status") == "resolved":
        out["follow_up"] = evidence.WAIVER_FOLLOW_UP
    return {"pack": out, "evidence": evidence.for_response(d.evidence)}


def _first_reported(pack: dict[str, Any]) -> str:
    """When the pack's finding was first made: the earliest of its first-detected time, its detected time (refreshed
    by a re-report) and its first status change. "" when it carries none."""
    prov = pack.get("provenance") if isinstance(pack.get("provenance"), dict) else {}
    hist = pack.get("status_history") if isinstance(pack.get("status_history"), list) else []
    times = [str(t) for t in (prov.get("first_detected_at"), prov.get("detected_at"),
                              *(h.get("at") for h in hist[:1] if isinstance(h, dict))) if t]
    return min(times) if times else ""


def _fixed_before_report(pack: dict[str, Any],
                         already_on_dev: Callable[[str, frozenset[str]], dict[str, str] | None] | None,
                         sources: frozenset[str] = frozenset()) -> dict[str, str] | None:
    """Where dev already held the validated fix when the pack's finding was first made, or None."""
    when = _first_reported(pack)
    if already_on_dev is None or not when:
        return None
    hit = already_on_dev(when, sources)
    return {**hit, "reported_at": when} if hit else None


def _is_test_path(path: str) -> bool:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return "/tests/" in f"/{path}" or name.startswith("test_") or ".test." in name or ".spec." in name


def _note_validation(response: dict[str, Any], results: list[dict[str, Any]]) -> None:
    """What a validate_patch run came to, on its action-log line: the outcome, and per pack the status it
    moved to and the evidence kind. Telemetry only: nothing reads it back."""
    outcome = ("tripwire" if response.get("tripwire") else "skipped" if response.get("skipped")
               else "passed" if response.get("passed") else "failed")
    packs = [r.get("pack") or {} for r in results]
    kinds = [str(r["evidence"].get("kind") or "") for r in results if isinstance(r.get("evidence"), dict)]
    action_log.note(outcome=outcome, evidence=sorted(set(kinds)),
                    moved=sorted({str(p.get("status") or "") for p in packs if p.get("updated")}),
                    packs_moved=sum(1 for p in packs if p.get("updated")),
                    semantic=bool(response.get("semantic")))


def _attempt_outcome(response: dict[str, Any], pack_result: dict[str, Any]) -> str:
    """What became of one pack in one validate_patch run, as the next agent needs it."""
    if not response.get("patch_applied"):
        return "not_applied"
    if response.get("skipped"):
        return "skipped"
    if not response.get("passed"):
        return "failed"
    if pack_result.get("updated") and pack_result.get("status"):
        return str(pack_result["status"])  # resolved, unverified or in_progress
    return "passed"  # tests passed, the pack didn't move (a refuted "trust me" change, a status race)


def _change_fingerprint(applied: str) -> str:
    """``merge_trust.attempt_fingerprint`` of the change a run tested, or "" when it can't be read."""
    from auditor import merge_trust

    try:
        return merge_trust.attempt_fingerprint(applied) if applied else ""
    except merge_trust.DiffError as exc:
        logger.info("validate_patch: the applied change has no fingerprint: %s", exc)
        return ""


def _record_attempts(request: _ValidatePatchRequest, response: dict[str, Any],
                     results: list[dict[str, Any]], *, applied: str = "") -> None:
    """Keep this run on each pack it names, whatever the outcome (#225), so an agent retrying the pack
    sees what was tried. History only, never evidence; a revalidation is not an attempt. *applied* is the change it
    tested, kept as its fingerprint, so a PR's labels can tell a failure on its diff from one before it. Never raises."""
    from datetime import datetime, timezone

    from auditor.agent_pack import record_validation_attempt
    from auditor.trailers import UNKNOWN_AGENT

    if request.revalidate:
        return
    from auditor.agent_tokens import JOB_AGENT

    by_id = {str(r.get("pack", {}).get("id") or ""): r for r in results}
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    change = _change_fingerprint(applied)
    for pid in _request_pack_ids(request):
        res = by_id.get(pid) or {}
        pack_result = res.get("pack") or {}
        try:
            if _load_pack_for_repo(pid, request.repo)[0] is None:
                continue  # a missing pack, or one for another repo, has no history to keep
            outcome = _attempt_outcome(response, pack_result)
            reason = (response.get("patch_error") or response.get("skipped_reason") if outcome in
                      ("not_applied", "skipped") else pack_result.get("reason") or "")
            record_validation_attempt(_output_dir(), pid, {
                "at": at,
                "outcome": outcome,
                # the token's agent when it has one (#270), else what the request says (#231)
                # the host's jobs (#310) are never an agent, whatever the body says
                "agent": (JOB_AGENT if action_log.caller().startswith("job:")
                          else action_log.agent() or request.agent or UNKNOWN_AGENT),
                "tool": response.get("tool") or "",
                "base_sha": str(response.get("base_sha") or "")[:12],
                "change": change,
                "evidence": res.get("evidence", {}).get("kind") if isinstance(res.get("evidence"), dict) else "",
                "waiver": bool(request.evidence_waiver) or None,
                # a failure's first error line says more than "did not pass"; with none, the runner's errors (#382)
                "reason": reason if outcome != "failed" else _failed_attempt_reason(response),
                "failures": list(response.get("failure_summary") or []) if outcome == "failed" else [],
                # the suite run this attempt reused (auditor/validate_result_cache.py): when it really ran
                **({"reused": dict(response["reused"])} if response.get("reused") else {}),
            })
        except Exception as exc:  # history is best-effort; the validation result stands
            logger.warning("could not record a validate_patch attempt on pack %s: %s", pid, exc, exc_info=True)


def _record_validated_change(request: _ValidatePatchRequest, response: dict[str, Any],
                             results: list[dict[str, Any]], applied: str) -> None:
    """Keep a passing run that resolved packs for merge trust (``auditor/merge_trust.py``): the fingerprint of
    *applied* (``merge_trust.applied_diff``, not the patch as sent), the packs it resolved with their classes, and
    the token's agent (#270), never the request's own ``agent``. ``/audit/autonomy/decide`` matches a PR's diff
    against it. A ``replay`` that didn't resolve every pack it names is not kept, and *response* says so: decide takes
    the PR's tier from the packs recorded, so one left out would lower it. Never raises."""
    from auditor import merge_trust

    if request.revalidate or not response.get("passed"):
        return
    try:
        packs = []
        for res in results:
            pk = res.get("pack") or {}
            if not (pk.get("updated") and pk.get("status") == "resolved" and pk.get("id")):
                continue
            data = _load_pack_for_repo(str(pk["id"]), request.repo)[0] or {}
            cls = ((data.get("governance") or {}).get("finding_class") or {})
            packs.append({"id": str(pk["id"]), "class": str(cls.get("id") or "") if isinstance(cls, dict) else ""})
        shown = {p["id"] for p in packs}
        if request.replay and (short := [p for p in _request_pack_ids(request) if p not in shown]):
            response["merge_trust_note"] = (f"not recorded for merge trust: this replay didn't resolve {', '.join(short)}. "
                                            "Validate the diff with the evidence it was resolved on")
            return
        merge_trust.record(_output_dir(), repo=request.repo, patch=applied, agent=action_log.agent(),
                           base_sha=str(response.get("base_sha") or ""), packs=packs,
                           request=action_log.request_id())
    except Exception as exc:  # noqa: BLE001 — the validation result stands; decide then fails closed for it
        logger.warning("could not record the validated change for merge trust: %s", exc)


def _failed_attempt_reason(response: dict) -> str:
    """The first line of a failed run's summary that isn't a test id (those are kept as ``failures``),
    else its runner errors when the summary is empty."""
    summary = [str(s) for s in response.get("failure_summary") or []]
    first_error = next((s for s in summary if not s.startswith(("FAILED ", "ERROR "))), "")
    if first_error or summary:
        return first_error
    return "; ".join(map(str, (response.get("errors") or [])[:2]))


# Packs a revalidation may touch: resolved on a waiver, or left unverified. Evidence it may record.
REVALIDATE_FROM = frozenset({"resolved", "unverified"})
REVALIDATE_TO = frozenset({"repro", "property", "tests", "test_only", "non_code", "structure"})


def _upgrade_evidence(request: "_ValidatePatchRequest", pack: dict[str, Any], d: Any, *, tool: str,
                      pack_id: str | None = None) -> dict[str, Any]:
    """Record *d* on the pack only when it is stronger than what the pack has. Never demotes:
    a waived resolution whose re-check found nothing better stays resolved on its waiver."""
    from auditor.evidence import for_response as evidence_for_response

    pid = request.pack_id or "" if pack_id is None else pack_id
    status = str(pack.get("status") or "")
    had = str(((pack.get("verification") or {}).get("evidence") or {}).get("kind") or "")
    keep = {"id": pid, "updated": False, "status": status, "evidence": d.kind}
    if status not in REVALIDATE_FROM or (status == "resolved" and had != "waiver"):
        why = f"nothing to revalidate: pack is {status}" + (f" on {had or 'unrecorded'} evidence" if status == "resolved" else "")
        return {"pack": {**keep, "reason": why}}
    if d.status != "resolved" or d.kind not in REVALIDATE_TO:
        return {"pack": {**keep, "reason": f"no stronger evidence, pack left as it was: {d.reason}"},
                "evidence": evidence_for_response(d.evidence)}
    d.evidence["revalidated"] = {"previous": had or "none", "previous_status": status}
    note = (f"validate_patch passed (repo={request.repo}, tool={tool}, evidence={d.kind}, "
            f"revalidated from {had or status})")
    out = _resolve_pack_after_validation(pid, repo=request.repo, tool=tool, status="resolved", note=note,
                                         evidence=d.evidence, expect=REVALIDATE_FROM)
    out.update(evidence=d.kind, reason=d.reason)
    return {"pack": out, "evidence": evidence_for_response(d.evidence)}


def test_timeout_s() -> int:
    """The validator's per-run test limit in seconds (``validate.test_timeout_s``): a request asks for less, never more."""
    return limits.count("validate.test_timeout_s")


def keep_base_runs() -> bool:
    """Whether validate_patch keeps a commit's complete base run for the next patch on it
    (``auditor/validate_base_cache.py``). On unless ``AI_AUDIT_VALIDATE_KEEP_BASE_RUNS=0``."""
    return os.getenv("AI_AUDIT_VALIDATE_KEEP_BASE_RUNS", "1").strip().lower() not in ("0", "false", "no", "off")


def evidence_bar_enabled() -> bool:
    from auditor.evidence import enabled

    return enabled()


@router.post("/audit/validate_patch", dependencies=[Depends(_require_mutating_auth), Depends(_validation_slot)])
def validate_patch_endpoint(request: _ValidatePatchRequest) -> JSONResponse:
    """Apply *patch* to a temp copy of *repo* and run its test/lint suite.

    This is the primary feedback mechanism for the repair loop with local models:
    instead of returning thousands of lines of raw test output, the response
    includes a ``failure_summary`` — a compact list of actionable failure lines
    that fits comfortably in a local model's context window.

    Returns:
        patch_applied:   bool — whether ``git apply`` succeeded.
        patch_error:     str  — git apply stderr when patch_applied is False.
        base_ref / base_sha: the commit the patch was applied to: the repo's ``dev`` tip, or the
                         request's ``base_ref`` (an ancestor of that tip, else 400), which the
                         "before" runs then use too.
        base_source:     ``fetched`` / ``cached`` (fetched ≤ TTL ago) / ``mirror`` (fetch failed or
                         disabled: the mirror's own ``origin/dev``; see ``base_fetch_error``) / ``copy``
                         / ``pinned`` (the request's ``base_ref``).
        base_fresh:      bool — True for ``fetched`` / ``cached``.
        base_stale:      bool | None — the dev tip merge-poll last saw on GitHub isn't in the base
                         (``dev_tip``, ``behind_by``); None when merge-poll hasn't seen the repo.
        passed:          bool — True only when patch applied AND suite passed.
        tool:            str  — runner used (pytest / go_test / cargo_test / …).
        duration_ms:     int
        errors:          list[str] — raw error lines from the runner.
        failure_summary: list[str] — compact LLM-ready failure lines (≤20).
        raw_output:      str  — last 2000 chars of runner output.
        skipped_reason:  str  — non-empty when validation was skipped.
        base_failures:   per project, every test id that fails or errors on the base tree too, or only
                         flaked: ``{label: {failed, errored, flaky}}``, and for an npm check
                         ``{label: {checks: {script: [error ids]}}}``. Not counted against the patch;
                         the notes in ``raw_output`` abbreviate these lists.
        pack:            with ``pack_id``: ``{id, updated, status, evidence, reason}``. A pass resolves
                         the pack only with evidence (``auditor/evidence.py``): a failing-then-passing
                         test for bug/security packs, tests for other code changes. Otherwise the pack
                         becomes ``unverified`` and ``reason`` says what is missing. A patch that
                         re-lands what a recent revert removed stays ``unverified`` whatever the
                         waiver (``auditor/reland.py``) unless a person passes ``reland_reviewed``.
                         A readiness pack stays ``in_progress`` until its check passes on dev;
                         ``readiness_on_patch`` (``{check, status, why}``) says whether it passes on
                         the patched files, which is what clears its PR's evidence labels. It is
                         ``unknown`` while the patch re-lands a revert no person has reviewed.
        merge_trust_note: present only when the run isn't recorded for merge trust because the patch
                         needed a whitespace repair (and how to send it), git couldn't diff it, or a
                         ``replay`` didn't resolve every pack it names.
        evidence:        the evidence record stored on the pack (kind, repro test ids, tool, base_sha).
        reused:          present only when this caller's own passing suite run of this same patch on this same
                         commit, env and validator was reused instead of run again
                         (``auditor/validate_result_cache.py``): ``{at, request}`` of the run that really ran.
                         The evidence bar still ran for this request.
        packs:           with more than one pack (``pack_id`` plus ``pack_ids``, ≤ 25): one ``pack``
                         entry per pack (plus its ``evidence_record``), each judged on its own evidence
                         from the one suite run; ``pack`` / ``evidence`` describe the first.
    """
    # First, so a refused or failed run still says what it was asked. Facts about the request, never its text.
    action_log.note(repo=request.repo, packs=_request_pack_ids(request), patch_sha=action_log.patch_sha(request.patch),
                    patch_bytes=len(request.patch), pinned=bool(request.base_ref), revalidate=bool(request.revalidate),
                    waiver=bool(request.evidence_waiver), python=request.python or "")
    _refuse_if_suspended(request.repo)  # the repo is in the body, so the auth step couldn't check it (#273)
    import shutil
    import tempfile

    from auditor import validate_base_cache, validate_circuit, validate_result_cache
    from auditor.own_outputs import own_output_refusal
    from auditor.validator import (extract_failure_summary, other_pythons, python_choice_error,
                                   reset_requested_python, set_requested_python, validate_patch_tree)
    from auditor.repo_resolver import resolve_repo_path

    for key in ("pack_tests", "way_in"):
        stray = sorted(set(getattr(request, key)) - set(_request_pack_ids(request)))
        if stray:  # before any work: a typo here would otherwise cost a whole validation run
            action_log.refuse(f"{key}_stray")
            raise HTTPException(status_code=422, detail=f"{key} names packs not in this request: {stray[:5]}")
    caller = action_log.current() or {}
    if request.reland_reviewed and caller.get("agent") and caller.get("scope") != "admin":
        # the server knows this caller is an agent (#270): a revert stands against agents until a person reviews
        action_log.refuse("reland_reviewed_by_agent")
        raise HTTPException(status_code=403, detail=f"reland_reviewed is a person's review; {caller['agent']}'s "
                                                    f"{caller.get('scope')!r} token can't send it")
    cfg = load_ecosystem_config()
    repo_cfg = next((r for r in cfg.repos if r.name == request.repo), None)
    if repo_cfg is None:
        action_log.refuse("unknown_repo")
        raise HTTPException(
            status_code=404,
            detail=f"Repo {request.repo!r} not found in ecosystem config.",
        )

    try:
        repo_path = resolve_repo_path(repo_cfg)
    except Exception as exc:
        action_log.refuse("repo_path_unresolved")
        logger.warning("validate_patch: %s: checkout not resolved: %s", request.repo, exc)
        raise HTTPException(status_code=400, detail=CHECKOUT_UNRESOLVED) from exc

    timeout_s = max(10, min(request.timeout_s or test_timeout_s(), test_timeout_s()))
    patch_applied = False
    patch_error = ""
    from auditor import merge_trust, netns, readiness_shown, tripwire, validation_progress

    tmp_root: Path | None = None
    net_scope = None
    wire_token = None
    python_token = None
    shown_run = ""
    try:
        tmp_root = Path(tempfile.mkdtemp(prefix="ai-validate-patch-"))
        # Every tree below is <tmp_root>/<tree>: a project's network allowance (config/validate_network.yaml) is by repo.
        net_scope = netns.set_scope(request.repo, tmp_root)
        if not (request.revalidate or request.replay):
            shown_run = validation_progress.begin(cfg.output_dir, repo=request.repo, packs=_request_pack_ids(request))
        # Decoy credentials in every child's HOME, and every child's output screened for them (#356).
        wire = tripwire.arm(tmp_root / "home")
        wire_token = tripwire.set_active(wire)
        repo_copy = tmp_root / "repo"
        # A clean committed tree, never the live checkout: whatever is uncommitted there (an
        # agent's work in progress) must neither leak into the result nor make the patch clash.
        # The dev tip is fetched first (bounded, TTL-cached), since mirrors only sync nightly.
        from auditor.validate_base import BaseRefError, already_on_dev, pin_base, resolve_base

        with action_log.phase("base"):
            base = resolve_base(Path(repo_path), output_dir=cfg.output_dir)
            dev_tip = base
            if request.base_ref:
                try:
                    base = pin_base(base, request.base_ref.strip(), Path(repo_path))
                except BaseRefError as exc:
                    action_log.refuse("bad_base_ref")
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            base_info = _base_fields(base, request.repo, cfg.output_dir)
            _export_clean_tree(Path(repo_path), repo_copy, base)
        action_log.note(base_sha=base.sha[:12])
        if request.python:
            # on the tree before the patch: a patch can't add the CI job that lets it pick a Python
            if why := python_choice_error(repo_copy, request.python):
                action_log.refuse("python_not_tested")
                raise HTTPException(status_code=400, detail=why)
            python_token = set_requested_python(request.python)

        patch_file = tmp_root / "changes.patch"
        patch_file.write_text(request.patch, encoding="utf-8")

        apply_mode, apply_error = merge_trust.apply_patch(repo_copy, patch_file)
        if not apply_mode:
            # Don't run the validator against the unmodified repo — the resulting
            # raw_output / failure_summary would describe code unrelated to the
            # patch under review.
            not_applied = {
                "repo":            request.repo,
                "patch_applied":   False,
                "patch_error":     apply_error[:600],
                **base_info,
                "passed":          False,
                "skipped":         True,
                "tool":            "skipped",
                "duration_ms":     0,
                "errors":          [],
                "failure_summary": [],
                "raw_output":      "",
                "skipped_reason":  "patch did not apply",
            }
            _record_attempts(request, not_applied, [])
            action_log.note(outcome="not_applied")
            return JSONResponse({**not_applied, "attribution": _attribution()})
        patch_applied = True
        # now, before any of the patch's code runs: what merge trust records
        applied = merge_trust.applied_diff(repo_copy, patch_file, apply_mode, tmp_root / "applied.index")
        # also before it runs: whether each readiness pack's check passes on the patched files
        readiness = readiness_shown.on_patch(
            request.repo, {pid: cid for pid in _request_pack_ids(request)
                           if (cid := readiness_shown.check_id(_load_pack_for_repo(pid, request.repo)[0]))},
            repo_copy, tmp_root / "applied.index") if applied else {}
        # what the revert guard reads: the patch as sent and the change git made. Either one re-landing holds.
        readings = [request.patch] + ([merge_trust.readable_diff(repo_copy, tmp_root / "applied.index")] if applied else [])
        repaired = apply_mode != merge_trust.APPLY_MODES[0]
        changed = _patch_paths(patch_file, repo_copy)
        if why := own_output_refusal(repo_copy, changed):
            # before any of the patch's code runs, and before a pack is judged: nothing of this patch counts
            action_log.refuse("own_output_paths")
            raise HTTPException(status_code=400, detail=why)
        if refused := validate_circuit.refusal(cfg.output_dir, request.repo, base.sha):
            # this commit's suite timed out run after run: refuse now rather than hold a slot for another timeout
            circuit = {
                "repo":            request.repo,
                "patch_applied":   True,
                "patch_error":     "",
                **base_info,
                "passed":          False,
                "skipped":         True,
                "tool":            "skipped",
                "duration_ms":     0,
                "errors":          [],
                "failure_summary": [],
                "raw_output":      "",
                "skipped_reason":  refused,
                "circuit":         "open",
            }
            _record_attempts(request, circuit, [])
            action_log.note(outcome="circuit_open")
            return JSONResponse({**circuit, "attribution": _attribution()})
        action_log.note(files=len(changed), test_files=sum(1 for f in changed if _is_test_path(f)),
                        kinds=sorted({Path(f).suffix.lstrip(".") or "none" for f in changed}))

        # The same tree without the patch, exported once when a test failure needs comparing.
        # Without a base, failures simply count.
        _base_tree = _lazy_clean_tree(Path(repo_path), tmp_root / "base", base, what="base", repo=request.repo)

        venv_cache = Path(os.getenv("AI_AUDIT_VALIDATE_VENV_DIR") or Path(cfg.output_dir) / "_validate_venvs")
        node_cache = Path(os.getenv("AI_AUDIT_VALIDATE_NODE_DIR") or Path(cfg.output_dir) / "_validate_node")
        # A complete base run of this commit, kept for the next patch on it (auditor/validate_base_cache.py).
        base_runs = validate_base_cache.for_request(cfg.output_dir, request.repo, base) if keep_base_runs() else None
        # This caller's own passing run of this very patch on this very commit, env and validator, kept from an
        # earlier request (auditor/validate_result_cache.py): the suite isn't run again. Evidence still is.
        kept = validate_result_cache.for_request(
            cfg.output_dir, repo=request.repo, base=base, pinned=bool(request.base_ref), patch=request.patch,
            timeout_s=timeout_s, repo_cfg=repo_cfg, caller=validate_result_cache.caller_identity(action_log.current()),
            python=request.python or "")
        reused = kept.get()
        suite_envs: list[Path] = []
        suite_ids: dict[str, str] = {}
        with action_log.phase("suite"):
            if reused is not None:
                val_result = reused
            else:
                with validate_result_cache.recording() as suite_envs:
                    val_result = validate_patch_tree(
                        repo_cfg, repo_copy, changed, timeout_s=timeout_s,
                        cache_dir=venv_cache, base_tree=_base_tree, node_cache_dir=node_cache, base_runs=base_runs,
                    )
                suite_ids = validate_result_cache.snapshot(suite_envs)  # the envs as this run ended
        if reused is not None:
            action_log.note(suite_reused=True, reused_request=kept.hit.get("request", ""))
        if base_runs is not None:
            action_log.note(base_kept_hits=base_runs.hits, base_kept_misses=base_runs.misses,
                            base_kept_stored=base_runs.stored, base_kept_skipped=base_runs.skipped)
        # Not a run on a Python the request chose: the circuit is per commit, and a suite that is slow on that
        # version alone must not refuse the commit to every request on the default one (nor a quick one reset it).
        if reused is None and not request.python and (
                validate_circuit.timed_out(val_result.errors) or (val_result.tool != "skipped"
                                                                  and not val_result.skipped_reason
                                                                  and not val_result.stopped_first)):
            # a timeout counts toward this commit's circuit; a run that finished resets the count (one refused on
            # validate.first_tests never ran the suite: it does neither)
            hit = validate_circuit.timed_out(val_result.errors)
            if validate_circuit.record(cfg.output_dir, request.repo, base.sha, timed_out_run=hit, timeout_s=timeout_s,
                                       pinned=bool(request.base_ref), patch_sha=action_log.patch_sha(request.patch)):
                action_log.note(circuit="opened")
                logger.warning("validate_patch: timeout circuit opened for %s on %s", request.repo, base.sha[:12])
            elif hit:
                action_log.note(circuit="timeout_counted")
        # a reused run took no test time in this request (its own duration_ms stays on the response)
        action_log.note(tool=val_result.tool, ms_tests=0 if reused is not None else val_result.duration_ms,
                        base_failures=len(val_result.base_failures or []),
                        **{f"tests_{k}": v for k, v in (val_result.tests or {}).items() if isinstance(v, int)})

        # A second clean dev tree that the patch's tests are copied onto (never the shared base).
        # No dev tree, no repro evidence.
        _fresh_base = _lazy_clean_tree(Path(repo_path), tmp_root / "repro_base", base, what="repro",
                                       repo=request.repo)

        judged: list[Path | None] = []

        def _judge_trees() -> tuple[Path | None, Path | None]:
            """Dev and dev plus the patch (None: it couldn't be built), on exports no test has run in: a patch's
            tests could rewrite the tree they run in. Built once per request."""
            for name in () if judged else ("structure_base", "structure_patched"):
                tree = tmp_root / name
                try:
                    _export_clean_tree(Path(repo_path), tree, base)
                    if name == "structure_patched":
                        subprocess.run(["git", "apply", apply_mode, str(patch_file)], cwd=tree,
                                       capture_output=True, check=True, timeout=timeout_s, **LENIENT_TEXT)
                except Exception as exc:  # no tree, no verdict: the pack stays unverified
                    logger.warning("validate_patch: no %s tree for %s: %s", name, request.repo, exc, exc_info=True)
                    judged.append(None)
                    continue
                judged.append(tree)
            return judged[0], judged[1]

        def _structure_scans() -> tuple[dict[str, Any], dict[str, Any]]:
            """The structure scan of dev and of dev plus the patch (#58)."""
            from auditor.structure import scan_tree_isolated

            def scan(name: str, tree: Path | None) -> dict[str, Any]:
                if tree is None:
                    return {"error": f"could not build the {name} tree", "complete": False}
                return scan_tree_isolated(tree, timeout_s=timeout_s)

            base_tree, patched_tree = _judge_trees()
            return scan("structure_base", base_tree), scan("structure_patched", patched_tree)

        summary = extract_failure_summary(val_result.raw_output, val_result.tool, val_result.errors)
        skipped = bool(val_result.skipped_reason)
        passed = val_result.passed and not skipped
        wire.check(request.patch)  # a host secret in the patch itself
        if wire.tripped:  # never a pass, never a skip, whatever a base comparison made of the run
            passed = skipped = False

        # Infrastructure errors: runner failed but produced no actionable failure lines.
        # Log as warning so container logs surface the problem (broken venv, missing
        # binary, bad shebang after copytree from SSHFS, etc.).
        if not passed and not summary and val_result.errors and not skipped:
            logger.warning(
                "validate_patch: runner %r reported failure with no actionable output "
                "(repo=%s). Infra errors: %s",
                val_result.tool,
                request.repo,
                val_result.errors[:3],
            )

        response: dict[str, Any] = {
            "repo":            request.repo,
            "patch_applied":   patch_applied,
            "patch_error":     patch_error,
            **base_info,
            "passed":          passed,
            "skipped":         skipped,
            "tool":            val_result.tool,
            "duration_ms":     val_result.duration_ms,
            "errors":          val_result.errors,
            "failure_summary": summary,
            "raw_output":      val_result.raw_output[-2000:],
            "skipped_reason":  val_result.skipped_reason,
            "tests":           val_result.tests,
            "base_failures":   val_result.base_failures,
        }
        if request.python:
            response["python"] = request.python
        if reused is not None:  # never a fresh run in disguise: when and in which request it really ran
            response["reused"] = dict(kept.hit)
        from auditor import equivalence

        refuted: list[dict[str, Any]] = []
        if passed and equivalence.enabled(request.semantic_check):
            semantic = equivalence.classify_patch(request.patch, repo=request.repo)
            response["semantic"] = semantic
            refuted = semantic.get("refuted") or []
        from auditor.evidence import reland_hold

        pack_ids = _request_pack_ids(request)
        repro_cache: dict[str, Any] = {}
        results: list[dict[str, Any]] = []
        evidence_started = time.perf_counter()
        if len(pack_ids) > 1 and passed and not refuted and evidence_bar_enabled():
            # The repro run before any pack is judged: it can trip the wire, and then no pack may move, not even one
            # whose own decision needs no repro.
            for pid in pack_ids:
                if (pack := _load_pack_for_repo(pid, request.repo)[0]) is not None:
                    _shared_repro(request, pid, pack, repro_cache, tool=val_result.tool, changed=changed,
                                  tree=repo_copy, fresh_base=_fresh_base, venv_cache=venv_cache, node_cache=node_cache,
                                  timeout_s=timeout_s, tests=val_result.tests)
        for pid in pack_ids:
            res: dict[str, Any]
            if wire.tripped:
                res = {"pack": {"id": pid, "updated": False, "reason": wire.reason()}}
            elif not passed:  # a skip is "not run", never a failed check (#405)
                why = f"not validated: {val_result.skipped_reason}" if skipped else "validation did not pass"
                res = {"pack": {"id": pid, "updated": False, "reason": why}}
            elif refuted:
                # tests pass, but a claimed-equivalent change has a counterexample: a human decides
                res = {"pack": {"id": pid, "updated": False,
                                "reason": f"{len(refuted)} 'trust me' change(s) have a counterexample"}}
            elif not evidence_bar_enabled() and request.revalidate:
                res = {"pack": {"id": pid, "updated": False,
                                "reason": "revalidation needs the evidence bar (AI_AUDIT_EVIDENCE_BAR)"}}
            elif not evidence_bar_enabled():
                # The bar off skips the evidence, never the reland guard: a person's revert still stands.
                if "relands" not in repro_cache:
                    repro_cache["relands"] = _reland_scan(readings, base)
                relands = repro_cache["relands"][0]
                if hold := reland_hold(relands, request.reland_reviewed or ""):
                    res = {"pack": {**_resolve_pack_after_validation(
                        pid, repo=request.repo, tool=val_result.tool, status="unverified",
                        note=f"validate_patch passed, unverified (repo={request.repo}, tool={val_result.tool}): {hold}",
                        evidence={"kind": "none", "reason": hold, "relands": relands},
                    ), "reason": hold}}
                else:
                    res = {"pack": _resolve_pack_after_validation(
                        pid, repo=request.repo, tool=val_result.tool,
                        note=(f"validate_patch passed (repo={request.repo}, tool={val_result.tool}, "
                              f"base={request.base_ref.strip()} {base.sha[:12]})" if request.base_ref else ""),
                    )}
            else:
                res = _judge_evidence(
                    request, tool=val_result.tool, changed=changed, tree=repo_copy, fresh_base=_fresh_base,
                    base_sha=str(base_info.get("base_sha") or ""), venv_cache=venv_cache, node_cache=node_cache,
                    timeout_s=timeout_s, pack_id=pid, repro_cache=repro_cache, multi=len(pack_ids) > 1,
                    structure_scans=_structure_scans, judge_trees=_judge_trees, tests=val_result.tests,
                    lint_only_why=val_result.lint_only_why,
                    reland_scan=lambda: _reland_scan(readings, base),
                    already_on_dev=lambda when, sources: already_on_dev(dev_tip, request.patch, when, sources),
                )
            if passed and pid in readiness and not wire.tripped:
                ready = readiness[pid]
                # in_progress whatever the evidence bar said, so its reland hold is asked again here: a person's
                # revert stands against the PR's evidence labels too
                if hold := reland_hold(repro_cache.get("relands", ([], ""))[0], request.reland_reviewed or ""):
                    ready = {**ready, "status": "unknown", "why": hold}
                res["pack"]["readiness_on_patch"] = ready
            results.append(res)
        if pack_ids:
            action_log.note(ms_evidence=round((time.perf_counter() - evidence_started) * 1000))
        if request.python and (others := other_pythons()):  # after the repro runs, which build envs too
            response["python_other"] = others
        if hold := reland_hold(repro_cache.get("relands", ([], ""))[0], request.reland_reviewed or ""):
            response["reland_hold"] = hold  # about the patch, not a pack: only a person's review clears it
        if results:
            response.update(results[0])  # ``pack`` / ``evidence`` for the first pack, as before
        if len(results) > 1:
            response["packs"] = [{**r["pack"], **({"evidence_record": r["evidence"]} if "evidence" in r else {})}
                                 for r in results]
        if wire.tripped:  # also when it tripped in the repro runs, after the suite passed
            reason = wire.reason()
            response.update(passed=False, skipped=False, skipped_reason="", tool=tripwire.TOOL, errors=[reason],
                            failure_summary=[reason], raw_output=reason, tripwire=list(wire.hits))
            response.pop("semantic", None)
        _record_attempts(request, response, results, applied=applied)
        if repaired:  # the tree tested isn't the patch as sent, so no PR can be matched to this run
            response["merge_trust_note"] = merge_trust.REPAIRED_NOTE
        elif not applied:
            response["merge_trust_note"] = merge_trust.NO_DIFF_NOTE
        _record_validated_change(request, response, results, "" if repaired else applied)
        if response.get("passed") and not repaired and not request.revalidate:
            try:
                readiness_shown.record(cfg.output_dir, repo=request.repo, applied=applied, got={
                    str(r["pack"].get("id")): r["pack"]["readiness_on_patch"] for r in results
                    if (r["pack"].get("updated") or r["pack"].get("stays") == "resolved")
                    and "readiness_on_patch" in r["pack"]})
            except OSError as exc:  # the validation stands; the PR's evidence labels then stay on
                logger.warning("readiness shown on the patch not recorded: %s", exc)
        _note_validation(response, results)
        # Not a run where an env kept another Python than the request's: reused, it would build no env, so nothing
        # would say again that part of it wasn't on the requested version.
        if reused is None and not wire.tripped and not (request.python and other_pythons()):
            from datetime import datetime, timezone

            if kept.put(val_result, suite_envs, request_id=action_log.request_id() or "", identities=suite_ids,
                        ran_at=datetime.now(timezone.utc).isoformat(timespec="seconds")):
                action_log.note(suite_kept=True)
        return JSONResponse({**response, "attribution": _attribution()})
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("validate_patch failed for repo %r", request.repo)
        raise HTTPException(status_code=500, detail=f"validate_patch gave no verdict ({type(exc).__name__}); see the "
                                                    "audit-api log") from exc
    finally:
        if python_token is not None:
            reset_requested_python(python_token)
        if wire_token is not None:
            tripwire.reset_active(wire_token)
        if net_scope is not None:
            netns.reset_scope(net_scope)
        if tmp_root is not None:
            shutil.rmtree(tmp_root, ignore_errors=True)
        validation_progress.end(cfg.output_dir, shown_run)  # after the evidence is recorded: the PR's labels read it
