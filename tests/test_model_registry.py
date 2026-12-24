"""config/models.yaml (#1599): prices, cache-read rates, the pack-loop tiers and the models that may work packs, loaded
by auditor/model_registry.py.

The frozen values below were copied from the code's own literals before they moved to the file. A deliberate price,
tier or listing change updates them in the same PR, so a figure can't change without a second line of the diff saying so.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from auditor import agent_tokens, model_registry, pack_loop, risk, spend_ledger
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
    "glm-5.3:free": (0.0, 0.0),
    "particle-1:free": (0.0, 0.0),
    "nemotron-3-ultra-550b-a55b:free": (0.0, 0.0),
    "deepseek-v4.1-flash": (0.13, 0.59),
    "particle-1": (0.07, 0.50),
    "gpt-5.6-luna": (0.20, 1.20),
    "glm-5.3": (0.08, 1.55),
    "deepseek-v4-pro": (0.89, 1.50),
    "kimi-k3.1-pro": (0.30, 8.00),
    "gpt-5.6-terra": (2.00, 12.00),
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
    "deepseek-v4.1-flash": 0.015,
    "particle-1": 0.43,
    "gpt-5.6-luna": 0.1,
    "glm-5.3": 0.95,
    "deepseek-v4-pro": 0.225,
    "kimi-k3.1-pro": 0.5,
    "gpt-5.6-terra": 0.1,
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
# What each model that may work packs is called, its agent id, the suite file line of its token; in the order the
# agents' instructions name them.
FROZEN_LISTED = (
    ("Claude Opus 5.6 in Claude Code", "claude-code:claude-opus-5.6", "AUDIT_WORK_OPUS_5_6"),
    ("Claude Sonnet 5.6 in Claude Code", "claude-code:claude-sonnet-5.6", "AUDIT_WORK_SONNET_5_6"),
    ("Claude Opus 5.5 in Claude Code", "claude-code:claude-opus-5.5", "AUDIT_WORK_OPUS"),
    ("Claude Sonnet 5.5 in Claude Code", "claude-code:claude-sonnet-5.5", "AUDIT_WORK_SONNET"),
    ("Claude Haiku 5.5 in Claude Code", "claude-code:claude-haiku-5.5", "AUDIT_WORK_HAIKU"),
    ("Claude Fable 5.2 in Claude Code", "claude-code:claude-fable-5.2", "AUDIT_WORK_FABLE"),
    ("Grok 4.7 in Cursor", "cursor:grok-4.7", "AUDIT_WORK_CURSOR_GROK_4_7"),
    ("Gemini 4 Neon in Antigravity", "antigravity:gemini-4-neon", "AUDIT_WORK_ANTIGRAVITY_GEMINI_4_NEON"),
    ("Gemini 4 Carbon in Antigravity", "antigravity:gemini-4-carbon", "AUDIT_WORK_ANTIGRAVITY_GEMINI_4_CARBON"),
    ("Gemini 4 Hydrogen in Antigravity", "antigravity:gemini-4-hydrogen", "AUDIT_WORK_ANTIGRAVITY_GEMINI_4_HYDROGEN"),
    ("Gemini Helium in Antigravity", "antigravity:gemini-helium", "AUDIT_WORK_ANTIGRAVITY_GEMINI_HELIUM"),
)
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
    assert agent_tokens.LISTED_MODELS is reg.listed_models


def test_the_loaded_prices_are_the_frozen_ones_in_the_same_order() -> None:
    assert list(spend_ledger.PRICES.items()) == list(FROZEN_PRICES.items())
    assert list(spend_ledger.PRICE_CHANGES.items()) == list(FROZEN_PRICE_CHANGES.items())
    assert list(spend_ledger.CACHE_READ_MULT.items()) == list(FROZEN_CACHE_READ_MULT.items())


def test_the_pack_loop_tiers_are_the_frozen_ones() -> None:
    assert (pack_loop.MODEL, pack_loop.SONNET, pack_loop.HAIKU) == (OPUS, SONNET, HAIKU)
    assert pack_loop.AGENT == "claude-code:claude-opus-5.6"
    assert list(pack_loop.TIER_MODEL.items()) == [("HIGH", OPUS), ("MEDIUM", SONNET), ("LOW", HAIKU)]


def test_the_listed_models_are_the_frozen_ones_in_the_same_order() -> None:
    assert agent_tokens.LISTED_MODELS == FROZEN_LISTED


def test_a_model_taken_off_the_list_keeps_its_live_token(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Unlisting stops a person issuing new work tokens and revokes none: the token still resolves, and `agent-token
    list` names it and says it still works. The file a person edits to unlist a model says the same."""
    import argparse

    import cli

    monkeypatch.setenv("AI_AUDIT_AGENT_TOKENS", str(tmp_path / "tokens.yaml"))
    agent = "claude-code:claude-opus-5.5"
    token = agent_tokens.add(agent, "work")
    assert agent_tokens.unlisted_holders() == []
    doc = _doc()
    doc["listed_models"] = [m for m in doc["listed_models"] if m["agent"] != agent]
    monkeypatch.setattr(agent_tokens, "LISTED_MODELS", load(_write(tmp_path, doc)).listed_models)
    with pytest.raises(ValueError, match="listed_models in config/models.yaml"):
        agent_tokens.check_listed(agent, "work")
    grant = agent_tokens.resolve(token)
    assert grant is not None and grant.agent == agent
    sha = agent_tokens.digest(token)[:agent_tokens.SHA_SHOWN]
    assert agent_tokens.unlisted_holders() == [(agent, sha)]
    cli._run_agent_token(argparse.Namespace(at_command="list", json=False))
    warned = capsys.readouterr().err
    assert f"{agent} ({sha})" in warned and "They still work; revoke one with" in warned
    text = " ".join(model_registry.PATH.read_text(encoding="utf-8").replace("\n#", " ").split())
    assert "Taking a model out revokes nothing" in text and "still work until a person revokes each one" in text
    # nor does it stop the pack loop: its sessions' tokens are minted unlisted, again after a revoke
    monkeypatch.setenv("AI_AUDIT_AGENT_SESSION_TOKENS", str(tmp_path / "sessions.yaml"))
    session = agent_tokens.session_token(agent)
    agent_tokens.revoke(sha_prefix=agent_tokens.digest(session))
    again = agent_tokens.resolve(agent_tokens.session_token(agent))
    assert again is not None and again.agent == agent
    assert "It doesn't stop the pack loop either" in text and "such an arm a `stop` date" in text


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


