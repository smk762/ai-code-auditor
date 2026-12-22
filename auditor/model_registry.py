"""What each model costs and which one works each pack-loop tier, read from ``config/models.yaml`` (#1599).

``REGISTRY`` is loaded once, at import. ``spend_ledger`` builds ``PRICES``, ``PRICE_CHANGES`` and ``CACHE_READ_MULT``
from it and ``pack_loop`` its tier constants; other code reads those names, not this module.

Unlike ``config/limits.yaml``, nothing here has a code default: a missing or bad file raises :class:`ModelsError`
naming the entry, so no process starts on a price nobody reviewed. Dicts keep the file's order. The file is the
checkout's for every audit profile, since the ledger is one bill.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from auditor.profile import REPO_ROOT
from auditor.yamlio import safe_load

PATH = REPO_ROOT / "config" / "models.yaml"
TIERS = ("HIGH", "MEDIUM", "LOW")

Rates = tuple[float, float]  # $ per 1M (input, output) tokens


class ModelsError(ValueError):
    """config/models.yaml is missing or holds something this module refuses."""


@dataclass(frozen=True)
class Registry:
    prices: dict[str, Rates]
    price_changes: dict[str, list[tuple[date, Rates]]]
    cache_read: dict[str, float]
    pack_loop_tiers: dict[str, str]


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
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        raise ModelsError(f"{where}: must be a number, not {raw!r}")
    return float(raw)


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


def load(path: Path = PATH) -> Registry:
    """The registry in *path*, or :class:`ModelsError` naming the file and the entry it refuses."""
    try:
        raw = safe_load(path.read_bytes())
    except (OSError, yaml.YAMLError) as exc:
        raise ModelsError(f"{path}: can't be read: {exc}") from exc
    top = _mapping(raw, str(path), ("prices", "cache_read", "pack_loop_tiers"))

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
    return Registry(prices, changes, cache_read, dict(tiers))


REGISTRY = load()
