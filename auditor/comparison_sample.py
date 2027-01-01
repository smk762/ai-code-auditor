"""A comparison's fixed sample (#546): drawn once, committed, worked each pack once, so a test stops at its n.

An open-ended split deals every pack of a tier forever. A test of N packs per arm instead names its packs in a
sample file beside the config (``config/samples/<name>.json``, ``sample:`` on the comparison):

* :func:`draw` (``ai-audit compare draw <name> --per-arm N --write``) takes the packs the loop would really pick
  (``pack_loop.select``), drops what the comparison may not deal (a security or sensitive pack, an arm that can't
  take the pack, such as an outside model in a repo without ``allow_outside_models``, a pack a fix-loop session
  already failed) for **every** arm, so each arm draws from the same packs, and deals the rest by the comparison's
  hash. Every arm then takes the same number of packs from each repo, round-robin over repos (sorted by name) while
  every arm still has one there, within a repo in the order of ``sha256(<salt>:draw:<pack id>)``: one repo with most
  of the queue can't make up most of an arm, and the arms' repo mix is identical. Nothing in the draw depends on when or how often it runs but
  the queue it reads, and the file it writes is the list itself, so anyone can read which packs are in.
* :func:`plan` says what is left: the sample's packs no session has worked under this comparison yet, and of those,
  which the loop would route to their arm now and why not for the rest (resolved meanwhile, claimed, a key missing
  from the loop's env, the comparison not started). It names those that can **never** run in this test (closed
  meanwhile, out of tries, or reclassified or re-tiered since the draw so that the tiers rule sends them to Opus or
  another tier) and takes them off the arm's n (``n_at_most``), so an arm's n is said honestly.
* :func:`run` (``ai-audit compare run <name>``) works what :func:`plan` says can run, through ``pack_loop.run``,
  starting no session past :func:`window_deadline` (nightly: ``pack_loop.compare_window_minutes`` from its own start,
  cut by the night's hard stop, so a late night shortens the nightly loop's share, not the test's): the
  same per-session cap, per-severity cap, month lane and "three in a row without a decision ends that provider's
  night" as the nightly loop (on a router, that model's: :func:`pack_loop.run`). Its night budgets are what the providers have left tonight
  (:func:`spent_tonight`), and the nightly loop counts this run's spend against its own night
  (``ai-audit pack-loop --nightly``), so the two share one night budget. Each pack is worked once: an arm stops at
  its sample size, and a run with nothing left says so and spends nothing. It works the arms side by side in
  **lanes** (:func:`lanes`), at most ``pack_loop.night_sessions`` sessions at once in all, so every arm progresses
  each night.

It informs a person; nothing here reads or moves a rank.
"""
from __future__ import annotations

import json
import logging
import math
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from pathlib import Path
from typing import Any

from auditor import comparisons
from auditor.comparisons import Comparison

logger = logging.getLogger(__name__)

RUNS_NAME = "compare-runs.jsonl"  # under reports/pack_loop/: one line per `compare run`, with what it spent
TONIGHT_HOURS = 12  # a run that ended this recently is tonight's


def _cmp(name: str, comps: list[Comparison] | None) -> tuple[Comparison, list[Comparison]]:
    comps = comparisons.load() if comps is None else comps
    c = comparisons.by_name(name, comps)
    if c is None:
        raise KeyError(name)
    return c, comps


