"""Early warning (#364): alert when an expected signal goes missing.

Two stages failed silently for days in late 2026: Haiku merge audits 404'd on a stale Ollama endpoint from 11-22 to
12-05, and semgrep refused ``--config=auto`` with metrics off from 11-28 to 12-05. Both ran and produced nothing, and
each only logged a warning. So these checks look for a signal that should be there, not for an error in a log:

- ``model``: a free ``count_tokens`` for each Anthropic model a lane is configured with (scan, conductor, workers,
  PR review). A wrong endpoint or a dead key fails here before it fails every call.
- ``lanes``: a spend lane that spent on several of the last 7 days and nothing in the last day. A broken model stops
  spend first; this caught the Haiku failure the day after it began, in a replay of the ledger.
- ``retries``: merges the poll stopped retrying (at ``merge_retry_max``) or that stayed unaudited for 2 days.
- ``poll``: a repo whose dev tip the hourly poll couldn't read for a day (a 404 is a token that can't see the repo).
- ``canary``: a seeded file every installed scanner must flag. A scanner that is installed but flags nothing is
  failing; one that isn't installed is a warning, since its findings never appear.
- ``spend`` (#501), per provider account (Anthropic, xAI, Gemini, OpenAI), every profile's spend: a provider that
  was spending and stopped (a dead key, spent credit: the ``lanes`` rule applied to the provider's spend outside
  campaign lanes), a jump (the last 24h over ``watchdog.jump_factor`` times the 7 days before, and over
  ``watchdog.jump_floor_usd``), a month heading within ``watchdog.cap_margin_pct`` of its cap at the 7-day burn,
  and recorded credit running out before the reset (``auditor/provider_credit.py``'s math).
- ``prices`` (#501): a model used in the last 30 days of the ledger, or configured (the scan providers in
  config/generator.yaml, the conductor's lanes, the hunter loop, ``AI_AUDIT_OUTSIDE_MODELS``, the pack-loop tiers),
  with no rate in ``spend_ledger.PRICES`` (it is charged the dearest rate), and each ``PRICE_CHANGES`` date
  within ``watchdog.price_change_notice_days``. Both are warnings sent once (a notice), not daily failures.
- ``tokens`` (#512): a live agent token expiring within ``tokens.expiry_notice_days``, and one with no write
  request for ``tokens.unused_days`` (a candidate to revoke). Notices, once per token; never the token itself.
- ``forecast``: a scheduled paid run (the nightly batch review and its pack classification, the pack loop, the
  night conductor, the weekly wiki refresh and bughunt) due within ``spend.warn_hours_before`` whose expected cost
  (the most its recent runs spent, plus ``spend.warn_margin_pct``) a cap it draws on won't cover: its lane's, its
  provider's monthly total, or recorded credit (``auditor/spend_forecast.py``). A notice, once per run and cap.
  Also one notice a morning when Claude's credit or monthly total won't last until 08:00 local, with about when it
  runs out, and a weekly one when no recent credit reading is recorded (nothing can warn without it).
- ``refusals``: a provider that refused its latest sessions (:data:`REFUSED_RUN` or more in a row in a day, or one that ended its night), or an
  agent box that refused to start that many.
- ``circuits``: an open timeout circuit (``auditor/validate_circuit.py``): a repo whose tests timed out
  ``validate.timeout_breaker_runs`` times in a row on one base commit, so validate_patch refuses it there.
- ``merges`` (#546 task 5): the nightly merge reconciliation (``auditor/merge_enforcement.py``). A merge into dev
  by the merge identity that the route's log doesn't hold is a failure (its credential was used elsewhere); one by
  anyone but the identity and the owner, or whose merger couldn't be read, a notice once per set of merge shas. The
  owner's merges never alert, nor does anything before a merge identity is configured, except a notice once per PR
  for a merge whose route call ended in error (who merged it is unproven until then). A reconciliation over two days
  old, or one that couldn't read a repo, is a warning.
- ``night``: the nightly pack loop's last start that reached its work (``auditor/night_start.py``). None in 30 hours while
  Anthropic has a night budget is a warning, once per last start: a night with no loop is otherwise silent.
- ``standing``: a recurring agent job (``auditor/standing_agents.py``) with no run recorded past its cadence, its
  term over with no verdict, or stopped (failed runs in a row, spend over its cap). A notice, once per case: the
  job stays quiet when all is well, so nothing else tells quiet from dead.
- ``services``: a service a scheduled job needs (the database, the API at its public address, GitHub, Redis, the report
  archive, search, the embedder, the outside models' APIs, the status webhooks) that doesn't answer, with the jobs that
  need it (``auditor/service_checks.py``). A failure, or a warning for one the jobs can go on without.
- ``dev_red`` (#1895): a check broken on a repo's ``dev`` that :data:`auditor.dev_blocked.NOTICE_AT` or more of its PRs
  are parked for. A notice, once per repo and check: no fix session runs on them until somebody fixes ``dev``. Also a
  red ``dev`` that has held a repo's every merge for :data:`DEV_HELD` (the merge route's ``dev_red``).
- ``interactive`` (#1611): interactive Claude Code usage (``auditor/session_usage.py``) not collected in full for
  ``session_usage.STALE_DAYS`` days, long before the transcripts it reads are deleted. A failure, also when none was
  ever made; a warning, sent once, while the last collection left something out.
- ``jobs``: a scheduled job whose last run failed, whose timer is off, or whose next run is missing or long past.
- ``box`` (#1158): the agent box's live isolation probe (``auditor/agent_box_probe.py``), run once a day and when the
  image, proxy, network, box code or config changed: a real box that reached what it must not (the host's environment
  and files, the Docker socket, a writable root, the LAN, a host off the egress list, a route past the proxy) is a
  failure, one per property; so is a probe that couldn't run. Nothing with the box off. No model call. Which property
  fails is a person's to read (``auditor/watchdog_report.py``).
- ``bombadil``: the nightly ingest of the repos' scheduled Bombadil runs (``auditor/bombadil_nightly.py``). A failure
  for each repo it couldn't ingest, when the step raised or had no mirror to look in, and once it hasn't run for
  ``bombadil_nightly.STALE_H`` hours; a notice for a run that failed on GitHub and gave no finding.

The web app shows every failure (``auditor/alerts.py``), with how long it has held (``since``, kept across runs).

The host timer runs every check, then ``model`` and ``canary`` again inside the API container (where merge audits run,
with its own env and its own semgrep), so a container whose env drifted from ``.env`` is caught too. A failure is sent
to the status webhooks once per reason (``alert_key`` when set, so a figure that moves every hour doesn't re-page)
and again after a day; a recovery is sent once, and only when what failed was looked at again (``Check.unread``); a
warning with an ``alert_key`` is a notice, sent once per key.
Every threshold is in config/limits.yaml under ``watchdog`` (``tokens`` for the token check). Nothing here calls a paid model.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from auditor import limits
from auditor.fsutil import atomic_write_text
from auditor.watchdog_report import DETAIL_NAME, REPORT_NAME, public_rows, read_report

logger = logging.getLogger(__name__)

ALERT_STATE_NAME = "watchdog_alerts.json"
ALERT_EVERY_S = 24 * 3600
DEV_HELD = timedelta(hours=1)  # a red dev holding every merge this long is told; a rerun or a fix is quicker
CHECKS = ("model", "lanes", "retries", "poll", "canary", "spend", "prices", "tokens", "circuits", "forecast",
          "merges", "night", "keys", "standing", "suspensions", "services", "jobs",
          "refusals", "dev_red", "interactive", "box", "bombadil")
CONTAINER_CHECKS = ("model", "canary")
DAY = 86400.0
CLOCK_SKEW_S = 300.0  # a stamp further ahead of now than this is a bad one, not a fast clock

# A shell=True call and an eval: semgrep's p/default flags both (subprocess-shell-true, eval-detected), and bandit
# flags both (B602, B307). Anything that runs a scanner on this and gets nothing back is not scanning.
CANARY_PY = '''import subprocess


def run(cmd):
    subprocess.call(cmd, shell=True)
    return eval(cmd)
'''


@dataclass(slots=True)
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str
    next_step: str = ""
    # What a repeat alert is judged on in place of the detail (one whose figures change every run), and on a
    # warning, what makes it a notice: sent once per key.
    alert_key: str = ""
    affects: list[str] = field(default_factory=list)  # the jobs that stop or lose something while it holds
    commands: list[str] = field(default_factory=list)  # what next_step has you run on the host, each one pasteable
    # The check couldn't look (it crashed, or what it reads is missing, stale or unreadable), so a failure of its family
    # that this run doesn't name may still hold: alert() clears none of them.
    unread: bool = False

    @property
    def step(self) -> str:
        """The next step with its commands, as one line of text."""
        from auditor.service_checks import step_text

        return step_text(self.next_step, self.commands)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


# ── model ───────────────────────────────────────────────────────────────────

def _anthropic_probe(model: str) -> str:
    """'' when ``count_tokens`` for *model* succeeds on the SDK's default URL and key, else why not. Free."""
    from auditor.llm_client import probe_anthropic_model

    return probe_anthropic_model(model)


def _scan_probe() -> tuple[bool, str, str]:
    from auditor.llm_client import LLMClient

    client = LLMClient()
    ok, reason = client.health_check()
    return ok, str(reason), f"{client.provider}/{client.model}"


