"""The cleanup crew's three PR bots: every 15 minutes, a session for each agent PR that is blocked.

The nightly and day pack loops look at their PRs once a run, so a PR that went red at 09:00 waited for the night. Each
bot (:data:`BOTS`) looks every 15 minutes and works one kind of block: ``conflict_resolution_bot`` a conflict with
dev, ``red_ci_bot`` red CI, ``review_bot`` a PR whose only red check is the pre-merge review. Each has its own timer, so
a long review never holds up a conflict, and its own switch, retry wait and share per pass (``config/agents.yaml``),
standing agent (what stops it after failures) and status file. What a PR waits on is read from the forge every pass, so
a hand-off needs no message: once red_ci_bot's push leaves only the review red, the PR is review_bot's. ``ai-audit
pr-scanner --bot NAME`` runs one bot's pass; without ``--bot``, each bot's in turn.

* **What it looks at** is :func:`auditor.unblock.selection`: the pack loop's PRs and the ones an agent registered
  (``POST /audit/prs/opened``), never a person's, never one labelled ``needs-human``. A PR another session holds
  (:func:`auditor.pr_lease.claim`) is passed over. A registered PR is its author's first: once it has been blocked for
  :data:`REGISTERED_AFTER`, one whose author's model runs unattended (a Claude Code model, or
  ``pr_lease.SAME_MODEL``) is recorded by :func:`adopt` in ``prs.json``, author and source kept, and from then on the
  loop follows it like its own. Any other waits for its author at ``GET /audit/work/unblock``.
* **A stale PR comes last.** One the nightly duty listed (:mod:`auditor.stale_prs`: idle for days, held for no more than
  what it touches) is looked at although it is a draft, after every other, and its session starts only while less than
  :data:`STALE_DAY_SHARE` of the day's cap is used.
* **While it is worked** a PR is a draft labelled ``<task>-in-progress`` (:mod:`auditor.pr_progress`); a mark whose
  session died is taken off by the next pass.
* **Who works it** is the agent that opened it, on its own model (:func:`auditor.pr_lease.unattended_model`). Where no
  unattended harness runs as that agent in that state, the PR is left, and the pass's log says why. Never another
  model.
* **How** is :func:`auditor.pack_loop.ci_pass`, the loop's own CI pass, given only the PRs picked here: the same
  prompts, attempt counts (``MAX_CI_FIXES``, ``MAX_CONFLICTS``, ``MAX_REVIEWS``, then ``needs-human``), suspensions and agent box,
  but no mirror fetch (:func:`_no_mirror_fetch`). One bot's sessions on a PR are ``retry_minutes`` apart, and a pass starts at
  most ``max_sessions``. Each session holds the PR's lease, not the pack loop's run lock, so the scanner runs
  beside a nightly run and neither starts a second session on one PR. Every fix is pushed to the PR's own branch.
* **What it costs** is capped three ways: ``spend.pr_scanner_day_usd`` a day, the ``pr_scanner`` ledger lane's
  month, and the bot's standing agent's term cap (``config/agents.yaml``, which also stops it
  after failed passes in a row). Every bot's and provider's sessions come out of the one day cap: a running session
  holds its whole cap (:func:`_held`) until its cost is in the ledger, so bots running at once can't each spend it, and an outside provider's
  month cap binds too. A session whose cap doesn't fit in what is left doesn't start. An outside model's PR is left
  where :func:`_outside_refusal` gives a reason: no key, no night budget of its own, or a repo that hasn't opted in.

A person or an agent can ask for a bot's next pass to skip its retry wait (:func:`request`, ``POST
/audit/cleanup/{bot}/run``); nothing else about the pass changes.

What became of each session is :mod:`auditor.pr_fixes` (``GET /audit/prs/fixes.json``, the fixed PRs page).

A pass with nothing to do reads the PRs (``gh pr view``, cached a minute) and stops: no model, no fetch, no session.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import yaml
from argus_cortex.fs import safe_name

from auditor import agents_config, dev_blocked, limits, local_models, model_scope, pack_loop, pr_fixes, pr_labels, pr_lease, pr_progress, providers, standing_agents, suspension, unblock, waiting_pr
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

LANE = "pr_scanner"  # the spend-ledger lane its sessions are recorded in
REQUESTS = "cleanup_requests.json"  # bot → who asked for its next pass, and when, in pack_loop/
HOLDS = "cleanup_holds.json"  # session → what it may still spend, in pack_loop/
HOLDS_UNREADABLE = f"pack_loop/{HOLDS} can't be read, so what other bots' sessions may spend is unknown"
# every state an open PR can show, for the ones left marked
_ANY_OPEN = (*unblock.STATES, "green", "pending", "needs_human", "bad_branch", dev_blocked.STATE, waiting_pr.STATE)
# A pass of every bot in turn (no --bot) starts none later than this, so the last one's two sessions (90 minutes each)
# still end inside the unit's TimeoutStartSec (4h), which would kill them.
START_WITHIN_S = 3600
STALE_DAY_SHARE = 0.5  # of spend.pr_scanner_day_usd: what a day's sessions may have spent before one on a stale PR starts
STALE_WAITS = "it is stale, and the rest of the day's cap is kept for PRs blocked since"
QUIET_EVERY = timedelta(minutes=50)  # a pass that did nothing is recorded at most this often


@dataclass(frozen=True)
class Bot:
    """One of the crew. *retry* spaces its sessions on one PR: a PR's attempts were sized for one look a night, and a
    session that ends without changing the PR (a usage limit, a crash) would spend them all in fifteen
    minutes. *max_sessions* is what one pass starts, at up to 90 minutes each, so it ends inside the unit's timeout."""
    name: str
    state: str  # what it works: a block (unblock.STATES), or green
    enabled: bool = True
    retry: timedelta = timedelta(minutes=30)
    max_sessions: int = 2

    @property
    def agent_id(self) -> str:
        """Its canonical hyphenated entry in config/agents.yaml."""
        return agents_config.canonical_agent_id(self.name)

    @property
    def states(self) -> tuple[str, ...]:
        """Every unblock state this bot works (``red_ci_bot`` handles both ``red`` and ``test_missing``)."""
        return STATES_FOR.get(self.name, (self.state,))


