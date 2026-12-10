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
  from the loop's env, the comparison not started).
* :func:`run` (``ai-audit compare run <name>``) works what :func:`plan` says can run, through ``pack_loop.run``: the
  same per-session cap, per-severity cap, month lane and "three in a row without a decision ends that provider's
  night" as the nightly loop. Its night budgets are what the providers have left tonight
  (:func:`spent_tonight`), and the nightly loop counts this run's spend against its own night
  (``ai-audit pack-loop --nightly``), so the two share one night budget. Each pack is worked once: an arm stops at
  its sample size, and a run with nothing left says so and spends nothing.

It informs a person; nothing here reads or moves a rank.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from auditor import comparisons
from auditor.comparisons import Comparison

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
    from auditor import autonomy, risk, work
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
    picks, _ = select(out, now=now, severities=list(risk.SEVERITIES[cast("risk.Tier", c.tier)]))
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
    return {str((r.get("pick") or {}).get("id")): agent_for(str(r.get("model") or ""))
            for r in sessions if r.get("comparison") == name and not r.get("preflight")
            and (r.get("pick") or {}).get("id")}


def plan(output_dir: str | Path, name: str, *, now: datetime | None = None,
         comps: list[Comparison] | None = None) -> dict[str, Any]:
    """Per arm: the sample, what sessions worked, what is left, and of that what runs now and why not the rest."""
    from auditor.pack_loop import agent_for, route, select

    c, comps = _cmp(name, comps)
    if not c.sample:
        raise ValueError(f"{name} has no fixed sample: `compare run` is for a sample (draw one with compare draw)")
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    done = attempted(out, name)
    left = [pid for pid, _ in c.sample_ids if pid not in done]
    picks = {p.id: p for p in select(out, now=now, ids=left)[0]} if left else {}
    arms: dict[str, dict[str, Any]] = {a.agent: {"model": a.model, "sample": 0, "attempted": 0, "left": 0,
                                                 "runnable": [], "blocked": {}} for a in c.arms}
    started = c.started(now.date())
    for pid, agent in c.sample_ids:
        a = arms[agent]
        a["sample"] += 1
        if pid in done:
            a["attempted"] += 1
            continue
        a["left"] += 1
        p = picks.get(pid)
        if p is None:
            why = "the loop wouldn't pick it now (resolved, claimed, out of tries or no checkout)"
        elif not started:
            why = f"the comparison starts {c.start}"
        else:
            r = route(p)
            if r.comparison == name:
                why = ""
            elif mine := next((part for part in r.why.split("; ") if part.startswith(f"{name}:")), ""):
                why = "its arm is held: " + mine.split("held: ", 1)[-1]  # e.g. the provider's key isn't in this env
            else:
                why = f"the loop routes it elsewhere ({r.comparison or r.tier}, {agent_for(r.model)})"
        if why:
            a["blocked"][why] = a["blocked"].get(why, 0) + 1
        else:
            a["runnable"].append(pid)
    return {"comparison": name, "sample": c.sample, "started": started, "arms": arms,
            "runnable": [pid for a in arms.values() for pid in a["runnable"]],
            "complete": all(a["left"] == 0 for a in arms.values())}


def spent_tonight(output_dir: str | Path, *, now: datetime | None = None) -> dict[str, float]:
    """USD per provider that `compare run` spent in runs that ended in the last :data:`TONIGHT_HOURS` hours: the
    nightly loop takes it off its own night budgets, so the two share one."""
    from auditor.pack_loop import REPORT_DIR

    now = now or datetime.now(UTC)
    got: dict[str, float] = defaultdict(float)
    # Fails closed: no log is "nothing spent", but a log that exists and can't be read raises rather than reading as
    # zero, and a damaged byte spoils only its own line (decoded with errors="replace", then skipped as bad JSON).
    try:
        raw = (Path(output_dir) / REPORT_DIR / RUNS_NAME).read_bytes()
    except FileNotFoundError:
        return {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
            ended = datetime.fromisoformat(str(row["ended_at"]))
        except (ValueError, KeyError, TypeError):
            continue
        if now - ended <= timedelta(hours=TONIGHT_HOURS):
            for prov, usd in (row.get("spent") or {}).items():
                got[str(prov)] += float(usd or 0)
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


def run(output_dir: str | Path, name: str, *, budget_usd: float, deadline: datetime | None = None,
        api: Any = None, binary: str = "", comps: list[Comparison] | None = None,
        runner: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Work what is left of *name*'s sample that can run now, each pack once, within tonight's budgets. *budget_usd*:
    the most Claude sessions may spend (capped by what Anthropic's night budget has left). Never loops: one pass,
    then it stops and says why."""
    from auditor import limits
    from auditor.pack_loop import REPORT_DIR, Report, provider_of
    from auditor.pack_loop import run as loop_run

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    pl = plan(out, name, now=now, comps=comps)
    if pl["complete"]:
        return {**pl, "stopped": f"the sample is done: every pack of {name} has had its session", "spent": {}}
    if not pl["runnable"]:
        return {**pl, "stopped": "nothing in the sample can run now (see blocked)", "spent": {}}
    night = night_budgets(out, anthropic=None, now=now)
    anthropic_left = night.get("anthropic")
    budgets = {**night, "anthropic": min(budget_usd, anthropic_left) if anthropic_left is not None else 0.0}
    t0 = datetime.now(UTC)
    rep = Report(started_at=t0.isoformat(timespec="seconds"))  # filled as sessions end: a raise keeps what was spent
    try:
        rep = (runner or loop_run)(
            out, api=api, binary=binary, limit=None, per_severity=limits.night_packs_per_severity(),
            provider_budgets={k: v for k, v in budgets.items() if k != "anthropic"},
            budget_usd=float(budgets["anthropic"] or 0.0), per_pack_usd=limits.number("spend.pack_loop_session_usd"),
            deadline=deadline, ids=pl["runnable"], report=rep)
    except BaseException as exc:
        rep.stopped = f"raised {type(exc).__name__}: {exc}"
        raise
    finally:
        # written however the run ended: what its sessions spent comes off the night budget either way
        spent: dict[str, float] = defaultdict(float)
        for o in rep.outcomes:
            spent[provider_of(o.model or "")] += float(o.cost_usd or 0)
        for ci in rep.ci:
            spent[provider_of(ci.model or "")] += float(ci.cost_usd or 0)
        row = {"comparison": name, "started_at": now.isoformat(timespec="seconds"),  # *now*: the clock of this run
               "ended_at": (now + (datetime.now(UTC) - t0)).isoformat(timespec="seconds"),
               "spent": {k: round(v, 4) for k, v in spent.items()}, "sessions": len(rep.outcomes),
               "stopped": rep.stopped}
        d = out / REPORT_DIR
        d.mkdir(parents=True, exist_ok=True)
        with (d / RUNS_NAME).open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    return {**pl, "budgets": budgets, "stopped": rep.stopped, "sessions": len(rep.outcomes), "spent": row["spent"]}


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
            lines.append(f"      blocked {n}: {why}")
    if "stopped" in pl:
        lines.append(f"  stopped: {pl['stopped']}" + (f" · spent {pl['spent']}" if pl.get("spent") else ""))
    return "\n".join(lines)
