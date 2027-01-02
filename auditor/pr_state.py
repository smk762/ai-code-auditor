"""Keep each open PR's labels and status card true to its state, without anyone asking (#2552).

The labels (:mod:`auditor.pr_labeller`) and the card (:mod:`auditor.pr_card`) were written when an agent registered a
PR and once a night. In between, a PR whose diff had been proven still said its evidence was missing, and one pushed to
since still looked proven.

One pass (``ai-audit pr-state``, every five minutes: ``ai-audit-pr-state.timer``) lists the open PRs into ``dev`` with
one search and works out each one's :func:`_key`, a digest of what its labels and card are read from:

- GitHub's side: the head, the draft flag, the labels, the title and body, the commits' messages;
- who registered it, and whether it is an agent's PR at all;
- ours: the status and last attempt of each pack it names, and the recorded runs that name one of them
  (``validated_changes.jsonl``, and the readiness record).

Only a PR whose key changed since it was last settled is read whole and written, so whoever changed the state (the
merge bot, a push by a person, the evidence sweeper) needs to tell nobody. A PR is settled once a refresh changes
nothing: what a refresh wrote is itself a change, which the next pass checks. One that couldn't be read or written is
tried again, :data:`TRIES` times, until its state changes again.

A PR a session is working (``*-in-progress``, or a live lease: a PR that was a draft already gets no such label) is
left until the session ends, as is one a validate_patch run is on (``validation-in-progress``, which the pass puts on
and takes off where the API couldn't: :mod:`auditor.validation_progress`). Both are read again just before a PR is written, since the search may be minutes old by
then. A pass refreshes at most
:data:`MAX_REFRESHES` PRs. The nightly sweeps still do every PR: they catch a change of the rules, which no key shows.

``pr_state.json`` in the output dir, ``{url: {key, seen, tries}}``. No model, no cost. Suite-only (``profile.refuse``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_join

from auditor import merge_trust, pr_card, pr_labeller, pr_labels, readiness_shown, validation_progress
from auditor.fsutil import atomic_write_text
from auditor.pr_lease import leases, locked

logger = logging.getLogger(__name__)

NAME = "pr_state.json"
# 240 an hour. One takes 8 to 15 REST calls (a whole read is four), of the 5,000 an hour the host's token has for
# everything it does.
MAX_REFRESHES = 20
TRIES = 12  # an hour of passes
# A pack id as a run record holds it, a whole JSON string: any pack's (``pack-ready-<repo>-<check>``, ``pack-class-...``),
# not only a finding's, which is all ``trailers.PACK_ID_RE`` knows.
_RECORDED_ID = re.compile(r'"(pack-[a-z0-9][a-z0-9-]*)"')


def _load(file: Path) -> dict[str, dict[str, Any]]:
    try:
        got = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # lost: every PR is refreshed once more, which changes nothing that is right
        return {}
    return {str(k): v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _save(out: Path, keep: Mapping[str, Any]) -> None:
    atomic_write_text(out / NAME, json.dumps(keep, indent=1, sort_keys=True))


def _runs(out: Path) -> dict[str, list[str]]:
    """The lines of the run records that name each pack."""
    got: dict[str, list[str]] = defaultdict(list)
    for name in (merge_trust.RECORD_NAME, readiness_shown.RECORD_NAME):
        try:
            # strict-decode: a damaged record proves nothing to the labels either, so it reads as no runs
            lines = safe_join(out, name).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for line in lines:
            for pid in set(_RECORDED_ID.findall(line)):
                got[pid].append(line)
    return got


def _key(pr: Mapping[str, Any], out: Path, runs: Mapping[str, list[str]], *, agent_pr: bool, registered: str) -> str:
    """A digest of what *pr*'s labels and card are worked out from (module docstring)."""
    from auditor.awaiting_evidence import pack_ids

    packs = [(pid, repr(pr_labels.PackEvidence.load(out, pid)), runs.get(pid) or []) for pid in pack_ids(dict(pr))]
    seen = [pr.get("head"), bool(pr.get("draft")), sorted(map(str, pr.get("labels") or [])), pr.get("title"),
            pr.get("body"), pr.get("messages"), packs, agent_pr, registered]
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode("utf-8", "surrogatepass")).hexdigest()