SESSION_BOTS = {"conflict_resolution_bot": "conflict", "red_ci_bot": "red", "review_bot": "review"}  # run by scan()
# Every unblock state each session bot works: red_ci_bot (examiner) works both red CI and missing evidence tests.
STATES_FOR: dict[str, tuple[str, ...]] = {
    "conflict_resolution_bot": ("conflict",),
    "red_ci_bot": ("red", "test_missing"),
    "review_bot": ("review",),
}
# these two run no session: auditor/merge_bot.py, auditor/issues_audit.py
BOTS = {**SESSION_BOTS, "merge_bot": "green", "issues_audit_bot": "issues"}


def bot(name: str, path: Path | None = None) -> Bot:
    """Bot *name* as ``config/agents.yaml`` (or *path*) sets it.

    Accepts both legacy underscore names (``red_ci_bot``) and canonical hyphenated IDs (``red-ci-bot``).
    ValueError for an unknown one or a bad entry: a bot whose switch can't be read doesn't run.
    """
    legacy_name = name if name in BOTS else agents_config.legacy_bot_id(name)
    if legacy_name not in BOTS:
        raise ValueError(f"unknown bot {name!r}; one of {', '.join(BOTS)}")
    cfg_path = path or agents_config.agents_config_file()
    cfg = agents_config.load_agents_config(cfg_path)
    try:
        rt = cfg.resolve(legacy_name).runtime
    except KeyError as exc:
        raise ValueError(f"{legacy_name}: missing from {cfg_path.name}") from exc
    if rt is None:
        raise ValueError(f"{legacy_name}: {cfg_path.name} must define a runtime mapping")
    retry, sessions = rt.retry_minutes, rt.max_sessions
    if (
        not isinstance(retry, int)
        or isinstance(retry, bool)
        or retry < 1
        or not isinstance(sessions, int)
        or isinstance(sessions, bool)
        or not 1 <= sessions <= 2
    ):
        raise ValueError(
            f"{legacy_name}: retry_minutes must be a whole number from 1, and max_sessions 1 or 2 (the unit's timeout)"
        )
    return Bot(legacy_name, BOTS[legacy_name], rt.enabled, timedelta(minutes=retry), sessions)


