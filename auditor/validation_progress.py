"""``validation-in-progress``: a PR that lacks evidence shows that a validate_patch run is on it (owner, 2027-01-01).

Without it, ``needs-evidence`` reads the same whether nobody is on it or the run that settles it ends in a minute.
While a run names one of an open PR's packs and the PR ``needs-evidence``, the PR carries the label and is a draft.
When no such run is left, whatever the result, its evidence labels are worked out again (off when the run proved this
exact diff, else they say what is missing), it is made ready again if it was ready before, and the label comes off
last. Every other label stays. A PR that was a draft of its own accord is labelled too, and stays a draft.

``POST /audit/validate_patch`` calls :func:`begin` once it takes a run and :func:`end` when it is over; GitHub is
written from one background thread: a validation never fails with it, and waits only at its end, :data:`END_WAIT_S` at
most, so the agent that asks to merge next doesn't find its PR still a draft. :func:`sweep`, in the
five-minute ``ai-audit pr-state`` pass, does the same for what those missed: a PR opened or pushed during a run, a
GitHub error, and a run the API's restart cut (:func:`forget_runs`, at startup).

Left alone: a person's own PR, one a session works (its label or its lease; one marked before the lease is unmarked once
the lease ends), one a person took (``human-only``) or approved for the landing queue, which merges no draft, and one
that waits for another PR (``auditor/waiting_pr.py`` gives a draft to a person). ``revalidate`` and ``replay`` runs mark nothing: the first is about merged fixes, the
second comes from the merge bot, which merges right after.

``validating_prs.json`` in the output dir: ``{runs: {id: {repo, packs, until}}, prs: {url: {..., ready, drafted}}}``,
where ``ready`` is what the PR was before and ``drafted`` whether it was made a draft since. ``AI_AUDIT_VALIDATION_LABEL=0``
stops new marks; those on still come off.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import merge_trust, pr_labeller, pr_labels
from auditor.fsutil import atomic_write_text
from auditor.pr_lease import leases, locked

logger = logging.getLogger(__name__)

NAME = "validating_prs.json"
SYNC = "validating_prs.sync"  # one writer of these PRs at a time, the API's thread or the host's pass
RUN_S = 3 * 3600  # longer than any run: one that never ended stops counting
END_WAIT_S = 20
LEFT_ALONE = frozenset({*pr_labels.IN_PROGRESS, pr_labels.HUMAN_ONLY, pr_labels.APPROVED_TO_LAND,
                        pr_labels.WAITING_FOR_PR})

_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="validation-label")  # one: a start before its end


def enabled() -> bool:
    off = os.getenv("AI_AUDIT_VALIDATION_LABEL", "1").strip().lower() in ("0", "false", "no", "off")
    return not off and pr_labels.enabled()


# ── what is running ──────────────────────────────────────────────────────────

def _read(out: Path) -> dict[str, dict[str, Any]]:
    try:
        got = json.loads((out / NAME).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):  # lost: a marked PR is still found by its label (``_give_back_ready``)
        got = {}
    got = got if isinstance(got, dict) else {}
    return {k: {str(i): r for i, r in (got.get(k) or {}).items() if isinstance(r, dict)}
            if isinstance(got.get(k), dict) else {} for k in ("runs", "prs")}


@contextmanager
def _state(out: Path) -> Iterator[dict[str, dict[str, Any]]]:
    """The file's content, written back if the block changed it."""
    with locked(out / NAME):
        state = _read(out)
        before = json.dumps(state, sort_keys=True)
        yield state
        if json.dumps(state, sort_keys=True) != before:
            atomic_write_text(out / NAME, json.dumps(state, indent=1, sort_keys=True))


def _validating(out: Path, repo: str, packs: Iterable[str]) -> bool:
    """Whether a live run on *repo* names one of *packs*."""
    now, want = datetime.now(UTC), set(packs)
    for r in _read(out)["runs"].values():
        if r.get("repo") != repo or not (want & set(r.get("packs") or [])):
            continue
        raw = r.get("until")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if until > now:
            return True
    return False


def begin(output_dir: str | Path, *, repo: str, packs: Sequence[str]) -> str:
    """Note a run on *packs* and mark their PRs, in the background. The run's id for :func:`end`; "" when there is
    nothing to mark. Never raises."""
    from auditor import profile

    if not packs or not enabled() or profile.active() is not None:
        return ""
    out, run = Path(output_dir), secrets.token_hex(8)
    until = (datetime.now(UTC) + timedelta(seconds=RUN_S)).isoformat()
    try:
        with _state(out) as state:
            state["runs"][run] = {"repo": repo, "packs": list(packs), "until": until}
        _later(lambda: _mark_repo(out, repo))
    except Exception:
        logger.warning("validation label: the run on %s isn't shown on its PR", repo, exc_info=True)
    return run


