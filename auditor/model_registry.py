"""What each model costs, which one works each pack-loop tier, which may work packs and which one, or which mix, runs
each job, read from ``config/models.yaml`` (#1599).

``REGISTRY`` is loaded once, at import. ``spend_ledger`` builds ``PRICES``, ``PRICE_CHANGES`` and ``CACHE_READ_MULT``
from it, ``pack_loop`` its tier constants and ``agent_tokens`` its ``LISTED_MODELS``; other code reads those
names, not this module. A job asks ``auditor/job_models.py`` for its model.

Unlike ``config/limits.yaml``, nothing here has a code default: a missing or bad file raises :class:`ModelsError`
naming the entry, so no process starts on a price nobody reviewed. Dicts keep the file's order. The file is the
checkout's for every audit profile, since the ledger is one bill.

Both the file and this module are merge policy (``autonomy.POLICY_PATHS``): they decide who may work packs.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from auditor.profile import REPO_ROOT
from auditor.providers import is_outside, provider_of
from auditor.trailers import CLAUDE_CODE_TOOL, agent_for
from auditor.yamlio import safe_load_unique

PATH = REPO_ROOT / "config" / "models.yaml"
TIERS = ("HIGH", "MEDIUM", "LOW")
EFFORTS = ("low", "medium", "high")  # what every provider a job may use accepts

Rates = tuple[float, float]  # $ per 1M (input, output) tokens
Listed = tuple[str, str, str]  # what a model that may work packs is called, its agent id, its suite file line


class ModelsError(ValueError):
    """config/models.yaml is missing or holds something this module refuses."""


@dataclass(frozen=True)
class MixArm:
    model: str
    share_pct: float


@dataclass(frozen=True)
class Mix:
    """Models that share one job's work by a hash of each item (``auditor/job_models.py``). The shares total 100."""
    name: str
    salt: str
    arms: tuple[MixArm, ...]

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(a.model for a in self.arms)


@dataclass(frozen=True)
class Job:
    """What the file gives a job: one model or one mix, and the reasoning effort every model of it runs at."""
    name: str
    model: str  # "" when the job is on a mix
    mix: Mix | None
    effort: str
    keep_reviews_by: tuple[str, ...] = ()  # other models whose fresh reviews still count, so none is paid for twice


@dataclass(frozen=True)
class JobSpec:
    """What a job's code can run. The config is checked against it, so a job can't be given a model it can't call."""
    providers: tuple[str, ...]


# The jobs the file must name, each one once. Another job moves here with the code that reads its entry.
JOB_SPECS = {
    "batch_review": JobSpec(providers=("anthropic", "xai", "gemini")),
    "weekly_hunt": JobSpec(providers=("anthropic", "xai", "gemini")),
}


@dataclass(frozen=True)
class EffortTrial:
    """A share of the fix loop's packs at a lower reasoning effort, for some models (``auditor/effort_trial.py``)."""
    salt: str
    effort: str
    share_pct: float
    models: tuple[str, ...]


@dataclass(frozen=True)
class Registry:
    prices: dict[str, Rates]
    price_changes: dict[str, list[tuple[date, Rates]]]
    cache_read: dict[str, float]
    pack_loop_tiers: dict[str, str]
    listed_models: tuple[Listed, ...]
    mixes: dict[str, Mix]
    jobs: dict[str, Job]
    fix_loop_effort: EffortTrial | None = None  # None: every fix-loop session runs at its provider's default


def _mapping(raw: Any, where: str, required: Iterable[str] | None = None,
             optional: Iterable[str] = ()) -> dict[str, Any]:
    """*raw* as a non-empty mapping with text keys; with *required*, holding all of those and nothing else but
    *optional*."""
    if not isinstance(raw, dict) or not raw:
        raise ModelsError(f"{where}: must be a mapping with at least one entry")
    if bad := [k for k in raw if not isinstance(k, str) or not k.strip()]:
        raise ModelsError(f"{where}: {bad[0]!r} is not a name")
    if required is not None:
        required = tuple(required)
        if unknown := [k for k in raw if k not in (*required, *optional)]:
            raise ModelsError(f"{where}: unknown key {unknown[0]!r}")
        if missing := [k for k in required if k not in raw]:
            raise ModelsError(f"{where}: {missing[0]!r} is missing")
    return raw