REGISTERED_WHY = "a registered PR: its author takes it at GET /audit/work/unblock"
# An interactive agent watches the CI of the PR it opened (house rules), without a lease until it claims one: it gets
# this long from when the PR was first seen blocked before the scanner takes the PR on.
REGISTERED_AFTER = timedelta(minutes=30)


@dataclass
class Pass:
    """One pass of one bot."""
    started_at: str
    bot: str = ""
    requested_by: str = ""  # who asked for this pass to skip the retry wait
    finished_at: str = ""
    looked_at: int = 0  # PRs blocked the bot's way
    merged: list[str] = field(default_factory=list)  # merge_bot: the PRs the server merged for it
    closable: list[str] = field(default_factory=list)  # issues_audit_bot: the issues it found fixed or stale
    asked: dict[str, str] = field(default_factory=dict)  # merge_bot: PR → when the server was last asked about it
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
    if local.tzinfo is not None:
        naive = local.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        return naive.astimezone()
    began = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return began.astimezone()


def spent_today(now: datetime) -> float | None:
    """USD the ``pr_scanner`` lane recorded since the day began; None when the ledger can't be read."""
    from auditor.spend_ledger import spent_matching

    return spent_matching(lanes=[LANE], since=day_start(now).timestamp())


def month_left() -> float:
    from auditor.spend_ledger import get_ledger

    return get_ledger().remaining(LANE)


def write_status(out: Path, rep: Pass) -> None:
    d = out / pack_loop.REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    body = {**asdict(rep), "spent": rep.spent}
    atomic_write_text(d / pr_fixes.scanner_status(rep.bot), json.dumps(body, indent=1, default=str))


def _failure_reason(rep: Pass) -> str:
    """Why a completed pass counts as ``failed`` for the standing agent's stop counter, or ``""``."""
    if rep.spent_today_usd is None and "spend ledger can't be read" in rep.stopped:
        return rep.stopped
    if rep.stopped == HOLDS_UNREADABLE:  # nothing repairs the file, so a quiet record would hide it from the watchdog
        return rep.stopped
    # a session its provider or the agent box turned away isn't the bot's failure: one provider out of credit must not
    # stop the bot for every other's PRs (watchdog.check_refusals says so instead)
    attempted = [r for r in rep.ci if r.action in ("fix", "review") and not r.untried]
    if attempted and all(r.error for r in attempted):
        return f"all {len(attempted)} session(s) failed: {attempted[-1].error}"[:500]
    return ""


def record_pass(out: Path, rep: Pass, who: Bot, *, now: datetime, failed: str = "") -> None:
    """The pass as one run of its standing agent: every pass that started a session or failed, and the quiet ones at
    most every :data:`QUIET_EVERY`, so the watchdog sees the timer stop."""
    try:
        agent = standing_agents.get(who.agent_id)
        st = standing_agents.state(agent, out, now=now)
        if st.status in ("stopped", "ended", "expired", "waiting"):
            return
        rows = standing_agents.runs(agent, out)
        # a quiet pass after a failed one is always recorded: it is what breaks the run of failures that stops the job
        if not failed and not rep.ci and not rep.merged and rows and rows[-1]["outcome"] != "failed" \
                and now - rows[-1]["at"] < QUIET_EVERY:
            return
        note = failed or (f"{len(rep.ci)} PR(s): " + ", ".join(f"{r.url} {r.action}" for r in rep.ci) if rep.ci
                          else "merged " + ", ".join(rep.merged) if rep.merged else rep.stopped)
        standing_agents.record(who.agent_id, out, outcome="failed" if failed else "quiet", note=note,
                               cost_usd=rep.spent, now=now)
    except (KeyError, ValueError, OSError) as exc:  # not started yet, or stopped: the pass's own log still says
        logger.info("%s: run not recorded: %s", who.name, exc)