def _refresh(pr: Mapping[str, Any], out: Path, hub: Any, *, agent_pr: bool, dry_run: bool) -> dict[str, Any]:
    """Labels, then the card, whose rows read them. ``{added, removed, ready, handed_back, card, problem}``."""
    repo, number = str(pr["repo"]), int(pr["number"])
    row: dict[str, Any] = {"added": [], "removed": [], "ready": False, "handed_back": False, "card": False,
                           "problem": ""}
    if pr["url"] in leases(out):
        return {**row, "problem": "a session is working it"}
    if agent_pr and pr_labels.enabled():
        try:
            now = merge_trust.fetch_pr(repo, number)
        except merge_trust.PrUnavailable as exc:
            return {**row, "problem": str(exc) or "the PR couldn't be read"}
        labels = [str(n) for n in now.get("labels") or []]  # the search's may be minutes old: a session or a hold since
        if str(now.get("state") or "open") != "open":
            return {**row, "problem": "the PR is not open"}
        if pr_labels.UNDER_WAY & {n.lower() for n in labels}:
            return {**row, "problem": "a session or a validation is working it"}
        got = pr_labeller.label_pr(repo, number, out, hub=hub, current=labels, fetch=lambda _repo, _number: now,
                                   dry_run=dry_run)
        row.update(added=got["added"], removed=got["removed"], ready=got["ready"], handed_back=got["handed_back"])
        if not got["readable"]:
            row["problem"] = got["problem"] or "the PR couldn't be read"
    if repo in pr_card.enabled_repos():
        card = pr_card.sync_pr(repo, number, out, hub=hub, dry_run=dry_run)  # reads the labels as they are now
        row["card"] = card["changed"]
        row["problem"] = row["problem"] or card["problem"]
    return row


def run(output_dir: str | Path, *, hub: Any = None, owner: str = "smk762", repos: set[str] | None = None,
        dry_run: bool = False) -> dict[str, Any]:
    """One pass. ``{prs: [each PR refreshed], looked_at, changed, errors, waiting}``, or ``skipped`` with why."""
    from auditor import opened_prs, profile

    profile.refuse("PR labels and status cards (they edit PRs on GitHub)")
    if repos is None:
        from auditor.repo_paths import MirrorsUnreadable, suite_repos

        try:
            repos = suite_repos()
        except MirrorsUnreadable as exc:  # never every repo under the owner (#921)
            return {"skipped": str(exc), "prs": []}
    if hub is None:
        from auditor.awaiting_evidence import GitHubHub

        hub = GitHubHub()
    out = Path(output_dir)
    with locked(out / NAME):
        registered: dict[str, str] = {}
        for r in opened_prs.records(out):  # the first registration is the one kept
            registered.setdefault(f"https://github.com/{owner}/{r.get('repo')}/pull/{r.get('pr')}", str(r.get("agent")))
        return _run(out, hub, owner, repos, dry_run, registered=registered)