def draw(output_dir: str | Path, name: str, per_arm: int, *, now: datetime | None = None,
         comps: list[Comparison] | None = None) -> dict[str, Any]:
    """The sample file's content for comparison *name*: up to *per_arm* packs per arm. Read-only."""
    from auditor import autonomy, work
    from auditor.comparison_report import _config_hold, excluded
    from auditor.pack_loop import select
    from auditor.providers import LOCAL, provider_of, runs_in_fix_loop

    if per_arm < 1:
        raise ValueError("per_arm must be at least 1")
    c, comps = _cmp(name, comps)
    if c.deal_rule != "even":
        raise ValueError(f"{name}: a fixed sample is for an even split")
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    cfg = autonomy.load_config()
    open_c = replace(c, sample="", sample_ids=())  # draw from the whole tier, not the sample it replaces
    walk_comps = [open_c if x.name == c.name else x for x in comps]
    on = max(now.date(), c.start) if c.start else now.date()
    index = {str(e.get("id")): e for e in work._index_entries(out)}
    picks, _ = select(out, now=now, severities=list(comparisons.TIER_SEVERITIES[c.tier]))
    dropped: Counter[str] = Counter()
    pool: dict[str, list[Any]] = defaultdict(list)
    for p in picks:
        e = index.get(p.id) or {}
        if why := excluded(e, cfg):
            dropped[why.split(":")[0].split(" (")[0]] += 1
            continue
        if p.stale_claim:
            dropped["claimed by an agent (stale)"] += 1
            continue
        if p.outside_failed and any(runs_in_fix_loop(a.model) for a in c.arms):
            dropped["a fix-loop session already failed it"] += 1
            continue
        # a local arm may take any repo's pack, and is held only until the sample being drawn names it
        if holds := sorted({h for a in c.arms if provider_of(a.model) != LOCAL and (h := _config_hold(a, e))}):
            dropped["an arm can't take it: " + ("a repo without allow_outside_models"
                                               if "allow_outside_models" in holds[0] else holds[0])] += 1
            continue
        got = comparisons.walk(p.id, c.tier, today=on, comparisons=walk_comps)
        if got.comparison is None or got.comparison.name != c.name or got.arm is None:
            dropped["an earlier comparison deals it"] += 1
            continue
        pool[got.arm.agent].append(p)
    # the same number from each repo for every arm: round-robin over repos (sorted), a repo giving one more pack to
    # each arm while every arm still has one there, so the arms' repo mix is identical
    per: dict[str, dict[str, list[Any]]] = {a.agent: defaultdict(list) for a in c.arms}
    for a in c.arms:
        for p in pool.get(a.agent, []):
            per[a.agent][p.repo].append(p)
    room = {r: min(len(per[a.agent].get(r, [])) for a in c.arms) for r in sorted({p.repo for ps in pool.values() for p in ps})}
    take: Counter[str] = Counter()
    while sum(take.values()) < per_arm and any(take[r] < n for r, n in room.items()):
        for r, n in room.items():
            if take[r] < n and sum(take.values()) < per_arm:
                take[r] += 1
    arms: dict[str, list[str]] = {}
    by_repo: dict[str, dict[str, int]] = {}
    for a in c.arms:
        chosen = [p for r in sorted(take) for p in sorted(
            per[a.agent][r], key=lambda p: comparisons.hash_int(f"{c.salt}:draw", p.id))[:take[r]]]
        arms[a.agent] = [p.id for p in chosen]
        by_repo[a.agent] = dict(sorted(Counter(p.repo for p in chosen).items()))
    population = Counter(p.repo for ps in pool.values() for p in ps)
    return {
        "comparison": c.name, "tier": c.tier, "salt": c.salt, "per_arm": per_arm,
        "drawn_at": now.isoformat(timespec="seconds"),
        "rule": (f"From the {c.tier} packs pack_loop.select would pick at drawn_at, less any pack some arm can't take "
                 f"(so every arm draws from the same packs), each dealt by sha256({c.salt}:<pack id>) mod "
                 f"{len(c.arms)}; every arm takes the same number from each repo (round-robin over repos sorted by "
                 f"name, while every arm has a pack left there), within a repo in the order of "
                 f"sha256({c.salt}:draw:<pack id>)"),
        "population": {"packs": sum(population.values()), "by_repo": dict(sorted(population.items())),
                       "by_arm": {a.agent: len(pool.get(a.agent, [])) for a in c.arms},
                       "dropped": dict(dropped.most_common())},
        "by_repo": by_repo,
        "short": {a: per_arm - len(ids) for a, ids in arms.items() if len(ids) < per_arm},
        "arms": arms,
    }


def write(doc: dict[str, Any], path: str | Path) -> Path:
    from auditor.fsutil import atomic_write_text

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(doc, indent=1) + "\n")
    return p