def _number(raw: Any, where: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ModelsError(f"{where}: must be a number, not {raw!r}")
    try:
        value = float(raw)
    except OverflowError:  # an integer past what a float holds
        value = math.inf
    if not math.isfinite(value):
        raise ModelsError(f"{where}: must be a number, not {value!r}")
    return value


def _rates(entry: dict[str, Any], where: str) -> Rates:
    rates = _number(entry["input"], f"{where}.input"), _number(entry["output"], f"{where}.output")
    for key, usd in zip(("input", "output"), rates, strict=True):
        if usd < 0:
            raise ModelsError(f"{where}.{key}: a price can't be negative ({usd:g})")
    return rates


def _changes(raw: Any, where: str) -> list[tuple[date, Rates]]:
    if not isinstance(raw, list) or not raw:
        raise ModelsError(f"{where}: must be a list with at least one entry")
    out = []
    for i, item in enumerate(raw):
        at = f"{where}[{i}]"
        entry = _mapping(item, at, ("from", "input", "output"))
        since = entry["from"]
        if not isinstance(since, date) or isinstance(since, datetime):
            raise ModelsError(f"{at}.from: must be a date (YYYY-MM-DD), not {since!r}")
        out.append((since, _rates(entry, at)))
    return out


def _suite_lines(agent: str) -> tuple[str, str]:
    """The suite file lines *agent*'s work token may be kept under: its own, and its family's legacy one ("" for an
    agent that has none). ``agent_tokens.suite_var`` can't be asked: it reads the list this module builds."""
    tool, _, model = agent.partition(":")
    claude = re.match(r"claude-([a-z]+)-", model) if tool == CLAUDE_CODE_TOOL else None
    own = model.removeprefix("claude-") if claude else agent
    return ("AUDIT_WORK_" + re.sub(r"[^A-Z0-9]+", "_", own.upper()).strip("_"),
            f"AUDIT_WORK_{claude[1].upper()}" if claude else "")


def _listed(raw: Any, where: str, prices: dict[str, Rates]) -> tuple[Listed, ...]:
    if not isinstance(raw, list) or not raw:
        raise ModelsError(f"{where}: must be a list with at least one entry")
    out: list[Listed] = []
    for i, item in enumerate(raw):
        at = f"{where}[{i}]"
        fields = ("name", "model", "harness", "agent", "line")
        entry = _mapping(item, at, fields, ("legacy_line",))
        for key in fields:
            # one line of text: the name goes into the agents' instructions as it stands
            text = entry[key]
            if not isinstance(text, str) or not text.strip() or text != text.strip() or not text.isprintable():
                raise ModelsError(f"{at}.{key}: must be one line of text, not {text!r}")
        name, model, harness, agent, line = (entry[key] for key in fields)
        if model not in prices:
            raise ModelsError(f"{at}.model: {model!r} has no entry under prices")
        try:
            want = agent_for(model, harness)
        except ValueError as exc:
            raise ModelsError(f"{at}.harness: {exc}") from exc
        if agent != want:
            raise ModelsError(f"{at}.agent: {model} in {harness} is credited as {want!r}, not {agent!r}")
        legacy = entry.get("legacy_line", False)
        if not isinstance(legacy, bool):
            raise ModelsError(f"{at}.legacy_line: must be true or false, not {legacy!r}")
        own_line, family_line = _suite_lines(agent)
        if legacy and not family_line:
            raise ModelsError(f"{at}.legacy_line: only a Claude model in Claude Code has a legacy line")
        if line != (expected := family_line if legacy else own_line):
            raise ModelsError(f"{at}.line: {agent}'s {'legacy ' if legacy else ''}line is {expected}, not {line!r}")
        for column, key in enumerate(("name", "agent", "line")):
            if any(row[column] == entry[key] for row in out):
                raise ModelsError(f"{at}.{key}: {entry[key]!r} is listed twice")
        out.append((name, agent, line))
    return tuple(out)


def _mix(name: str, raw: Any, where: str, prices: dict[str, Rates]) -> Mix:
    entry = _mapping(raw, where, ("salt", "arms"))
    salt = entry["salt"]
    if not isinstance(salt, str) or not salt.strip():
        raise ModelsError(f"{where}.salt: must be text, not {salt!r}")
    if not isinstance(entry["arms"], list) or len(entry["arms"]) < 2:
        raise ModelsError(f"{where}.arms: must be a list of two or more models")
    arms = []
    for i, item in enumerate(entry["arms"]):
        at = f"{where}.arms[{i}]"
        arm = _mapping(item, at, ("model", "share_pct"))
        model, share = arm["model"], _number(arm["share_pct"], f"{at}.share_pct")
        if not isinstance(model, str) or model not in prices:
            raise ModelsError(f"{at}.model: {model!r} has no entry under prices")
        if share <= 0:
            raise ModelsError(f"{at}.share_pct: must be above 0, not {share:g}")
        if abs(share * 100 - round(share * 100)) > 1e-6:  # a point has two decimals: a finer share deals wrong
            raise ModelsError(f"{at}.share_pct: at most two decimals, not {share:g}")
        arms.append(MixArm(model, share))
    if len({a.model for a in arms}) != len(arms):
        raise ModelsError(f"{where}.arms: a model is listed twice")
    if round(total := sum(a.share_pct for a in arms), 6) != 100:
        raise ModelsError(f"{where}.arms: the shares total {total:g}, not 100")
    return Mix(name, salt.strip(), tuple(arms))


def _job(name: str, raw: Any, where: str, prices: dict[str, Rates], mixes: dict[str, Mix]) -> Job:
    entry, spec = _mapping(raw, where, ("effort",), ("model", "mix", "keep_reviews_by")), JOB_SPECS[name]
    if ("model" in entry) == ("mix" in entry):
        raise ModelsError(f"{where}: must name either a model or a mix")
    if entry["effort"] not in EFFORTS:
        raise ModelsError(f"{where}.effort: must be one of {', '.join(EFFORTS)}, not {entry['effort']!r}")
    mix = None
    if "mix" in entry:
        if not isinstance(entry["mix"], str) or entry["mix"] not in mixes:
            raise ModelsError(f"{where}.mix: no mix {entry['mix']!r} under mixes")
        mix = mixes[entry["mix"]]
    elif not isinstance(entry["model"], str) or entry["model"] not in prices:
        raise ModelsError(f"{where}.model: {entry['model']!r} has no entry under prices")
    models = mix.models if mix else (entry["model"],)
    for model in models:
        if provider_of(model) not in spec.providers:
            raise ModelsError(f"{where}: this job can't run {model!r} (it runs models of {', '.join(spec.providers)})")
    # A repo that hasn't opted in to outside models needs a model that may see it.
    if all(is_outside(m) for m in models):
        raise ModelsError(f"{where}: needs a Claude model for the repos outside models may not see")
    keep = entry.get("keep_reviews_by", [])
    if not isinstance(keep, list) or any(not isinstance(m, str) or m not in prices for m in keep):
        raise ModelsError(f"{where}.keep_reviews_by: must be a list of models under prices, not {keep!r}")
    return Job(name, "" if mix else entry["model"], mix, entry["effort"], tuple(keep))


def _effort_trial(raw: Any, where: str, prices: dict[str, Rates]) -> EffortTrial:
    entry = _mapping(raw, where, ("salt", "effort", "share_pct", "models"))
    if not isinstance(entry["salt"], str) or not entry["salt"].strip():
        raise ModelsError(f"{where}.salt: must be text, not {entry['salt']!r}")
    if entry["effort"] not in EFFORTS:
        raise ModelsError(f"{where}.effort: must be one of {', '.join(EFFORTS)}, not {entry['effort']!r}")
    share = _number(entry["share_pct"], f"{where}.share_pct")
    if not 0 < share < 100:
        raise ModelsError(f"{where}.share_pct: must be above 0 and below 100, not {share:g}: both sides need packs")
    models = entry["models"]
    if not isinstance(models, list) or not models:
        raise ModelsError(f"{where}.models: must be a list with at least one model")
    for model in models:
        if not isinstance(model, str) or model not in prices:
            raise ModelsError(f"{where}.models: {model!r} has no entry under prices")
        if provider_of(model) != "gemini":  # whose endpoint is known to take all of EFFORTS with tools
            raise ModelsError(f"{where}.models: {model!r} is not a Gemini model")
    if len(set(models)) != len(models):
        raise ModelsError(f"{where}.models: a model is listed twice")
    return EffortTrial(entry["salt"].strip(), entry["effort"], share, tuple(models))


def load(path: Path = PATH) -> Registry:
    """The registry in *path*, or :class:`ModelsError` naming the file and the entry it refuses."""
    try:
        raw = safe_load_unique(path.read_bytes())
    except (OSError, yaml.YAMLError, ValueError) as exc:  # ValueError: a date like 2027-13-01
        raise ModelsError(f"{path}: can't be read: {exc}") from exc
    top = _mapping(raw, str(path), ("prices", "cache_read", "pack_loop_tiers", "listed_models", "mixes", "jobs"),
                   ("fix_loop_effort",))

    prices: dict[str, Rates] = {}
    changes: dict[str, list[tuple[date, Rates]]] = {}
    for model, item in _mapping(top["prices"], f"{path}: prices").items():
        where = f"{path}: prices.{model}"
        entry = _mapping(item, where, ("input", "output"), ("changes",))
        prices[model] = _rates(entry, where)
        if "changes" in entry:
            changes[model] = _changes(entry["changes"], f"{where}.changes")

    cache_read: dict[str, float] = {}
    for model, item in _mapping(top["cache_read"], f"{path}: cache_read").items():
        where = f"{path}: cache_read.{model}"
        if model not in prices:
            raise ModelsError(f"{where}: no such model under prices")
        cache_read[model] = _number(item, where)
        if not 0 < cache_read[model] <= 1:
            raise ModelsError(f"{where}: must be above 0 and at most 1, not {item!r}")

    tiers = _mapping(top["pack_loop_tiers"], f"{path}: pack_loop_tiers", TIERS)
    for tier, model in tiers.items():
        if not isinstance(model, str) or model not in prices:
            raise ModelsError(f"{path}: pack_loop_tiers.{tier}: {model!r} has no entry under prices")
        # pack_loop.route sends a tier's packs (HIGH: every CRITICAL and security pack) to its model with no hold
        # check: an outside model gets packs only as a comparison's arm, where arm_hold asks for the repo's opt-in
        if is_outside(model):
            raise ModelsError(f"{path}: pack_loop_tiers.{tier}: {model!r} is an outside model; give it a comparison "
                              "in config/comparisons.yaml")
    listed = _listed(top["listed_models"], f"{path}: listed_models", prices)
    mixes = {name: _mix(name, item, f"{path}: mixes.{name}", prices)
             for name, item in _mapping(top["mixes"], f"{path}: mixes").items()}
    jobs = {name: _job(name, item, f"{path}: jobs.{name}", prices, mixes)
            for name, item in _mapping(top["jobs"], f"{path}: jobs", JOB_SPECS).items()}
    trial = (_effort_trial(top["fix_loop_effort"], f"{path}: fix_loop_effort", prices)
             if "fix_loop_effort" in top else None)
    return Registry(prices, changes, cache_read, dict(tiers), listed, mixes, jobs, trial)


REGISTRY = load()