def scan(output_dir: str | Path, who: Bot, *, binary: str, day_usd: float, per_session_usd: float, dry_run: bool = False,
         view: Callable[[str], dict[str, Any]] | None = None, ci: Callable[..., list[pack_loop.CiResult]] | None = None,
         spent: Callable[[datetime], float | None] = spent_today, month: Callable[[], float] = month_left,
         preflight: Callable[[str], str] | None = None, now: datetime | None = None) -> Pass:
    """One pass of session bot *who* (:data:`SESSION_BOTS`): pick the agent PRs blocked its way that a session can work as their author, and run :func:`pack_loop.ci_pass`
    on them under the day's cap. *view*, *ci*, *spent*, *month* and *preflight* are for tests."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    rep = Pass(started_at=now.isoformat(timespec="seconds"), bot=who.name)
    try:
        _scan(out, rep, who, binary=binary, day_usd=day_usd, per_session_usd=per_session_usd, dry_run=dry_run, view=view,
              ci=ci or pack_loop.ci_pass, spent=spent, month=month,
              preflight=preflight or pack_loop.preflight, now=now)
    except Exception as exc:  # the pass's record says it failed; the next pass tries again
        logger.exception("%s: the pass failed", who.name)
        rep.stopped = f"{type(exc).__name__}: {exc}"[:500]
        if not dry_run:
            record_pass(out, rep, who, now=now, failed=rep.stopped)
        raise
    finally:
        rep.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
        if not dry_run:
            write_status(out, rep)
    if not dry_run:
        record_pass(out, rep, who, now=now, failed=_failure_reason(rep))
    return rep


def _outside_refusal(repo: str, model: str) -> str:
    """Why no session on outside *model* may start on *repo*, found before it would cost the PR an attempt."""
    if providers.is_free_variant(model):
        return f"{model} is a :free variant whose host may keep prompts (model-taste only, never PR sessions)"
    provider = providers.provider_of(model)
    if provider == providers.LOCAL:
        return local_models.unavailable()
    if not limits.pack_loop_night_usd().get(provider):
        return f"{provider} has no budget (spend.pack_loop_night_usd.{provider}), so it runs no session"
    try:
        model_scope.check(repo, model)
    except model_scope.OutsideModelRefused as exc:
        return str(exc)[:300]
    return pack_loop.unfunded(model, LANE)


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


def _unmark_stale(out: Path, *, view: Callable[[str], dict[str, Any]] | None, now: datetime) -> None:
    """Take the in-progress mark off a PR no lease holds: its session ended without doing so."""
    stale = [i for i in unblock.selection(out, view=view, now=now, states=_ANY_OPEN, with_head=True) if i["marked"] and not i["lease"]]
    for item in stale:
        url = item["url"]
        try:  # the lease again, under its lock: a session may have started since the selection
            lease = pr_lease.claim(out, url, item["author"])
        except (pr_lease.Held, OSError, ValueError):
            continue
        try:
            pr_progress.finish(url, Path.home(), view or unblock.gh_view)
        finally:
            pr_lease.release(out, url, item["author"], lease["token"])


def _scan(out: Path, rep: Pass, who: Bot, *, binary: str, day_usd: float, per_session_usd: float, dry_run: bool,
          view: Callable[[str], dict[str, Any]] | None, ci: Callable[..., list[pack_loop.CiResult]],
          spent: Callable[[datetime], float | None], month: Callable[[], float], preflight: Callable[[str], str],
          now: datetime) -> None:
    if not who.enabled:
        rep.stopped = f"{who.name} is off (runtime.enabled in config/agents.yaml)"
        return
    # the kill switch and the job's own term first: both are free, and either starts nothing
    if halted := suspension.covering(output_dir=out):
        rep.stopped = f"autonomy suspended ({halted['id']}): {halted['reason']}"
        return
    try:
        agent = standing_agents.get(who.agent_id)
    except (KeyError, ValueError) as exc:
        rep.stopped = f"no standing agent {who.agent_id!r} in config/agents.yaml: {exc}"
        return
    st = standing_agents.state(agent, out, now=now)
    # waiting: before `started` its runs aren't recorded, so neither its term cap nor its failures would hold
    if st.status in ("stopped", "ended", "expired", "waiting"):
        rep.stopped = f"standing agent {who.agent_id} is {st.status}: {st.why}"
        return
    term_left = agent.spend_cap_usd - st.spent_usd
    if not dry_run:  # used up by this pass even when it finds nothing: an ask is for the next pass, not a later one
        rep.requested_by = take_request(out, who.name)

    if who.state == "conflict" and not dry_run:  # free: PRs parked until dev is fixed, or until another PR merges. One let go is worked next pass
        for by, label in ((dev_blocked, pr_labels.BLOCKED_BY_DEV), (waiting_pr, pr_labels.WAITING_FOR_PR)):
            parked = unblock.selection(out, view=view, now=now, states=(by.STATE,), with_head=True)
            if parked:
                prs = pack_loop._load_prs(out)
                for url, came in by.release(
                        out, parked, now=now, hand_over=partial(pack_loop.hand_over_parked, Path.home())).items():
                    rep.left[url] = f"{label}: {came}"
                    if by is dev_blocked and url in prs and not came.startswith("wait"):
                        pack_loop.set_dev_red(out, url, prs[url], [])
    if not dry_run:
        _unmark_stale(out, view=view, now=now)
    label_only: list[str] = []  # PRs the CI pass hands to a person, with no session and no spend
    sessions: list[str] = []
    provider_of: dict[str, str] = {}
    state_of_url: dict[str, str] = {}
    stale: set[str] = set()  # those auditor.stale_prs listed: last in the selection, and never on the day's last half
    followed = pack_loop._load_prs(out)
    for item in unblock.selection(out, view=view, now=now):
        if item["state"] not in who.states:  # another bot's
            continue
        rep.looked_at += 1
        url = item["url"]
        if item.get("lease"):
            rep.leased.append(url)
        elif not (want := pr_lease.unattended_model(item))[0] and url in followed \
                and str(item.get("author")).startswith(f"{pack_loop.OUTSIDE_TOOL}:"):
            label_only.append(url)  # nobody could ever take it: the CI pass labels it needs-human, with no session
        elif not want[0]:
            rep.left[url] = REGISTERED_WHY if url not in followed else want[1]
        elif followed.get(url, {}).get("needs_human"):
            rep.left[url] = "handed to a person: the loop sends it no more sessions"
        elif providers.runs_in_fix_loop(want[0]) and (why := _outside_refusal(item["repo"], want[0])):
            rep.left[url] = why
        elif url not in followed and (why := adopt(
                out, item, want[0], lines=pr_fixes.timelines(out), now=now, write=not dry_run)):
            rep.left[url] = why
        else:
            sessions.append(url)
            provider_of[url] = pack_loop.provider_of(want[0])
            state_of_url[url] = str(item["state"])
            if item.get("stale"):
                stale.add(url)
    for url, why in rep.left.items():
        logger.info("%s: left %s: %s", who.name, url, why)
    if sessions:
        prs = pack_loop._load_prs(out)
        for url in [] if rep.requested_by else list(sessions):
            entry = prs.get(url, {})
            # an entry from before the attempts were kept per kind has only the last one's time
            counter = pack_loop.COUNTERS[state_of_url.get(url, who.state)]
            last_at = (entry.get("attempts_at") or {}).get(counter) if "attempts_at" in entry \
                else entry.get("attempt_at")
            try:
                last = datetime.fromisoformat(str(last_at or ""))
            except ValueError:
                continue
            last = last if last.tzinfo else last.replace(tzinfo=UTC)
            if timedelta(0) <= now - last < who.retry:
                sessions.remove(url)
                rep.later[url] = (f"its last session started at {last.isoformat(timespec='minutes')}: the next waits "
                                  f"until {(last + who.retry).isoformat(timespec='minutes')}")
        for url in sessions[who.max_sessions:]:
            rep.later[url] = f"this pass starts at most {who.max_sessions} session(s): the next pass takes it"
        sessions = sessions[:who.max_sessions]
    rep.todo = label_only + sessions
    if not rep.todo:
        return

    def day_for(url: str) -> float:
        """The day's cap for a session on *url*: a stale PR's starts only inside the first half, so a PR blocked later
        in the day still finds room."""
        return day_usd * STALE_DAY_SHARE if url in stale else day_usd

    room = 0.0
    if sessions:
        rep.spent_today_usd = spent(now)
        if rep.spent_today_usd is None:  # an unreadable ledger never reads as $0
            rep.stopped = "the spend ledger can't be read, so the day's spend is unknown"
        elif (held := _held(out, now)) is None:
            rep.stopped = HOLDS_UNREADABLE
        elif (room := min(day_usd - rep.spent_today_usd - held, month() - held, term_left)) < pack_loop.CLAUDE_MIN_FIX_USD:
            rep.stopped = (f"budget: ${max(room, 0):.2f} left (spend.pr_scanner_day_usd ${day_usd:.2f}, "
                           f"${rep.spent_today_usd:.2f} spent today, ${held:.2f} held by running sessions), under one session's "
                           f"${pack_loop.CLAUDE_MIN_FIX_USD:.2f}")
        elif stale and day_usd * STALE_DAY_SHARE - rep.spent_today_usd - held < pack_loop.CLAUDE_MIN_FIX_USD:
            rep.later.update({u: STALE_WAITS for u in sessions if u in stale})
            sessions = [u for u in sessions if u not in stale]
            rep.todo = label_only + sessions
            if not rep.todo:
                return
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
        def fits(held: float, batch: list[str] = batch) -> float:
            """What this session may spend, the day and the month read again: another bot may have spent or held some
            of either since this pass began."""
            if batch is label_only or (today := spent(now)) is None:
                return 0.0
            left_usd = min(per_session_usd, room - rep.spent, day_for(batch[0]) - today - held, month() - held)
            return left_usd if left_usd >= pack_loop.CLAUDE_MIN_FIX_USD else 0.0

        with _hold(out, batch[0], fits) as here:
            if batch is not label_only and here < pack_loop.CLAUDE_MIN_FIX_USD:
                if batch[0] in stale:
                    rep.later[batch[0]] = STALE_WAITS
                continue

            def left(_provider: str = pack_loop.ANTHROPIC, here: float = here) -> float:
                return here

            with pack_loop.in_lane(LANE):
                done = ci(out, binary=binary, per_pack_usd=per_session_usd, budget_left=left,
                          view=view or pack_loop.gh_view, urls=batch, states_only=list(who.states), sync=_no_mirror_fetch)
        for r in done:
            r.bot = who.name
        rep.ci += done
        pack_loop._append_ci(out, done)


# ── the day's money, shared by the bots ──────────────────────────────────────

def _read_holds(out: Path) -> dict[str, dict[str, Any]] | None:
    """The holds file; {} when there is none, None when it can't be read (which must never read as nothing held)."""
    try:
        data = json.loads((out / pack_loop.REPORT_DIR / HOLDS).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and all(isinstance(v, dict) for v in data.values()) else None


def _live_holds(holds: dict[str, dict[str, Any]], now: datetime) -> dict[str, dict[str, Any]]:
    """Holds still in force. A missing, empty or unparseable ``until`` is not live, and a naive timestamp is UTC:
    one bad entry must not stop the rest, or the pass."""
    now = now if now.tzinfo else now.replace(tzinfo=UTC)
    live: dict[str, dict[str, Any]] = {}
    for key, hold in holds.items():
        try:
            until = datetime.fromisoformat(str(hold.get("until") or ""))
        except ValueError:
            continue
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if until > now:
            live[key] = hold
    return live


def _held(out: Path, now: datetime) -> float | None:
    """What the crew's running sessions may still spend, which the ledger can't show yet; None when unknown."""
    if (holds := _read_holds(out)) is None:
        return None
    try:
        return sum(float(v["usd"]) for v in _live_holds(holds, now).values())
    except (KeyError, TypeError, ValueError):
        return None


@contextmanager
def _hold(out: Path, url: str, room: Callable[[float], float]) -> Iterator[float]:
    """Hold for a session on *url* what ``room(held by others)`` gives, for as long as the block runs: read and
    written under one lock, so two bots never take the same dollars. A killed pass's hold ends with the PR's lease.
    Each hold has its own key: two bots can reach one PR at once, and the one its lease turns away must not replace
    or drop the hold of the one at work."""
    file = out / pack_loop.REPORT_DIR / HOLDS
    key = f"{url} {uuid.uuid4().hex}"
    with pr_lease.locked(file):
        at = datetime.now(UTC)
        held = _held(out, at)
        usd = 0.0 if held is None else max(0.0, round(room(held), 4))
        if usd:
            atomic_write_text(file, json.dumps({**_live_holds(_read_holds(out) or {}, at), key: {
                "usd": usd, "until": (at + timedelta(seconds=pr_lease.LEASE_S)).isoformat(timespec="seconds")}}))
    try:
        yield usd
    finally:
        if usd:
            with pr_lease.locked(file):
                atomic_write_text(file, json.dumps({k: v for k, v in (_read_holds(out) or {}).items() if k != key}))


# ── asking for a pass ────────────────────────────────────────────────────────

def request(output_dir: str | Path, name: str, by: str, *, now: datetime | None = None) -> dict[str, str]:
    """Ask for bot *name*'s next pass to skip its retry wait. It changes nothing else: the timer starts the pass, and
    the switch, the caps, the leases and each PR's number of attempts hold as ever. A second ask replaces the first."""
    if name not in BOTS:
        raise ValueError(f"unknown bot {name!r}; one of {', '.join(BOTS)}")
    file = Path(output_dir) / pack_loop.REPORT_DIR / REQUESTS
    row = {"by": by, "at": (now or datetime.now(UTC)).isoformat(timespec="seconds")}
    with pr_lease.locked(file):
        atomic_write_text(file, json.dumps({**pr_lease.read_map(file), name: row}, indent=1, sort_keys=True))
    return row


def take_request(out: Path, name: str) -> str:
    """Who asked for this pass, the ask used up; "" when nobody did."""
    file = out / pack_loop.REPORT_DIR / REQUESTS
    if name not in pr_lease.read_map(file):
        return ""
    with pr_lease.locked(file):
        asks = pr_lease.read_map(file)
        row = asks.pop(name, {})
        atomic_write_text(file, json.dumps(asks, indent=1, sort_keys=True))
    return str(row.get("by") or "")


def status(output_dir: str | Path, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Each bot: whether it is on, where its standing agent stands, who asked for a pass, and its last pass."""
    out = Path(output_dir)
    asks = pr_lease.read_map(out / pack_loop.REPORT_DIR / REQUESTS)
    rows = []
    for name, state in BOTS.items():
        row: dict[str, Any] = {"bot": name, "works": state, "enabled": False, "status": "unknown", "why": "",
                               "requested_by": str((asks.get(name) or {}).get("by") or ""),
                               "last_pass": pr_fixes.last_pass(out, name)}
        try:
            who = bot(name)
            st = standing_agents.state(standing_agents.get(who.agent_id), out, now=now)
            row |= {"enabled": who.enabled, "status": st.status if who.enabled else "off", "why": st.why}
        except (KeyError, ValueError, OSError, yaml.YAMLError) as exc:
            row["why"] = f"its settings can't be read: {type(exc).__name__}"
        rows.append(row)
    return rows


def _no_mirror_fetch(_repo: str) -> str:
    """The CI pass's mirror sync, for the scanner: none. A PR's session works from its branch in the working checkout,
    never from the mirror, and a fetch every few minutes all day would race the nightly full sync
    (``conductor/mirrors.py``), which takes no lock with the loops."""
    return ""


def render(rep: Pass) -> str:
    lines = [f"{rep.bot} {rep.started_at}: {rep.looked_at} blocked agent PR(s), {len(rep.todo)} to work, "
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
