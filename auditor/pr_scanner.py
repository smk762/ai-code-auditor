"""The PR scanner: every few minutes, a session for each agent PR that is red, conflicting or waiting on its review.

The nightly and day pack loops look at their PRs once a run, so a PR that went red at 09:00 waited for the night. The
scanner (``ai-audit pr-scanner``, ``ai-audit-pr-scanner.timer``: a oneshot every 5 minutes, so two passes never
overlap) looks every few minutes and works the same PRs the same way:

* **What it looks at** is :func:`auditor.unblock.selection`: the pack loop's PRs and the ones an agent registered
  (``POST /audit/prs/opened``), never a person's, never one labelled ``needs-human``. A PR another session holds
  (:func:`auditor.pr_lease.claim`) is passed over. A registered PR is its author's to take at
  ``GET /audit/work/unblock``, except one whose author is a model the fix loop runs too (``pr_lease.SAME_MODEL``:
  Grok 4.7 in Cursor): once it has been blocked for :data:`REGISTERED_AFTER`, :func:`adopt` records it in
  ``prs.json``, author and source kept, and from then on the loop follows it like its own.
* **Who works it** is the agent that opened it, on its own model (:func:`auditor.pr_lease.unattended_model`). Where no
  unattended harness runs as that agent in that state, the PR is left, and the pass's log says why. Never another
  model.
* **How** is :func:`auditor.pack_loop.ci_pass`, the loop's own CI pass, given only the PRs picked here: the same
  prompts, attempt counts (``MAX_CI_FIXES``, ``MAX_REVIEWS``, then ``needs-human``), suspensions and agent box,
  but no mirror fetch (:func:`_no_mirror_fetch`). A PR's sessions are :data:`RETRY_AFTER` apart, and a pass starts at
  most :data:`MAX_SESSIONS`. Each session holds the PR's lease, not the pack loop's run lock, so the scanner runs
  beside a nightly run and neither starts a second session on one PR. Every fix is pushed to the PR's own branch.
* **What it costs** is capped three ways: ``spend.pr_scanner_day_usd`` a day, the ``pr_scanner`` ledger lane's
  month, and its standing agent's term cap (``config/standing_agents.yaml``, ``pr-scanner``, which also stops it
  after failed passes in a row). Every provider's sessions come out of the one day cap, and an outside provider's
  month cap binds too. A session whose cap doesn't fit in what is left doesn't start. An outside model's PR is left
  where :func:`_outside_refusal` gives a reason: no key, no night budget of its own, or a repo that hasn't opted in.

What became of each session is :mod:`auditor.pr_fixes` (``GET /audit/prs/fixes.json``, the fixed PRs page).

A pass with nothing to do reads the PRs (``gh pr view``, cached a minute) and stops: no model, no fetch, no session.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_name

from auditor import limits, model_scope, pack_loop, pr_fixes, pr_lease, providers, standing_agents, suspension, unblock
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

LANE = "pr_scanner"  # the spend-ledger lane its sessions are recorded in
AGENT_ID = "pr-scanner"  # its entry in config/standing_agents.yaml
STATUS_NAME = pr_fixes.SCANNER_STATUS  # the last pass, in pack_loop/
QUIET_EVERY = timedelta(minutes=50)  # a pass that did nothing is recorded at most this often
# A PR's attempts (MAX_CI_FIXES, MAX_REVIEWS) were sized for one look a night: a session that ends without changing
# the PR (a plan's usage limit, a refused box, a crash) would spend them all in three passes, fifteen minutes, and hand
# the PR to a person. Its next session waits this long after the last one started.
RETRY_AFTER = timedelta(minutes=30)
# Sessions one pass starts, at up to 90 minutes each, so a pass ends inside the unit's TimeoutStartSec (4h) and its
# standing agent's cadence; the rest wait for the next pass, five minutes after this one ends.
MAX_SESSIONS = 2
REGISTERED_WHY = "a registered PR: its author takes it at GET /audit/work/unblock"
# An interactive agent watches the CI of the PR it opened (house rules), without a lease until it claims one: it gets
# this long from when the PR was first seen blocked before the scanner takes the PR on.
REGISTERED_AFTER = timedelta(minutes=30)


@dataclass
class Pass:
    """One pass of the scanner."""
    started_at: str
    finished_at: str = ""
    looked_at: int = 0  # blocked PRs the selection gave
    todo: list[str] = field(default_factory=list)  # PRs a session was started for (or, dry run, would be)
    left: dict[str, str] = field(default_factory=dict)  # PR → why no session runs as its author here
    leased: list[str] = field(default_factory=list)  # PRs another session holds
    later: dict[str, str] = field(default_factory=dict)  # PR → why its session waits for a later pass
    ci: list[pack_loop.CiResult] = field(default_factory=list)
    spent_today_usd: float | None = None
    would_spend_usd: float | None = None  # dry run: the most its sessions could spend, each at its cap
    stopped: str = ""  # why the pass started no session at all, when it didn't for a reason other than "nothing"

    @property
    def spent(self) -> float:
        return round(sum(r.cost_usd for r in self.ci), 4)


def day_start(now: datetime) -> datetime:
    """The start of *now*'s day on the host's clock: the day the cap counts."""
    local = now.astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def spent_today(now: datetime) -> float | None:
    """USD the ``pr_scanner`` lane recorded since the day began; None when the ledger can't be read."""
    from auditor.spend_ledger import spent_matching

    return spent_matching(lanes=[LANE], since=day_start(now).timestamp())