def _run(out: Path, hub: Any, owner: str, repos: set[str], dry_run: bool, *,
         registered: Mapping[str, str]) -> dict[str, Any]:
    try:
        leased = leases(out)
    except (OSError, ValueError) as exc:  # can't tell which PRs a session is working: none is touched
        return {"skipped": f"the PR leases can't be read: {exc}"[:300], "prs": []}
    tracked = set(registered) | pr_labeller._loop_prs(out)
    rows: list[dict[str, Any]] = []
    known, runs = _load(out / NAME), _runs(out)
    found = hub.open_prs(owner, "", query="base:dev", repos=repos, tolerate_errors=True)
    marked: set[str] = set()  # written just now: the next pass's
    try:
        if not dry_run:
            marked = validation_progress.sweep(out, found, hub=hub)
    except Exception:  # its own file unreadable: the labels and cards don't wait for that
        logger.warning("pr state: the running validations weren't shown", exc_info=True)
    cut_off = [p for p in found if p.get("error")]
    rows += [{"url": str(p.get("url") or ""), "error": str(p["error"])[:300]} for p in cut_off]
    # a PR a cut-off search left out may still be open: its row stays
    keep = dict(known) if cut_off else {}
    due: list[tuple[int, dict[str, Any], str]] = []
    looked_at = 0
    for p in found:
        url = str(p.get("url") or "")
        if p.get("error") or not url or p.get("repo") not in repos:
            continue
        looked_at += 1
        old = known.get(url) or {}
        if old:
            keep[url] = old
        agent_pr = pr_labeller.is_agent_pr(p, tracked)
        if not agent_pr and p["repo"] not in pr_card.enabled_repos():
            continue
        if url in leased or url in marked or pr_labels.UNDER_WAY & {str(n).lower() for n in p.get("labels") or []}:
            continue
        key = _key(p, out, runs, agent_pr=agent_pr, registered=registered.get(url, ""))
        tries = int(old.get("tries") or 0) if old.get("seen") == key else 0
        if old.get("key") == key or tries >= TRIES:
            continue
        # what changed before what was never looked at, what failed last
        due.append((tries * 2 + (not old), {**p, "agent_pr": agent_pr}, key))
        if not dry_run:
            keep[url] = {"key": "", "seen": key, "tries": tries}
    due.sort(key=lambda d: d[0])
    for _, p, key in due[:MAX_REFRESHES]:
        url = str(p["url"])
        try:
            row = {"url": url, **_refresh(p, out, hub, agent_pr=p["agent_pr"], dry_run=dry_run)}
        except Exception as exc:  # one PR's forge error leaves the rest refreshed
            logger.warning("pr state: %s failed: %s", url, exc, exc_info=True)
            row = {"url": url, "error": f"{type(exc).__name__}: {exc}"[:300]}
        rows.append(row)
        if dry_run:
            continue
        if row.get("error") or row.get("problem"):
            keep[url]["tries"] += 1
        elif not (row["added"] or row["removed"] or row["ready"] or row["handed_back"] or row["card"]):
            keep[url] = {"key": key, "seen": key, "tries": 0}
        _save(out, keep)  # each time: a pass the unit's time limit stops still counts what it did
    if not dry_run:
        _save(out, keep)
    return {"at": datetime.now(UTC).isoformat(timespec="seconds"), "dry_run": dry_run, "looked_at": looked_at,
            "prs": rows, "waiting": max(0, len(due) - MAX_REFRESHES),
            "changed": sum(1 for r in rows if any(r.get(k) for k in ("added", "removed", "ready", "handed_back", "card"))),
            "errors": sum(1 for r in rows if r.get("error"))}


def render(rep: Mapping[str, Any]) -> str:
    """Plain text for ``ai-audit pr-state``."""
    if rep.get("skipped"):
        return f"pr-state skipped: {rep['skipped']}"
    lines = []
    for r in rep["prs"]:
        if r.get("error") or r.get("problem"):
            lines.append(f"  left     {r['url']}  {r.get('error') or r['problem']}"[:300])
            continue
        did = [*(f"+{n}" for n in r["added"]), *(f"-{n}" for n in r["removed"]),
               *(["ready"] if r["ready"] else []),
               *(["back to the bots"] if r["handed_back"] else []), *(["card"] if r["card"] else [])]
        if did:
            lines.append(f"  {'would do' if rep['dry_run'] else 'changed '} {r['url']}  {' '.join(did)}")
    more = f", {rep['waiting']} left for the next pass" if rep["waiting"] else ""
    return "\n".join([*lines, f"{rep['looked_at']} open PRs, {len(rep['prs'])} looked into, {rep['changed']} "
                              f"{'would change' if rep['dry_run'] else 'changed'}, {rep['errors']} errors{more}"])