def check_models(*, scan_probe: Callable[[], tuple[bool, str, str]] | None = None,
                 probe: Callable[[str], str] | None = None) -> list[Check]:
    """One check for the scan model (through the client the scan uses, so its endpoint is the one probed) and one
    per distinct Anthropic model the conductor's lanes use. A non-Anthropic model is listed, not probed."""
    from conductor.llm import _is_anthropic, load_conductor_models

    out: list[Check] = []
    try:
        ok, reason, label = (scan_probe or _scan_probe)()
    except Exception as exc:  # noqa: BLE001 — a probe that can't run is a failed probe
        ok, reason, label = False, f"{type(exc).__name__}: {exc}", "scan"
    out.append(Check(f"model:scan ({label})", "ok" if ok else "fail", reason[:400],
                     "" if ok else "Check AI_AUDIT_LLM_PROVIDER/MODEL/ENDPOINT and the key in .env, then recreate "
                                   "audit-api (docker compose up -d audit-api) so it reads them"))
    models = load_conductor_models()
    lanes: dict[str, list[str]] = {}
    for lane, model in (("conductor", models.conductor), ("workers", models.workers),
                        ("pr_review", models.pr_review)):
        lanes.setdefault(model, []).append(lane)
    run = probe or _anthropic_probe
    for model, names in lanes.items():
        name = f"model:{'+'.join(names)} ({model})"
        if not _is_anthropic(model):
            out.append(Check(name, "ok", "not probed (not an Anthropic model)"))
            continue
        why = run(model.split("/", 1)[-1])
        out.append(Check(name, "fail" if why else "ok", why or "ok (count_tokens)",
                         "Check the model name and ANTHROPIC_API_KEY in .env" if why else ""))
    return out


# ── lanes ───────────────────────────────────────────────────────────────────

# Lanes that run in campaigns (an eval, a one-off labelling pass), so a quiet day after one is expected; and the PR
# scanner's, which spends only while an agent PR is blocked, and the issues audit's, which waits for merged PRs (a
# quiet day is each working; its standing agent's record shows the timer alive).
DEFAULT_QUIET_IGNORE = "eval,fixer_eval,recurrence,prose_rules,ask,pr_scanner,issues_audit,pr_audit"