def month_left() -> float:
    from auditor.spend_ledger import get_ledger

    return get_ledger().remaining(LANE)


def _write_status(out: Path, rep: Pass) -> None:
    d = out / pack_loop.REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    body = {**asdict(rep), "spent": rep.spent}
    atomic_write_text(d / STATUS_NAME, json.dumps(body, indent=1, default=str))


def _failure_reason(rep: Pass) -> str:
    """Why a completed pass counts as ``failed`` for the standing agent's stop counter, or ``""``."""
    if rep.spent_today_usd is None and "spend ledger can't be read" in rep.stopped:
        return rep.stopped
    attempted = [r for r in rep.ci if r.action in ("fix", "review")]
    if attempted and all(r.error for r in attempted):
        return f"all {len(attempted)} session(s) failed: {attempted[-1].error}"[:500]
    return ""


def _record(out: Path, rep: Pass, *, now: datetime, failed: str = "") -> None:
    """The pass as one run of its standing agent: every pass that started a session or failed, and the quiet ones at
    most every :data:`QUIET_EVERY`, so the watchdog sees the timer stop."""
    try:
        agent = standing_agents.get(AGENT_ID)
        st = standing_agents.state(agent, out, now=now)
        if st.status in ("stopped", "ended", "expired", "waiting"):
            return
        rows = standing_agents.runs(agent, out)
        # a quiet pass after a failed one is always recorded: it is what breaks the run of failures that stops the job
        if not failed and not rep.ci and rows and rows[-1]["outcome"] != "failed" \
                and now - rows[-1]["at"] < QUIET_EVERY:
            return
        note = failed or (f"{len(rep.ci)} PR(s): " + ", ".join(f"{r.url} {r.action}" for r in rep.ci) if rep.ci
                          else rep.stopped)
        standing_agents.record(AGENT_ID, out, outcome="failed" if failed else "quiet", note=note,
                               cost_usd=rep.spent, now=now)
    except (KeyError, ValueError, OSError) as exc:  # not started yet, or stopped: the pass's own log still says
        logger.info("pr-scanner: run not recorded: %s", exc)


