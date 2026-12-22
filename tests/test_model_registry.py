"""config/models.yaml (#1599): prices, cache-read rates and the pack-loop tiers, loaded by auditor/model_registry.py.

The frozen values below were copied from the code's own literals before they moved to the file. A deliberate price or
tier change updates them in the same PR, so a figure can't change without a second line of the diff saying so.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from auditor import model_registry, pack_loop, risk, spend_ledger
from auditor.model_registry import ModelsError, load

FROZEN_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-6": (2.00, 10.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-5-6": (4.00, 20.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-5": (5.00, 25.00),
    "claude-fable-5-2": (8.00, 40.00),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "grok-4.7": (2.00, 6.00),
    "grok-4.6": (2.00, 6.00),
    "grok-4.5": (2.00, 6.00),
    "grok-4.3": (1.25, 2.50),
    "grok-4.20-0309-reasoning": (1.25, 2.50),
    "grok-4.20-0309-non-reasoning": (1.25, 2.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-helium": (1.50, 7.50),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-carbon": (4.00, 20.00),
}
FROZEN_PRICE_CHANGES = {
    "gemini-3.8-flash": [(date(2027, 1, 1), (1.50, 7.50))],
}
FROZEN_CACHE_READ_MULT = {
    "claude-sonnet-5-6": 0.05,
    "claude-sonnet-5-5": 0.05,
    "claude-opus-5-6": 0.05,
    "claude-opus-5-5": 0.05,
    "claude-fable-5-2": 0.025,
    "grok-4.7": 0.25,
    "gemini-2.5-flash-lite": 0.10,
    "gemini-3.5-flash-lite": 0.10,
    "gemini-3.8-flash": 0.10,
    "gemini-4-hydrogen": 0.05,
    "gemini-helium": 0.05,
    "gemini-4-neon": 0.05,
    "gemini-4-carbon": 0.05,
}
OPUS, SONNET, HAIKU = "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"
# (model, tier label) of a pack no comparison deals, by severity; every security pack goes to Opus instead.
FROZEN_ROUTES = {
    "CRITICAL": (OPUS, "opus"), "HIGH": (OPUS, "opus"), "MEDIUM": (SONNET, "sonnet"), "LOW": (HAIKU, "haiku"),
    "INFO": (HAIKU, "haiku"), "": (OPUS, "opus"), "WEIRD": (OPUS, "opus"),
}
SECURITY = [*({"finding_class": c} for c in sorted(risk.SECURITY_CLASSES)),
            {"file_path": "/host/r/alembic/versions/1.py"}, {"title": "Missing auth check on export"}]


def test_the_ledger_and_the_loop_read_the_files_values() -> None:
    """The names other code imports are the registry's own objects, and the registry is what the file holds."""
    reg = model_registry.REGISTRY
    assert reg == load(model_registry.PATH)
    assert spend_ledger.PRICES is reg.prices
    assert spend_ledger.PRICE_CHANGES is reg.price_changes
    assert spend_ledger.CACHE_READ_MULT is reg.cache_read
    assert pack_loop.TIER_MODEL == reg.pack_loop_tiers


def test_the_loaded_prices_are_the_frozen_ones_in_the_same_order() -> None:
    assert list(spend_ledger.PRICES.items()) == list(FROZEN_PRICES.items())
    assert list(spend_ledger.PRICE_CHANGES.items()) == list(FROZEN_PRICE_CHANGES.items())
    assert list(spend_ledger.CACHE_READ_MULT.items()) == list(FROZEN_CACHE_READ_MULT.items())


def test_the_pack_loop_tiers_are_the_frozen_ones() -> None:
    assert (pack_loop.MODEL, pack_loop.SONNET, pack_loop.HAIKU) == (OPUS, SONNET, HAIKU)
    assert pack_loop.AGENT == "claude-code:claude-opus-5.6"
    assert list(pack_loop.TIER_MODEL.items()) == [("HIGH", OPUS), ("MEDIUM", SONNET), ("LOW", HAIKU)]


@pytest.mark.parametrize("severity", FROZEN_ROUTES)
def test_every_severity_and_security_case_routes_as_the_frozen_table(severity: str, set_comparisons) -> None:
    set_comparisons("comparisons: []\n")

    def routed(**kw: str) -> tuple[str, str]:
        r = pack_loop.route(pack_loop.Pick(id="pack-r-1", repo="r", severity=severity, score=1.0, status="open",
                                           checkout="", **kw))
        return r.model, r.tier

    assert routed() == FROZEN_ROUTES[severity]
    for case in SECURITY:
        assert routed(**case) == (OPUS, "opus"), case


def test_the_model_eval_prices_by_the_ledgers_table() -> None:
    from scripts import model_eval

    assert model_eval.PRICES is spend_ledger.PRICES