def sample_path(c: Comparison, config: Path | None = None) -> Path:
    base = (config or comparisons.config_file()).parent
    return Path(c.sample) if Path(c.sample).is_absolute() else base / c.sample


# ── what is left, and working it ─────────────────────────────────────────────

def attempted(output_dir: str | Path, name: str) -> dict[str, str]:
    """``{pack id: agent}`` of the packs a session has worked under comparison *name* (its run-log rows). One the
    provider refused outright (``pack_loop.refused_outright``) worked nothing: its pack is still left to its arm."""
    from auditor.comparison_report import load_runs
    from auditor.pack_loop import agent_for, refused_outright

    sessions, _ci, _skips = load_runs(output_dir)
    # the agent the row says the session ran as; a row from before it was written, the model's maker's
    return {str((r.get("pick") or {}).get("id")): str(r.get("agent") or "") or agent_for(str(r.get("model") or ""))
            for r in sessions if r.get("comparison") == name and not r.get("preflight")
            and (r.get("pick") or {}).get("id") and not refused_outright(r)}


def plan(output_dir: str | Path, name: str, *, now: datetime | None = None,
         comps: list[Comparison] | None = None) -> dict[str, Any]:
    """Per arm: the sample, what sessions worked, what is left, and of that what runs now and why not the rest."""
    from auditor import local_models, work
    from auditor.pack_loop import CLAIMED, route, select, session_agent
    from auditor.providers import LOCAL, provider_of

    c, comps = _cmp(name, comps)
    if not c.sample:
        raise ValueError(f"{name} has no fixed sample: `compare run` is for a sample (draw one with compare draw)")
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    done = attempted(out, name)
    left = [pid for pid, _ in c.sample_ids if pid not in done]
    picks, skipped = select(out, now=now, ids=left) if left else ([], [])
    picked = {p.id: p for p in picks}
    passed = {str(s.get("id")): str(s.get("why") or "") for s in skipped}
    index = {str(e.get("id")): e for e in work._index_entries(out)} if left else {}
    arms: dict[str, dict[str, Any]] = {a.agent: {"model": a.model, "sample": 0, "attempted": 0, "left": 0,
                                                 "runnable": [], "blocked": {}, "never": {},
                                                 "stopped": a.stop.isoformat() if a.stop and a.stopped(now.date())
                                                 else None}
                                       for a in c.arms}
    started = c.started(now.date())
    for pid, agent in c.sample_ids:
        a = arms[agent]
        a["sample"] += 1
        if pid in done:
            a["attempted"] += 1
            continue
        a["left"] += 1
        p = picked.get(pid)
        never = False
        if p is None:
            why, never = _not_picked(index.get(pid), passed.get(pid, ""), CLAIMED)
        elif not started:
            why = f"the comparison starts {c.start}"
        else:
            r = route(p)
            mine = next((part for part in r.why.split("; ") if part.startswith(f"{name}:")), "")
            if r.comparison == name and r.tier != "opus":
                # said here, not a hold: a held arm's packs go on to other models, and a sample's wait for theirs
                why = local_models.unavailable() if provider_of(r.model) == LOCAL else ""
            elif mine and r.comparison != name:
                why = "its arm is held: " + mine.split("held: ", 1)[-1]  # e.g. the provider's key isn't in this env
                # its fix-loop sessions are used up (pack_loop.outside_spent): that arm can't have it; a stopped arm takes nothing new
                never = "already failed" in why or "the arm stopped on" in why
            elif r.tier == "opus":
                # the tiers rule, which no comparison can override: sensitive work goes to Opus
                change = ("reclassified as a security or sensitive pack" if r.why.startswith("security")
                          else f"re-tiered {p.severity or 'unknown'}")
                why = f"{change} since the draw ({r.why}): the tiers rule sends it to Opus, never to a comparison"
                never = True
            elif p.severity not in risk_severities(c.tier):
                why = (f"re-tiered {p.severity} since the draw: a {c.tier} comparison can't deal it (the loop "
                       f"routes it to {r.comparison or r.tier}, {session_agent(r.model)})")
                never = True
            else:
                why = f"the loop routes it elsewhere ({r.comparison or r.tier}, {session_agent(r.model)})"
        if why:
            a["blocked"][why] = a["blocked"].get(why, 0) + 1
            if never:
                a["never"][why] = a["never"].get(why, 0) + 1
        else:
            a["runnable"].append(pid)
    for a in arms.values():
        a["n_at_most"] = a["sample"] - sum(a["never"].values())  # the arm's honest n: what can still be worked
    return {"comparison": name, "sample": c.sample, "started": started, "arms": arms,
            "runnable": [pid for a in arms.values() for pid in a["runnable"]],
            "complete": all(a["left"] == sum(a["never"].values()) or a["stopped"] for a in arms.values())}


