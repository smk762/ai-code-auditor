"""What each model costs, which one works each pack-loop tier and which may work packs, read from
``config/models.yaml`` (#1599).

``REGISTRY`` is loaded once, at import. ``spend_ledger`` builds ``PRICES``, ``PRICE_CHANGES`` and ``CACHE_READ_MULT``
from it, ``pack_loop`` its tier constants and ``agent_tokens`` its ``LISTED_MODELS``; other code reads those
names, not this module.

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
from auditor.providers import is_outside
from auditor.trailers import CLAUDE_CODE_TOOL, agent_for
from auditor.yamlio import safe_load_unique

PATH = REPO_ROOT / "config" / "models.yaml"
TIERS = ("HIGH", "MEDIUM", "LOW")

Rates = tuple[float, float]  # $ per 1M (input, output) tokens
Listed = tuple[str, str, str]  # what a model that may work packs is called, its agent id, its suite file line


class ModelsError(ValueError):
    """config/models.yaml is missing or holds something this module refuses."""


@dataclass(frozen=True)
class Registry:
    prices: dict[str, Rates]
    price_changes: dict[str, list[tuple[date, Rates]]]
    cache_read: dict[str, float]
    pack_loop_tiers: dict[str, str]
    listed_models: tuple[Listed, ...]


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


def load(path: Path = PATH) -> Registry:
    """The registry in *path*, or :class:`ModelsError` naming the file and the entry it refuses."""
    try:
        raw = safe_load_unique(path.read_bytes())
    except (OSError, yaml.YAMLError, ValueError) as exc:  # ValueError: a date like 2027-13-01
        raise ModelsError(f"{path}: can't be read: {exc}") from exc
    top = _mapping(raw, str(path), ("prices", "cache_read", "pack_loop_tiers", "listed_models"))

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
    return Registry(prices, changes, cache_read, dict(tiers), listed)


REGISTRY = load()