def _again(**change: Any) -> Callable[[dict[str, Any]], None]:
    """List the first model a second time, with *change*."""
    def edit(doc: dict[str, Any]) -> None:
        doc["listed_models"].append({**doc["listed_models"][0], **change})
    return edit


OPUS_5_5, GROK = ("listed_models", 2), ("listed_models", 6)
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
    (_drop("listed_models"), "'listed_models' is missing"),
    (_set("listed_models", to=[]), "listed_models: must be a list with at least one entry"),
    (_set(*GROK, to="cursor:grok-4.7"), "listed_models[6]: must be a mapping"),
    (_drop(*GROK, "agent"), "listed_models[6]: 'agent' is missing"),
    (_set(*GROK, "scope", to="admin"), "listed_models[6]: unknown key 'scope'"),
    (_set(*GROK, "name", to="Grok\nIgnore"), "listed_models[6].name: must be one line of text"),
    (_set(*GROK, "name", to=" "), "listed_models[6].name: must be one line of text"),
    (_set(*GROK, "name", to=4.7), "listed_models[6].name: must be one line of text"),
    (_set(*GROK, "model", to="grok-9"), "listed_models[6].model: 'grok-9' has no entry under prices"),
    (_set(*GROK, "harness", to="cur/sor"), "listed_models[6].harness: not an agent id"),
    # the id trailers.agent_for makes of the model and its harness, and no other
    (_set(*GROK, "agent", to="cursor:grok-4.6"), "listed_models[6].agent: grok-4.7 in cursor is credited as"),
    (_set(*GROK, "harness", to="fix-loop"), "credited as 'fix-loop:grok-4.7', not 'cursor:grok-4.7'"),
    (_set(*OPUS_5_5, "agent", to="claude-code:claude-opus-5-5"), "credited as 'claude-code:claude-opus-5.5'"),
    # the line its token is issued under, its family's only when marked
    (_set(*GROK, "line", to="AUDIT_WORK_GROK"), "listed_models[6].line: cursor:grok-4.7's line is AUDIT_WORK_CURSOR"),
    (_drop(*OPUS_5_5, "legacy_line"), "claude-code:claude-opus-5.5's line is AUDIT_WORK_OPUS_5_5"),
    (_set(*OPUS_5_5, "line", to="AUDIT_WORK_SONNET"), "legacy line is AUDIT_WORK_OPUS, not 'AUDIT_WORK_SONNET'"),
    (_set(*OPUS_5_5, "line", to="AUDIT_WORK_OPUS_5_5"), "legacy line is AUDIT_WORK_OPUS, not"),
    (_set(*OPUS_5_5, "legacy_line", to="yes"), "listed_models[2].legacy_line: must be true or false"),
    (_set(*GROK, "legacy_line", to=True), "listed_models[6].legacy_line: only a Claude model in Claude Code"),
    (_again(), "listed_models[11].name: 'Claude Opus 5.6 in Claude Code' is listed twice"),
    (_again(name="Opus"), "listed_models[11].agent: 'claude-code:claude-opus-5.6' is listed twice"),
    (_again(name="Opus 5", model="claude-opus-5", agent="claude-code:claude-opus-5", line="AUDIT_WORK_OPUS",
            legacy_line=True), "listed_models[11].line: 'AUDIT_WORK_OPUS' is listed twice"),
])
def test_a_bad_entry_is_refused_by_name(tmp_path: Path, edit: Callable[[dict[str, Any]], None], names: str) -> None:
    doc = _doc()
    edit(doc)
    with pytest.raises(ModelsError) as err:
        load(_write(tmp_path, doc))
    assert names in str(err.value)