@dataclass(slots=True)
class _Quiet:
    key: str
    last: float
    days: int      # days of the week up to its last spend it spent on
    usual: float   # its longest silence that week, seconds
    expired: bool  # past the watch window: reported once as no longer watched

    @property
    def since(self) -> str:
        return datetime.fromtimestamp(self.last, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _gone_quiet(stamps: dict[str, list[float]], now: float, *, quiet_s: float, active_days: int,
                max_s: float) -> list[_Quiet]:
    """Keys (lanes, providers) that spent on at least *active_days* days of the week up to their last spend and
    on nothing since for longer than *quiet_s* or their own longest silence that week, whichever is longer: a
    nightly key that skips a night isn't stopped, one that spends every few hours is after a day. Activity is
    measured before the last spend, not before now, so a stopped key doesn't read as recovered when its busy days
    age out. Quiet for over *max_s*, a key is returned once more with ``expired`` (the day after), then dropped."""
    out: list[_Quiet] = []
    for key in sorted(stamps):
        ts = sorted(stamps[key])
        last = ts[-1]
        week = [t for t in ts if t > last - 7 * DAY]
        days = len({int(t // DAY) for t in week})
        usual = max((b - a for a, b in zip(week, week[1:], strict=False)), default=0.0)
        if last >= now - max(quiet_s, usual) or days < active_days:
            continue
        if last < now - max_s:
            if last >= now - max_s - DAY:
                out.append(_Quiet(key, last, days, usual, True))
            continue
        out.append(_Quiet(key, last, days, usual, False))
    return out


def _ignored_lanes() -> set[str]:
    return {s.strip() for s in os.getenv("AI_AUDIT_WATCHDOG_QUIET_IGNORE", DEFAULT_QUIET_IGNORE).split(",")
            if s.strip()}


def check_lanes(*, ledger_path: str | Path | None = None, now: float | None = None) -> list[Check]:
    """A lane that spent on at least ``AI_AUDIT_WATCHDOG_ACTIVE_DAYS`` (3) days of the week up to its last spend,
    and nothing in the last ``AI_AUDIT_WATCHDOG_QUIET_H`` (24) hours, has stopped: a model or endpoint failure stops
    spend before anything else shows it. It stays flagged until it spends again, for up to
    ``watchdog.quiet_max_days`` (config/limits.yaml); then it is reported once as no longer watched. Activity is measured
    before the last spend, not before now, so a stopped lane doesn't read as recovered when its busy days age out.
    Campaign lanes (``AI_AUDIT_WATCHDOG_QUIET_IGNORE``) are skipped."""
    from auditor.spend_ledger import DEFAULT_PATH, SpendLedger

    now = time.time() if now is None else now
    quiet_s = _int_env("AI_AUDIT_WATCHDOG_QUIET_H", 24) * 3600
    active_days = _int_env("AI_AUDIT_WATCHDOG_ACTIVE_DAYS", 3)
    max_s = limits.number("watchdog.quiet_max_days") * DAY
    ignore = _ignored_lanes()
    db = Path(ledger_path or os.getenv("AI_AUDIT_SPEND_DB", DEFAULT_PATH))
    if not db.is_file():
        return [Check("lanes", "warn", f"no spend ledger at {db}", "Nothing to compare against yet", unread=True)]
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(spend)")}
            # One day past the watch window, so a lane that just left it is reported once as no longer watched.
            where, args = "ts >= ? AND ts < ?", [now - max_s - 8 * DAY, now]
            if "profile" in cols:
                where += " AND profile = ?"
                args.append(SpendLedger.scope())
            rows = [(lane, float(ts)) for lane, ts in conn.execute(f"SELECT lane, ts FROM spend WHERE {where}", args)]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [Check("lanes", "fail", f"spend ledger {db} unreadable: {exc}", "Check the file and its mount", unread=True)]
    stamps: dict[str, list[float]] = {}
    for lane, ts in rows:
        stamps.setdefault(lane, []).append(ts)
    recent = sum(1 for ts in stamps.values() if max(ts) >= now - 7 * DAY)
    out: list[Check] = []
    for q in _gone_quiet({k: v for k, v in stamps.items() if k not in ignore}, now, quiet_s=quiet_s,
                         active_days=active_days, max_s=max_s):
        if q.expired:
            out.append(Check(f"lanes:{q.key}", "ok", f"quiet since {q.since}, over the watch window: no longer "
                             "watched until it spends again"))
            continue
        out.append(Check(f"lanes:{q.key}", "fail",
                         f"spent on {q.days} days of the week up to {q.since}, nothing since (its longest "
                         f"silence that week was {q.usual / 3600:.0f}h)",
                         f"Find what stopped the {q.key} lane: its timer or service log, then the model check. "
                         "If the lane is finished, add it to AI_AUDIT_WATCHDOG_QUIET_IGNORE"))
    if not any(c.status == "fail" for c in out):
        out.append(Check("lanes", "ok", f"{recent} lane(s) spent in the last 7 days; none went quiet"))
    return out


# ── spend per provider ─────────────────────────────────────────────────────

def _ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)


def _usd(v: float) -> str:
    return f"${v:,.2f}"


def check_spend(*, ledger_path: str | Path | None = None, now: float | None = None) -> list[Check]:
    """Per provider account (``provider_credit.account_of``: an outside provider's own, else Anthropic's), every
    profile's spend, since one account pays for all:

    - **stopped**: the ``lanes`` rule (:func:`_gone_quiet`) on the provider's spend outside campaign lanes, with
      ``watchdog.provider_quiet_hours`` and ``watchdog.provider_active_days``: a dead key or spent credit stops
      spend first. Expected only of a provider that was spending, never by the calendar.
    - **jump**: its last 24h over ``watchdog.jump_factor`` times its daily average over the 7 days before and over
      ``watchdog.jump_floor_usd``. No spend in those 7 days: no average to jump from, no alert.
    - **cap**: this budget month's spend plus the 7-day burn to the reset within ``watchdog.cap_margin_pct`` of the
      provider's cap (Anthropic's is ``spend.total_usd``), or already at it.
    - **credit**: a recorded credit reading (``ai-audit credit set``) that runs out before the reset at that burn.

    Manual entries and ``baseline:`` one-offs count toward the month's spend, as the caps count them, but not
    toward the burn, a jump or activity (``provider_credit``'s rule). Read-only on the ledger."""
    from auditor import provider_credit
    from auditor.providers import BY_ID, PROVIDERS, key_var
    from auditor.spend_ledger import DEFAULT_PATH, budget_month_start

    now = time.time() if now is None else now
    db = Path(ledger_path or os.getenv("AI_AUDIT_SPEND_DB", DEFAULT_PATH))
    if not db.is_file():
        return [Check("spend", "warn", f"no spend ledger at {db}", "Nothing to compare against yet", unread=True)]
    today = datetime.fromtimestamp(now).date()
    start = budget_month_start(today)
    start_ts = datetime(start.year, start.month, start.day).timestamp()
    reset = provider_credit.next_reset(start)
    burn_from = today - timedelta(days=provider_credit.BURN_DAYS - 1)
    burn_ts = datetime(burn_from.year, burn_from.month, burn_from.day).timestamp()
    max_s = limits.number("watchdog.quiet_max_days") * DAY
    since = min(start_ts, burn_ts, now - max_s - 8 * DAY)
    try:
        conn = _ro(db)
        try:
            rows = [(float(t), lane, model, note, float(c)) for t, lane, model, note, c in conn.execute(
                "SELECT ts, lane, model, COALESCE(note,''), cost_usd FROM spend WHERE ts >= ? AND ts < ?",
                (since, now))]
            readings: dict[str, tuple[float, float, float]] = {}  # provider → (at, usd, spent since)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='credit_reading'").fetchone():
                for p in PROVIDERS:
                    got = conn.execute("SELECT ts, usd FROM credit_reading WHERE provider = ? AND ts <= ? "
                                       "ORDER BY ts DESC, rowid DESC LIMIT 1", (p.id, now)).fetchone()
                    if got:
                        spent = sum(float(c) for m, c in conn.execute(
                            "SELECT model, cost_usd FROM spend WHERE ts > ? AND ts < ?", (got[0], now))
                            if provider_credit.account_of(m) == p.id)
                        readings[p.id] = (float(got[0]), float(got[1]), spent)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [Check("spend", "fail", f"spend ledger {db} unreadable: {exc}", "Check the file and its mount", unread=True)]

    ignore = _ignored_lanes()
    one_off = provider_credit.ONE_OFF_PREFIX
    month: dict[str, float] = {}
    burn: dict[str, float] = {}
    day: dict[str, float] = {}
    week: dict[str, float] = {}
    stamps: dict[str, list[float]] = {}
    for ts, lane, model, note, usd in rows:
        acc = provider_credit.account_of(model)
        if ts >= start_ts:
            month[acc] = month.get(acc, 0.0) + usd
        if model == "manual" or note.startswith(one_off):
            continue
        if ts >= burn_ts:
            burn[acc] = burn.get(acc, 0.0) + usd
        if ts >= now - DAY:
            day[acc] = day.get(acc, 0.0) + usd
        elif ts >= now - 8 * DAY:
            week[acc] = week.get(acc, 0.0) + usd
        if lane not in ignore:
            stamps.setdefault(acc, []).append(ts)

    out: list[Check] = []
    quiet_s = limits.number("watchdog.provider_quiet_hours") * 3600
    for q in _gone_quiet(stamps, now, quiet_s=quiet_s, active_days=limits.count("watchdog.provider_active_days"),
                         max_s=max_s):
        p = BY_ID.get(q.key)
        label = p.label if p else q.key
        if q.expired:
            out.append(Check(f"spend:{q.key}:stopped", "ok", f"{label}: no spend since {q.since}, over the watch "
                             "window: no longer watched until it spends again"))
            continue
        out.append(Check(f"spend:{q.key}:stopped", "fail",
                         f"{label} spent on {q.days} days of the week up to {q.since}, nothing since (its longest "
                         f"silence that week was {q.usual / 3600:.0f}h)",
                         f"Check {key_var(q.key) if p else 'its key'} and the provider's console: a revoked key, spent "
                         "credit or a billing stop looks like this. Then the lanes that call it (ai-audit budget)"))

    factor = limits.number("watchdog.jump_factor")
    floor = limits.number("watchdog.jump_floor_usd")
    for acc in sorted(day):
        avg = week.get(acc, 0.0) / 7
        if avg > 0 and day[acc] >= floor and day[acc] > factor * avg:
            out.append(Check(f"spend:{acc}:jump", "fail",
                             f"{_usd(day[acc])} in the last 24h, {day[acc] / avg:.1f}x its {_usd(avg)}/day "
                             f"average over the 7 days before (flagged over {factor:g}x and {_usd(floor)})",
                             "Find the lane and the run behind it (ai-audit budget, /ui/usage/lanes): a loop that "
                             "doesn't stop, or a campaign bigger than planned", alert_key="jump"))

    margin = limits.number("watchdog.cap_margin_pct")
    caps = {"anthropic": limits.usd("spend.total_usd"), **limits.provider_caps()}
    # What today has spent is in the month already, so only the rest of today is still to burn, not a whole day.
    days_left = max(0.0, (datetime(reset.year, reset.month, reset.day).timestamp() - now) / DAY)
    for acc, cap in caps.items():
        spent, per_day = month.get(acc, 0.0), burn.get(acc, 0.0) / provider_credit.BURN_DAYS
        key = "spend.total_usd" if acc == "anthropic" else f"spend.providers.{acc}_usd"
        projected = spent + per_day * days_left
        if not cap or cap <= 0 or projected < cap * (1 - margin / 100):
            continue
        if spent >= cap:
            out.append(Check(f"spend:{acc}:cap", "fail",
                             f"{_usd(spent)} spent this budget month, at or over its {_usd(cap)} cap "
                             f"({key}): its calls are refused until the {reset} reset",
                             f"Raise {key} in {limits.spend_file()} if the spend is meant", alert_key="over"))
            continue
        hit = (f"reaching the cap ~{today + timedelta(days=math.ceil((cap - spent) / per_day))}"
               if projected >= cap else f"within {margin:g}% of the cap")
        out.append(Check(f"spend:{acc}:cap", "fail",
                         f"{_usd(spent)} of its {_usd(cap)} cap ({key}) spent this budget month; at "
                         f"{_usd(per_day)}/day (its 7-day burn) it heads for {_usd(projected)} by the {reset} "
                         f"reset, {hit}",
                         f"Find the lane that is burning (ai-audit budget), or raise {key} in {limits.spend_file()} if "
                         "the use is meant: at the cap every call to it is refused", alert_key="near"))

    for acc, (at, usd, spent) in sorted(readings.items()):
        per_day = burn.get(acc, 0.0) / provider_credit.BURN_DAYS
        ro = provider_credit.run_out(usd - spent, per_day, today, reset)
        if ro and ro["warn"]:
            read = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d")
            out.append(Check(f"spend:{acc}:credit", "fail",
                             f"credit ~{_usd(usd - spent)} left ({_usd(usd)} read {read}, {_usd(spent)} spent "
                             f"since) runs out ~{ro['date']} at {_usd(per_day)}/day, before the {reset} reset",
                             f"Top up the account, then record the new balance: ai-audit credit set {acc} <usd>",
                             alert_key="credit"))

    if not any(c.status == "fail" for c in out):
        active = sum(1 for v in stamps.values() if max(v) >= now - 7 * DAY)
        out.append(Check("spend", "ok", f"{active} provider(s) spent in the last 7 days; none stopped, jumped or "
                         "near a cap"))
    return out


# ── prices ──────────────────────────────────────────────────────────────────

def configured_models(root: Path | None = None) -> list[tuple[str, str, bool]]:
    """(where, model, in_use) for every paid model the config names: the scan provider map in generator.yaml
    (``in_use`` only for the selected one), the conductor's lanes, the hunter loop, the outside models
    (``AI_AUDIT_OUTSIDE_MODELS``, whether or not their key is set), the pack-loop tiers and each job's model or mix. Local models
    (Ollama, a localhost endpoint) are left out: they have no price."""
    import yaml

    from auditor import outside_models, pack_loop
    from auditor.config import load_model_provider_config
    from auditor.profile import REPO_ROOT, config_path
    from conductor.hunter_loop import loop_model
    from conductor.llm import load_conductor_models

    gen = config_path("generator.yaml", (root or REPO_ROOT) / "config" / "generator.yaml")
    raw = (yaml.safe_load(gen.read_text(encoding="utf-8")) if gen.is_file() else None) or {}
    scan = load_model_provider_config(gen)
    out: list[tuple[str, str, bool]] = []

    def local(name: str, entry: dict[str, Any]) -> bool:
        endpoint = str(entry.get("endpoint") or "")
        parsed = urlparse(endpoint if "://" in endpoint else f"//{endpoint}")
        return name == "ollama" or parsed.hostname in {"localhost", "127.0.0.1", "::1"}

    for name, entry in (raw.get("providers") or {}).items():
        if isinstance(entry, dict) and entry.get("model") and not local(name, entry):
            if name != scan.provider:
                out.append((f"generator.yaml providers.{name}", str(entry["model"]), False))
    if scan.provider != "ollama" and not local(scan.provider, {"endpoint": scan.endpoint}):
        out.append((f"scan ({scan.provider})", scan.model, True))
    models = load_conductor_models(gen)
    for lane, model in (("conductor", models.conductor), ("workers", models.workers),
                        ("pr_review", models.pr_review), ("hunter loop", loop_model(gen)[0] or "")):
        if model:
            out.append((lane, model, True))
    for m in os.getenv("AI_AUDIT_OUTSIDE_MODELS", outside_models.DEFAULT_MODELS).split(","):
        if m.strip():
            out.append(("outside models", m.strip(), True))
    for tier, model in (("opus", pack_loop.MODEL), ("sonnet", pack_loop.SONNET), ("haiku", pack_loop.HAIKU)):
        out.append((f"pack loop {tier}", model, True))
    from auditor import comparisons, job_models, model_registry

    for job in model_registry.REGISTRY.jobs:
        out += [(f"job {job}", model, True) for model in job_models.plan(job).models]
    for model in comparisons.models():  # every arm; an unpriced one is charged the dearest rate: its budget buys less
        out.append(("pack loop comparison arm", model, True))
    from auditor.spend_ledger import LOCAL_PROVIDERS

    return [(w, m, u) for w, m, u in out if not m.startswith(LOCAL_PROVIDERS)]


def _rates(name: str, day: date) -> tuple[float, float]:
    """*name*'s list rate on *day* (PRICES with every PRICE_CHANGES entry up to it), free tier or not."""
    from auditor.spend_ledger import PRICE_CHANGES, PRICES

    rates = PRICES[name]
    for since, changed in sorted(PRICE_CHANGES.get(name, [])):
        if day >= since:
            rates = changed
    return rates


def agent_models(now: float) -> list[tuple[str, str]]:
    """(where, model) for every agent the token store holds a live token for and every agent whose token made a
    write request in the last 30 days (the action log): the model its agent id names (``grok-cli:grok-4`` →
    ``grok-4``, ``action_record.model_of_agent``). An interactive agent's spend is in no ledger row, so this is how
    its model is seen at all. [] for a source that can't be read."""
    from auditor import action_log, agent_tokens
    from auditor.action_record import model_of_agent

    out: list[tuple[str, str]] = []
    try:
        for r in agent_tokens.listing():
            if (r.get("agent") and not r.get("revoked") and not agent_tokens.is_job(str(r["agent"]))
                    and (m := model_of_agent(str(r["agent"])))):
                out.append((f"agent token {r['agent']}", m))
    except Exception as exc:  # noqa: BLE001 — the other sources still count
        # the class only: a YAML error quotes the line it choked on, and the store is token material
        logger.info("prices: agent store unreadable: %s", type(exc).__name__)
    since = datetime.fromtimestamp(now - 30 * DAY, timezone.utc).isoformat(timespec="seconds")
    seen: set[str] = set()
    try:
        for row in action_log.read():
            caller = str(row.get("caller") or "")
            if caller.startswith("agent:") and str(row.get("at") or "") >= since and caller not in seen:
                seen.add(caller)
                if m := model_of_agent(caller.removeprefix("agent:")):
                    out.append((f"requests by {caller.removeprefix('agent:')}", m))
    except Exception as exc:  # the other sources still count
        logger.info("prices: action log unreadable: %s", exc, exc_info=True)
    return out


def check_prices(*, ledger_path: str | Path | None = None, now: float | None = None,
                 configured: Callable[[], list[tuple[str, str, bool]]] | None = None,
                 agents: Callable[[float], list[tuple[str, str]]] | None = None) -> list[Check]:
    """A model with no rate in PRICES (charged the dearest known rate, so its spend reads high and can starve a
    cap) that the ledger recorded in the last 30 days, the config names, or an agent id names (:func:`agent_models`:
    an agent in the token store or one that made requests, whose own spend no ledger row holds); and each
    PRICE_CHANGES date within ``watchdog.price_change_notice_days``. Each is a notice: a warning sent once."""
    from auditor.spend_ledger import DEFAULT_PATH, PRICE_CHANGES, is_priced

    now = time.time() if now is None else now
    out: list[Check] = []
    used: dict[str, tuple[int, float]] = {}
    db = Path(ledger_path or os.getenv("AI_AUDIT_SPEND_DB", DEFAULT_PATH))
    if db.is_file():
        try:
            conn = _ro(db)
            try:
                used = {m: (int(n), float(t)) for m, n, t in conn.execute(
                    "SELECT model, COUNT(*), MAX(ts) FROM spend WHERE ts >= ? AND ts < ? AND model != 'manual' "
                    "GROUP BY model", (now - 30 * DAY, now))}
            finally:
                conn.close()
        except sqlite3.Error as exc:
            out.append(Check("prices:ledger", "warn", f"spend ledger {db} unreadable: {exc}",
                             "Check the file and its mount", unread=True))
    where: dict[str, list[str]] = {}
    in_use: dict[str, bool] = {}
    for w, m, u in (configured or configured_models)():
        where.setdefault(m, []).append(w)
        in_use[m] = in_use.get(m, False) or u
    by_agent: dict[str, list[str]] = {}
    for w, m in (agents or agent_models)(now):
        if w not in by_agent.setdefault(m, []):
            by_agent[m].append(w)
    for model in sorted(set(used) | set(where) | set(by_agent)):
        if is_priced(model):
            continue
        said = []
        if model in used:
            n, last = used[model]
            said.append(f"{n} ledger row(s) in the last 30 days, the last "
                        f"{datetime.fromtimestamp(last, timezone.utc).strftime('%Y-%m-%d')}")
        if model in where:
            said.append("configured in " + ", ".join(where[model])
                        + ("" if in_use[model] or model in used else " (not selected)"))
        if model in by_agent:
            said.append("named by " + ", ".join(by_agent[model]))
        out.append(Check(f"prices:{model}", "warn",
                         f"{model} has no rate in PRICES ({'; '.join(said)}): its calls are charged the dearest "
                         "known rate, so its spend reads high against the caps",
                         "Add its list price to config/models.yaml (from the provider's price page), "
                         "or change the config to a priced model", alert_key="unpriced"))
    notice = limits.number("watchdog.price_change_notice_days")
    today = datetime.fromtimestamp(now).date()
    for name, changes in sorted(PRICE_CHANGES.items()):
        for when, new in sorted(changes):
            days = (when - today).days
            if not 0 <= days <= notice:
                continue
            old = _rates(name, when - timedelta(days=1))
            out.append(Check(f"prices:change:{name}:{when}", "warn",
                             f"{name} goes from ${old[0]:.2f}/${old[1]:.2f} to ${new[0]:.2f}/${new[1]:.2f} per 1M tokens "
                             f"(input/output) on {when}, in {days} day(s)",
                             f"Check the lanes that use it still fit their caps at the new rate ({limits.spend_file()}), "
                             "or move them to another model", alert_key=f"{when}"))
    if not out:
        out.append(Check("prices", "ok", f"{len(used)} model(s) used in the last 30 days and {len(where)} "
                         f"configured, all priced; no price change within {notice:g} days"))
    return out


# ── agent tokens (#512) ─────────────────────────────────────────────────────

# The product names agent clients put in User-Agent, as the action log records them.
AGENT_CLIENTS = frozenset({"claude-code", "Cursor", "antigravity-client"})


def _agent_on_the_shared_token(row: dict[str, Any]) -> str:
    """What says this write request came from an agent though it carried the shared token, or "". The labels are the
    client's own (``action_log``: Origin), so this only tells a person where to look; nothing gates on it."""
    if row.get("caller") != "token":
        return ""
    ua, origin = str(row.get("ua") or ""), str(row.get("origin") or "")
    if ua in AGENT_CLIENTS:
        return ua
    return origin if origin == "mcp" or ":" in origin else ""  # an agent id, <tool>:<model>

def check_tokens(*, rows: list[dict[str, Any]] | None = None, actions: list[dict[str, Any]] | None = None,
                 now: float | None = None) -> list[Check]:
    """A live agent token expiring within ``tokens.expiry_notice_days``, and one with no write request in the
    action log (or since it was issued) for ``tokens.unused_days``: a candidate to revoke. Also one whose expiry or
    revocation date can't be read, which the API refuses. And write requests in the last day that an agent's client
    sent with the shared token (#762): that work counts toward no agent's merge trust. Each is a notice, sent
    once per token (and per expiry date), or per day for the shared token. Names the token by its sha256 prefix, agent and label, never the token."""
    from auditor import action_log, agent_tokens

    now = time.time() if now is None else now
    at = datetime.fromtimestamp(now, timezone.utc)
    rows = agent_tokens.listing(now=at) if rows is None else rows
    actions = action_log.read(tail_bytes=128 << 20) if actions is None else actions
    used = agent_tokens.last_used(rows, actions)
    notice = limits.number("tokens.expiry_notice_days")
    idle = limits.number("tokens.unused_days")

    def when(v: Any) -> datetime | None:
        if not v:
            return None
        try:
            t = datetime.fromisoformat(str(v))
        except ValueError:
            return None
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

    out: list[Check] = []
    shared = [(w, str(a.get("route") or "")) for a in actions if (w := _agent_on_the_shared_token(a))
              and (t := when(a.get("at"))) and 0 <= (at - t).total_seconds() < DAY]
    if shared:
        out.append(Check("tokens:shared", "warn",
                         f"{len(shared)} write request(s) in the last day came from an agent "
                         f"({', '.join(sorted({w for w, _ in shared}))}) on the shared token, so no agent is credited: "
                         f"{', '.join(sorted({r for _, r in shared})[:3])}",
                         "Give that client its own work token (ai-audit agent-token add --scope work), or have its "
                         "launcher get one from agent_tokens.session_token", alert_key=f"shared:{at.date()}"))
    live = 0
    for r in rows:
        due, exp = when(r.get("revoke_at")), when(r.get("expires"))
        if r.get("revoked") or (due and due <= at) or (exp and exp <= at) or r.get("revoke_pending"):
            continue  # gone, or rotated and on its way out
        sha, who = str(r.get("sha256") or ""), f"{r.get('agent')} ({r.get('scope')}" + (
            f", {r['label']})" if r.get("label") else ")")
        bad = [k for k in ("expires", "revoke_at") if r.get(k) and when(r[k]) is None]
        if bad:  # agent_tokens.resolve takes a date it can't read as past
            out.append(Check(f"tokens:unreadable:{sha}", "warn",
                             f"agent token {sha} for {who}: its {' and '.join(bad)} can't be read as a date, so the "
                             "API refuses it",
                             f"Issue a new one and revoke this (/ui/agents/tokens, or ai-audit agent-token revoke "
                             f"--sha {sha})", alert_key="unreadable:" + ",".join(bad)))
            continue
        live += 1
        if exp and (exp - at).total_seconds() <= notice * DAY:
            days = (exp - at).total_seconds() / DAY
            out.append(Check(f"tokens:expiring:{sha}", "warn",
                             f"agent token {sha} for {who} expires {exp.date()}, in {days:.0f} day(s)",
                             f"Rotate it (/ui/agents/tokens, or ai-audit agent-token rotate --sha {sha}) and put "
                             "the new line in that machine's suite file", alert_key=f"expires:{exp.date()}"))
        since = when(used.get(sha)) or when(r.get("created"))
        if since and (at - since).total_seconds() >= idle * DAY:
            last = f"last used {since.date()}" if used.get(sha) else f"never used since it was issued {since.date()}"
            out.append(Check(f"tokens:unused:{sha}", "warn",
                             f"agent token {sha} for {who}: {last} (no write request for {idle:g}+ days)",
                             f"Revoke it if that machine no longer runs this agent (ai-audit agent-token revoke "
                             f"--sha {sha}); a read token makes no write requests, so it is never seen in use",
                             alert_key="unused"))
    if not out:
        out.append(Check("tokens", "ok", f"{live} live agent token(s): none expiring within {notice:g} days or "
                         f"unused for {idle:g}"))
    return out


# ── merges into dev the merge route didn't make (#546 task 5) ───────────────

def _merge_key(u: dict[str, Any]) -> str:
    """A flagged merge's alert key: its merge sha, or repo#pr when there is none (a null merge commit is written as
    "None"), or a content hash when both repo and pr are missing, so two unidentified merges don't share a key and
    hide each other's alert."""
    sha = str(u.get("merge_sha") or "").strip()
    if sha and sha != "None":
        return sha[:12]
    repo = u.get("repo")
    pr = u.get("pr")
    if repo or pr:
        return f"{repo}#{pr}"
    return hashlib.sha256(json.dumps(u, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]


def check_merges(*, report: dict[str, Any] | None = None, now: float | None = None) -> list[Check]:
    """The last merge reconciliation: an out-of-band merge into dev once the merge route is live, or a stale or
    partial reconciliation. Reads the report; never calls GitHub."""
    from auditor import merge_enforcement

    now = time.time() if now is None else now
    rep = merge_enforcement.load_reconciliation() if report is None else report
    if not rep:
        return [Check("merges", "ok", "no merge reconciliation yet (the nightly run writes it)", unread=True)]
    age = _age_s(str(rep.get("at") or ""), now)
    if age is None or age < -CLOCK_SKEW_S or age > 2 * DAY:
        return [Check("merges:stale", "warn", f"the merge reconciliation is from {rep.get('at') or 'an unknown time'}",
                      "Run ai-audit merge-enforcement reconcile; the nightly repo audit runs it", unread=True)]
    out: list[Check] = []
    flagged = [u for u in rep.get("flagged") or [] if isinstance(u, dict)]
    stolen = [u for u in flagged if u.get("category") == "identity_unlogged"]
    other = [u for u in flagged if u.get("category") != "identity_unlogged"]

    def names(rows: list[dict[str, Any]]) -> str:
        return ", ".join(f"{u.get('repo')}#{u.get('pr')} by {u.get('merged_by') or 'unknown'}" for u in rows[:8])

    if stolen:
        out.append(Check("merges:identity_unlogged", "fail",
                         f"{len(stolen)} merge(s) into dev by the merge identity that the merge route's log doesn't "
                         f"hold: {names(stolen)}",
                         "Its credential was used outside the route: rotate AI_AUDIT_MERGE_TOKEN (or the GitHub App's "
                         "private key) and see "
                         "reports/merge_reconciliation.json",
                         alert_key="identity:" + ",".join(sorted(_merge_key(u) for u in stolen))))
    if other:
        out.append(Check("merges:outside_route", "warn",
                         f"{len(other)} merge(s) into dev by neither the merge identity nor the owner: {names(other)}",
                         "They bypassed the merge route: restrict dev (docs/deployment.md) and see "
                         "reports/merge_reconciliation.json",
                         alert_key="other:" + ",".join(sorted(_merge_key(u) for u in other))))
    out += [Check(f"merges:unproven:{u.get('repo')}#{u.get('pr')}", "warn",
                  f"{u.get('repo')}#{u.get('pr')} was merged into dev, but {merge_enforcement.UNPROVEN_WHY}",
                  merge_enforcement.UNPROVEN_FIX, alert_key=f"unproven:{u.get('repo')}#{u.get('pr')}")
            for u in merge_enforcement.unproven(rep)]
    if bad := merge_enforcement.unread(rep):
        why = "; ".join(f"{u['repo']}: {u['error']}" for u in bad[:8]) + (f"; {len(bad) - 8} more" if len(bad) > 8 else "")
        out.append(Check("merges:unread", "warn", f"the reconciliation couldn't read every merge into dev ({why})",
                         merge_enforcement.fixes_text(bad), unread=True))
    if not out:
        share = rep.get("share_by_route")
        out.append(Check("merges", "ok", f"{rep.get('merged', 0)} merge(s) into dev in {rep.get('days')} days, "
                         f"{rep.get('by_route', 0)} by the merge route"
                         + (f" ({share * 100:.0f}%)" if isinstance(share, int | float) else "")))
    return out


# ── merge retries and the poll ─────────────────────────────────────────────

def _age_s(stamp: str, now: float) -> float | None:
    try:
        return now - datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _state(state_path: Path | None) -> tuple[dict[str, Any], bool]:
    """The poll state, and whether there is one. Raises when it can't be read: that is not an empty state."""
    from auditor.merge_state import load_state, merge_poll_state_path

    path = Path(state_path or merge_poll_state_path())
    return load_state(path, strict=True), path.exists()


def check_retries(*, state_path: Path | None = None, now: float | None = None) -> list[Check]:
    from auditor.merge_state import attempts_of, batch_waiting, merge_retry_max

    now = time.time() if now is None else now
    state, found = _state(state_path)
    pending = dict(state.get("pending") or {})
    limit = merge_retry_max()
    # A merge waiting on its batch review (under 24 h) is waiting, not failing: never stuck or old.
    waiting = sorted(r for r, e in pending.items() if batch_waiting(e, now))
    stuck = sorted(r for r, e in pending.items() if r not in waiting and attempts_of(e) >= limit)
    old = sorted(r for r, e in pending.items() if r not in stuck and r not in waiting
                 and (_age_s(e.get("first_failed_at", ""), now) or 0) >= 2 * DAY)
    out: list[Check] = []
    if stuck:
        errors = sorted({str(pending[r].get("error") or "")[:160] for r in stuck})
        out.append(Check("retries:exhausted", "fail",
                         f"{len(stuck)} merge(s) not audited after {limit} attempts, no longer retried: "
                         f"{', '.join(stuck)}. Error(s): {' | '.join(errors)}",
                         "Fix the error, then set those entries' attempts to 0 in reports/merge_poll_state.json "
                         "(or run ai-audit merge-refresh --repo <name> --schedule); the next poll retries them"))
    if old:
        out.append(Check("retries:old", "warn", f"{len(old)} merge(s) unaudited for over 2 days: {', '.join(old)}",
                         "Read each entry's error in reports/merge_poll_state.json"))
    if not out:
        out.append(Check("retries", "ok", f"{len(pending)} merge(s) pending, none stuck"
                         + (f"; {len(waiting)} waiting on a batch review" if waiting else ""), unread=not found))
    return out


def check_poll(*, state_path: Path | None = None, now: float | None = None) -> list[Check]:
    now = time.time() if now is None else now
    hours = _int_env("AI_AUDIT_WATCHDOG_POLL_ERROR_H", 24)
    state, found = _state(state_path)
    repos = dict(state.get("repos") or {})
    failing = {r: e for r, e in repos.items() if e.get("error")}
    # a failure whose start can't be read (state from before failing_since, or a bad stamp) may be weeks old: it fails
    ages = {r: _age_s(e.get("failing_since", ""), now) for r, e in failing.items()}
    long = sorted(r for r, age in ages.items() if age is None or age >= hours * 3600)
    if long:
        detail = "; ".join(f"{r}{' (failing since: unknown)' if ages[r] is None else ''}: "
                           f"{str(failing[r]['error'])[:200]}" for r in long)
        return [Check("poll", "fail", f"{len(long)} repo(s) unreadable by the merge poll for over {hours}h: {detail}",
                      "A 404 on every branch is a GITHUB_TOKEN that can't see the repo: grant it the repo, or "
                      "drop the repo from config/repo_mirrors.yaml")]
    if failing:
        return [Check("poll", "warn", f"{len(failing)} repo(s) failed the last poll: {', '.join(sorted(failing))}")]
    return [Check("poll", "ok", f"{len(repos)} repo(s) polled cleanly", unread=not found)]


# ── canary ──────────────────────────────────────────────────────────────────

class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def check_canary(*, which: Callable[[str], str | None] | None = None) -> list[Check]:
    """Run the scanners the scans use on a seeded file. Installed and silent is a failure (with the scanner's own
    warning, which is otherwise only logged); not installed is a warning."""
    from auditor import static_tools

    which = which or static_tools.tool_path  # the lookup the scans use, so the canary can't see a tool they don't
    out: list[Check] = []
    with tempfile.TemporaryDirectory(prefix="watchdog-canary-") as tmp:
        target = Path(tmp) / "canary.py"
        target.write_text(CANARY_PY, encoding="utf-8")
        for tool, run in (("semgrep", static_tools._run_semgrep), ("bandit", static_tools._run_bandit)):
            if which(tool) is None:
                out.append(Check(f"canary:{tool}", "warn", f"{tool} is not installed here, so scans never report "
                                 f"its findings", f"Install {tool}, or stop calling it from auditor/static_tools.py",
                                 unread=True))
                continue
            cap = _Capture()
            logging.getLogger(static_tools.__name__).addHandler(cap)
            try:
                found = run("watchdog-canary", [str(target)])
            except Exception as exc:  # noqa: BLE001 — a scanner that crashes is a failed canary, reported as one
                found, cap.lines = [], [*cap.lines, f"{type(exc).__name__}: {exc}"]
            finally:
                logging.getLogger(static_tools.__name__).removeHandler(cap)
            if found:
                out.append(Check(f"canary:{tool}", "ok", f"flagged the canary ({len(found)} finding(s))"))
            else:
                why = " | ".join(cap.lines)[:400] or "no warning logged"
                out.append(Check(f"canary:{tool}", "fail", f"{tool} ran and flagged nothing on the canary: {why}",
                                 f"Run `{tool}` by hand on the canary file with the same rule config the scan uses; "
                                 f"every scan is missing its findings until it flags one"))
    return out


# ── the container ──────────────────────────────────────────────────────────

def container_name() -> str:
    return os.getenv("AI_AUDIT_WATCHDOG_CONTAINER", "audit-api").strip()


def check_container(name: str, *, runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None) -> list[Check]:
    """``model`` and ``canary`` inside the container, named ``<container>: ...``."""
    cmd = ["docker", "exec", name, "ai-audit", "watchdog", "--only", ",".join(CONTAINER_CHECKS), "--json",
           "--no-alert", "--no-container"]
    run = runner or (lambda c: subprocess.run(c, capture_output=True, text=True, timeout=600, check=False))
    try:
        proc = run(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        return [Check(f"{name}: reachable", "fail", f"docker exec failed: {exc}",
                      f"Is docker running and the {name} container up? (docker compose up -d {name})")]
    try:
        report = json.loads(proc.stdout or "")
    except ValueError:
        err = (proc.stderr or proc.stdout or "").strip()[-400:]
        step = (f"Rebuild {name} so its ai-audit has the watchdog (docker compose up -d --build {name})"
                if "invalid choice" in err else f"Start {name}: docker compose up -d {name}")
        return [Check(f"{name}: reachable", "fail", f"exit {proc.returncode}: {err or 'no output'}", step)]
    # The container always runs its checks (CONTAINER_CHECKS), and each reports at least one result: a payload
    # with none (an error object, `"checks": []`, a malformed entry) is a failed run, never "nothing to report".
    checks = report.get("checks") if isinstance(report, dict) else None
    out = [Check(f"{name}: {c['name']}", str(c["status"]), str(c.get("detail") or ""), str(c.get("next_step") or ""),
                 unread=bool(c.get("unread")))
           for c in (checks if isinstance(checks, list) else []) if isinstance(c, dict) and c.get("name") and c.get("status")]
    if not isinstance(checks, list) or not out or len(out) != len(checks):
        why = (report.get("error") if isinstance(report, dict) else None) or (proc.stderr or "").strip()[-300:]
        out.append(Check(f"{name}: reachable", "fail",
                         f"exit {proc.returncode}: its watchdog returned no usable checks"
                         + (f": {str(why)[:300]}" if why else f" ({str(proc.stdout or '')[:200]})"),
                         f"Run it by hand: docker exec {name} ai-audit watchdog --only "
                         f"{','.join(CONTAINER_CHECKS)} --json --no-alert --no-container"))
    return out


# ── the timeout circuit ─────────────────────────────────────────────────────

def check_circuits(*, output_dir: str | Path | None = None) -> list[Check]:
    from auditor import validate_circuit

    out_dir = output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    if why := validate_circuit.unreadable(out_dir):
        return [Check("circuits", "fail", f"the timeout circuits can't be read ({why}), so none holds",
                      "Move the file aside: a repo that still times out opens its circuit again", unread=True)]
    out = [Check(f"circuits:{e['repo']}", "fail",
                 f"validate_patch refuses {e['repo']} on base commit {str(e['sha'])[:12]}: its tests timed out "
                 f"{e.get('timeouts')} run(s) in a row there (limit {e.get('timeout_s')} s), since {e.get('opened_at')}",
                 validate_circuit.CLEAR_HINT, alert_key=f"{e['repo']}@{e['sha']}")
           for e in validate_circuit.open_circuits(out_dir)]
    return out or [Check("circuits", "ok", "no open timeout circuit")]


# ── scheduled runs against the caps ─────────────────────────────────────────

def check_forecast(*, output_dir: str | Path | None = None, **kw: Any) -> list[Check]:
    from auditor import spend_forecast

    return [Check(**c) for c in spend_forecast.checks(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports",
                                                      **kw)]


# ── the nightly loop's start ────────────────────────────────────────────────

NIGHT_STALE_H = 30.0  # a night's start older than this: last night's never came


def check_night(*, output_dir: str | Path | None = None, now: datetime | None = None,
                budgeted: bool | None = None) -> list[Check]:
    """When the nightly pack loop last began its work (``auditor/night_start.py``): none in :data:`NIGHT_STALE_H` hours
    while Anthropic has a night budget is a warning, since a night with no loop is otherwise silent."""
    from auditor import night_start

    out_dir = output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    now = now or datetime.now(timezone.utc)
    # a start that never got past its checks to its work (claude missing, a broken env) is no night's loop
    last = next((str(r["worked"]) for r in reversed(night_start.starts(out_dir)) if r.get("worked")), "")
    if budgeted is None:
        budgeted = limits.pack_loop_night_usd().get("anthropic") is not None
    if not budgeted:
        return [Check("night", "ok", "the nightly loop has no night budget (spend.pack_loop_night_usd.anthropic)")]
    try:
        at = datetime.fromisoformat(last) if last else None
    except ValueError:
        at = None
    if at is None or at.tzinfo is None or (now - at).total_seconds() > NIGHT_STALE_H * 3600:
        return [Check("night", "warn", f"the nightly pack loop hasn't started since {last}" if last
                      else "the nightly pack loop has no recorded start",
                      "journalctl --user -u ai-audit-batch-review.service -u ai-audit-pack-loop.service --since -1d "
                      "(the batch review starts it once its packs are ready, and again when it ends)",
                      alert_key=f"night:{last}")]
    return [Check("night", "ok", f"the nightly pack loop last started at {last}")]


# ── running and alerting ───────────────────────────────────────────────────

def check_keys() -> list[Check]:
    """An outside provider whose calls go on the suite's shared key (auditor/providers.py: own keys): its console
    then counts other services' calls, so it can't be reconciled with the spend ledger. A notice, sent once."""
    from auditor.providers import PROVIDERS, key_source

    out: list[Check] = []
    for p in PROVIDERS:
        if not p.own_env:
            continue
        src = key_source(p.id)
        if src == "shared":
            out.append(Check(f"keys:{p.id}", "warn", f"{p.label} calls go on the suite's shared {p.key_env}",
                             f"Create a key for the auditor alone in the provider's console and set {p.own_env} "
                             "(the Argus suite file or .env)", alert_key="shared"))
        elif src == "own":
            out.append(Check(f"keys:{p.id}", "ok", f"{p.label}: the auditor's own {p.own_env}"))
    return out


def check_standing(*, output_dir: str | Path | None = None, now: datetime | None = None,
                   path: str | Path | None = None) -> list[Check]:
    """Each standing agent job that missed a run, outlived its term without a verdict, stopped or keeps failing."""
    from auditor import standing_agents

    rows = standing_agents.overview(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", now=now, path=path)
    steps = {"overdue": "Its schedule may be gone (a Claude Code cron job fires only while a session is open): check "
                        "it, then copy its instruction again from /ui/timers",
             "expired": "Run it once more for its verdict, or move term.until in config/agents.yaml and "
                        "rebuild the API",
             "stopped": f"Fix the cause, then {standing_agents.RESTART}",
             "failing": "Fix the cause; its next good run clears this"}

    def step(r: dict[str, Any]) -> str:
        unit = standing_agents.RECORD_ONLY.get(r["id"])
        if unit and r["status"] in ("overdue", "failing"):  # a systemd unit, not a chat session's schedule
            return f"Read journalctl --user -u {unit}. " + (steps["failing"] if r["status"] == "failing" else
                                                             "Check that its timer still starts it")
        return steps[r["status"]]

    # a failing job records a new run each time: one notice for the streak, not one a run
    out = [Check(f"standing:{r['id']}", "warn", f"standing agent {r['id']}: {r['why']}", step(r),
                 alert_key="failing" if r["status"] == "failing" else f"{r['status']}:{r['last_run']}")
           for r in rows if r["status"] in steps]
    return out or [Check("standing", "ok", f"{len(rows)} standing agent job(s), none missed, failing or stopped")]


def check_suspensions(*, output_dir: str | Path | None = None, now: datetime | None = None) -> list[Check]:
    """Each active autonomy suspension (#273): a warning while it holds, a failure once it is past its deadline
    (``suspension.DEADLINE``) or the log can't be read. Every agent's PRs wait on it."""
    from auditor import suspension

    out_dir = output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    when = now or datetime.now(timezone.utc)
    out: list[Check] = []
    for s in suspension.active(out_dir):
        scope = f"{s.get('repo')}/{s.get('finding_class')}/{s.get('agent')}"
        if s["id"] == suspension.UNREADABLE:
            out.append(Check("suspension:unreadable", "fail", f"everything is suspended: {s['reason']}",
                             "Repair the suspension log by hand (auditor/authority_log.py)", unread=True))
            continue
        due = suspension.due(s)
        late = due is None or when > due
        auto = str(s.get("by", "")).startswith("auto:")
        step = ("Fix the checker or eval behind the gate (its P0 issue says which); it lifts the night its gates "
                "pass on a fresh run" if auto else f"Resume it once it's safe: ai-audit autonomy resume --id {s['id']}")
        out.append(Check(f"suspension:{'overdue' if late else 'held'}:{s['id']}", "fail" if late else "warn",
                         f"{s['id']} ({scope}) since {s.get('at')}, due {due.date() if due else 'unknown'}"
                         f"{', overdue' if late else ''}: {s.get('reason')}", step,
                         alert_key=f"{'overdue' if late else 'held'}:{s['id']}"))
    # named for the family of the checks above, so a lifted suspension's alert reads as cleared
    return out or [Check("suspension", "ok", "no autonomy suspension holds")]


def check_services() -> list[Check]:
    from auditor import service_checks

    return [Check(**c) for c in service_checks.check_services()]


def check_jobs(*, output_dir: str | Path | None = None, now: datetime | None = None) -> list[Check]:
    from auditor import service_checks

    out_dir = output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    return [Check(**c) for c in service_checks.check_jobs(out_dir, now=now)]


REFUSED_RUN = 2  # refusals in a row before it is an alert: one may be a busy minute
_REFUSED_ERROR = re.compile(r"HTTPError: (401|402|403|429)\b")  # for the status, and a line with no ``refused``


_MODEL_ENDED = "model_failing"  # pack_loop's code for one model's night: its provider's others may go on


def _ended_night(row: dict[str, Any]) -> bool:
    """Whether this session ended its provider's or model's night in the pack loop, for a fault of the provider's, a
    spending cap set there or our config: not our own budget, nor three packs that went wrong."""
    return row.get("ended_night") in ("no_credit", "spending_cap", "offline", "provider_failing", _MODEL_ENDED) and bool(row.get("outage"))


def check_refusals(*, output_dir: str | Path | None = None, now: datetime | None = None) -> list[Check]:
    """A provider whose latest sessions were all refused (no credit, a dead key, a rate limit), or whose failing ended its
    night in the pack loop, in the last day of the loop's two logs: the packs' and the PR sessions'. A refused PR session
    costs its PR no attempt, so the PR waits without ever reaching a person, and this is what says so. The next session it
    answers clears it. A provider that showed up in that window and is not refusing is an explicit ``ok``
    (``refusals:<id>``): a missing check is not the same as all clear. A local model's server is apart from every
    provider (``refusals:local``): its sessions cost nothing, so an answered one is known by its tokens.

    The same for the agent box (``refusals:box``), whichever provider's sessions it refused to start. A repo's
    refusals are cleared by a boxed session that ran on that repo: what refuses one repo's (no App token for it) may
    let every other's through."""
    from auditor.model_outage import SPENDING_CAP, SPENDING_CAP_WHY, worked_usd
    from auditor.pack_loop import MODEL, REPORT_DIR
    from auditor.provider_credit import account_of
    from auditor.providers import BY_ID, LOCAL, provider_of
    from auditor.textio import read_text_lenient

    at = now or datetime.now(timezone.utc)
    since = at - timedelta(days=1)
    root = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / REPORT_DIR
    rows: list[tuple[datetime, dict[str, Any]]] = []
    for day in (since.date(), at.date()):
        for name in (f"{day}.jsonl", f"ci-{day}.jsonl"):
            for line in read_text_lenient(root / name, default="").splitlines():
                try:
                    row = json.loads(line)
                    began = datetime.fromisoformat(str(row["started_at"]))
                    if since <= began <= at:
                        rows.append((began, row))
                except (ValueError, KeyError, TypeError):  # a line cut short, or with no usable time
                    continue
    runs: dict[str, list[dict[str, Any]]] = {}
    boxed: dict[str, list[dict[str, Any]]] = {}  # repo → its sessions the box refused since one ran
    for _, row in sorted(rows, key=lambda r: r[0]):
        pick = row["pick"] if isinstance(row.get("pick"), dict) else {}
        repo = str(row.get("repo") or pick.get("repo") or "")
        tokens = row["tokens"] if isinstance(row.get("tokens"), dict) else {}
        if row.get("box_refused"):
            boxed.setdefault(repo, []).append(row)
        elif row.get("box") and (row.get("cost_usd") or row.get("refused") or any(tokens.values())):  # it started, whatever became of it
            boxed.pop(repo, None)
        model = str(row.get("model") or MODEL)
        local = provider_of(model) == LOCAL
        run = runs.setdefault(LOCAL if local else account_of(model), [])
        if _ended_night(row) or row.get("refused") or _REFUSED_ERROR.search(str(row.get("error") or "")):
            run.append(row)
        elif worked_usd(row) or local and any(tokens.values()):  # it answered: that clears the provider, and of a model that failed only itself
            run[:] = [r for r in run if r.get("ended_night") == _MODEL_ENDED and r.get("model") != row.get("model")]
    out = []
    for pid, run in sorted(runs.items()):
        label = "The local model server" if pid == LOCAL else BY_ID[pid].label
        # one is enough when it ended the provider's night (pack_loop): no second one will come.
        # explicit ok, not a skipped name: absence must not be read as "no alert"
        if len(run) < REFUSED_RUN and not any(_ended_night(r) for r in run):
            detail = (f"{label} is not refusing sessions" if not run else
                      f"{label} refused {len(run)} session(s) in the last day, under the alert line of {REFUSED_RUN}")
            out.append(Check(f"refusals:{pid}", "ok", detail))
            continue
        code = _REFUSED_ERROR.search(str(run[-1].get("error") or ""))
        prs = len({r["url"] for r in run if r.get("url")})
        # a PR session's line names no outage: its error says it
        capped = run[-1].get("outage") == SPENDING_CAP or SPENDING_CAP_WHY in str(run[-1].get("error") or "")
        failed = any(map(_ended_night, run)) and not run[-1].get("refused")
        one = {str(r.get("model")) for r in run} if all(r.get("ended_night") == _MODEL_ENDED for r in run) else set()
        out.append(Check(f"refusals:{pid}", "fail",
                         f"{label}{f' ({chr(44).join(sorted(one))} only)' if one else ''} "
                         f"{'failed' if failed else 'refused'} its last {len(run)} session(s)"
                         f"{f' (HTTP {code.group(1)})' if code else ''}"
                         f"{': its monthly spending cap is reached' if capped else ''}, since {run[0]['started_at']}"
                         f"{f': {prs} PR(s) wait on it' if prs else ''}",
                         ("Raise the monthly spending cap in the provider's console, or wait for the new month: it is "
                          "apart from the credit balance. The sessions start again by themselves") if capped else
                         ("Check that Ollama runs at AI_AUDIT_FIX_LOOP_OLLAMA_URL and that no other work holds the GPU. "
                          "The sessions start again by themselves") if pid == LOCAL else
                         "Check the account's credit and key: 402 is no credit, 400, 401 or 403 a key or its access, "
                         "429 a rate limit. The sessions start again by themselves", alert_key="refused"))
    stuck = sorted((r for run in boxed.values() for r in run), key=lambda r: str(r["started_at"]))
    if len(stuck) >= REFUSED_RUN:
        prs = len({r["url"] for r in stuck if r.get("url")})
        # not the reason itself, which can name the host's docker objects: the next step prints it
        out.append(Check("refusals:box", "fail",
                         f"the agent box refused to start {len(stuck)} session(s), since {stuck[0]['started_at']}"
                         f"{f': {prs} PR(s) wait on it' if prs else ''}",
                         "Run ai-audit agent-box check --repo REPO on the pack-loop host: it says what is wrong and how "
                         "to fix it. The sessions start again by themselves", alert_key="box_refused"))
    if not any(c.status == "fail" for c in out):
        out.append(Check("refusals", "ok", "no provider and no agent box is refusing sessions"))
    return out


def _held_by_red_dev(output_dir: str | Path | None) -> list[tuple[str, float, str]]:
    """``(repo, hours, checks)`` where the merge route has refused merges for a red ``dev`` for an hour or more, is still
    refusing them, and has merged nothing there since. The merge bot asks about a PR every 15 to 20 minutes, so a repo
    with no refusal in the last hour isn't held any more."""
    from auditor import server_merge

    now = datetime.now(timezone.utc)
    first: dict[str, datetime] = {}
    last: dict[str, tuple[datetime, str]] = {}
    for row in server_merge.read_log(output_dir):
        try:
            at = datetime.fromisoformat(str(row.get("at")))
        except ValueError:
            continue
        if at.tzinfo is None:
            continue
        repo = str(row.get("repo") or "")
        if row.get("outcome") == "merged":
            first.pop(repo, None)
        elif "dev_red" in (row.get("codes") or []):
            if repo in last and at - last[repo][0] > DEV_HELD:  # an earlier hold, over since
                first.pop(repo, None)
            first.setdefault(repo, at)
            last[repo] = (at, ", ".join(sorted(row.get("red_on_dev") or {})) or "a check")
    return [(repo, (now - since).total_seconds() / 3600, last[repo][1]) for repo, since in sorted(first.items())
            if now - since >= DEV_HELD and now - last[repo][0] <= DEV_HELD]


def check_dev_red(*, output_dir: str | Path | None = None) -> list[Check]:
    """One notice per repo and check once enough PRs are parked for it (:func:`auditor.dev_blocked.waiting`). A person
    is told of each PR only after ``dev_blocked.WAIT``, and nothing else says that ``dev`` is broken before that."""
    from auditor import dev_blocked
    from auditor.pack_loop import _load_prs

    prs = _load_prs(Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"))
    out = [Check(f"dev_red:{repo}:{name.replace(': ', ':')}", "warn",  # ": " would read as a container's prefix
                 f"{name} fails on {repo}'s dev, and {len(urls)} PRs wait for it",
                 "Fix it in a PR into dev. Once it passes there, the parked PRs come back by themselves",
                 alert_key="dev_red")
           for (repo, name), urls in sorted(dev_blocked.waiting(prs).items()) if len(urls) >= dev_blocked.NOTICE_AT]
    out += [Check(f"dev_red:{repo}:merges", "warn",
                  f"nothing has merged into {repo}'s dev for {hours:.0f}h because {names} fails on it",
                  "Fix it in a PR into dev, with origin/dev merged in: the merge route lets that one through",
                  alert_key="dev_red") for repo, hours, names in _held_by_red_dev(output_dir)]
    return out or [Check("dev_red", "ok", f"no check broken on a dev holds {dev_blocked.NOTICE_AT} or more PRs")]


def check_interactive() -> list[Check]:
    from auditor import session_usage

    return [Check(**session_usage.health())]


def check_box(*, output_dir: str | Path | None = None, **kw: Any) -> list[Check]:
    """The agent box's isolation, probed live once a day (``auditor/agent_box_probe.py``). Off: nothing to probe."""
    from auditor import agent_box, agent_box_probe

    if not agent_box.wanted():
        return [Check("box", "ok", "the agent box is off: no session runs in one, so none is probed")]
    report = agent_box_probe.nightly(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", **kw)
    return [Check(**c) for c in agent_box_probe.checks(report)]


def check_bombadil(*, output_dir: str | Path | None = None, now: datetime | None = None) -> list[Check]:
    from auditor import bombadil_nightly

    return [Check(**c) for c in bombadil_nightly.checks(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports",
                                                        now=now)]


RUNNERS: dict[str, Callable[[], list[Check]]] = {
    "model": check_models,
    "lanes": check_lanes,
    "retries": check_retries,
    "poll": check_poll,
    "canary": check_canary,
    "spend": check_spend,
    "prices": check_prices,
    "tokens": check_tokens,
    "circuits": check_circuits,
    "forecast": check_forecast,
    "merges": check_merges,
    "night": check_night,
    "keys": check_keys,
    "standing": check_standing,
    "suspensions": check_suspensions,
    "services": check_services,
    "jobs": check_jobs,
    "refusals": check_refusals,
    "dev_red": check_dev_red,
    "interactive": check_interactive,
    "box": check_box,
    "bombadil": check_bombadil,
}


def run_checks(only: list[str] | tuple[str, ...] = CHECKS, *, container: str = "") -> list[Check]:
    out: list[Check] = []
    for key in only:
        try:
            out.extend(RUNNERS[key]())
        except Exception as exc:  # one broken check is a failure to report, not a stopped watchdog
            logger.exception("watchdog check %s crashed", key)
            out.append(Check(key, "fail", f"the check crashed: {type(exc).__name__}: {str(exc)[:300]}",
                             "Run ai-audit watchdog by hand to see the traceback", unread=True))
    if container:
        out.extend(check_container(container))
    return out


def _ran_group(name: str) -> str:
    """The host check or the container a result came from: what a run re-checks as a whole."""
    return name.split(": ", 1)[0] + ": " if ": " in name else _family(name)


def write_report(checks: list[Check], output_dir: str | Path, *, partial: bool = False) -> Path:
    """The report, each failure and warning with ``since``: when a run first found it, kept while it holds. In full to
    ``DETAIL_NAME``, and as ``public_rows`` to ``REPORT_NAME``, so what reads that file can't tell more.

    A *partial* run (``--only``) keeps the last report's results for the checks it didn't run, and its ``ran_at``
    ("" with no report before it): the web app reads this file as everything there is, so a run of one check must not
    read as the others passing, or as the hourly run being alive."""
    path = Path(output_dir) / REPORT_NAME
    ran_at = datetime.now(timezone.utc).isoformat()
    try:
        last = read_report(output_dir, detail=True)
        before = {c["name"]: c.get("since") for c in last["checks"] if c["status"] != "ok"}
    except (OSError, ValueError, KeyError, TypeError):
        last, before = {"checks": []}, {}
    try:  # one private failure clearing while another holds must not move the public row's date
        shown = {c["name"]: str(c.get("since") or "") for c in read_report(output_dir)["checks"] if c["status"] != "ok"}
    except (OSError, ValueError, KeyError, TypeError):
        shown = {}
    rows = [{**asdict(c), "since": "" if c.status == "ok" else before.get(c.name) or ran_at} for c in checks]
    for row in rows:
        del row["unread"]  # alert()'s, not the page's
    if partial:
        ran = {_ran_group(c.name) for c in checks}
        rows += [c for c in last["checks"] if _ran_group(c["name"]) not in ran]
        ran_at = str(last.get("ran_at") or "")
    atomic_write_text(path.with_name(DETAIL_NAME), json.dumps({"ran_at": ran_at, "checks": rows}, indent=1))
    atomic_write_text(path, json.dumps({"ran_at": ran_at, "checks": public_rows(rows, since=shown)}, indent=1))
    return path


def _family(name: str) -> str:
    """``lanes:audit`` → ``lanes``; ``audit-api: canary:semgrep`` → ``audit-api: canary``, so an unreachable
    container (``audit-api: reachable``) never reads as its earlier failures recovering."""
    if ": " in name:
        where, rest = name.split(": ", 1)
        return f"{where}: {rest.split(':', 1)[0]}"
    family = name.split(":", 1)[0]
    return "suspension" if family == "suspensions" else family  # a crash is named for the check, its results aren't


def _reason(c: Check) -> str:
    return c.alert_key or c.detail


def alert(checks: list[Check], output_dir: str | Path, *, notify: Callable[[dict[str, Any]], Any] | None = None,
          now: float | None = None) -> dict[str, list[str]]:
    """Send each failure once per reason and again after a day, and each recovery once. Returns what was sent. What no
    status webhook took is sent again by the next run; with none configured there is nothing to send again."""
    now = time.time() if now is None else now
    path = Path(output_dir) / ALERT_STATE_NAME
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    failing = {c.name: c for c in checks if c.status == "fail"}
    notices = {c.name: c for c in checks if c.status == "warn" and c.alert_key}
    new = [c for n, c in failing.items()
           if (seen.get(n) or {}).get("reason") != _reason(c) or now - float((seen.get(n) or {}).get("at") or 0)
           >= ALERT_EVERY_S]
    notes = [c for n, c in notices.items() if (seen.get(n) or {}).get("reason") != _reason(c)]
    # A remembered failure has recovered when this run looked at it again and it isn't failing: a check of its own name
    # says so, or its family ran, looked at everything (no ``unread``) and doesn't name it. A family that didn't run
    # (an --only run) is left as it was. A notice that is gone is forgotten without a message.
    looked = {c.name for c in checks if not c.unread}
    whole = {_family(c.name) for c in checks} - {_family(c.name) for c in checks if c.unread}
    gone = [n for n in seen if n not in failing and n not in notices and (n in looked or _family(n) in whole)]
    recovered = sorted(n for n in gone if not (seen.get(n) or {}).get("notice"))
    if new or recovered or notes:
        lines = [f"FAIL {c.name}: {c.detail}" + (f" → {c.step}" if c.step else "") for c in new]
        lines += [f"NOTE {c.name}: {c.detail}" + (f" → {c.step}" if c.step else "") for c in notes]
        detail = {c.name: c.detail for c in checks}
        lines += [f"cleared {n}" + (f": {detail[n]}" if n in detail else "") for n in recovered]
        summary = f"Watchdog: {len(new)} failing, {len(recovered)} cleared" + (f", {len(notes)} notice(s)"
                                                                               if notes else "")
        try:
            from conductor.webhook import nothing_to_retry, notify_extra_targets

            if notify is None:
                def notify(status: dict[str, Any]) -> Any:
                    return notify_extra_targets(status=status)
            results = notify({"type": "watchdog", "source": "ai-code-auditor",
                              "summary": "\n".join([summary, *lines]), "summary_one_liner": summary})
            delivered = nothing_to_retry(results)
            if not delivered:
                logger.error("watchdog alert reached no target: %s", results)
        except Exception:
            logger.exception("watchdog alert failed")
            delivered = False
        if not delivered:  # the report is still written; the next run sends it again
            return {"sent": [], "recovered": [], "notices": []}
    for c in new:
        seen[c.name] = {"reason": _reason(c), "at": now}
    for c in notes:
        seen[c.name] = {"reason": _reason(c), "at": now, "notice": True}
    for n in gone:
        if not n.startswith("merges:unproven:"):  # once per PR, though a stale or partial reconciliation drops it
            seen.pop(n, None)
    atomic_write_text(path, json.dumps(seen, indent=1))
    return {"sent": [c.name for c in new], "recovered": recovered, "notices": [c.name for c in notes]}


def render(checks: list[Check]) -> str:
    mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}
    lines = []
    for c in checks:
        lines.append(f"{mark.get(c.status, c.status)} {c.name}: {c.detail}")
        if c.step and c.status != "ok":
            lines.append(f"       → {c.step}")
    return "\n".join(lines)
