"""Which model runs a job, and in a mix which model an item goes to (#1636).

A job (``jobs`` in ``config/models.yaml``) names one model, or a **mix** of models that share its work.
:func:`plan` says what a job runs now: a value passed by the caller goes first, then the job's env var, then the file.
A pinned model switches the job's mix off, and :attr:`Plan.source` says so.

:func:`deal` gives an item to one model of a mix by its hash (``auditor/hash_deal.py``). Nothing else decides it: not
the date, the order of the items or what the others got. An item the dealt model may not see (*blocked*, a repo that
hasn't opted in to outside models) is dealt again, by a second hash, between the models that may see it, in proportion
to their shares. The deal keeps both models and the reason, so a comparison can leave those items out: the outside
models never had a chance at them.

A model whose provider is out (``auditor/model_outage.py``; never our own limits) hands the items it can't do to the others
(:func:`delegate`): a third hash, between the models that are not out and may see the item, in proportion to their
shares. The first deal stands, so the item goes to its own model again the next time.

A code unit's id in a deal is :func:`auditor.llm_cache.unit_key`: its repo, its path in the repo, its symbol and its
normalised code. Not the model, the effort or the prompt, so a prompt change doesn't move a unit to another model, nor
where the repo is checked out, so another host or a moved mirror deals it the same.
"""
from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from auditor import hash_deal, model_registry
from auditor.contracts import CodeUnit
from auditor.llm_cache import unit_key
from auditor.model_registry import Mix

CONFIG = "config/models.yaml"
REDEAL = "may-see"  # the second deal's salt is "<salt>:may-see"
DELEGATE = "delegate"
NOT_OPTED_IN = "not_opted_in"


def env_names(job: str) -> tuple[str, str]:
    """The env vars that set *job*'s model and effort: ``AI_AUDIT_<JOB>_MODEL`` and ``_EFFORT``."""
    return f"AI_AUDIT_{job.upper()}_MODEL", f"AI_AUDIT_{job.upper()}_EFFORT"


@dataclass(frozen=True)
class Plan:
    """What a job runs: one model, or a mix. *source* is where that came from."""
    job: str
    model: str  # "" on a mix
    mix: Mix | None
    effort: str
    source: str
    pinned_by: str = ""  # the flag or env var that names one model for the job, if one does

    @property
    def models(self) -> tuple[str, ...]:
        return self.mix.models if self.mix else (self.model,)

    def __str__(self) -> str:
        what = f"mix {self.mix.name}" if self.mix else self.model
        return f"{self.job}: {what} at {self.effort} effort, from {self.source}"


def plan(job: str, *, model: str | None = None, effort: str | None = None, flag: str = "--model") -> Plan:
    """What *job* runs now. *model* and *effort* are the caller's own (its *flag*), which go before the env vars."""
    entry = model_registry.REGISTRY.jobs[job]
    model_env, effort_env = env_names(job)
    env_model = os.getenv(model_env, "").strip()
    effort = effort or os.getenv(effort_env, "").strip() or entry.effort
    if pinned := model or env_model:
        source = pin = flag if model else model_env
        if entry.mix:
            source += f" (the {entry.mix.name} mix is off)"
        return Plan(job, pinned, None, effort, source, pin)
    return Plan(job, entry.model, entry.mix, effort, f"{CONFIG}: jobs.{job}")


def batch_refusal(p: Plan, scan_provider: str) -> str:
    """Why ``repo-run --batch`` can't run *p*, or "": it needs the scan's provider to be Anthropic and a Claude model."""
    from auditor import model_scope

    if scan_provider != "anthropic":
        return f"the scan provider is {scan_provider}, so nothing is batched"
    if not any(model_scope.provider_class(m) == model_scope.ANTHROPIC for m in p.models):
        return f"{p.model} can't run the batch review alone; it needs a Claude model"
    return ""


@dataclass(frozen=True)
class Dealt:
    """Where one item went. *first* is the model the hash gave it; *model* differs from it only for a *reason*."""
    model: str
    first: str
    point: float
    reason: str = ""
    second_point: float | None = None


def _among(mix: Mix, key: str, salt: str, may: Callable[[str], bool]) -> tuple[str, float] | None:
    """The model that *key*'s point under *salt* gives it between those that *may* take it, by their relative shares, and
    the point. None when none may."""
    able = [a for a in mix.arms if may(a.model)]
    if not able:
        return None
    p = hash_deal.point(salt, key)
    i = hash_deal.band([a.share_pct for a in able], p / 100 * sum(a.share_pct for a in able))
    return able[-1 if i is None else i].model, p


def deal(mix: Mix, key: str, blocked: Callable[[str], str] | None = None) -> Dealt:
    """The model of *mix* that takes *key*. *blocked* says why a model may never see this item, or ""."""
    p = hash_deal.point(mix.salt, key)
    i = hash_deal.band([a.share_pct for a in mix.arms], p)
    assert i is not None, "a mix's shares total 100"
    first = mix.arms[i].model
    why = blocked(first) if blocked else ""
    if not why or blocked is None:
        return Dealt(first, first, p)
    second = _among(mix, key, f"{mix.salt}:{REDEAL}", lambda m: not blocked(m))
    if second is None:
        raise ValueError(f"no model of the {mix.name} mix may see this item ({why})")
    return Dealt(second[0], first, p, why, second[1])