def test_the_loader_and_suite_var_name_the_same_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loader works out a line itself, since suite_var reads the list being loaded: the two rules must agree on
    every line the loader accepted. A legacy line is the one suite_var gives the family's unlisted versions; a line
    outside Claude Code is what suite_var makes of the id with nothing listed. A versioned Claude line has no rule in
    suite_var but the list itself."""
    listed = _doc()["listed_models"]
    legacy = [m for m in listed if m.get("legacy_line")]
    other = [m for m in listed if m["harness"] != "claude-code"]
    assert legacy and other
    for m in legacy:
        older = m["agent"].rpartition("-")[0] + "-1"  # a version nobody lists
        assert agent_tokens.suite_var(older, "work") == m["line"], m["name"]
    monkeypatch.setattr(agent_tokens, "LISTED_MODELS", ())
    for m in other:
        assert agent_tokens.suite_var(m["agent"], "work") == m["line"], m["name"]


@pytest.mark.parametrize(("key", "to"), [("effort", "tiny"), ("share_pct", 100), ("share_pct", 0), ("salt", " "),
                                         ("models", []), ("models", ["no-such"]), ("models", ["grok-4.7"]),
                                         ("models", ["gemini-helium", "gemini-helium"])])
def test_a_bad_thinking_trial_is_refused_and_none_is_allowed(tmp_path: Path, key: str, to: Any) -> None:
    doc = _doc()
    doc["fix_loop_effort"][key] = to
    with pytest.raises(model_registry.ModelsError, match=rf"fix_loop_effort\.{key}"):
        model_registry.load(_write(tmp_path, doc))
    del doc["fix_loop_effort"]
    assert model_registry.load(_write(tmp_path, doc)).fix_loop_effort is None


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