def end(output_dir: str | Path, run: str) -> None:
    """The run is over, however it went: unmark the PRs no other run is on, in the background. Never raises."""
    if not run:
        return
    out = Path(output_dir)
    try:
        with _state(out) as state:
            was = state["runs"].pop(run, None) or {}
            marked = any(p.get("repo") == was.get("repo") and set(p.get("packs") or []) & set(was.get("packs") or [])
                         for p in state["prs"].values())
        done = _later(lambda: _unmark_known(out))
        if marked:
            done.result(END_WAIT_S)
    except TimeoutError:  # the thread goes on with it
        logger.info("validation label: GitHub is slow; the answer goes out before the PR is unmarked")
    except Exception:
        logger.warning("validation label: the end of a run wasn't noted", exc_info=True)
        try:
            with _state(out) as state:
                state["runs"].pop(run, None)
            _later(lambda: _unmark_known(out))
        except Exception:
            logger.warning("validation label: the ended run couldn't be removed", exc_info=True)


def forget_runs(output_dir: str | Path) -> None:
    """At the API's start: no run of the process before it is still going. The next pass unmarks their PRs."""
    with _state(Path(output_dir)) as state:
        state["runs"].clear()


def _later(job: Callable[[], None]) -> Future[None]:
    def quietly() -> None:
        try:
            job()
        except Exception:  # the five-minute pass does it again
            logger.warning("validation label: a PR wasn't updated", exc_info=True)

    return _worker.submit(quietly)


def wait(timeout: float | None = None) -> None:
    """Until the GitHub writes asked for so far are done."""
    _worker.submit(lambda: None).result(timeout)


# ── the PRs ──────────────────────────────────────────────────────────────────

def _hub() -> Any:
    from auditor.awaiting_evidence import GitHubHub

    return GitHubHub()


def _mark_repo(out: Path, repo: str) -> None:
    slug = merge_trust.github_slug(repo)
    if slug and any(r.get("repo") == repo for r in _read(out)["runs"].values()):
        hub = _hub()
        sweep(out, hub.open_prs(slug.split("/")[0], "", query="base:dev", repos={repo}, tolerate_errors=True), hub=hub)


def _unmark_known(out: Path) -> None:
    due = [p for p in _read(out)["prs"].values() if not _validating(out, str(p.get("repo")), p.get("packs") or [])]
    if due:
        sweep(out, [{**p, "labels": [pr_labels.VALIDATING]} for p in due], hub=_hub())


def sweep(output_dir: str | Path, prs: Iterable[Mapping[str, Any]], *, hub: Any) -> set[str]:
    """Mark each of the open *prs* a run is on, and unmark each marked one no run is on. The URLs written to. One
    PR's failure is logged and leaves the rest; its label or its run is still there for the next pass. One with a
    record but no label had it taken off by a person: not marked again, and given back as it was when the run ends."""
    from auditor.awaiting_evidence import pack_ids

    out = Path(output_dir)
    did: set[str] = set()
    known = _read(out)["prs"]
    for p in prs:
        if p.get("error") or not p.get("url") or not p.get("slug"):
            continue
        packs = list(p.get("packs") or pack_ids(dict(p)))
        rec = known.get(str(p["url"])) or {}
        labelled = pr_labels.VALIDATING in {str(n).lower() for n in p.get("labels") or []}
        on = bool(rec) or labelled
        running = _validating(out, str(p.get("repo")), packs)
        if running and on:
            todo = _draft if labelled and rec.get("ready") and not rec.get("drafted") else None
        elif running:
            todo = _mark if enabled() and pr_labeller.is_agent_pr(
                p, pr_labeller.tracked_urls(out, str(p["slug"]).split("/")[0])) else None
        else:
            todo = _unmark if on else None
        if todo is None:
            continue
        try:
            with locked(out / SYNC):
                if str(p["url"]) not in leases(out) and todo(out, {**p, "packs": packs}, hub):
                    did.add(str(p["url"]))
        except Exception:
            logger.warning("validation label: %s wasn't updated", p["url"], exc_info=True)
    return did


