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
  night" as the nightly loop. Its night budgets are what the providers have left tonight
  (:func:`spent_tonight`), and the nightly loop counts this run's spend against its own night
  (``ai-audit pack-loop --nightly``), so the two share one night budget. Each pack is worked once: an arm stops at
  its sample size, and a run with nothing left says so and spends nothing. It works the providers side by side, one
  **lane** each (:func:`lanes`; a provider with two arms alternates them), so every arm progresses each night: see
  :func:`run` for what keeps the lanes apart.

It informs a person; nothing here reads or moves a rank.
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
    from auditor.providers import is_outside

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
        if p.outside_failed and any(is_outside(a.model) for a in c.arms):
            dropped["a fix-loop session already failed it"] += 1
            continue
        if holds := sorted({h for a in c.arms if (h := _config_hold(a, e))}):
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
    """``{pack id: agent}`` of the packs a session has worked under comparison *name* (its run-log rows)."""
    from auditor.comparison_report import load_runs
    from auditor.pack_loop import agent_for

    sessions, _ci, _skips = load_runs(output_dir)
    # the agent the row says the session ran as; a row from before it was written, the model's maker's
    return {str((r.get("pick") or {}).get("id")): str(r.get("agent") or "") or agent_for(str(r.get("model") or ""))
            for r in sessions if r.get("comparison") == name and not r.get("preflight")
            and (r.get("pick") or {}).get("id")}


def plan(output_dir: str | Path, name: str, *, now: datetime | None = None,
         comps: list[Comparison] | None = None) -> dict[str, Any]:
    """Per arm: the sample, what sessions worked, what is left, and of that what runs now and why not the rest."""
    from auditor import work
    from auditor.pack_loop import CLAIMED, route, select, session_agent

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
            if r.comparison == name:
                why = ""
            elif mine := next((part for part in r.why.split("; ") if part.startswith(f"{name}:")), ""):
                why = "its arm is held: " + mine.split("held: ", 1)[-1]  # e.g. the provider's key isn't in this env
                # one fix-loop session a pack: that arm can't have it again; a stopped arm takes nothing new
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
            "complete": all(a["left"] == 0 or a["stopped"] for a in arms.values())}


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
    except (TypeError, ValueError):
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


# ── lanes: the providers side by side ────────────────────────────────────────