def delegate(mix: Mix, key: str, usable: Callable[[str], bool]) -> str | None:
    """The model that takes *key* over from one that is out. *usable*: it is not out, and may see the item. None: nobody
    is left."""
    got = _among(mix, key, f"{mix.salt}:{DELEGATE}", usable)
    return got[0] if got else None


def deal_in_turn(mix: Mix, keys: list[tuple[str, Callable[[str], str]]], turns: dict[str, int]) -> list[Dealt]:
    """Deal a job of few items, where a deal by hash alone would give one model three of six and most none. Each
    ``(id, blocked)`` goes to a model that has had the fewest *turns* of those that may see it, picked between them by
    the item's hash in proportion to their shares. The items that the fewest models may see are dealt first: a model given
    an open one could have been the only one left behind for a closed one. The answer is in the order of *keys*. *turns*
    counts the ones before; it is not changed."""
    had = {m: turns.get(m, 0) for m in mix.models}
    out: dict[int, Dealt] = {}
    for i, (key, blocked) in sorted(enumerate(keys), key=lambda k: sum(not k[1][1](m) for m in mix.models)):
        least = min((had[m] for m in mix.models if not blocked(m)), default=0)
        got = _among(mix, key, mix.salt, lambda m: had[m] == least and not blocked(m))
        if got is None:
            raise ValueError(f"no model of the {mix.name} mix may see {key}")
        model, p = got
        had[model] += 1
        out[i] = Dealt(model, model, p)
    return [out[i] for i in range(len(keys))]


def repo_block(repo: str) -> Callable[[str], str]:
    """*blocked* for *repo*'s code: an outside model may see it only when the repo opted in."""
    from auditor import model_scope

    open_ = model_scope.opted_in(repo)
    return lambda model: "" if open_ or model_scope.provider_class(model) != model_scope.OUTSIDE else NOT_OPTED_IN


# ── what the CLI shows ───────────────────────────────────────────────────────

def bands(mix: Mix) -> list[tuple[str, float, float]]:
    """Each model's band of 0-100, in order."""
    out, edge = [], 0.0
    for a in mix.arms:
        out.append((a.model, edge, edge + a.share_pct))
        edge += a.share_pct
    return out


def show() -> dict[str, Any]:
    from auditor.config import load_model_provider_config

    reg = model_registry.REGISTRY
    scan_provider = load_model_provider_config().provider
    plans = [plan(job) for job in reg.jobs]
    return {"jobs": [{"job": p.job, "model": p.model or None, "mix": p.mix.name if p.mix else None,
                      "effort": p.effort, "source": p.source, "runs": str(p),
                      "refused": batch_refusal(p, scan_provider) if p.job == "batch_review" else ""} for p in plans],
            "mixes": [{"mix": m.name, "salt": m.salt,
                       "arms": [{"model": model, "from": lo, "to": hi} for model, lo, hi in bands(m)]}
                      for m in reg.mixes.values()]}


def assign(mix_name: str, units: Iterable[CodeUnit], root: str | Path) -> list[dict[str, Any]]:
    """Where each of *units* (of the repo at *root*) falls in the mix, and why. Raises KeyError on an unknown mix."""
    mix = model_registry.REGISTRY.mixes[mix_name]
    out = []
    for u in units:
        key = unit_key(u, root)
        d = deal(mix, key, repo_block(u.repo))
        band = next((lo, hi) for m, lo, hi in bands(mix) if m == d.first)
        why = f"point {d.point:.2f} is in {d.first}'s band, {band[0]:g} to {band[1]:g}"
        if d.reason:
            why += (f"; {u.repo} has not opted in to outside models, so point {d.second_point:.2f} of the second deal, "
                    f"between the models that may see it, gives it to {d.model}")
        out.append({"unit": f"{u.symbol} (line {u.start_line})", "model": d.model, "first": d.first,
                    "reason": d.reason or None, "point": d.point, "id": key, "why": why})
    return out


def render_show(got: dict[str, Any]) -> str:
    lines = ["Jobs"]
    lines += [f"  {j['job']}: {'mix ' + j['mix'] if j['mix'] else j['model']}, {j['effort']} effort ({j['source']})" + (f"; doesn't run: {j['refused']}" if j["refused"] else "")
              for j in got["jobs"]]
    for m in got["mixes"]:
        lines += [f"Mix {m['mix']} (salt {m['salt']})"]
        lines += [f"  {a['model']:<20} {a['to'] - a['from']:g}%  points {a['from']:g} to {a['to']:g}" for a in m["arms"]]
    return "\n".join(lines)


def render_assign(rows: list[dict[str, Any]]) -> str:
    return "\n".join(f"{r['unit']}: {r['model']}\n  {r['why']}" for r in rows) or "no units"