def risk_severities(tier: str) -> tuple[str, ...]:
    """The severities a comparison of *tier* deals (HIGH: not CRITICAL, which goes to Opus)."""
    return comparisons.TIER_SEVERITIES[tier]


# select()'s skip reasons that a later night can't undo (the pack's own record, not the night's state)
_FOR_GOOD = ("failed validate_patch runs already", "feedback says", "a class guard", "a harness file")
# statuses a pack doesn't come back from to the loop
_DONE_STATUSES = ("resolved", "obsolete", "wontfix", "duplicate")


def _not_picked(entry: dict[str, Any] | None, skip_why: str, claimed: tuple[str, ...]) -> tuple[str, bool]:
    """Why the loop wouldn't pick a sampled pack now, and whether that is for good (it never runs in this test)."""
    if entry is None:
        return "it is gone from the pack index", True
    status = str(entry.get("status") or "open")
    if status in _DONE_STATUSES:
        return f"it is {status} now (worked outside this test, or closed)", True
    if skip_why:
        return f"the loop skips it: {skip_why[:120]}", any(k in skip_why for k in _FOR_GOOD)
    if status in claimed:
        return "claimed by an agent (it comes back if the claim is released or goes stale)", False
    return f"the loop wouldn't pick it now (status {status})", status not in ("open", "unverified")


def _dollars(usd: Any) -> float | None:
    """A finite dollar amount of at least 0, or None when *usd* can't be one.

    ``None`` and ``""`` are 0, as ``float(usd or 0)`` was. A list, a dict or a non-numeric string is None
    (``float`` would raise), and so are NaN, Infinity and a negative.
    """
    if usd is None or usd == "":
        return 0.0
    # bool is an int subclass; float(True) is 1, which the old ``float(usd or 0)`` also produced.
    if not isinstance(usd, (int, float, str)):
        return None
    try:
        value = float(usd)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def window_deadline(start: datetime, *, minutes: int | None, until: datetime | None) -> datetime | None:
    """When a run that starts at *start* stops starting sessions: *minutes* after *start* (the test's window, so a
    late start still gives the test its share), but never past *until* (the night's hard stop). None: neither set."""
    ends = [t for t in (start + timedelta(minutes=minutes) if minutes is not None else None, until) if t is not None]
    return min(ends) if ends else None