def scan(output_dir: str | Path, *, binary: str, day_usd: float, per_session_usd: float, dry_run: bool = False,
         view: Callable[[str], dict[str, Any]] | None = None, ci: Callable[..., list[pack_loop.CiResult]] | None = None,
         spent: Callable[[datetime], float | None] = spent_today, month: Callable[[], float] = month_left,
         preflight: Callable[[str], str] | None = None, now: datetime | None = None) -> Pass:
    """One pass: pick the blocked agent PRs a session can work as their author, and run :func:`pack_loop.ci_pass`
    on them under the day's cap. *view*, *ci*, *spent*, *month* and *preflight* are for tests."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    rep = Pass(started_at=now.isoformat(timespec="seconds"))
    try:
        _scan(out, rep, binary=binary, day_usd=day_usd, per_session_usd=per_session_usd, dry_run=dry_run, view=view,
              ci=ci or pack_loop.ci_pass, spent=spent, month=month,
              preflight=preflight or pack_loop.preflight, now=now)
    except Exception as exc:  # the pass's record says it failed; the next pass tries again
        logger.exception("pr-scanner: the pass failed")
        rep.stopped = f"{type(exc).__name__}: {exc}"[:500]
        if not dry_run:
            _record(out, rep, now=now, failed=rep.stopped)
        raise
    finally:
        rep.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
        if not dry_run:
            _write_status(out, rep)
    if not dry_run:
        _record(out, rep, now=now, failed=_failure_reason(rep))
    return rep


def _outside_refusal(repo: str, model: str) -> str:
    """Why no session on outside *model* may start on *repo*, found before it would cost the PR an attempt."""
    from auditor.spend_ledger import get_ledger

    provider = providers.provider_of(model)
    if not limits.pack_loop_night_usd().get(provider):
        return f"{provider} has no budget (spend.pack_loop_night_usd.{provider}), so it runs no session"
    if not providers.api_key(provider):
        return f"{providers.key_var(provider)} is not set, so {model} can't run"
    try:
        model_scope.check(repo, model)
    except model_scope.OutsideModelRefused as exc:
        return str(exc)[:300]
    if (left := get_ledger().remaining(LANE, model)) < pack_loop.OUTSIDE_MIN_SESSION_USD:
        return f"{provider} has ${max(left, 0):.2f} left of its month cap, under one session's minimum"
    return ""


CLONES = Path.home() / ".cache" / "ai-audit" / "pr-checkouts"


def checkout_for(repo: str, url: str) -> Path:
    """The checkout an adopted PR's worktree hangs off: the host's own ``~/<repo>``, else a clone kept under
    :data:`CLONES` (an agent may open a PR from another machine). Never the mirror, which only its sync writes."""
    if (own := pack_loop.checkouts().get(repo)) is not None:
        return own
    clone = CLONES / safe_name(repo, label="repo")
    with pack_loop.repo_git_lock(clone):
        if not (clone / ".git").exists():
            CLONES.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.run(["git", "clone", "-q", "--no-checkout", url.rsplit("/pull/", 1)[0] + ".git", str(clone)],
                               check=True, capture_output=True, timeout=600)
            except (subprocess.SubprocessError, OSError):
                shutil.rmtree(clone, ignore_errors=True)  # a clone killed at its timeout would pass for a whole one
                raise
    return clone


def adopt(out: Path, item: dict[str, Any], model: str, *, lines: dict[str, pr_fixes.Line],
          now: datetime, write: bool = True) -> str:
    """Record registered PR *item* in ``prs.json`` so :func:`pack_loop.ci_pass` can run *model* on it, or say why
    not. :func:`unblock.selection` already checked that its commits name its author and that it is no fork's."""
    url, repo = item["url"], item["repo"]
    since = next((a for a, b in pr_fixes.episodes(lines.get(url, []), now) if b is None), now)
    if now - since < REGISTERED_AFTER:
        return (f"{REGISTERED_WHY}; the scanner takes it on at "
                f"{(since + REGISTERED_AFTER).isoformat(timespec='minutes')} if it is still blocked")
    if write:
        try:
            checkout = checkout_for(repo, url)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return f"no checkout of {repo}: {type(exc).__name__}"
        pack_loop._update_pr(out, url, {
            "pack_id": f"pr-{repo}-{item['number']}", "repo": repo, "checkout": str(checkout),
            "branch": item["branch"], "model": model, "author": item["author"], "source": "registered", "fixes": 0,
            "state": item["state"], "needs_human": False})
    return ""