def lanes(c: Comparison, pl: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """One lane per provider, in arm order: its arms and its packs, the arms' runnable packs dealt round-robin (a
    lane with two arms alternates them, so both progress every night), each arm's in the sample's order."""
    from auditor.providers import provider_of

    got: dict[str, dict[str, Any]] = {}
    for a in c.arms:
        got.setdefault(provider_of(a.model), {"arms": [], "ids": []})["arms"].append(a.agent)
    for lane in got.values():
        queues = [list(pl["arms"][agent]["runnable"]) for agent in lane["arms"]]
        while any(queues):
            for q in queues:
                if q:
                    lane["ids"].append(q.pop(0))
    return got


class RepoGuard:
    """At most one lane's session in a repo at a time. Every session of a repo cuts its worktree from the same
    checkout and shares its git dir (``pack_loop.make_worktree``: a fetch, a branch, ``worktree add``; then the
    session's own fetch, commit and push, and ``remove_if_empty``), and two git processes updating the same refs at
    once can fail on a ref lock, which would spend a sampled pack's one session on an error. A lane takes the first
    pack in its order whose repo no other lane is in, and waits while every repo it has left is taken. It holds a
    repo only while a pick is in hand: it lets go when it asks for the next (``pack_loop.run`` asks once the last
    is done) or stops. A waiting lane holds no repo, so lanes can't wait on each other."""

    def __init__(self, poll_s: float = 30.0) -> None:
        self._cv = threading.Condition()
        self._poll_s = poll_s
        self.busy: dict[str, str] = {}  # repo → the lane in it
        self.waits: Counter[str] = Counter()  # lane → times every repo it had left was taken
        self._wanted: dict[str, set[str]] = {}  # a waiting lane → the repos it has left
        self._stopped = False

    def stop(self) -> None:
        """Hand out no more picks: each lane's loop ends once its session in hand is done."""
        with self._cv:
            self._stopped = True
            self._cv.notify_all()

    def _let_go(self, repo: str) -> None:
        if repo:
            self.busy.pop(repo, None)
            self._cv.notify_all()

    def order(self, lane: str, *, deadline: datetime | None = None,
              arms: dict[str, str] | None = None) -> Callable[[list[Any]], Iterator[Any]]:
        """``pack_loop.run``'s *order* for *lane*. *arms* (pack id → arm): the lane's arms take turns, each the
        first of its own packs whose repo is free, so a busy repo can't make one arm run twice in a row."""

        def deal(picks: list[Any]) -> Iterator[Any]:
            queues: dict[str, list[Any]] = {}
            for p in picks:
                queues.setdefault((arms or {}).get(p.id, ""), []).append(p)
            turns, last, held = list(queues), -1, ""

            def free(avoid: str = "") -> tuple[int, Any]:
                for step in range(1, len(turns) + 1):
                    i = (last + step) % len(turns)
                    if p := next((x for x in queues[turns[i]] if x.repo not in self.busy and x.repo != avoid),
                                 None):
                        return i, p
                return -1, None

            try:
                while any(queues.values()):
                    with self._cv:
                        if self._stopped:
                            return
                        self._let_go(held)
                        # a lane waiting for the repo just let go gets it first, or a lane with more packs there
                        # would keep it until they were all worked
                        avoid = held if any(held in want for k, want in self._wanted.items() if k != lane) else ""
                        held = ""
                        i, nxt = free(avoid)
                        if nxt is None:
                            self.waits[lane] += 1
                            self._wanted[lane] = {x.repo for q in queues.values() for x in q}
                        try:
                            while nxt is None and not self._stopped and not (deadline and
                                                                             datetime.now(UTC) >= deadline):
                                self._cv.wait(self._poll_s)
                                i, nxt = free()
                        finally:
                            self._wanted.pop(lane, None)
                        if self._stopped:
                            return
                        if nxt is None:  # past the deadline: run() stops on it before any session
                            i = next(j for j, k in enumerate(turns) if queues[k])
                            nxt = queues[turns[i]][0]
                        else:
                            self.busy[nxt.repo] = lane
                            held = nxt.repo
                    queues[turns[i]].remove(nxt)
                    last = i
                    yield nxt
            finally:
                with self._cv:
                    self._let_go(held)

        return deal


def _ledger_hold(usd: float) -> Any:
    from auditor.pack_loop import LANE
    from auditor.spend_ledger import get_ledger

    return get_ledger().hold(LANE, usd)


def reserving(worker: Callable[..., Any], hold: Callable[[float], Any] | None = None) -> Callable[..., Any]:
    """*worker*, with a Claude session's dollar cap reserved in the spend ledger's ``pack_loop`` lane while it runs.

    Alone, the loop checks the month's ledger lane (``month_left``), then starts the session, and nothing else spends
    in between. With lanes side by side, the fix-loop lanes spend in the same ledger lane during a Claude session,
    so that check alone could let the month pass its cap by what they spent meanwhile. Each fix-loop turn reserves
    its own worst case (``fix_loop``: ``ledger.hold``), atomically, and sees this reservation; a Claude session whose
    cap doesn't fit ends the Claude lane's night (``month_budget``) before anything is spent. A plan-billed session
    isn't money and reserves nothing."""
    from auditor.pack_loop import ANTHROPIC, NotStarted, billing_for, route
    from auditor.providers import provider_of
    from auditor.spend_ledger import BudgetExceeded

    def work(pick: Any, *, budget_usd: float, model: str | None = None, **kw: Any) -> Any:
        if provider_of(model or route(pick).model) != ANTHROPIC or billing_for(pick.id) == "plan":
            return worker(pick, budget_usd=budget_usd, model=model, **kw)
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context((hold or _ledger_hold)(budget_usd))
            except BudgetExceeded as exc:
                raise NotStarted("month_budget", f"budget: the next session's ${budget_usd:.2f} cap doesn't fit "
                                                 f"what the month has left ({exc})"[:300]) from None
            return worker(pick, budget_usd=budget_usd, model=model, **kw)

    return work


def _premint(agents: list[str]) -> None:
    """Each arm's session token, before the lanes start. ``agent_tokens.session_token`` reads, mints and writes the
    session store without a lock, so two lanes minting at once would lose one's entry (an extra live token, never a
    wrong one). A stored token is reused while it has a day left (30-day tokens), so none is minted during the run."""
    from auditor import agent_tokens

    for agent in agents:
        try:
            agent_tokens.session_token(agent)
        except Exception as exc:  # noqa: BLE001 — the session says so itself when it can't get one
            # the class only: a YAML error from the session store quotes the line it choked on, a raw token
            logger.warning("compare run: no session token for %s yet: %s", agent, type(exc).__name__)


def _lane_summary(agents: list[str], rep: Any) -> dict[str, Any]:
    from auditor.pack_loop import session_agent

    by_arm = Counter(o.agent or session_agent(o.model or "") for o in rep.outcomes)
    return {"arms": {a: by_arm.get(a, 0) for a in agents}, "sessions": len(rep.outcomes),
            "spent": round(sum(float(o.cost_usd or 0) for o in rep.outcomes), 4), "stopped": rep.stopped or ""}


def run(output_dir: str | Path, name: str, *, budget_usd: float, deadline: datetime | None = None,
        api: Any = None, binary: str = "", comps: list[Comparison] | None = None,
        runner: Any = None, now: datetime | None = None, ci: Callable[..., list[Any]] | None = None,
        recover_map: dict[str, Path] | None = None, hold: Callable[[float], Any] | None = None,
        guard: RepoGuard | None = None, **loop_kw: Any) -> dict[str, Any]:
    """Work what is left of *name*'s sample that can run now, each pack once, within tonight's budgets. *budget_usd*:
    the most Claude sessions may spend (capped by what Anthropic's night budget has left). Never loops: one pass,
    then it stops and says why.

    One **lane** per provider (:func:`lanes`), side by side in threads: each is a ``pack_loop.run`` over its own
    packs on its own provider's budget, one session at a time. A provider's night budget, per-severity cap and
    "three in a row without a decision" are each one lane's alone, so they bind as in one run, and each lane checks
    the deadline before each session. Once, around the lanes: the run lock, recovery, and the CI pass before and
    after (no fix session runs beside a lane). Between the lanes: :class:`RepoGuard` (one session per repo
    checkout), :func:`reserving` (the month's ledger lane, which Claude and fix-loop sessions share) and
    :func:`_premint` (the session token store). *loop_kw* goes to each lane's ``pack_loop.run`` (tests: *worker*,
    *holds*, *month_left*)."""
    from auditor import limits
    from auditor import pack_loop as loop
    from auditor.pack_loop import ANTHROPIC, MODEL, REPORT_DIR, Report
    from auditor.providers import provider_of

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
    arm_of = {pid: agent for agent, a in pl["arms"].items() for pid in a["runnable"]}
    per_pack = limits.number("spend.pack_loop_session_usd")
    month_left = loop_kw.get("month_left", loop.lane_left)
    ci_pass = ci or loop.ci_pass
    guard = guard or RepoGuard()
    synced = loop_kw.pop("sync", None) or loop.MirrorSync()  # one sync per repo for the whole run, every lane
    t0 = datetime.now(UTC)
    rep = Report(started_at=t0.isoformat(timespec="seconds"))  # the CI passes; each lane fills its own beside it
    reps = {k: Report(started_at=rep.started_at) for k in by_lane}
    errors: list[BaseException] = []

    def spent(provider: str) -> float:
        return round(sum(float(o.cost_usd or 0) for r in reps.values() for o in r.outcomes
                         if provider_of(o.model or MODEL) == provider)
                     + sum(float(x.cost_usd or 0) for x in rep.ci if provider_of(x.model or MODEL) == provider), 4)

    def left(provider: str = ANTHROPIC) -> float:
        room = float(budgets.get(provider) or 0.0) - spent(provider)
        return min(room, month_left()) if provider == ANTHROPIC else room

    def after_ci(provider: str) -> float | None:
        """*provider*'s night budget less what the CI pass before the lanes spent: a lane's run starts empty."""
        b = budgets.get(provider)
        return None if b is None else max(0.0, round(float(b) - spent(provider), 4))

    def lane_run(lane: str, ids: list[str], room: float | None) -> None:
        kw = {k: v for k, v in loop_kw.items() if k != "worker"}
        try:
            got = (runner or loop.run)(
                out, api=api, binary=binary, limit=None, per_severity=limits.night_packs_per_severity(),
                provider_budgets={} if lane == ANTHROPIC else {lane: room},
                budget_usd=float(room or 0.0) if lane == ANTHROPIC else 0.0,
                per_pack_usd=per_pack, deadline=deadline, ids=ids, report=reps[lane], locked=True,
                ci=lambda *a, **k: [], recover_map={}, order=guard.order(lane, deadline=deadline, arms=arm_of), latest=False,
                worker=reserving(loop_kw.get("worker") or loop.work_one, hold), sync=synced, **kw)
            if got is not None:
                reps[lane] = got
        except BaseException as exc:  # noqa: BLE001 — kept, and raised once every lane has stopped
            reps[lane].stopped = f"raised {type(exc).__name__}: {exc}"
            errors.append(exc)

    try:
        with loop.run_lock(out) as got_lock:
            if not got_lock:
                rep.stopped = "another pack loop is running"
            else:
                rep.recovered = loop.recover(out, api, recover_map if recover_map is not None else loop.checkouts())
                first = ci_pass(out, binary=binary, per_pack_usd=per_pack, budget_left=left,
                                sync=synced)  # last night's PRs
                rep.ci += first
                loop._append_ci(out, first)
                _premint([a.agent for a in c.arms])
                threads = [threading.Thread(target=lane_run, args=(k, v["ids"], after_ci(k)),
                                            name=f"compare-lane-{k}") for k, v in by_lane.items()]
                for t in threads:
                    t.start()
                try:
                    for t in threads:
                        t.join()
                except BaseException:  # e.g. Ctrl-C: no new session, and the lock and the row wait for the lanes
                    guard.stop()
                    for t in threads:
                        t.join()
                    raise
                if errors:
                    raise errors[0]
                if any(getattr(o, "pr_url", "") for r in reps.values() for o in r.outcomes):
                    late = ci_pass(out, binary=binary, per_pack_usd=per_pack, budget_left=left,
                                   wait_s=loop.CI_WAIT_S, sync=synced)  # tonight's PRs, once their checks finish
                    rep.ci += late
                    loop._append_ci(out, late)
    except BaseException as exc:
        rep.stopped = rep.stopped or f"raised {type(exc).__name__}: {exc}"
        raise
    finally:
        # written however the run ended: what its sessions spent comes off the night budget either way
        total: dict[str, float] = defaultdict(float)
        for r in reps.values():
            for o in r.outcomes:
                total[provider_of(o.model or MODEL)] += float(o.cost_usd or 0)
        for x in rep.ci:
            if x.cost_usd:
                total[provider_of(x.model or MODEL)] += float(x.cost_usd)
        summary = {k: _lane_summary(by_lane[k]["arms"], r) for k, r in reps.items()}
        stopped = rep.stopped or "; ".join(f"{k}: {v['stopped'] or '?'}" for k, v in summary.items())
        row = {"comparison": name, "started_at": now.isoformat(timespec="seconds"),  # *now*: the clock of this run
               "ended_at": (now + (datetime.now(UTC) - t0)).isoformat(timespec="seconds"),
               "spent": {k: round(v, 4) for k, v in total.items()},
               "sessions": sum(len(r.outcomes) for r in reps.values()), "stopped": stopped, "lanes": summary}
        d = out / REPORT_DIR
        d.mkdir(parents=True, exist_ok=True)
        with (d / RUNS_NAME).open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        if runner is None and rep.stopped != "another pack loop is running":
            merged = Report(started_at=rep.started_at, stopped=stopped, recovered=rep.recovered, ci=rep.ci)
            for r in reps.values():
                merged.picks += r.picks
                merged.skipped += r.skipped
                merged.outcomes += r.outcomes
                merged.preflight += r.preflight
            merged.mirror_sync = loop.mirror_sync_summary(getattr(synced, "failed", {}),
                                                          ((o.pick.repo, o.preflight) for o in merged.preflight))
            loop.write_latest(out, merged)
            loop.publish_mirror_sync(out, merged)
    return {**pl, "budgets": budgets, "lanes": summary, "stopped": stopped, "sessions": row["sessions"],
            "spent": row["spent"]}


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
    return "\n".join(lines)


def render_lanes(by_lane: dict[str, dict[str, Any]], budgets: dict[str, float | None], *,
                 deadline: str = "", show: int = 6) -> str:
    """``compare run --dry-run``: the lanes that would run side by side tonight, and what each works, in order."""
    lines = ["lanes tonight (side by side, each one session at a time; never two sessions in one repo at once"
             + (f"; no new session after {deadline}" if deadline else "") + "):"]
    for lane, v in by_lane.items():
        b = budgets.get(lane)
        lines.append(f"  {lane}: {' + '.join(v['arms'])} · {len(v['ids'])} packs in this order · night budget "
                     + (f"${b:.2f}" if b else "none (runs no session)"))
        lines += [f"      {pid}" for pid in v["ids"][:show]]
        if len(v["ids"]) > show:
            lines.append(f"      ... {len(v['ids']) - show} more")
    return "\n".join(lines)