def _write(tmp_path: Path, doc: Any) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(doc if isinstance(doc, str) else yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _doc() -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(model_registry.PATH.read_text(encoding="utf-8"))
    return doc


def _set(*keys: Any, to: Any) -> Callable[[dict[str, Any]], None]:
    def edit(doc: Any) -> None:
        for k in keys[:-1]:
            doc = doc[k]
        doc[keys[-1]] = to
    return edit


def _drop(*keys: Any) -> Callable[[dict[str, Any]], None]:
    def edit(doc: Any) -> None:
        for k in keys[:-1]:
            doc = doc[k]
        del doc[keys[-1]]
    return edit


FLASH = ("prices", "gemini-3.8-flash", "changes")


@pytest.mark.parametrize(("edit", "names"), [
    (_drop("prices"), "'prices' is missing"),
    (_drop("cache_read"), "'cache_read' is missing"),
    (_drop("pack_loop_tiers"), "'pack_loop_tiers' is missing"),
    (_drop("mixes"), "'mixes' is missing"),
    (_drop("jobs"), "'jobs' is missing"),
    (_set("job", to={}), "unknown key 'job'"),
    (_set("prices", to={}), "prices: must be a mapping"),
    (_set("prices", 5, to={"input": 1, "output": 1}), "prices: 5 is not a name"),
    (_set("prices", OPUS, to=4.0), f"prices.{OPUS}: must be a mapping"),
    (_drop("prices", OPUS, "output"), f"prices.{OPUS}: 'output' is missing"),
    (_set("prices", OPUS, "cached", to=1), f"prices.{OPUS}: unknown key 'cached'"),
    (_set("prices", OPUS, "input", to=-1), f"prices.{OPUS}.input: a price can't be negative"),
    (_set("prices", OPUS, "output", to="20"), f"prices.{OPUS}.output: must be a number"),
    (_set("prices", OPUS, "output", to=True), f"prices.{OPUS}.output: must be a number"),
    (_set("prices", OPUS, "output", to=float("nan")), f"prices.{OPUS}.output: must be a number"),
    (_set("prices", OPUS, "output", to=float("inf")), f"prices.{OPUS}.output: must be a number"),
    (_set("prices", OPUS, "output", to=10**400), f"prices.{OPUS}.output: must be a number"),
    (_set(*FLASH, to=[]), "prices.gemini-3.8-flash.changes: must be a list"),
    (_drop(*FLASH, 0, "from"), "prices.gemini-3.8-flash.changes[0]: 'from' is missing"),
    (_set(*FLASH, 0, "from", to="soon"), "prices.gemini-3.8-flash.changes[0].from: must be a date"),
    (_set(*FLASH, 0, "input", to=-1), "prices.gemini-3.8-flash.changes[0].input: a price can't be negative"),
    (_set("cache_read", OPUS, to=0), f"cache_read.{OPUS}: must be above 0 and at most 1"),
    (_set("cache_read", OPUS, to=-0.1), f"cache_read.{OPUS}: must be above 0 and at most 1"),
    (_set("cache_read", OPUS, to=1.01), f"cache_read.{OPUS}: must be above 0 and at most 1"),
    (_set("cache_read", OPUS, to=None), f"cache_read.{OPUS}: must be a number"),
    (_set("cache_read", "claude-opus-9", to=0.1), "cache_read.claude-opus-9: no such model under prices"),
    (_drop("pack_loop_tiers", "LOW"), "pack_loop_tiers: 'LOW' is missing"),
    (_set("pack_loop_tiers", "CRITICAL", to=OPUS), "pack_loop_tiers: unknown key 'CRITICAL'"),
    (_set("pack_loop_tiers", "LOW", to="claude-haiku-9"), "pack_loop_tiers.LOW: 'claude-haiku-9' has no entry"),
    (_set("pack_loop_tiers", "HIGH", to="gemini-4-carbon"), "pack_loop_tiers.HIGH: 'gemini-4-carbon' is an outside"),
    (_set("pack_loop_tiers", "LOW", to="grok-4.7"), "pack_loop_tiers.LOW: 'grok-4.7' is an outside model"),
])
def test_a_bad_entry_is_refused_by_name(tmp_path: Path, edit: Callable[[dict[str, Any]], None], names: str) -> None:
    doc = _doc()
    edit(doc)
    with pytest.raises(ModelsError) as err:
        load(_write(tmp_path, doc))
    assert names in str(err.value)


def test_a_cache_rate_of_one_loads(tmp_path: Path) -> None:
    doc = _doc()
    doc["cache_read"][OPUS] = 1
    assert load(_write(tmp_path, doc)).cache_read[OPUS] == 1.0


@pytest.mark.parametrize(("line", "repeat", "key"), [
    (f"  {OPUS}: {{input: 4.00, output: 20.00}}\n", f"  {OPUS}: {{input: 1.00, output: 1.00}}\n", OPUS),
    (f"  LOW: {HAIKU}\n", f"  LOW: {OPUS}\n", "LOW"),
    (f"  LOW: {HAIKU}\n", "cache_read:\n  grok-4.7: 0.5\n", "cache_read"),
])
def test_a_repeated_key_is_refused(tmp_path: Path, line: str, repeat: str, key: str) -> None:
    """YAML keeps the last of two and says nothing, so a stray line further down would reprice a model."""
    text = model_registry.PATH.read_text(encoding="utf-8")
    assert text.count(line) == 1
    with pytest.raises(ModelsError, match=f"models.yaml: .*'{key}' is given twice"):
        load(_write(tmp_path, text.replace(line, line + repeat)))


@pytest.mark.parametrize("text", ["prices: [unclosed\n", "", "- a list\n", "prices: {from: 2027-13-01}\n"])
def test_a_malformed_file_is_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(ModelsError, match="models.yaml"):
        load(_write(tmp_path, text))


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ModelsError, match="models.yaml"):
        load(tmp_path / "models.yaml")


def test_a_pack_on_the_registry_or_its_file_needs_a_person() -> None:
    """The prices and tiers were in files the loop never edits by itself; the file they moved to is one too."""
    for f in ("config/models.yaml", "auditor/model_registry.py"):
        assert "harness file" in pack_loop.person_only({"file_path": "/host/r/" + f}), f