def _scan(out: Path, rep: Pass, *, binary: str, day_usd: float, per_session_usd: float, dry_run: bool,
          view: Callable[[str], dict[str, Any]] | None, ci: Callable[..., list[pack_loop.CiResult]],
          spent: Callable[[datetime], float | None], month: Callable[[], float], preflight: Callable[[str], str],
          now: datetime) -> None:
    # the kill switch and the job's own term first: both are free, and either starts nothing
    if halted := suspension.covering(output_dir=out):
        rep.stopped = f"autonomy suspended ({halted['id']}): {halted['reason']}"
        return
    try:
        agent = standing_agents.get(AGENT_ID)
    except (KeyError, ValueError) as exc:
        rep.stopped = f"no standing agent {AGENT_ID!r} in config/standing_agents.yaml: {exc}"
        return
    st = standing_agents.state(agent, out, now=now)
    # waiting: before `started` its runs aren't recorded, so neither its term cap nor its failures would hold
    if st.status in ("stopped", "ended", "expired", "waiting"):
        rep.stopped = f"standing agent {AGENT_ID} is {st.status}: {st.why}"
        return
    term_left = agent.spend_cap_usd - st.spent_usd

    label_only: list[str] = []  # PRs the CI pass hands to a person, with no session and no spend
    sessions: list[str] = []
    provider_of: dict[str, str] = {}
    followed = pack_loop._load_prs(out)
    for item in unblock.selection(out, view=view, now=now):
        rep.looked_at += 1
        url = item["url"]
        if item.get("lease"):
            rep.leased.append(url)
        elif url not in followed and item["author"] not in pr_lease.SAME_MODEL:
            rep.left[url] = REGISTERED_WHY
        elif not (want := pr_lease.unattended_model(item))[0] \
                and str(item.get("author")).startswith(f"{pack_loop.OUTSIDE_TOOL}:"):
            label_only.append(url)  # nobody could ever take it: the CI pass labels it needs-human, with no session
        elif not want[0]:
            rep.left[url] = want[1]
        elif followed.get(url, {}).get("needs_human"):
            rep.left[url] = "handed to a person: the loop sends it no more sessions"
        elif pack_loop.is_outside(want[0]) and (why := _outside_refusal(item["repo"], want[0])):
            rep.left[url] = why
        elif url not in followed and (why := adopt(
                out, item, want[0], lines=pr_fixes.timelines(out), now=now, write=not dry_run)):
            rep.left[url] = why
        else:
            sessions.append(url)
            provider_of[url] = pack_loop.provider_of(want[0])
    for url, why in rep.left.items():
        logger.info("pr-scanner: left %s: %s", url, why)
    if sessions:
        prs = pack_loop._load_prs(out)
        for url in list(sessions):
            try:
                last = datetime.fromisoformat(str(prs.get(url, {}).get("attempt_at") or ""))
            except ValueError:
                continue
            last = last if last.tzinfo else last.replace(tzinfo=UTC)
            if timedelta(0) <= now - last < RETRY_AFTER:
                sessions.remove(url)
                rep.later[url] = (f"its last session started at {last.isoformat(timespec='minutes')}: the next waits "
                                  f"until {(last + RETRY_AFTER).isoformat(timespec='minutes')}")
        for url in sessions[MAX_SESSIONS:]:
            rep.later[url] = f"this pass starts at most {MAX_SESSIONS} session(s): the next pass takes it"
        sessions = sessions[:MAX_SESSIONS]
    rep.todo = label_only + sessions
    if not rep.todo:
        return

    room = 0.0
    if sessions:
        rep.spent_today_usd = spent(now)
        if rep.spent_today_usd is None:  # an unreadable ledger never reads as $0
            rep.stopped = "the spend ledger can't be read, so the day's spend is unknown"
        elif (room := min(day_usd - rep.spent_today_usd, month(), term_left)) < pack_loop.CLAUDE_MIN_FIX_USD:
            rep.stopped = (f"budget: ${max(room, 0):.2f} left (spend.pr_scanner_day_usd ${day_usd:.2f}, "
                           f"${rep.spent_today_usd:.2f} spent today), under one session's "
                           f"${pack_loop.CLAUDE_MIN_FIX_USD:.2f}")
        if rep.stopped:  # the PRs that need no session still go to a person
            room, rep.todo = 0.0, label_only
            if not rep.todo:
                return
    if dry_run:
        rep.would_spend_usd = round(min(room, len(sessions) * min(per_session_usd, room)), 2) if room else 0.0
        return
    if room and pack_loop.ANTHROPIC in (provider_of[u] for u in sessions if u in rep.todo):
        preflight(binary)

    # One CI pass per PR: ci_pass counts what it spent per provider, and the day's room is one for all of them.
    for batch in ([label_only] if label_only else []) + [[u] for u in sessions if u in rep.todo]:
        here = max(0.0, room - rep.spent)

        def left(_provider: str = pack_loop.ANTHROPIC, here: float = here) -> float:
            return here

        with pack_loop.in_lane(LANE):
            done = ci(out, binary=binary, per_pack_usd=per_session_usd, budget_left=left,
                      view=view or pack_loop.gh_view, urls=batch, sync=_no_mirror_fetch)
        rep.ci += done
        pack_loop._append_ci(out, done)


def _no_mirror_fetch(_repo: str) -> str:
    """The CI pass's mirror sync, for the scanner: none. A PR's session works from its branch in the working checkout,
    never from the mirror, and a fetch every few minutes all day would race the nightly full sync
    (``conductor/mirrors.py``), which takes no lock with the loops."""
    return ""


def render(rep: Pass) -> str:
    lines = [f"pr-scanner {rep.started_at}: {rep.looked_at} blocked agent PR(s), {len(rep.todo)} to work, "
             f"{len(rep.left)} left for their authors, {len(rep.leased)} held"]
    if rep.stopped:
        lines.append(f"  stopped: {rep.stopped}")
    for url, why in rep.left.items():
        lines.append(f"  left {url}: {why}")
    for url, why in rep.later.items():
        lines.append(f"  later {url}: {why}")
    for r in rep.ci:
        lines.append(f"  {r.action:<11} {r.url} {r.model} ${r.cost_usd:.2f} {r.error or r.result_line}".rstrip())
    if rep.spent_today_usd is not None:
        lines.append(f"  spent: ${rep.spent:.2f} this pass, ${rep.spent_today_usd:.2f} today before it")
    if rep.would_spend_usd is not None:
        lines.append(f"  dry run: at most ${rep.would_spend_usd:.2f} ({len(rep.todo)} session(s), each capped at "
                     "spend.pack_loop_session_usd, within the day's room)")
    return "\n".join(lines)