def _now(p: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The PR as GitHub has it now (the list may be minutes old), and its labels."""
    now = merge_trust.fetch_pr(str(p["repo"]), int(p["number"]))
    return now, [str(n) for n in now.get("labels") or []]


def _mark(out: Path, p: Mapping[str, Any], hub: Any) -> bool:
    repo, slug, number, url = str(p["repo"]), str(p["slug"]), int(p["number"]), str(p["url"])
    now, labels = _now(p)
    have = {n.lower() for n in labels}
    if str(now.get("state") or "open") != "open" or have & {*LEFT_ALONE, pr_labels.VALIDATING}:
        return False
    # its labels first: one pushed to a minute ago may not say yet that its evidence is stale
    got = pr_labeller.label_pr(repo, number, out, hub=hub, current=labels, fetch=lambda _r, _n: now)
    if pr_labels.NEEDS_EVIDENCE not in got["want"] or not _validating(out, repo, p["packs"]):
        return False
    ready = not now.get("draft")
    with _state(out) as state:  # before the PR changes: what it was can't be read off it afterwards
        state["prs"][url] = {"url": url, "repo": repo, "slug": slug, "number": number, "packs": p["packs"],
                             "ready": ready, "drafted": False, "said": _said(now)}
    try:
        pr_labels.apply(hub, slug, number, add=[pr_labels.VALIDATING])
    except Exception:
        # a timeout may hide a label that went on: the record goes only once the PR is seen without it
        if pr_labels.VALIDATING not in {n.lower() for n in _now(p)[1]}:
            with _state(out) as state:  # unmarked still: the next pass marks it
                state["prs"].pop(url, None)
        raise
    if ready:
        _make_draft(out, url, now, hub)
    return True


def _make_draft(out: Path, url: str, now: Mapping[str, Any], hub: Any) -> None:
    hub.mark_draft(str(now.get("node_id") or ""))
    with _state(out) as state:
        if url in state["prs"]:
            state["prs"][url]["drafted"] = True


def _draft(out: Path, p: Mapping[str, Any], hub: Any) -> bool:
    """Make a marked PR the draft GitHub refused to make it. Never one that was a draft since: a person readied it."""
    now, labels = _now(p)
    have = {n.lower() for n in labels}
    if str(now.get("state") or "open") != "open" or pr_labels.VALIDATING not in have or have & LEFT_ALONE:
        return False
    _make_draft(out, str(p["url"]), now, hub)
    return True


def _said(pr: Mapping[str, Any]) -> list[str] | None:
    """The reasons the PR's body gives for being a draft; None without a ``Draft:`` line."""
    reasons = pr_labels.draft_reasons(str(pr.get("body") or ""))
    return None if reasons is None else sorted(reasons)


def _give_back_ready(rec: Mapping[str, Any] | None, now: Mapping[str, Any]) -> bool:
    """Whether the PR was ready before it was marked, and its author hasn't said since that it is a draft: the body's
    ``Draft:`` line is where they can, the PR being one already (``Draft: evidence``, once proven, is ``label_pr``'s). With its record lost: unless the body has that line."""
    said = _said(now)
    if not rec:
        return said is None
    return bool(rec.get("ready")) and (said is None or said == rec.get("said"))


def _unmark(out: Path, p: Mapping[str, Any], hub: Any) -> bool:
    repo, slug, number, url = str(p["repo"]), str(p["slug"]), int(p["number"]), str(p["url"])
    if _validating(out, repo, p["packs"]):  # a run began since the sweep looked
        return False
    now, labels = _now(p)
    have = {n.lower() for n in labels}
    marked, rec = pr_labels.VALIDATING in have, _read(out)["prs"].get(url)
    if (marked or rec) and str(now.get("state") or "open") == "open":
        others = [n for n in labels if n.lower() != pr_labels.VALIDATING]
        # a diff it can't read (an empty one, say) leaves the evidence labels as they are; the PR is given back all the same
        got = pr_labeller.label_pr(repo, number, out, hub=hub, current=others, fetch=lambda _r, _n: now)
        # not one a person took meanwhile, nor one a session works now (it makes the PR ready when it ends)
        if (now.get("draft") and not got["ready"] and not have & {*pr_labels.IN_PROGRESS, pr_labels.HUMAN_ONLY}
                and _give_back_ready(rec, now)):
            node_id = str(now.get("node_id") or "")
            if not node_id:  # nothing to name it by: it stays marked and recorded, so the next pass tries again
                logger.warning("validation label: GitHub's answer for %s has no node_id; not made ready yet", url)
                return False
            hub.mark_ready(node_id)
    if marked:  # last: a step that failed above leaves it on, so the next pass tries again
        pr_labels.apply(hub, slug, number, add=[], remove=[pr_labels.VALIDATING])
    with _state(out) as state:
        state["prs"].pop(url, None)
    return marked or rec is not None