def spent_tonight(output_dir: str | Path, *, now: datetime | None = None) -> dict[str, float]:
    """USD per provider that `compare run` spent in runs that ended in the last :data:`TONIGHT_HOURS` hours: the
    nightly loop takes it off its own night budgets, so the two share one."""
    from auditor.pack_loop import REPORT_DIR

    now = now or datetime.now(UTC)
    got: dict[str, float] = defaultdict(float)
    # An unreadable log fails closed: no log is "nothing spent", but a log that exists and can't be read raises
    # rather than reading as zero. Anything short of that is one bad piece, not a closed night. A damaged byte
    # spoils only its line (decoded with errors="replace", then skipped as bad JSON). An amount that isn't finite
    # non-negative dollars — NaN, Infinity, a negative, or a value float() can't read — is skipped with a warning
    # and counts as nothing spent, and a `spent` value that isn't an object is skipped the same way. The other
    # amounts, and every other line, still count, so one bad value can't zero the night, raise it, or abort the
    # calculation. Counting that value as nothing spent is the permissive side; only the unreadable file fails closed.
    try:
        raw = (Path(output_dir) / REPORT_DIR / RUNS_NAME).read_bytes()
    except FileNotFoundError:
        return {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
            ended = datetime.fromisoformat(str(row["ended_at"]))
            # A naive timestamp parses, then aware-minus-naive raises outside this try and
            # aborts the whole night. A damaged line spoils only itself.
            if ended.tzinfo is None:
                raise ValueError("naive ended_at")
        except (ValueError, KeyError, TypeError):
            continue
        if now - ended <= timedelta(hours=TONIGHT_HOURS):
            spent = row.get("spent")
            if not isinstance(spent, dict):
                if spent is not None:
                    logger.warning("%s: skipped a spend map that isn't an object: %r", RUNS_NAME, spent)
                continue
            for prov, usd in spent.items():
                value = _dollars(usd)
                if value is None:
                    logger.warning("%s: skipped a bad spend for %s: %r", RUNS_NAME, prov, usd)
                    continue
                got[str(prov)] += value
    return {k: round(v, 4) for k, v in got.items()}


def night_budgets(output_dir: str | Path, *, anthropic: float | None, now: datetime | None = None,
                  ran_tonight: dict[str, float] | None = None) -> dict[str, float | None]:
    """Each provider's night budget (``spend.pack_loop_night_usd``; *anthropic* overrides Claude's) less what
    `compare run` already spent tonight."""
    from auditor import limits

    spent = spent_tonight(output_dir, now=now) if ran_tonight is None else ran_tonight
    out: dict[str, float | None] = {}
    for prov, usd in {**limits.pack_loop_night_usd(), **({"anthropic": anthropic} if anthropic is not None else {})}.items():
        out[prov] = None if usd is None else max(0.0, round(float(usd) - spent.get(prov, 0.0), 4))
    return out


# ── lanes: the arms side by side ─────────────────────────────────────────────

def lanes(c: Comparison, pl: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The run's lanes, in arm order, each one session at a time: one per provider, but one per arm where the provider
    is a router (``pack_loop.lane_of``), whose arms are different makers' models. Each has its provider, its arms and
    its packs, the arms' runnable packs dealt round-robin (a lane with two arms alternates them, so both progress every
    night), each arm's in the sample's order."""
    from auditor.pack_loop import lane_of
    from auditor.providers import provider_of

    got: dict[str, dict[str, Any]] = {}
    for a in c.arms:
        got.setdefault(lane_of(a.model), {"provider": provider_of(a.model), "arms": [], "ids": []}
                       )["arms"].append(a.agent)
    for lane in got.values():
        lane["ids"] = _in_turns([pl["arms"][agent]["runnable"] for agent in lane["arms"]])
    return got


def _in_turns(queues: list[list[str]]) -> list[str]:
    """The first of each queue, then the second of each, and so on: each queue's own order is kept."""
    return [pid for turn in zip_longest(*queues) for pid in turn if pid is not None]


def _lane_summary(lane: dict[str, Any], models: list[str], rep: Any) -> dict[str, Any]:
    from auditor.pack_loop import session_agent

    mine = [o for o in rep.outcomes if (o.agent or session_agent(o.model or "")) in lane["arms"]]
    by_arm = Counter(o.agent or session_agent(o.model or "") for o in mine)
    had = {o.pick.id for o in (*rep.outcomes, *rep.preflight)}
    why = "no packs left to try"
    if set(lane["ids"]) - had:  # its provider or its model ended, else the run stopped first
        why = next((rep.ended[k] for k in (lane["provider"], *models) if k in rep.ended), rep.stopped)
    return {"arms": {a: by_arm.get(a, 0) for a in lane["arms"]}, "sessions": len(mine),
            "spent": round(sum(float(o.cost_usd or 0) for o in mine), 4), "stopped": why}


def run(output_dir: str | Path, name: str, *, budget_usd: float, deadline: datetime | None = None,
        api: Any = None, binary: str = "", comps: list[Comparison] | None = None,
        runner: Any = None, now: datetime | None = None, ci: Callable[..., list[Any]] | None = None,
        **loop_kw: Any) -> dict[str, Any]:
    """Work what is left of *name*'s sample that can run now, each pack once, within tonight's budgets. *budget_usd*:
    the most Claude sessions may spend (capped by what Anthropic's night budget has left). Never loops: one pass,
    then it stops and says why.

    One ``pack_loop.run`` works every lane (:func:`lanes`; its *by_lane*): one session at a time in each, at most
    ``pack_loop.night_sessions`` in all, under one run lock and one CI pass before and after. So a provider's night
    budget and per-severity cap, the month and the deadline are one count over all its lanes, and a running session's
    whole cap is taken off before the next starts. When more lanes than sessions wait, the one whose next pack comes
    first in turn goes first. *loop_kw* goes to ``pack_loop.run`` (tests: *worker*, *holds*, *month_left*, *hold*).

    **Several sessions in one repo**: they may run at once, each in its own worktree. Until 2026-12-24 only one lane
    could be in a repo, because two git processes updating one checkout's refs can fail on a ref lock. Every such step
    of the loop now holds ``pack_loop.repo_git_lock`` (the fetch and worktree, their removal, the fix loop's push), and
    the nightly loop has worked two sessions in a repo since 2026-12-19. Two never share a file."""
    from auditor import limits
    from auditor import pack_loop as loop
    from auditor.pack_loop import MODEL, REPORT_DIR, Report
    from auditor.providers import LOCAL, provider_of

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    pl = plan(out, name, now=now, comps=comps)
    if pl["complete"]:
        return {**pl, "stopped": f"the sample is done: every pack of {name} has had its session", "spent": {}}
    if not pl["runnable"]:
        return {**pl, "stopped": "nothing in the sample can run now (see blocked)", "spent": {}}
    c, _ = _cmp(name, comps)
    night = night_budgets(out, anthropic=None, now=now)
    anthropic_left = night.get("anthropic")
    budgets = {**night, "anthropic": min(budget_usd, anthropic_left) if anthropic_left is not None else 0.0}
    by_lane = {k: v for k, v in lanes(c, pl).items() if v["ids"]}
    if LOCAL in by_lane:  # it spends nothing: a session's cap, so the loop lets its sessions start
        budgets[LOCAL] = max(limits.number("spend.pack_loop_session_usd"), loop.OUTSIDE_MIN_SESSION_USD)
    at_once = limits.count("pack_loop.night_sessions")
    t0 = datetime.now(UTC)
    rep = Report(started_at=t0.isoformat(timespec="seconds"))
    try:
        rep = (runner or loop.run)(
            out, api=api, binary=binary, limit=None, per_severity=limits.night_packs_per_severity(),
            provider_budgets=budgets,  # every provider's: the CI passes also fix PRs of models with no lane tonight
            budget_usd=float(budgets["anthropic"] or 0.0), per_pack_usd=limits.number("spend.pack_loop_session_usd"),
            deadline=deadline, ids=_in_turns([v["ids"] for v in by_lane.values()]), report=rep, by_lane=True,
            parallel=at_once, per_provider=at_once, ci=ci or loop.ci_pass, **loop_kw)
    except BaseException as exc:
        rep.stopped = f"raised {type(exc).__name__}: {exc}"
        raise
    finally:
        # written however the run ended: what its sessions spent comes off the night budget either way
        total: dict[str, float] = defaultdict(float)
        spent = [(o.model, o.cost_usd) for o in rep.outcomes] + [(x.model, x.cost_usd) for x in rep.ci if x.cost_usd]
        for model, usd in spent:
            total[provider_of(model or MODEL)] += float(usd or 0)
        models = {a.agent: a.model for a in c.arms}
        summary = {k: _lane_summary(v, [models[a] for a in v["arms"]], rep) for k, v in by_lane.items()}
        stopped = (rep.stopped if rep.stopped.startswith(("raised ", loop.ANOTHER_RUN)) else
                   "; ".join(f"{k}: {v['stopped'] or '?'}" for k, v in summary.items()))
        row = {"comparison": name, "started_at": now.isoformat(timespec="seconds"),  # *now*: the clock of this run
               "ended_at": (now + (datetime.now(UTC) - t0)).isoformat(timespec="seconds"),
               "spent": {k: round(v, 4) for k, v in total.items()},
               "sessions": len(rep.outcomes), "stopped": stopped, "lanes": summary,
               "ci_left_past_deadline": loop.past_deadline(rep.ci)}
        d = out / REPORT_DIR
        d.mkdir(parents=True, exist_ok=True)
        with (d / RUNS_NAME).open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    return {**pl, "budgets": budgets, "lanes": summary, "stopped": stopped, "sessions": row["sessions"],
            "spent": row["spent"], "ci_left_past_deadline": row["ci_left_past_deadline"]}


def render_draw(doc: dict[str, Any], path: str = "") -> str:
    lines = [f"Sample for {doc['comparison']} ({doc['tier']}), {doc['per_arm']} per arm, drawn {doc['drawn_at']}"
             + (f" -> {path}" if path else " (dry: not written)"), f"  {doc['rule']}",
             f"  population: {doc['population']['packs']} packs every arm can take "
             f"({', '.join(f'{r} {n}' for r, n in doc['population']['by_repo'].items())})"]
    for why, n in doc["population"]["dropped"].items():
        lines.append(f"    dropped {n}: {why}")
    for agent, ids in doc["arms"].items():
        lines.append(f"  {agent:32} {len(ids):>3}  " + ", ".join(f"{r} {n}" for r, n in doc["by_repo"][agent].items()))
    for agent, n in doc["short"].items():
        lines.append(f"  SHORT: {agent} has {n} fewer than {doc['per_arm']}")
    return "\n".join(lines)


def render_plan(pl: dict[str, Any]) -> str:
    lines = [f"{pl['comparison']}: sample {pl['sample']}" + ("" if pl["started"] else " (not started)")]
    for agent, a in pl["arms"].items():
        lines.append(f"  {agent:32} sample {a['sample']:>3} · worked {a['attempted']:>3} · left {a['left']:>3} · "
                     f"runs now {len(a['runnable']):>3}")
        for why, n in a["blocked"].items():
            lines.append(f"      {'NEVER RUNS' if why in a.get('never', {}) else 'blocked'} {n}: {why}")
        if a.get("never"):
            lines.append(f"      so this arm's n is at most {a['n_at_most']} of {a['sample']}: "
                         f"{sum(a['never'].values())} sampled packs will never run in this test")
    for lane, sm in (pl.get("lanes") or {}).items():
        lines.append(f"  lane {lane}: {sm['sessions']} sessions ("
                     + ", ".join(f"{a} {n}" for a, n in sm["arms"].items())
                     + f"), ${sm['spent']:.2f}; stopped: {sm['stopped']}")
    if "stopped" in pl:
        lines.append(f"  stopped: {pl['stopped']}" + (f" · spent {pl['spent']}" if pl.get("spent") else ""))
    if n := pl.get("ci_left_past_deadline"):
        from auditor.pack_loop import past_deadline_line

        lines.append(f"  {past_deadline_line(n)}")
    return "\n".join(lines)


def render_lanes(by_lane: dict[str, dict[str, Any]], budgets: dict[str, float | None], *,
                 deadline: str = "", show: int = 6, at_once: int = 1) -> str:
    """``compare run --dry-run``: the lanes that would run side by side tonight, and what each works, in order."""
    lines = [f"lanes tonight (side by side, each one session at a time, at most {at_once} at once in all; "
             "never two sessions on one file at once" + (f"; no new session after {deadline}" if deadline else "") + "):"]
    from auditor.providers import LOCAL

    of = Counter(v["provider"] for v in by_lane.values())
    for lane, v in by_lane.items():
        b = budgets.get(v["provider"])
        lines.append(f"  {lane}: {' + '.join(v['arms'])} · {len(v['ids'])} packs in this order · night budget "
                     + ("not needed (a local model is free)" if v["provider"] == LOCAL else
                        (f"${b:.2f}" + (f", one for all {of[v['provider']]} {v['provider']} lanes"
                                        if of[v["provider"]] > 1 else "")) if b else "none (runs no session)"))
        lines += [f"      {pid}" for pid in v["ids"][:show]]
        if len(v["ids"]) > show:
            lines.append(f"      ... {len(v['ids']) - show} more")
    return "\n".join(lines)
