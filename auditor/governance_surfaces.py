"""Thin CLI, HTTP API, and MCP surface wiring for rankings, eval-bot, and Chancellor (#2267, #2268).

Centralizes surface adaptation so ``cli.py``, ``auditor/api_app.py``, and ``auditor/mcp_server.py``
need only one-line interior mounts. Delegates seamlessly via :func:`importlib.import_module` to
``auditor.rankings``, ``auditor.eval_bot``, ``auditor.chancellor``, and ``auditor.chancellor_deferrals``
whenever those modules are installed, and provides deterministic, read-safe standalone fallbacks when
running before sibling branches merge.
"""
from __future__ import annotations

import argparse
import fcntl
import importlib
import json
import logging
import math
import os
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal

from argus_cortex.fs import PathRefused, safe_join
from argus_cortex.hashing import sha256_hex
from argus_cortex.timestamps import utc_now_iso
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from mcp.server.mcpserver import Context
from pydantic import BaseModel, Field

from auditor import accuracy_bar, agents_config, binomial, model_registry, profile, risk, standing_agents, untrusted, yamlio
from auditor.fsutil import atomic_write_text
from auditor.routes import output_dir as dep_output_dir
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

CLI_COMMANDS: frozenset[str] = frozenset({"rankings", "eval-bot", "chancellor"})

GroupByMode = Literal["task_severity", "task", "severity", "subclass_severity"]
DeferDuration = Literal["3d", "7d", "14d", "until-change"]

GROUP_BY_MODES: tuple[str, ...] = ("task_severity", "task", "severity", "subclass_severity")
TASK_TYPES: tuple[str, ...] = ("bug_security", "architecture", "module_cycle", "cortex_dedupe")
PRESET_DAYS: dict[str, int | None] = {
    "3d": 3,
    "7d": 7,
    "14d": 14,
    "until-change": None,
}
CANONICAL_ITEM_PREFIXES: tuple[str, ...] = ("pr:", "adr:", "harness:", "approval:", "eval:", "pack:")
_EVERY_CARD = 100_000
# The feed each of CANONICAL_ITEM_PREFIXES comes from, in the same order.
_PREFIX_FEEDS: tuple[str, ...] = (
    "needs_human_prs", "proposed_adrs", "unapplied_harness_commands", "pending_approvals", "eval_proposals",
    "pack_decisions")
CHANCELLOR_FEEDS: tuple[str, ...] = (
    "needs_human_prs",
    "unapplied_harness_commands",
    "proposed_adrs",
    "pending_approvals",
    "eval_proposals",
    "pack_decisions",
)
ADR_SKIP_FILES = frozenset({"0000-template.md", "readme.md"})

MIN_CONFIDENT_N = 30
SHORT_SAMPLE_N = 10
CI_ONE_SIDED_CONF = 0.975

PROPOSALS_FILENAME = "eval_proposals.json"
CHANCELLOR_LATEST_FILENAME = "chancellor_latest.json"
DEFERRALS_FILENAME = "chancellor_deferrals.json"
HARNESS_CHANGES_FILENAME = "harness_changes.jsonl"
TARGET_ROUTING_FILE = "config/routing.yaml"

GOVERNANCE_SPEND_LANE = "conductor"
CHANCELLOR_AGENT_ID = "chancellor"
EVAL_BOT_AGENT_ID = "eval-bot"
DEPENDENCY_SWEEPER_AGENT_ID = "dependency-sweeper"

DEFAULT_EVAL_LLM_MODEL = "claude-sonnet-5-6"
DEFAULT_EVAL_INPUT_TOKENS = 8_000
DEFAULT_EVAL_OUTPUT_TOKENS = 1_500
DEFAULT_PRESCREEN_MODEL = "claude-haiku-5-5"
DEFAULT_COUNSEL_MODEL = "claude-opus-5-6"
DEFAULT_PRESCREEN_MAX_TOKENS = 1024
DEFAULT_COUNSEL_MAX_TOKENS = 4096
DEFAULT_EVAL_NARRATIVE_MAX_TOKENS = 1500

_JSON_FENCE_RE = re.compile(r"\A\s*```(?:json)?\s*\n(.*?)\n```\s*\Z", re.DOTALL | re.IGNORECASE)

_RESULT_RE = re.compile(r"RESULT:\s*([a-z_]+)")
_STOOD_VERDICT = frozenset({"wontfix", "obsolete"})
_STOOD_RESOLVED = frozenset({"resolved", "obsolete"})
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)", re.DOTALL)
_TABLE_STATUS_RE = re.compile(
    r"^\|\s*\**\s*status\s*\**\s*\|\s*`?\**([^|\n`*]+?)`?\**\s*\|",
    re.IGNORECASE | re.MULTILINE,
)
_INLINE_STATUS_RE = re.compile(
    r"^(?:[-*]\s+)?\**\s*status\s*\**:\**\s*`?\**([a-zA-Z_-]+)",
    re.IGNORECASE | re.MULTILINE,
)
_HEADING_STATUS_RE = re.compile(
    r"^##\s+status\s*\n+\s*`?\**([a-zA-Z_-]+)",
    re.IGNORECASE | re.MULTILINE,
)
_TITLE_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


# ── Optional sibling-module delegation ───────────────────────────────────────


def _load_optional_module(module_name: str) -> Any | None:
    """Import *module_name* when present; return ``None`` only when that module is absent."""
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name or (exc.name and module_name.startswith(exc.name + ".")):
            return None
        raise


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    """Convert a dataclass/object with ``to_dict`` or a mapping into a plain dict."""
    if isinstance(obj, dict):
        return dict(obj)
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, Mapping):
            return dict(result)
    if isinstance(obj, Mapping):
        return dict(obj)
    raise TypeError(f"Expected mapping or object with to_dict(), got {type(obj).__name__}")


def _parse_ts(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _within_window(started_at: str, *, since: str = "", until: str = "") -> bool:
    if not since and not until:
        return True
    at = _parse_ts(started_at)
    if at is None:
        return False
    if since:
        since_dt = _parse_ts(since)
        if since_dt is not None and at < since_dt:
            return False
    if until:
        until_dt = _parse_ts(until)
        if until_dt is not None:
            if len(until.strip()) == 10 and "T" not in until:
                if at.date() > until_dt.date():
                    return False
            elif at >= until_dt:
                return False
    return True


def _canonical_model_id(raw: str) -> str:
    text = str(raw or "").strip()
    return text.rsplit("/", 1)[-1] if "/" in text else text


def _safe_child(root: Path, *parts: str) -> Path | None:
    """Resolve *parts* inside *root* using :func:`safe_join`, returning ``None`` on refusal."""
    rel = "/".join(parts)
    try:
        return safe_join(root, rel)
    except (PathRefused, ValueError) as exc:
        logger.warning("governance_surfaces: refused path %s under %s: %s", rel, root, exc)
        return None


# ── Standing-agent watchdog integration & pinned LLM callbacks (#2328) ──────


class StandingAgentRefusedError(RuntimeError):
    """Raised before spending when a standing agent is stopped, ended, expired, or over its spend cap."""


@dataclass(frozen=True)
class PinnedRoleConfig:
    """Resolved pinned model entry from ``config/routing.yaml``."""

    role: str
    agent: str
    model: str
    effort: str


def resolve_pinned_models(
    routing_config_path: str | Path | None = None,
) -> dict[str, PinnedRoleConfig]:
    """Resolve pinned governance models (``chancellor_prescreen``, ``chancellor``) from ``config/routing.yaml``."""
    defaults = {
        "chancellor_prescreen": PinnedRoleConfig(
            role="chancellor_prescreen",
            agent="claude-code:claude-haiku-5.5",
            model=DEFAULT_PRESCREEN_MODEL,
            effort="low",
        ),
        "chancellor": PinnedRoleConfig(
            role="chancellor",
            agent="claude-code:claude-opus-5.6",
            model=DEFAULT_COUNSEL_MODEL,
            effort="high",
        ),
    }
    try:
        cfg = agents_config.load_routing_config(routing_config_path)
    except agents_config.AgentsConfigError as exc:
        if routing_config_path is not None:
            raise ValueError(f"cannot load pinned models from {routing_config_path}: {exc}") from exc
        logger.warning("governance_surfaces: routing.yaml unavailable (%s); using default pinned models", exc)
        return defaults
    resolved = dict(defaults)
    for role, pin in cfg.pinned.items():
        resolved[role] = PinnedRoleConfig(
            role=role,
            agent=pin.agent,
            model=pin.model,
            effort=pin.effort,
        )
    return resolved


def _standing_agent_state(
    agent_id: str,
    output_dir: str | Path,
    *,
    now: datetime | None = None,
    config_path: str | Path | None = None,
) -> tuple[standing_agents.Agent | None, standing_agents.State | None]:
    agents = standing_agents.load(config_path)
    agent = agents.get(agent_id)
    if agent is None:
        return None, None
    return agent, standing_agents.state(agent, output_dir, now=now)


def check_standing_agent_runnable(
    agent_id: str,
    output_dir: str | Path,
    *,
    require_llm_budget: bool = False,
    now: datetime | None = None,
    config_path: str | Path | None = None,
) -> tuple[standing_agents.Agent | None, standing_agents.State | None]:
    """Refuse cleanly before spending if *agent_id* is stopped, ended, expired, or out of spend cap.

    A ``waiting`` agent (``started`` in the future, e.g. ``2027-01-01`` in ``config/agents.yaml``) is
    permitted to run manually without failing; recording skips cleanly until ``started`` arrives.
    An unregistered agent has no spend cap to check: refused with *require_llm_budget*, else ``(None, None)``.
    """
    agent, st = _standing_agent_state(agent_id, output_dir, now=now, config_path=config_path)
    if agent is None:
        if require_llm_budget:
            raise StandingAgentRefusedError(
                f"standing agent {agent_id!r} is not registered: its spend cap could not be resolved; "
                "paid LLM calls are forbidden"
            )
        return None, None
    if st is None:
        raise StandingAgentRefusedError(
            f"standing agent {agent_id!r} is registered, but its run state could not be resolved"
        )
    if st.status in ("stopped", "ended", "expired"):
        raise StandingAgentRefusedError(
            f"standing agent {agent_id!r} is {st.status}: {st.why}"
        )
    if require_llm_budget:
        if agent.spend_cap_usd <= 0.0:
            raise StandingAgentRefusedError(
                f"standing agent {agent_id!r} has spend_cap_usd=${agent.spend_cap_usd:.2f}; "
                "paid LLM calls are forbidden"
            )
        if st.spent_usd >= agent.spend_cap_usd:
            raise StandingAgentRefusedError(
                f"standing agent {agent_id!r} reached its ${agent.spend_cap_usd:.2f} spend cap "
                f"(spent ${st.spent_usd:.2f})"
            )
    return agent, st


def record_standing_agent_run(
    agent_id: str,
    output_dir: str | Path,
    *,
    outcome: str,
    note: str = "",
    cost_usd: float = 0.0,
    now: datetime | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record one run in ``<output_dir>/standing_agents/<agent_id>.jsonl`` when active.

    Pre-start (``waiting``) and already-stopped/ended jobs skip cleanly without raising so pre-2027
    manual CLI invocations succeed.
    """
    at = now or datetime.now(UTC)
    agent, st = _standing_agent_state(agent_id, output_dir, now=at, config_path=config_path)
    if agent is None or st is None:
        return {"recorded": False, "agent_id": agent_id, "reason": "unregistered"}
    if st.status == "waiting":
        logger.info("governance_surfaces: %s not recorded (waiting until %s)", agent_id, agent.started.date())
        return {
            "recorded": False,
            "agent_id": agent_id,
            "reason": "waiting",
            "starts": agent.started.date().isoformat(),
        }
    if not st.runnable:
        logger.info("governance_surfaces: %s not recorded (%s: %s)", agent_id, st.status, st.why)
        return {"recorded": False, "agent_id": agent_id, "reason": st.status, "why": st.why}
    clean_note = " ".join(str(note or "").split())[:standing_agents.NOTE_MAX]
    if outcome != "quiet" and not clean_note:
        clean_note = f"{agent_id} {outcome}"
    safe_cost = round(max(0.0, float(cost_usd)), 6)
    try:
        new_state = standing_agents.record(
            agent_id,
            output_dir,
            outcome=outcome,
            note=clean_note,
            cost_usd=safe_cost,
            now=at,
            path=config_path,
        )
    except (KeyError, ValueError, OSError) as exc:
        logger.warning("governance_surfaces: could not record standing agent %s: %s", agent_id, exc)
        return {"recorded": False, "agent_id": agent_id, "reason": str(exc)}
    return {
        "recorded": True,
        "agent_id": agent_id,
        "outcome": outcome,
        "cost_usd": safe_cost,
        "status": new_state.status,
        "spent_usd": new_state.spent_usd,
    }


def _validate_spend_lane(lane: str) -> str:
    from auditor import limits

    cleaned = str(lane or "").strip()
    if cleaned not in limits.LANE_DEFAULTS:
        raise ValueError(
            f"unknown spend_ledger lane {cleaned!r}; expected one of {', '.join(sorted(limits.LANE_DEFAULTS))}"
        )
    return cleaned


def _strip_json_fence(raw: str) -> str:
    match = _JSON_FENCE_RE.match(raw)
    return match.group(1).strip() if match else raw.strip()


def _call_anthropic_text(
    *,
    lane: str,
    model: str,
    prompt: str,
    effort: str = "",
    max_tokens: int = DEFAULT_COUNSEL_MAX_TOKENS,
    note: str = "",
    client: Any = None,
    ledger: Any = None,
) -> tuple[str, float]:
    """Send one metered Anthropic call through :func:`auditor.llm_client.anthropic_create`."""
    from auditor.llm_client import anthropic_create

    valid_lane = _validate_spend_lane(lane)
    params: dict[str, Any] = {
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if effort:
        params["output_config"] = {"effort": effort}
    msg, usd = anthropic_create(
        valid_lane,
        model,
        note=note,
        client=client,
        ledger=ledger,
        **params,
    )
    text = "".join(
        getattr(block, "text", "")
        for block in (getattr(msg, "content", None) or ())
        if getattr(block, "type", None) == "text"
    )
    return _strip_json_fence(text), float(usd)


def build_chancellor_llm_callbacks(
    *,
    prescreen_pin: PinnedRoleConfig,
    counsel_pin: PinnedRoleConfig,
    spend_lane: str = GOVERNANCE_SPEND_LANE,
    max_run_usd: float | None = None,
    client: Any = None,
    ledger: Any = None,
) -> tuple[Callable[[str, str], str], Callable[[str, str], str], dict[str, float]]:
    """Build metered ``prescreen_complete`` and ``llm_complete`` callbacks for ``chancellor.build_digest``."""
    valid_lane = _validate_spend_lane(spend_lane)
    costs: dict[str, float] = {"prescreen_usd": 0.0, "counsel_usd": 0.0, "total_usd": 0.0}

    def _check_run_cap(stage: str) -> None:
        if max_run_usd is not None and costs["total_usd"] >= max_run_usd:
            raise StandingAgentRefusedError(
                f"chancellor {stage} refused: run spend ${costs['total_usd']:.4f} "
                f"reached remaining cap ${max_run_usd:.4f}"
            )

    def _prescreen(model: str, prompt: str) -> str:
        _check_run_cap("prescreen")
        target_model = model or prescreen_pin.model
        text, usd = _call_anthropic_text(
            lane=valid_lane,
            model=target_model,
            prompt=prompt,
            effort=prescreen_pin.effort,
            max_tokens=DEFAULT_PRESCREEN_MAX_TOKENS,
            note="chancellor:prescreen",
            client=client,
            ledger=ledger,
        )
        costs["prescreen_usd"] = round(costs["prescreen_usd"] + usd, 6)
        costs["total_usd"] = round(costs["prescreen_usd"] + costs["counsel_usd"], 6)
        return text

    def _counsel(model: str, prompt: str) -> str:
        _check_run_cap("counsel")
        target_model = model or counsel_pin.model
        text, usd = _call_anthropic_text(
            lane=valid_lane,
            model=target_model,
            prompt=prompt,
            effort=counsel_pin.effort,
            max_tokens=DEFAULT_COUNSEL_MAX_TOKENS,
            note="chancellor:counsel",
            client=client,
            ledger=ledger,
        )
        costs["counsel_usd"] = round(costs["counsel_usd"] + usd, 6)
        costs["total_usd"] = round(costs["prescreen_usd"] + costs["counsel_usd"], 6)
        return text

    return _prescreen, _counsel, costs


def _completion_token_count(text: str) -> int:
    """Approximate tokens the same way Chancellor prices a prompt (~4 chars/token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _estimate_completion_usd(model: str, prompt: str, text: str) -> float:
    """Price one completion from visible prompt and response text. Never $0 for non-empty text on a priced model."""
    from auditor.spend_ledger import cost_usd

    return round(
        max(
            0.0,
            cost_usd(
                model or "",
                _completion_token_count(prompt),
                _completion_token_count(text),
            ),
        ),
        6,
    )


def _completion_text(result: Any) -> str:
    if isinstance(result, tuple):
        if not result or result[0] is None:
            return ""
        return str(result[0])
    if result is None:
        return ""
    return str(result)


def _reported_completion_usd(result: Any) -> float | None:
    """Honor an explicit ``(text, usd)`` report, but never a non-numeric or negative second element."""
    if not isinstance(result, tuple) or len(result) < 2 or isinstance(result[1], bool):
        return None
    try:
        usd = float(result[1])
    except (TypeError, ValueError):
        return None
    if not math.isfinite(usd) or usd < 0.0:
        return None
    return round(usd, 6)


_CHANCELLOR_COST_BUCKETS: tuple[str, ...] = ("prescreen_usd", "counsel_usd")


def _meter_injected_completion(
    callback: Callable[..., Any],
    *,
    stage: str,
    bucket: str,
    costs: dict[str, float],
    max_run_usd: float | None,
) -> Callable[[str, str], str]:
    """Wrap a caller-supplied completion so its spend lands in *costs* and the run cap still applies.

    The default callbacks from :func:`build_chancellor_llm_callbacks` already meter themselves.
    A public override replaces that callback entirely; without this wrapper ``costs`` stays 0 and
    the standing-agent cap is not reduced.
    """
    if bucket not in _CHANCELLOR_COST_BUCKETS:
        raise ValueError(
            f"unknown chancellor cost bucket {bucket!r}; expected one of {', '.join(_CHANCELLOR_COST_BUCKETS)}"
        )

    def wrapped(model: str, prompt: str) -> str:
        if max_run_usd is not None and costs["total_usd"] >= max_run_usd:
            raise StandingAgentRefusedError(
                f"chancellor {stage} refused: run spend ${costs['total_usd']:.4f} "
                f"reached remaining cap ${max_run_usd:.4f}"
            )
        def record(usd: float) -> None:
            costs[bucket] = round(costs[bucket] + usd, 6)
            costs["total_usd"] = round(costs["total_usd"] + usd, 6)

        completed = False
        try:
            result = callback(model, prompt)
            text = _completion_text(result)
            # A caller can under-report (or return only text). Charge at least the visible-text price,
            # and the reported amount when that is higher (thinking tokens, tool use, their own ledger).
            usd = max(_reported_completion_usd(result) or 0.0, _estimate_completion_usd(model, prompt, text))
            completed = True
            return text
        finally:
            # A provider may have billed before an injected callback raises. The prompt is the only
            # visible usage available on this failure path, so charge its conservative estimate.
            if not completed:
                usd = _estimate_completion_usd(model, prompt, "")
            record(usd)

    return wrapped


def _build_eval_narrative_prompt(proposals: Sequence[Mapping[str, Any]]) -> str:
    serialized = json.dumps(list(proposals), indent=2, default=str)
    return "\n".join(
        [
            "You are eval-bot narrative counsel summarizing strict-Weismann germline routing proposals.",
            "Write a concise 3-5 sentence executive brief highlighting the highest-impact proposals and tradeoffs.",
            "Never suggest auto-applying edits to config/routing.yaml.",
            untrusted.NOTE,
            "",
            untrusted.block(serialized),
        ]
    )


def _persist_chancellor_latest(output_dir: Path, digest: Mapping[str, Any]) -> Path:
    target = _safe_child(output_dir, CHANCELLOR_LATEST_FILENAME)
    if target is None:
        raise ValueError(f"Refused unsafe Chancellor digest path inside {output_dir}")
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, json.dumps(dict(digest), indent=2) + "\n")
    return target


# ── Rankings (delegated + standalone fallback) ───────────────────────────────


@dataclass(frozen=True)
class _FallbackLifecycleRow:
    pack_id: str
    agent: str
    model: str
    task_type: str
    severity: str
    resolved: bool
    success: bool
    initial_usd: float
    cleanup_usd: float
    started_at: str = ""
    subclass: str = ""

    @property
    def total_lifecycle_usd(self) -> float:
        return round(self.initial_usd + self.cleanup_usd, 6)


def _classify_task_type(*, kind: str = "", pack_id: str = "", title: str = "") -> str:
    blob = " ".join(part.strip().lower() for part in (kind, pack_id, title) if part)

    def contains_token(token: str) -> bool:
        return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", blob) is not None

    if any(contains_token(tok) for tok in ("module_cycle", "private_import", "import_cycle", "circular_import", "cycle")):
        return "module_cycle"
    if any(contains_token(tok) for tok in ("cortex_dedupe", "cortex-dedupe", "dedupe", "extraction", "duplicate_helper")):
        return "cortex_dedupe"
    if any(contains_token(tok) for tok in ("architecture", "pack-arch", "layer_violation", "boundary")):
        return "architecture"
    return "bug_security"


def _float_field(row: Mapping[str, Any], *keys: str) -> float:
    for key in keys:
        raw = row.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val) and val >= 0.0:
            return val
    return 0.0


def _read_pack_index(out_dir: Path) -> dict[str, dict[str, Any]]:
    path = _safe_child(out_dir, "agent_packs", "INDEX.json")
    if path is None or not path.is_file() or path.is_symlink():
        return {}
    try:
        doc = json.loads(read_text_lenient(path))
    except (OSError, ValueError) as exc:
        logger.warning("governance_surfaces: unreadable pack index %s: %s", path, exc)
        return {}
    packs = doc.get("packs") if isinstance(doc, Mapping) else None
    if not isinstance(packs, list):
        return {}
    return {
        str(p["id"]): dict(p)
        for p in packs
        if isinstance(p, Mapping) and p.get("id")
    }


def _read_tripped_circuits(out_dir: Path) -> list[dict[str, Any]]:
    path = _safe_child(out_dir, "routing_circuit.json")
    if path is None or not path.is_file() or path.is_symlink():
        return []
    try:
        doc = json.loads(read_text_lenient(path))
    except (OSError, ValueError) as exc:
        logger.warning("governance_surfaces: unreadable routing_circuit.json %s: %s", path, exc)
        return []
    entries: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(doc, Mapping):
        raw_circuits = doc.get("circuits")
        if isinstance(raw_circuits, Mapping):
            entries.extend((str(k), v) for k, v in raw_circuits.items() if isinstance(v, Mapping))
        elif isinstance(raw_circuits, list):
            entries.extend(("", v) for v in raw_circuits if isinstance(v, Mapping))
        else:
            entries.extend((str(k), v) for k, v in doc.items() if isinstance(v, Mapping))
    tripped: list[dict[str, Any]] = []
    for key, entry in entries:
        state = str(entry.get("state") or entry.get("status") or "").strip().lower()
        if not (
            entry.get("tripped") is True
            or entry.get("is_tripped") is True
            or state in ("tripped", "open", "halted", "disabled")
        ):
            continue
        model = str(entry.get("model") or key).strip()
        tripped.append(
            {
                "key": key or model,
                "model": model,
                "agent": str(entry.get("agent") or "").strip(),
                "task_type": str(entry.get("task_type") or "").strip().lower(),
                "severity": str(entry.get("severity") or "").strip().upper(),
                "reason": str(entry.get("reason") or entry.get("error") or "circuit breaker tripped"),
            }
        )
    return tripped


def _read_autonomy_units(out_dir: Path) -> list[dict[str, Any]]:
    path = _safe_child(out_dir, "autonomy.json")
    if path is None or not path.is_file() or path.is_symlink():
        return []
    try:
        doc = json.loads(read_text_lenient(path))
    except (OSError, ValueError) as exc:
        logger.warning("governance_surfaces: unreadable autonomy.json %s: %s", path, exc)
        return []
    units = doc.get("units") if isinstance(doc, Mapping) else None
    return [dict(u) for u in units if isinstance(u, Mapping)] if isinstance(units, list) else []


def _read_fallback_lifecycle_rows(out_dir: Path) -> list[_FallbackLifecycleRow]:
    loop_dir = _safe_child(out_dir, "pack_loop")
    if loop_dir is None or not loop_dir.is_dir() or loop_dir.is_symlink():
        return []
    pack_index = _read_pack_index(out_dir)

    cleanup_by_pr: dict[str, float] = defaultdict(float)
    cleanup_by_pack: dict[str, float] = defaultdict(float)
    initial_rows: list[dict[str, Any]] = []

    for jsonl_path in sorted(loop_dir.glob("*.jsonl")):
        if jsonl_path.is_symlink() or not jsonl_path.is_file():
            continue
        is_ci = jsonl_path.name.startswith("ci-")
        try:
            lines = read_text_lenient(jsonl_path).splitlines()
        except OSError as exc:
            logger.warning("governance_surfaces: could not read %s: %s", jsonl_path, exc)
            continue
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except ValueError as exc:
                logger.warning("governance_surfaces: skipping malformed jsonl row in %s: %s", jsonl_path.name, exc)
                continue
            if not isinstance(row, Mapping):
                continue
            if is_ci or str(row.get("session_kind") or "").lower() in ("ci", "cleanup", "review"):
                usd = _float_field(row, "cost_usd", "usd", "total_usd", "spend_usd")
                pr_url = str(row.get("pr_url") or row.get("pr") or "").strip()
                pack_id = str(row.get("pack_id") or "").strip()
                if pr_url:
                    cleanup_by_pr[pr_url] += usd
                elif pack_id:
                    cleanup_by_pack[pack_id] += usd
            else:
                initial_rows.append(dict(row))

    records: list[_FallbackLifecycleRow] = []
    for row in initial_rows:
        pack_id = str(row.get("pack_id") or row.get("work_item_id") or "").strip()
        agent = str(row.get("agent") or row.get("caller") or "unknown").strip()
        model = str(row.get("model") or (agent.split(":", 1)[1] if ":" in agent else agent)).strip()
        meta = pack_index.get(pack_id, {})
        task_type = str(row.get("task_type") or "").strip().lower()
        if task_type not in TASK_TYPES:
            task_type = _classify_task_type(
                kind=str(row.get("kind") or meta.get("kind") or ""),
                pack_id=pack_id,
                title=str(row.get("title") or meta.get("title") or ""),
            )
        severity = risk.tier_of(str(row.get("severity") or meta.get("severity") or "MEDIUM"))
        outcome_raw = str(row.get("outcome") or row.get("status") or row.get("result") or "").strip().lower()
        if not outcome_raw and isinstance(row.get("summary"), str):
            m = _RESULT_RE.search(row["summary"])
            if m:
                outcome_raw = m.group(1).lower()
        resolved = bool(row.get("resolved")) or outcome_raw in _STOOD_RESOLVED
        success = resolved or bool(row.get("success")) or outcome_raw in _STOOD_VERDICT
        initial_usd = _float_field(row, "cost_usd", "initial_usd", "usd", "total_usd", "spend_usd")
        pr_url = str(row.get("pr_url") or row.get("pr") or "").strip()
        pr_cleanup = cleanup_by_pr.pop(pr_url, 0.0) if pr_url else 0.0
        pack_cleanup = cleanup_by_pack.pop(pack_id, 0.0) if pack_id else 0.0
        cleanup_usd = _float_field(row, "cleanup_usd") + pr_cleanup + pack_cleanup
        started_at = str(row.get("started_at") or row.get("timestamp") or row.get("created_at") or "")
        fc_raw = str(row.get("finding_class") or meta.get("finding_class") or "").strip()
        sub = (
            str(row.get("subclass") or "").strip().lower()
            if str(row.get("subclass") or "").strip().lower() in risk.BUG_SECURITY_SUBCLASSES
            else risk.classify_bug_security_subclass(fc_raw)
        ) if task_type == "bug_security" else ""
        records.append(
            _FallbackLifecycleRow(
                pack_id=pack_id or f"row-{len(records) + 1}",
                agent=agent,
                model=model,
                task_type=task_type,
                severity=severity,
                resolved=resolved,
                success=success,
                initial_usd=round(initial_usd, 6),
                cleanup_usd=round(cleanup_usd, 6),
                started_at=started_at,
                subclass=sub,
            )
        )
    return records


def _fallback_compute_rankings(
    output_dir: str | Path,
    *,
    by: str = "task_severity",
    task_type: str = "",
    subclass: str = "",
    severity: str = "",
    min_sample: int = 1,
    since: str = "",
    until: str = "",
) -> dict[str, Any]:
    if by not in GROUP_BY_MODES:
        raise ValueError(f"by must be one of {GROUP_BY_MODES}, got {by!r}")
    if min_sample < 1:
        raise ValueError(f"min_sample must be >= 1, got {min_sample}")

    want_task = task_type.strip().lower()
    if want_task and want_task not in TASK_TYPES:
        raise ValueError(f"task_type must be one of {TASK_TYPES}, got {task_type!r}")
    want_subclass = subclass.strip().lower()
    if want_subclass and want_subclass not in risk.BUG_SECURITY_SUBCLASSES:
        raise ValueError(f"subclass must be one of {risk.BUG_SECURITY_SUBCLASSES}, got {subclass!r}")
    want_sev = risk.tier_of(severity) if severity.strip() else ""

    out_dir = Path(output_dir)
    all_rows = _read_fallback_lifecycle_rows(out_dir)
    filtered = [
        r
        for r in all_rows
        if (not want_task or r.task_type == want_task)
        and (not want_subclass or (r.task_type == "bug_security" and r.subclass == want_subclass))
        and (not want_sev or r.severity == want_sev)
        and _within_window(r.started_at, since=since, until=until)
    ]

    tripped_entries = _read_tripped_circuits(out_dir)
    autonomy_units = _read_autonomy_units(out_dir)

    grouped: dict[tuple[str | None, str | None, str | None], dict[tuple[str, str], list[_FallbackLifecycleRow]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for row in filtered:
        g_key: tuple[str | None, str | None, str | None]
        if by == "subclass_severity":
            g_key = (row.task_type, row.severity, row.subclass if row.task_type == "bug_security" else None)
        elif by == "task_severity":
            g_key = (row.task_type, row.severity, None)
        elif by == "task":
            g_key = (row.task_type, None, None)
        else:
            g_key = (None, row.severity, None)
        grouped[g_key][(row.agent, row.model)].append(row)

    groups: list[dict[str, Any]] = []
    confident_cells = 0
    tripped_models: set[str] = set()

    for (g_task, g_sev, g_sub), by_model in sorted(grouped.items(), key=lambda kv: (kv[0][0] or "", kv[0][2] or "", kv[0][1] or "")):
        ranked_models: list[dict[str, Any]] = []
        eff_sev = g_sev or want_sev or None  # by="task" groups have none, though the severity filter still holds
        for (agent, model), recs in by_model.items():
            n_total = len(recs)
            if n_total < min_sample:
                continue
            n_resolved = sum(1 for r in recs if r.resolved)
            n_success = sum(1 for r in recs if r.success)
            resolve_rate = round(n_resolved / n_total, 4)
            success_rate = round(n_success / n_total, 4)
            ci_lo, ci_hi = binomial.interval(n_resolved, n_total, conf=CI_ONE_SIDED_CONF)
            resolve_ci_low = round(ci_lo, 4)
            resolve_ci_high = round(ci_hi, 4)
            initial_usd = round(sum(r.initial_usd for r in recs), 4)
            cleanup_usd = round(sum(r.cleanup_usd for r in recs), 4)
            total_lifecycle_usd = round(sum(r.total_lifecycle_usd for r in recs), 4)
            usd_per_resolved = round(total_lifecycle_usd / n_resolved, 4) if n_resolved > 0 else None
            usd_per_success = round(total_lifecycle_usd / n_success, 4) if n_success > 0 else None
            cleanup_overhead_ratio = (
                round(cleanup_usd / total_lifecycle_usd, 4) if total_lifecycle_usd > 0.0 else 0.0
            )
            sufficient_sample = n_total >= MIN_CONFIDENT_N
            confidence = "high" if sufficient_sample else ("short" if n_total >= SHORT_SAMPLE_N else "low")
            meets_accuracy_floor = accuracy_bar.could_meet(n_resolved, ci_hi, eff_sev)
            accuracy_proven = sufficient_sample and accuracy_bar.proven(ci_lo, eff_sev)

            circuit_tripped = False
            circuit_reason = ""
            trip_task = g_task or want_task or None
            targets = {model, agent, _canonical_model_id(model)}
            for entry in tripped_entries:
                ids = {entry["model"], _canonical_model_id(entry["model"]), entry["agent"], entry["key"]}
                if not (ids & targets):
                    continue
                if entry["task_type"] and entry["task_type"] != trip_task:
                    continue
                if entry["severity"] and entry["severity"] != eff_sev:
                    continue
                circuit_tripped = True
                circuit_reason = entry["reason"]
                tripped_models.add(model)
                break

            autonomy_rank: str | None = None
            harm_events = 0
            for unit in autonomy_units:
                u_agent = str(unit.get("agent") or "")
                u_tier = str(unit.get("tier") or "").upper()
                if u_agent and u_agent != agent and _canonical_model_id(u_agent) != _canonical_model_id(model):
                    continue
                if eff_sev and u_tier and u_tier != eff_sev:
                    continue
                autonomy_rank = str(unit.get("rank") or "") or autonomy_rank
                harm_events += int(unit.get("harm_events") or 0)

            ranked_models.append(
                {
                    "agent": agent,
                    "model": model,
                    "n_total": n_total,
                    "n_resolved": n_resolved,
                    "n_success": n_success,
                    "resolve_rate": resolve_rate,
                    "success_rate": success_rate,
                    "resolve_ci_low": resolve_ci_low,
                    "resolve_ci_high": resolve_ci_high,
                    "sufficient_sample": sufficient_sample,
                    "confidence": confidence,
                    "meets_accuracy_floor": meets_accuracy_floor,
                    "accuracy_proven": accuracy_proven,
                    "accuracy_floor": accuracy_bar.floor_for(eff_sev),
                    "initial_usd": initial_usd,
                    "cleanup_usd": cleanup_usd,
                    "total_lifecycle_usd": total_lifecycle_usd,
                    "usd_per_resolved": usd_per_resolved,
                    "usd_per_success": usd_per_success,
                    "cleanup_overhead_ratio": cleanup_overhead_ratio,
                    "circuit_tripped": circuit_tripped,
                    "circuit_reason": circuit_reason,
                    "autonomy_rank": autonomy_rank,
                    "harm_events": harm_events,
                }
            )

        if not ranked_models:
            continue

        def _sort_key(row: dict[str, Any]) -> tuple[Any, ...]:
            tripped = bool(row["circuit_tripped"])
            proven = bool(row["accuracy_proven"])
            meets = bool(row["meets_accuracy_floor"])
            upr = row["usd_per_resolved"]
            tier = 3 if tripped else (0 if (proven and upr is not None) else (1 if (meets and upr is not None) else 2))
            return (
                tier,
                tier == 1 and not row["sufficient_sample"],
                float(upr) if upr is not None else math.inf,
                -float(row["resolve_rate"]),
                -float(row["resolve_ci_low"]),
                -int(row["n_total"]),
                str(row["model"]),
                str(row["agent"]),
            )

        ranked_models.sort(key=_sort_key)
        for idx_rank, rank_row in enumerate(ranked_models, 1):
            rank_row["rank"] = idx_rank

        primary_row = next(
            (
                r
                for r in ranked_models
                if not r["circuit_tripped"]
                and r["accuracy_proven"]
                and r["usd_per_resolved"] is not None
            ),
            None,
        )
        standby_row = next(
            (
                r
                for r in ranked_models
                if r is not primary_row
                and not r["circuit_tripped"]
                and r["meets_accuracy_floor"]
                and r["usd_per_resolved"] is not None
            ),
            None,
        )
        if primary_row is not None:
            confident_cells += 1

        def _brief(r: dict[str, Any]) -> dict[str, Any]:
            return {
                "agent": r["agent"],
                "model": r["model"],
                "usd_per_resolved": r["usd_per_resolved"],
                "resolve_rate": r["resolve_rate"],
                "resolve_ci_low": r["resolve_ci_low"],
                "resolve_ci_high": r["resolve_ci_high"],
                "n_total": r["n_total"],
                "confidence": r["confidence"],
                "autonomy_rank": r["autonomy_rank"],
            }

        if by == "subclass_severity":
            group_key = f"{g_task}:{g_sub}|{g_sev}" if g_sub else f"{g_task}|{g_sev}"
        elif by == "task_severity":
            group_key = f"{g_task}|{g_sev}"
        else:
            group_key = str(g_task or g_sev)
        groups.append(
            {
                "key": group_key,
                "task_type": g_task,
                "subclass": g_sub,
                "severity": g_sev,
                "ranked_models": ranked_models,
                "recommended_primary": _brief(primary_row) if primary_row else None,
                "recommended_standby": _brief(standby_row) if standby_row else None,
            }
        )

    return {
        "generated_at": utc_now_iso(),
        "source": "standalone_fallback",
        "by": by,
        "filters": {
            "task_type": want_task or None,
            "subclass": want_subclass or None,
            "severity": want_sev or None,
            "min_sample": min_sample,
            "min_confident_n": MIN_CONFIDENT_N,
            "since": since or None,
            "until": until or None,
        },
        "groups": groups,
        "summary": {
            "total_groups": len(groups),
            "total_records": len(filtered),
            "total_lifecycle_usd": round(sum(r.total_lifecycle_usd for r in filtered), 4),
            "total_cleanup_usd": round(sum(r.cleanup_usd for r in filtered), 4),
            "confident_cells": confident_cells,
            "tripped_models": sorted(tripped_models),
        },
    }


def get_rankings(
    output_dir: str | Path,
    *,
    by: str = "task_severity",
    task_type: str = "",
    subclass: str = "",
    severity: str = "",
    min_sample: int = 1,
    since: str = "",
    until: str = "",
) -> dict[str, Any]:
    """Compute rankings via ``auditor.rankings.compute_rankings`` when installed, else standalone fallback.

    A *since* or *until* that can't be read is refused here (``ValueError``), for both: each ignores one, which would
    rank every record as if it were in the window."""
    for bound, given in (("since", since), ("until", until)):
        if given and _parse_ts(given) is None:
            raise ValueError(f"{bound} must be an ISO date or time, such as 2026-12-01, got {given!r}")
    mod = _load_optional_module("auditor.rankings")
    fn = getattr(mod, "compute_rankings", None) if mod is not None else None
    if callable(fn):
        return _to_plain_dict(
            fn(
                output_dir,
                by=by,
                task_type=task_type,
                subclass=subclass,
                severity=severity,
                min_sample=min_sample,
                since=since,
                until=until,
            )
        )
    return _fallback_compute_rankings(
        output_dir,
        by=by,
        task_type=task_type,
        subclass=subclass,
        severity=severity,
        min_sample=min_sample,
        since=since,
        until=until,
    )


# ── Eval-Bot (delegated + standalone fallback) ───────────────────────────────


def _fallback_estimate_eval_cost(*, use_llm: bool = False, model: str = DEFAULT_EVAL_LLM_MODEL) -> dict[str, Any]:
    if not use_llm:
        return {
            "mode": "deterministic",
            "use_llm": False,
            "model": None,
            "input_tokens": 0,
            "output_tokens": 0,
            "input_rate_per_1m": 0.0,
            "output_rate_per_1m": 0.0,
            "estimated_usd": 0.0,
        }
    canon = _canonical_model_id(model)
    rates = model_registry.REGISTRY.prices.get(canon)
    if rates is None:
        raise ValueError(f"unknown model for eval_bot cost estimate: {model!r}")
    in_rate, out_rate = rates
    usd = (DEFAULT_EVAL_INPUT_TOKENS * in_rate + DEFAULT_EVAL_OUTPUT_TOKENS * out_rate) / 1_000_000.0
    return {
        "mode": "llm_synthesis",
        "use_llm": True,
        "model": canon,
        "input_tokens": DEFAULT_EVAL_INPUT_TOKENS,
        "output_tokens": DEFAULT_EVAL_OUTPUT_TOKENS,
        "input_rate_per_1m": in_rate,
        "output_rate_per_1m": out_rate,
        "estimated_usd": round(usd, 6),
    }


def get_eval_proposals(output_dir: str | Path) -> dict[str, Any]:
    """Load persisted strict-Weismann proposals via ``auditor.eval_bot.load_proposals`` or fallback."""
    mod = _load_optional_module("auditor.eval_bot")
    fn = getattr(mod, "load_proposals", None) if mod is not None else None
    if callable(fn):
        return _to_plain_dict(fn(output_dir))

    empty: dict[str, Any] = {
        "generated_at": None,
        "weismann_compliant": True,
        "proposal_count": 0,
        "proposals": [],
    }
    path = _safe_child(Path(output_dir), PROPOSALS_FILENAME)
    if path is None or not path.is_file() or path.is_symlink():
        return empty
    try:
        data = json.loads(read_text_lenient(path))
    except (OSError, ValueError) as exc:
        logger.warning("governance_surfaces: unreadable eval_proposals.json %s: %s", path, exc)
        return empty
    if not isinstance(data, Mapping):
        return empty
    result = dict(data)
    result.setdefault("weismann_compliant", True)
    proposals = result.get("proposals")
    if not isinstance(proposals, list):
        result["proposals"] = []
    result.setdefault("proposal_count", len(result["proposals"]))
    return result


def run_eval_bot_surface(
    output_dir: str | Path,
    *,
    dry_run: bool = False,
    use_llm: bool = False,
    record_run: bool = False,
    now: datetime | None = None,
    standing_config_path: str | Path | None = None,
    spend_lane: str = GOVERNANCE_SPEND_LANE,
    narrative_complete: Callable[[str, str], tuple[str, float] | str] | None = None,
    llm_client: Any = None,
    ledger: Any = None,
) -> dict[str, Any]:
    """Run eval-bot via ``auditor.eval_bot.run_eval_bot`` when installed, else standalone fallback.

    Enforces the ``eval-bot`` standing-agent watchdog contract before spending, supports optional
    metered LLM narrative synthesis when ``use_llm=True`` and ``not dry_run`` (Strict Weismann
    Barrier preserved: writes only JSON inside *output_dir*), and records outcomes when
    ``record_run=True`` and ``not dry_run``.
    """
    out_dir = Path(output_dir)
    at = now or datetime.now(UTC)

    if not dry_run and (use_llm or record_run):
        check_standing_agent_runnable(
            EVAL_BOT_AGENT_ID,
            out_dir,
            require_llm_budget=use_llm,
            now=at,
            config_path=standing_config_path,
        )

    actual_cost_usd = 0.0
    try:
        mod = _load_optional_module("auditor.eval_bot")
        fn = getattr(mod, "run_eval_bot", None) if mod is not None else None
        if callable(fn):
            payload = _to_plain_dict(fn(out_dir, dry_run=dry_run, use_llm=use_llm))
        else:
            est_fn = getattr(mod, "estimate_eval_cost", None) if mod is not None else None
            cost_estimate = (
                _to_plain_dict(est_fn(use_llm=use_llm))
                if callable(est_fn)
                else _fallback_estimate_eval_cost(use_llm=use_llm)
            )
            target = _safe_child(out_dir, PROPOSALS_FILENAME)
            if target is None:
                raise ValueError(f"Refused unsafe eval proposals path inside {out_dir}")

            rank_report = get_rankings(out_dir, by="task_severity")
            existing = get_eval_proposals(out_dir)
            proposals = list(existing.get("proposals") or [])
            payload = {
                "generated_at": utc_now_iso(),
                "weismann_compliant": True,
                "target_file": TARGET_ROUTING_FILE,
                "output_path": str(target),
                "dry_run": dry_run,
                "cost_estimate": cost_estimate,
                "rankings_summary": rank_report.get("summary") or {},
                "proposal_count": len(proposals),
                "proposals": proposals,
            }
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(target, json.dumps(payload, indent=2) + "\n")

        if use_llm and not dry_run:
            raw_props = payload.get("proposals")
            # One a person rejected is not summarised (and paid for) again.
            props_list = [p for p in raw_props if isinstance(p, Mapping) and p.get("status") != "rejected"
                          ] if isinstance(raw_props, list) else []
            if props_list:
                prompt = _build_eval_narrative_prompt(props_list)
                if narrative_complete is not None:
                    result = narrative_complete(DEFAULT_EVAL_LLM_MODEL, prompt)
                    if isinstance(result, tuple):
                        narrative_text = str(result[0])
                        actual_cost_usd = round(max(0.0, float(result[1])), 6)
                    else:
                        narrative_text = str(result)
                else:
                    narrative_text, usd = _call_anthropic_text(
                        lane=spend_lane,
                        model=DEFAULT_EVAL_LLM_MODEL,
                        prompt=prompt,
                        max_tokens=DEFAULT_EVAL_NARRATIVE_MAX_TOKENS,
                        note="eval-bot:narrative",
                        client=llm_client,
                        ledger=ledger,
                    )
                    actual_cost_usd = round(max(0.0, usd), 6)
                payload["llm_narrative"] = narrative_text
            else:
                payload["llm_narrative"] = ""
            payload["actual_cost_usd"] = actual_cost_usd
            payload["spend_lane"] = _validate_spend_lane(spend_lane)
            target_json = _safe_child(out_dir, PROPOSALS_FILENAME)
            if target_json is None:
                raise ValueError(f"Refused unsafe eval proposals path inside {out_dir}")
            target_json.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target_json, json.dumps(payload, indent=2) + "\n")
    except Exception as exc:
        if record_run and not dry_run:
            record_standing_agent_run(
                EVAL_BOT_AGENT_ID,
                out_dir,
                outcome="failed",
                note=f"{type(exc).__name__}: {exc}",
                cost_usd=actual_cost_usd,
                now=at,
                config_path=standing_config_path,
            )
        raise

    if record_run and not dry_run:
        rows = payload.get("proposals") or []
        rejected = sum(1 for p in rows if isinstance(p, Mapping) and p.get("status") == "rejected")
        prop_count = max(0, int(payload.get("proposal_count") or len(rows)) - rejected)
        outcome = "messaged" if prop_count > 0 else "quiet"
        note = f"{prop_count} routing proposal(s)" if prop_count > 0 else "no routing proposals"
        payload["standing_agent_record"] = record_standing_agent_run(
            EVAL_BOT_AGENT_ID,
            out_dir,
            outcome=outcome,
            note=note,
            cost_usd=actual_cost_usd,
            now=at,
            config_path=standing_config_path,
        )

    return payload


# ── Chancellor Deferrals (delegated + standalone fallback) ───────────────────


def _validate_item_id(item_id: str) -> str:
    cleaned = str(item_id or "").strip()
    if not cleaned:
        raise ValueError("item_id must not be empty")
    for prefix in CANONICAL_ITEM_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            return cleaned
    raise ValueError(
        f"item_id {cleaned!r} must start with one of {', '.join(CANONICAL_ITEM_PREFIXES)}"
    )


def _validate_duration(duration: str) -> str:
    dur = str(duration or "7d").strip().lower()
    if dur not in PRESET_DAYS:
        raise ValueError(f"duration must be one of {', '.join(PRESET_DAYS)}, got {duration!r}")
    return dur


@contextmanager
def _deferral_lock(output_dir: Path) -> Iterator[None]:
    output_dir.mkdir(parents=True, exist_ok=True)
    lock_path = _safe_child(output_dir, f".{DEFERRALS_FILENAME}.lock")
    if lock_path is None:
        raise ValueError(f"Refused unsafe lock path under {output_dir}")
    with open(lock_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _fallback_read_deferrals(output_dir: Path) -> dict[str, dict[str, Any]]:
    path = _safe_child(output_dir, DEFERRALS_FILENAME)
    if path is None or not path.is_file() or path.is_symlink():
        return {}
    try:
        doc = json.loads(read_text_lenient(path))
    except (OSError, ValueError) as exc:
        logger.warning("governance_surfaces: unreadable deferrals store %s: %s", path, exc)
        return {}
    raw = doc.get("deferrals") if isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, Mapping)}


def _fallback_write_deferrals(output_dir: Path, records: dict[str, dict[str, Any]], *, updated_at: str) -> None:
    path = _safe_child(output_dir, DEFERRALS_FILENAME)
    if path is None:
        raise ValueError(f"Refused unsafe deferrals path under {output_dir}")
    payload = {"version": 1, "updated_at": updated_at, "deferrals": records}
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def get_deferrals(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """List deferrals via ``auditor.chancellor_deferrals.list_deferrals`` or standalone fallback."""
    mod = _load_optional_module("auditor.chancellor_deferrals")
    fn = getattr(mod, "list_deferrals", None) if mod is not None else None
    if callable(fn):
        raw = fn(output_dir)
        if isinstance(raw, Mapping):
            return {str(k): _to_plain_dict(v) for k, v in raw.items()}
    return _fallback_read_deferrals(Path(output_dir))


def _canonical_fingerprint_value(value: Any) -> Any:
    """JSON-stable form of a fingerprint value.

    Sets and frozensets become sorted lists so the digest does not follow hash-seed
    iteration order. Anything ``json.dumps`` cannot encode raises ``TypeError`` instead
    of being passed through ``default=str``, which would embed ``<Foo object at 0x...>``
    or other run-specific text.
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        return {key: _canonical_fingerprint_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_fingerprint_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_canonical_fingerprint_value(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")))
    raise TypeError(f"fingerprint value of type {type(value).__name__} has no stable JSON form")


def _fingerprint_digest(fingerprint: Mapping[str, Any]) -> str:
    payload = json.dumps(
        _canonical_fingerprint_value(dict(fingerprint)),
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_hex(payload.encode("utf-8"))


def _card_fingerprint(card: Mapping[str, Any]) -> dict[str, Any]:
    """Extract or synthesize a material-state fingerprint from a Chancellor decision card."""
    direct = card.get("fingerprint")
    if isinstance(direct, Mapping) and direct:
        return dict(direct)
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    nested = meta.get("fingerprint") if isinstance(meta, Mapping) else None
    if isinstance(nested, Mapping) and nested:
        return dict(nested)
    snap: dict[str, Any] = {}
    if "blocks_count" in card:
        snap["blocks_count"] = card["blocks_count"]
    if "rethink_suggested" in card:
        rethink_suggested = card["rethink_suggested"]
        if isinstance(rethink_suggested, str):
            normalized = {"true": True, "false": False, "1": True, "0": False}.get(
                rethink_suggested.strip().lower()
            )
            snap["rethink_suggested"] = (
                normalized if normalized is not None else rethink_suggested
            )
        else:
            snap["rethink_suggested"] = rethink_suggested
    if isinstance(meta, Mapping):
        for key in ("head_sha", "labels", "reverts", "drift_commits", "open_packs", "status", "state", "proposal_id"):
            if key in meta and meta[key] is not None:
                snap[key] = meta[key]
    return snap


def _snapshot_card_fingerprint(output_dir: str | Path, item_id: str, *,
                               patient: bool = False) -> tuple[dict[str, Any], str]:
    """*item_id*'s current material fingerprint, from a non-LLM pass over its own feed, and why there is none."""
    feed = dict(zip(CANONICAL_ITEM_PREFIXES, _PREFIX_FEEDS, strict=True))[item_id.split(":", 1)[0] + ":"]
    try:
        digest = get_chancellor_digest(output_dir, include_deferred=True, limit=_EVERY_CARD, feed=feed, patient=patient)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("governance_surfaces: could not snapshot fingerprint for %s: %s", item_id, exc)
        return {}, f"the digest could not be read ({type(exc).__name__})"
    for card in digest.get("cards") or []:
        if isinstance(card, Mapping) and str(card.get("item_id") or "") == item_id:
            return _card_fingerprint(card), ""
    unread = next((u for u in digest.get("unread_feeds") or [] if u.get("feed") == feed), None)
    return {}, f"{feed} was not fully read: {unread['reason']}" if unread else "it is not in the current digest"


def apply_chancellor_deferral(
    output_dir: str | Path,
    *,
    item_id: str,
    duration: str = "7d",
    note: str = "",
    clear: bool = False,
    fingerprint: Mapping[str, Any] | None = None,
    patient: bool = False,
) -> dict[str, Any]:
    """Record or clear a Chancellor 'Decide later' deferral.

    Without *fingerprint* the item's current state is read now. ``until-change`` is refused when there is none: no
    change could ever wake it. A timed deferral is kept, with a ``warning`` that only its timer wakes it."""
    mod = _load_optional_module("auditor.chancellor_deferrals")
    if clear:
        cleaned = str(item_id or "").strip()
        if not cleaned:
            raise ValueError("item_id must not be empty")
        clear_fn = getattr(mod, "clear_deferral", None) if mod is not None else None
        if callable(clear_fn):
            removed = bool(clear_fn(output_dir, item_id=cleaned))
        else:
            out_dir = Path(output_dir)
            with _deferral_lock(out_dir):
                records = _fallback_read_deferrals(out_dir)
                removed = cleaned in records
                if removed:
                    del records[cleaned]
                    _fallback_write_deferrals(out_dir, records, updated_at=utc_now_iso())
        return {
            "item_id": cleaned,
            "action": "cleared",
            "cleared": removed,
            "deferred": False,
        }

    cid = _validate_item_id(item_id)
    dur = _validate_duration(duration)
    raw_fp, no_fp = ((dict(fingerprint), "the fingerprint given is empty") if fingerprint is not None
                     else _snapshot_card_fingerprint(output_dir, cid, patient=patient))
    if not raw_fp and dur == "until-change":
        raise ValueError(f"{cid} can't be deferred until-change: {no_fp}, so there is no state to compare with and "
                         "no change could ever wake it. Try again, or defer it for 3d, 7d or 14d")
    # Canonicalise before hashing and storing. The fallback writer uses json.dumps
    # with no default, and the digest must not fall back to default=str either.
    resolved_fp = _canonical_fingerprint_value(raw_fp)
    if not isinstance(resolved_fp, dict):
        raise TypeError("fingerprint must be a JSON object")
    defer_fn = getattr(mod, "defer_item", None) if mod is not None else None
    if callable(defer_fn):
        record_dict = _to_plain_dict(
            defer_fn(output_dir, item_id=cid, duration=dur, note=note, fingerprint=resolved_fp)
        )
    else:
        at = datetime.now(UTC)
        days = PRESET_DAYS[dur]
        until = (at + timedelta(days=days)).isoformat() if days is not None else None
        fp_hash = _fingerprint_digest(resolved_fp)
        record_dict = {
            "item_id": cid,
            "duration": dur,
            "deferred_at": at.isoformat(),
            "until": until,
            "note": str(note or "").strip()[:1000],
            "fingerprint": resolved_fp,
            "fingerprint_hash": fp_hash,
        }
        out_dir = Path(output_dir)
        with _deferral_lock(out_dir):
            records = _fallback_read_deferrals(out_dir)
            records[cid] = record_dict
            _fallback_write_deferrals(out_dir, records, updated_at=at.isoformat())
    return {
        "item_id": cid,
        "action": "deferred",
        "deferred": True,
        "record": record_dict,
        **({} if raw_fp else {"warning": f"only the timer wakes this item: {no_fp}"}),
    }


def decide_eval_proposal(
    output_dir: str | Path, *, item_id: str, reason: str = "", reopen: bool = False, recorded_by: str
) -> dict[str, Any]:
    """Record a person's rejection of an eval-bot proposal, or take one back (:func:`auditor.eval_bot.reject`)."""
    from auditor import eval_bot

    if reopen:
        return eval_bot.reopen(output_dir, item_id, recorded_by=recorded_by)
    row = eval_bot.reject(output_dir, item_id, reason=reason, recorded_by=recorded_by)
    # An earlier snooze ends with the decision, or it would hide the proposal when new evidence brings it back.
    apply_chancellor_deferral(output_dir, item_id=f"eval:{row['proposal_id']}", clear=True)
    return row


# ── Chancellor Digest (delegated + standalone fallback) ──────────────────────


def _extract_adr_status_and_title(text: str, fallback_title: str) -> tuple[str, str]:
    status = ""
    fm = _FRONTMATTER_RE.match(text)
    if fm:
        try:
            loaded = yamlio.safe_load(fm.group(1))
        except ValueError as exc:
            logger.warning("governance_surfaces: invalid YAML frontmatter in ADR %s: %s", fallback_title, exc)
            loaded = None
        if isinstance(loaded, Mapping) and loaded.get("status"):
            status = str(loaded["status"]).strip().lower()
    if not status:
        for pat in (_TABLE_STATUS_RE, _INLINE_STATUS_RE, _HEADING_STATUS_RE):
            m = pat.search(text)
            if m:
                status = m.group(1).strip().lower()
                break
    title_match = _TITLE_RE.search(text)
    title = title_match.group(1).strip() if title_match else fallback_title
    return status, title


def _fallback_estimate_chancellor_cost(item_count: int) -> dict[str, Any]:
    pre_in = item_count * 350
    pre_out = item_count * 60
    coun_in = max(item_count, 1) * 900 if item_count > 0 else 0
    coun_out = max(item_count, 1) * 350 if item_count > 0 else 0

    pre_rates = model_registry.REGISTRY.prices.get(DEFAULT_PRESCREEN_MODEL, (0.0, 0.0))
    coun_rates = model_registry.REGISTRY.prices.get(DEFAULT_COUNSEL_MODEL, (0.0, 0.0))
    pre_usd = round((pre_in * pre_rates[0] + pre_out * pre_rates[1]) / 1_000_000.0, 6)
    coun_usd = round((coun_in * coun_rates[0] + coun_out * coun_rates[1]) / 1_000_000.0, 6)
    return {
        "prescreen_model": DEFAULT_PRESCREEN_MODEL,
        "counsel_model": DEFAULT_COUNSEL_MODEL,
        "prescreen_input_tokens": pre_in,
        "prescreen_output_tokens": pre_out,
        "prescreen_usd": pre_usd,
        "counsel_input_tokens": coun_in,
        "counsel_output_tokens": coun_out,
        "counsel_usd": coun_usd,
        "total_usd": round(pre_usd + coun_usd, 6),
        "item_count": item_count,
    }


def _fallback_collect_adrs(adr_root: Path) -> list[dict[str, Any]]:
    adr_dir = _safe_child(adr_root, "docs", "adr")
    if adr_dir is None or not adr_dir.is_dir() or adr_dir.is_symlink():
        return []
    cards: list[dict[str, Any]] = []
    repo_name = adr_root.name or "repo"
    for entry in sorted(adr_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file() or entry.suffix.lower() != ".md":
            continue
        if entry.name.lower() in ADR_SKIP_FILES:
            continue
        safe_entry = _safe_child(adr_dir, entry.name)
        if safe_entry is None or safe_entry.is_symlink():
            continue
        try:
            text = read_text_lenient(safe_entry)
        except OSError as exc:
            logger.warning("governance_surfaces: could not read ADR %s: %s", safe_entry, exc)
            continue
        status, title = _extract_adr_status_and_title(text, entry.stem)
        if status != "proposed":
            continue
        rel = f"docs/adr/{entry.name}"
        item_id = f"adr:{repo_name}:{rel}"
        cards.append(
            {
                "item_id": item_id,
                "feed": "proposed_adrs",
                "repo": repo_name,
                "title": title,
                "url": "",
                "priority_score": 50.0,
                "blocks_count": 0,
                "blocks_prs": [],
                "why_needed": f"Proposed ADR `{rel}` awaits acceptance or rejection.",
                "counsel": "Review the proposed ADR and accept, revise, or reject it.",
                "options": [
                    {
                        "id": "accept_adr",
                        "label": "Accept ADR",
                        "tradeoffs": "Locks in the architectural decision.",
                        "recommended": True,
                        "action": f"Update status in {rel} to accepted",
                    },
                    {
                        "id": "decide_later",
                        "label": "Decide later",
                        "tradeoffs": "Snoozes card until expiry or material change.",
                        "recommended": False,
                        "action": f"ai-audit chancellor defer {item_id} --for 7d",
                    },
                ],
                "deferral_status": None,
                "resurfaced_from_deferral": None,
                "rethink_suggested": False,
                "deferred": False,
                "metadata": {"path": rel, "status": status},
            }
        )
    return cards


def _fallback_collect_harness_changes(out_dir: Path) -> list[dict[str, Any]]:
    path = _safe_child(out_dir, HARNESS_CHANGES_FILENAME)
    if path is None or not path.is_file() or path.is_symlink():
        return []
    cards: list[dict[str, Any]] = []
    try:
        lines = read_text_lenient(path).splitlines()
    except OSError as exc:
        logger.warning("governance_surfaces: could not read %s: %s", path, exc)
        return []
    for idx, line in enumerate(lines, 1):
        text = line.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
        except ValueError as exc:
            logger.warning("governance_surfaces: malformed harness_changes.jsonl line %d: %s", idx, exc)
            continue
        if not isinstance(row, Mapping):
            continue
        state = str(row.get("state") or row.get("status") or "").strip().lower()
        if state not in ("pending", "unapplied", "needs_action"):
            continue
        change_id = str(row.get("id") or f"line-{idx}").strip()
        item_id = f"harness:{change_id}"
        cards.append(
            {
                "item_id": item_id,
                "feed": "unapplied_harness_commands",
                "repo": str(row.get("repo") or "ai-code-auditor"),
                "title": str(row.get("summary") or row.get("what") or f"Harness change {change_id}"),
                "url": str(row.get("url") or ""),
                "priority_score": 80.0,
                "blocks_count": 0,
                "blocks_prs": [],
                "why_needed": "Pending harness change has not been applied or closed yet.",
                "counsel": "Verify and apply the harness change, then record its metric verdict.",
                "options": [
                    {
                        "id": "apply_harness",
                        "label": "Apply & record harness change",
                        "tradeoffs": "Brings harness log and deployed rules back in sync.",
                        "recommended": True,
                        "action": str(row.get("command") or f"ai-audit harness-change add ({change_id})"),
                    },
                    {
                        "id": "decide_later",
                        "label": "Decide later",
                        "tradeoffs": "Snoozes card until expiry or material change.",
                        "recommended": False,
                        "action": f"ai-audit chancellor defer {item_id} --for 7d",
                    },
                ],
                "deferral_status": None,
                "resurfaced_from_deferral": None,
                "rethink_suggested": False,
                "deferred": False,
                "metadata": dict(row),
            }
        )
    return cards


def _fallback_collect_eval_proposals(out_dir: Path) -> list[dict[str, Any]]:
    doc = get_eval_proposals(out_dir)
    proposals = doc.get("proposals")
    if not isinstance(proposals, list):
        return []
    cards: list[dict[str, Any]] = []
    for prop in proposals:
        if not isinstance(prop, Mapping) or prop.get("status") in ("rejected", "superseded"):
            continue
        pid = str(prop.get("proposal_id") or "").strip()
        if not pid:
            continue
        item_id = f"eval:{pid}"
        cards.append(
            {
                "item_id": item_id,
                "feed": "eval_proposals",
                "repo": "ai-code-auditor",
                "title": str(prop.get("summary") or f"Eval proposal {pid}"),
                "url": "",
                "priority_score": 60.0,
                "blocks_count": 0,
                "blocks_prs": [],
                "why_needed": f"Strict-Weismann germline routing proposal `{item_id}` awaits human review.",
                "counsel": str(prop.get("rationale") or "Verify benchmark evidence before updating config/routing.yaml."),
                "options": [
                    {
                        "id": "approve_proposal",
                        "label": "Approve & apply routing proposal",
                        "tradeoffs": "Updates germline routing configuration after review.",
                        "recommended": True,
                        "action": f"Review and apply snippet targeting {prop.get('target_file') or TARGET_ROUTING_FILE}",
                    },
                    {
                        "id": "decide_later",
                        "label": "Decide later",
                        "tradeoffs": "Snoozes card until expiry or material change.",
                        "recommended": False,
                        "action": f"ai-audit chancellor defer {item_id} --for 7d",
                    },
                ],
                "deferral_status": None,
                "resurfaced_from_deferral": None,
                "rethink_suggested": False,
                "deferred": False,
                "metadata": dict(prop),
            }
        )
    return cards


def _unread_line(digest: Mapping[str, Any]) -> str:
    """Which feeds *digest* couldn't read, or read only in part, and why; "" when it read them all."""
    said = [f"{u.get('feed')} ({'in part, ' if u.get('partial') else ''}{u.get('reason')})"
            for u in digest.get("unread_feeds") or [] if isinstance(u, Mapping)]
    return f"unread: {', '.join(said)}" if said else ""


def _is_deferral_active(record: Mapping[str, Any], *, now: datetime) -> bool:
    until_dt = _parse_ts(record.get("until"))
    if until_dt is not None and now >= until_dt:
        return False
    return True


def _fallback_build_digest(
    output_dir: str | Path,
    *,
    include_deferred: bool = False,
    limit: int = 25,
    dry_run: bool = False,
    adr_root: Path | None = None,
    feed: str | None = None,
) -> dict[str, Any]:
    out_dir = Path(output_dir)
    now = datetime.now(UTC)
    deferrals = get_deferrals(out_dir)

    raw_cards = [
        *_fallback_collect_harness_changes(out_dir),
        *_fallback_collect_eval_proposals(out_dir),
        *_fallback_collect_adrs(adr_root if adr_root is not None else profile.REPO_ROOT),
    ]
    raw_cards = [c for c in raw_cards if not feed or c.get("feed") == feed]
    raw_cards.sort(key=lambda c: (-float(c.get("priority_score") or 0.0), str(c.get("item_id") or "")))

    visible_cards: list[dict[str, Any]] = []
    deferred_count = 0
    for card in raw_cards:
        rec = deferrals.get(str(card["item_id"]))
        if rec is not None and _is_deferral_active(rec, now=now):
            deferred_count += 1
            if include_deferred:
                card["deferred"] = True
                card["deferral_status"] = dict(rec)
                visible_cards.append(card)
        else:
            visible_cards.append(card)

    limited_cards = visible_cards[:limit]
    feed_counts = {name: 0 for name in CHANCELLOR_FEEDS}
    for card in limited_cards:
        if not card.get("deferred"):
            name = str(card.get("feed") or "")
            feed_counts[name] = feed_counts.get(name, 0) + 1

    active_count = sum(1 for c in limited_cards if not c.get("deferred"))
    return {
        "generated_at": utc_now_iso(),
        "dry_run": dry_run,
        "prescreen_model": DEFAULT_PRESCREEN_MODEL,
        "counsel_model": DEFAULT_COUNSEL_MODEL,
        "cards": limited_cards,
        "deferred_count": deferred_count,
        "stale_dropped_count": 0,
        "feed_counts": feed_counts,
        "cost_estimate": _fallback_estimate_chancellor_cost(active_count),
        "counsel_prompt_preview": "",
    }


def get_chancellor_digest(
    output_dir: str | Path,
    *,
    include_deferred: bool = False,
    limit: int = 25,
    dry_run: bool = False,
    llm: bool = False,
    persist: bool = False,
    record_run: bool = False,
    adr_root: Path | None = None,
    now: datetime | None = None,
    standing_config_path: str | Path | None = None,
    routing_config_path: str | Path | None = None,
    spend_lane: str = GOVERNANCE_SPEND_LANE,
    prescreen_complete: Callable[[str, str], str] | None = None,
    llm_complete: Callable[[str, str], str] | None = None,
    llm_client: Any = None,
    ledger: Any = None,
    feed: str | None = None,
    patient: bool = False,
) -> dict[str, Any]:
    """Build Chancellor digest via ``auditor.chancellor.build_digest`` when installed, else fallback.

    Paid LLM calls are ONLY enabled when ``llm=True`` and ``dry_run=False`` (HTTP ``GET /audit/chancellor``
    and MCP ``chancellor_digest`` always pass ``llm=False, persist=False, record_run=False``). *patient*: nobody
    waits on the answer (the timer, the CLI), so GitHub is read to the end. *feed*: read that feed alone.
    """
    if limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")

    out_dir = Path(output_dir)
    at = now or datetime.now(UTC)
    run_live_llm = bool(llm and not dry_run)

    agent: standing_agents.Agent | None = None
    st: standing_agents.State | None = None
    if not dry_run and (run_live_llm or record_run):
        agent, st = check_standing_agent_runnable(
            CHANCELLOR_AGENT_ID,
            out_dir,
            require_llm_budget=run_live_llm,
            now=at,
            config_path=standing_config_path,
        )

    costs: dict[str, float] = {"prescreen_usd": 0.0, "counsel_usd": 0.0, "total_usd": 0.0}
    # True only when build_digest ran with the metered LLM callbacks; the standalone fallback makes no call.
    llm_ran = False
    try:
        mod = _load_optional_module("auditor.chancellor")
        fn = getattr(mod, "build_digest", None) if mod is not None else None
        if callable(fn):
            kwargs: dict[str, Any] = {
                "include_deferred": include_deferred,
                "limit": limit,
                "dry_run": dry_run,
                **({"feed": feed} if feed else {}),
                **({"patient": True} if patient else {}),
            }
            if run_live_llm:
                llm_ran = True
                pins = resolve_pinned_models(routing_config_path)
                prescreen_pin = pins["chancellor_prescreen"]
                counsel_pin = pins["chancellor"]
                remaining_cap = (
                    max(0.0, agent.spend_cap_usd - st.spent_usd)
                    if (agent is not None and st is not None)
                    else None
                )
                default_pre, default_counsel, costs = build_chancellor_llm_callbacks(
                    prescreen_pin=prescreen_pin,
                    counsel_pin=counsel_pin,
                    spend_lane=spend_lane,
                    max_run_usd=remaining_cap,
                    client=llm_client,
                    ledger=ledger,
                )
                kwargs["prescreen_model"] = prescreen_pin.model
                kwargs["counsel_model"] = counsel_pin.model
                # Every callback passed to build_digest must update ``costs``. Defaults already do;
                # a caller override would otherwise replace them and leave the cap unreduced.
                kwargs["prescreen_complete"] = (
                    _meter_injected_completion(
                        prescreen_complete,
                        stage="prescreen",
                        bucket="prescreen_usd",
                        costs=costs,
                        max_run_usd=remaining_cap,
                    )
                    if prescreen_complete is not None
                    else default_pre
                )
                kwargs["llm_complete"] = (
                    _meter_injected_completion(
                        llm_complete,
                        stage="counsel",
                        bucket="counsel_usd",
                        costs=costs,
                        max_run_usd=remaining_cap,
                    )
                    if llm_complete is not None
                    else default_counsel
                )
                logger.info(
                    "governance_surfaces: chancellor --llm active (prescreen=%s, counsel=%s, lane=%s)",
                    prescreen_pin.model,
                    counsel_pin.model,
                    spend_lane,
                )
            digest = _to_plain_dict(fn(out_dir, **kwargs))
            cards = digest.get("cards")
            if isinstance(cards, list):
                digest["cards"] = cards[:limit]
        else:
            digest = _fallback_build_digest(
                out_dir,
                include_deferred=include_deferred,
                limit=limit,
                dry_run=dry_run,
                adr_root=adr_root,
                feed=feed,
            )

        if llm_ran:
            digest["llm_used"] = True
            digest["actual_cost_usd"] = costs["total_usd"]
            digest["spend_lane"] = _validate_spend_lane(spend_lane)

        if persist and not dry_run:
            saved = _persist_chancellor_latest(out_dir, digest)
            digest["output_path"] = str(saved)
    except Exception as exc:
        if record_run and not dry_run:
            record_standing_agent_run(
                CHANCELLOR_AGENT_ID,
                out_dir,
                outcome="failed",
                note=f"{type(exc).__name__}: {exc}",
                cost_usd=costs["total_usd"],
                now=at,
                config_path=standing_config_path,
            )
        raise

    if record_run and not dry_run:
        raw_cards = digest.get("cards")
        cards_list: list[Any] = raw_cards if isinstance(raw_cards, list) else []
        active_count = sum(1 for c in cards_list if isinstance(c, Mapping) and not c.get("deferred"))
        unread = _unread_line(digest)
        # no cards and a feed unread is a check that couldn't be done, not a quiet day
        outcome = "messaged" if active_count > 0 else "failed" if unread else "quiet"
        note = f"{active_count} active decision card(s)" if active_count > 0 else "no active decision cards"
        note += f"; {unread}" if unread else ""
        digest["standing_agent_record"] = record_standing_agent_run(
            CHANCELLOR_AGENT_ID,
            out_dir,
            outcome=outcome,
            note=note,
            cost_usd=costs["total_usd"],
            now=at,
            config_path=standing_config_path,
        )

    return digest


def run_dependency_sweeper(
    output_dir: str | Path,
    *,
    dry_run: bool = False,
    record_run: bool = True,
    now: datetime | None = None,
    standing_config_path: str | Path | None = None,
    view: Callable[[str], dict[str, Any]] | None = None,
    api: Any = None,
    hand_over: Callable[[str, str], None] | None = None,
    unlabel: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Deterministic ($0) hourly sweep releasing ``blocked-by-dev`` and ``waiting-for-pr`` PRs."""
    from auditor import dev_blocked, pack_loop, suspension, unblock, waiting_pr

    out_dir = Path(output_dir)
    at = now or datetime.now(UTC)

    if not dry_run:
        check_standing_agent_runnable(
            DEPENDENCY_SWEEPER_AGENT_ID,
            out_dir,
            require_llm_budget=False,
            now=at,
            config_path=standing_config_path,
        )

    halted = suspension.covering(output_dir=out_dir)
    if halted:
        reason = f"autonomy suspended ({halted['id']}): {halted['reason']}"
        report: dict[str, Any] = {
            "generated_at": at.isoformat(timespec="seconds"),
            "dry_run": dry_run,
            "stopped": reason,
            "cost_usd": 0.0,
            "blocked_by_dev": {},
            "waiting_for_pr": {},
            "released_count": 0,
        }
        if record_run and not dry_run:
            report["standing_agent_record"] = record_standing_agent_run(
                DEPENDENCY_SWEEPER_AGENT_ID,
                out_dir,
                outcome="quiet",
                note=reason,
                cost_usd=0.0,
                now=at,
                config_path=standing_config_path,
            )
        return report

    try:
        dev_parked = unblock.selection(out_dir, view=view, now=at, states=(dev_blocked.STATE,), with_head=True)
        wait_parked = unblock.selection(out_dir, view=view, now=at, states=(waiting_pr.STATE,), with_head=True)
        if dry_run:
            return {
                "generated_at": at.isoformat(timespec="seconds"),
                "dry_run": True,
                "stopped": "",
                "cost_usd": 0.0,
                "blocked_by_dev_parked": [str(item.get("url") or "") for item in dev_parked],
                "waiting_for_pr_parked": [str(item.get("url") or "") for item in wait_parked],
                "blocked_by_dev": {},
                "waiting_for_pr": {},
                "released_count": 0,
            }

        handoff_fn = hand_over or partial(pack_loop.hand_over_parked, Path.home())
        dev_outcomes = (
            dev_blocked.release(out_dir, dev_parked, now=at, hand_over=handoff_fn, api=api, unlabel=unlabel)
            if dev_parked
            else {}
        )
        if dev_outcomes:
            prs_path = _safe_child(out_dir, pack_loop.REPORT_DIR, pack_loop.PRS_NAME)
            prs_doc: dict[str, Any] = {}
            if prs_path is not None and prs_path.is_file() and not prs_path.is_symlink():
                try:
                    loaded_prs = json.loads(read_text_lenient(prs_path))
                    if isinstance(loaded_prs, dict):
                        prs_doc = loaded_prs
                except (OSError, ValueError) as exc:
                    logger.warning("governance_surfaces: unreadable %s: %s", prs_path, exc)
            for url, came in dev_outcomes.items():
                entry = prs_doc.get(url)
                if isinstance(entry, dict) and not str(came).startswith("wait"):
                    pack_loop.set_dev_red(out_dir, url, entry, [])
        wait_outcomes = (
            waiting_pr.release(out_dir, wait_parked, now=at, hand_over=handoff_fn, api=api, unlabel=unlabel)
            if wait_parked
            else {}
        )
    except Exception as exc:
        if record_run and not dry_run:
            try:
                record_standing_agent_run(
                    DEPENDENCY_SWEEPER_AGENT_ID,
                    out_dir,
                    outcome="failed",
                    note=f"{type(exc).__name__}: {exc}",
                    cost_usd=0.0,
                    now=at,
                    config_path=standing_config_path,
                )
            except Exception as record_exc:
                logger.warning("governance_surfaces: failed to record dependency sweep failure: %s", record_exc,
                               exc_info=True)
        raise

    released = [
        url
        for outcomes in (dev_outcomes, wait_outcomes)
        for url, res in outcomes.items()
        if not str(res).startswith("wait")
    ]
    report = {
        "generated_at": at.isoformat(timespec="seconds"),
        "dry_run": False,
        "stopped": "",
        "cost_usd": 0.0,
        "blocked_by_dev": dev_outcomes,
        "waiting_for_pr": wait_outcomes,
        "released_count": len(released),
    }
    if record_run:
        outcome = "messaged" if released else "quiet"
        note = (
            f"released {len(released)} parked PR(s)"
            if released
            else f"checked {len(dev_parked) + len(wait_parked)} parked PR(s); none ready"
        )
        report["standing_agent_record"] = record_standing_agent_run(
            DEPENDENCY_SWEEPER_AGENT_ID,
            out_dir,
            outcome=outcome,
            note=note,
            cost_usd=0.0,
            now=at,
            config_path=standing_config_path,
        )
    return report


# ── HTTP API Router (mounted in auditor/api_app.py; NO ui tag) ─────────────


class ChancellorDeferRequest(BaseModel):
    """Request body for ``POST /audit/chancellor/defer``."""

    item_id: str = Field(..., min_length=1, description="Canonical Chancellor item id (e.g. pr:repo#42)")
    duration: DeferDuration = Field(default="7d", description="Snooze preset: 3d, 7d, 14d, or until-change")
    note: str = Field(default="", max_length=1000, description="Optional reason for deferring")
    clear: bool = Field(default=False, description="Clear an existing deferral instead of setting one")
    fingerprint: dict[str, Any] | None = Field(
        default=None,
        description="Optional material-state snapshot for smart auto-wake and until-change deferrals",
    )


class ChancellorRejectRequest(BaseModel):
    """Request body for ``POST /audit/chancellor/reject``."""

    item_id: str = Field(..., min_length=1, max_length=200, description="An eval-bot proposal: eval:ep-… or ep-…")
    reason: str = Field(default="", max_length=1000, description="Why it is turned down (20 characters or more)")
    reopen: bool = Field(default=False, description="Take an earlier rejection back instead")


def build_router(*, person_auth: Callable[..., Any]) -> APIRouter:
    """Build the non-UI governance API router (rankings, eval-proposals, chancellor)."""
    router = APIRouter()

    @router.get("/audit/rankings")
    def get_rankings_route(
        by: GroupByMode = Query(default="task_severity"),
        task_type: str = Query(default=""),
        subclass: str = Query(default=""),
        severity: str = Query(default=""),
        min_sample: int = Query(default=1, ge=1),
        since: str = Query(default=""),
        until: str = Query(default=""),
        out_dir: str = Depends(dep_output_dir),
    ) -> JSONResponse:
        try:
            payload = get_rankings(
                out_dir,
                by=by,
                task_type=task_type,
                subclass=subclass,
                severity=severity,
                min_sample=min_sample,
                since=since,
                until=until,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(payload)

    @router.get("/audit/eval-proposals")
    def get_eval_proposals_route(out_dir: str = Depends(dep_output_dir)) -> JSONResponse:
        return JSONResponse(get_eval_proposals(out_dir))

    @router.get("/audit/chancellor")
    def get_chancellor_route(
        include_deferred: bool = Query(default=False),
        limit: int = Query(default=25, ge=1, le=200),
        dry_run: bool = Query(default=False),
        out_dir: str = Depends(dep_output_dir),
    ) -> JSONResponse:
        payload = get_chancellor_digest(
            out_dir,
            include_deferred=include_deferred,
            limit=limit,
            dry_run=dry_run,
            llm=False,
            persist=False,
            record_run=False,
        )
        return JSONResponse(payload)

    @router.post("/audit/chancellor/defer", dependencies=[Depends(person_auth)])
    def post_chancellor_defer_route(
        body: ChancellorDeferRequest,
        out_dir: str = Depends(dep_output_dir),
    ) -> JSONResponse:
        try:
            result = apply_chancellor_deferral(
                out_dir,
                item_id=body.item_id,
                duration=body.duration,
                note=body.note,
                clear=body.clear,
                fingerprint=body.fingerprint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(result)

    @router.post("/audit/chancellor/reject", dependencies=[Depends(person_auth)])
    def post_chancellor_reject_route(
        body: ChancellorRejectRequest,
        out_dir: str = Depends(dep_output_dir),
    ) -> JSONResponse:
        """Turn an eval-bot routing proposal down, so the next run doesn't ask again without new evidence."""
        try:
            return JSONResponse(decide_eval_proposal(
                out_dir, item_id=body.item_id, reason=body.reason, reopen=body.reopen, recorded_by="api"))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return router


# ── MCP Tools (registered via auditor/mcp_server.py) ─────────────────────────


def register_mcp_tools(
    _tool: Callable[[Literal["read", "write"]], Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]],
    _call: Callable[..., Awaitable[Any]],
) -> None:
    """Register governance MCP tools on ``auditor.mcp_server``."""

    @_tool("read")
    async def agent_rankings(
        ctx: Context,
        by: GroupByMode = "task_severity",
        task_type: str = "",
        subclass: str = "",
        severity: str = "",
        min_sample: int = 1,
    ) -> dict[str, Any]:
        """Lifecycle economic and accuracy rankings by task_type x severity or bug_security subclass_severity
        (usd_per_resolved, resolve_rate, 95% Clopper-Pearson intervals, circuit breaker health, and read-only
        autonomy context)."""
        return (
            await _call(
                ctx,
                "GET",
                "/audit/rankings",
                params={
                    "by": by,
                    "task_type": task_type,
                    "subclass": subclass,
                    "severity": severity,
                    "min_sample": min_sample,
                },
            )
        ).json()

    @_tool("read")
    async def chancellor_digest(
        ctx: Context,
        include_deferred: bool = False,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Read the leverage-prioritized Chancellor human decision digest across needs-human PRs, unapplied
        harness commands, proposed ADRs, pending approvals, strict-Weismann eval proposals, and the packs agents
        refused (at most 5 have a card: feed_counts has them all, not_listed the rest). `unread_feeds` names each feed that couldn't be read and why: those are unknown, not empty. Read-only; never spends paid
        LLM tokens."""
        return (
            await _call(
                ctx,
                "GET",
                "/audit/chancellor",
                params={"include_deferred": include_deferred, "limit": limit},
            )
        ).json()

    @_tool("write")
    async def chancellor_defer(
        ctx: Context,
        item_id: str,
        duration: DeferDuration = "7d",
        note: str = "",
        clear: bool = False,
        fingerprint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record or clear a 'Decide later' snooze on a Chancellor decision card (item_id prefixed with
        pr:, adr:, harness:, approval:, eval:, or pack:). Pass fingerprint to snapshot material state for
        until-change and smart auto-wake; omitted fingerprints snapshot the live card when present.
        until-change without a snapshot is refused.
        Person-authenticated write."""
        return (
            await _call(
                ctx,
                "POST",
                "/audit/chancellor/defer",
                body={
                    "item_id": item_id,
                    "duration": duration,
                    "note": note,
                    "clear": clear,
                    "fingerprint": fingerprint,
                },
            )
        ).json()


# ── CLI Parsers & Handlers (mounted in cli.py) ───────────────────────────────


def register_cli_parsers(sub: argparse._SubParsersAction[Any]) -> None:
    """Register ``rankings``, ``eval-bot``, and ``chancellor`` subcommands on the CLI parser."""
    rk = sub.add_parser(
        "rankings",
        help="Unified task_type x severity economic and accuracy rankings over pack lifecycle telemetry",
    )
    rk.add_argument(
        "--by",
        choices=GROUP_BY_MODES,
        default="task_severity",
        help="Grouping axis: task_severity (default), task, severity, or subclass_severity",
    )
    rk.add_argument("--task-type", default="", help="Filter by task_type (bug_security, architecture, module_cycle, cortex_dedupe)")
    rk.add_argument("--subclass", default="", help="Filter by bug_security sub-class family (concurrency_async, boundary_validation, resource_lifecycle, test_repair, general)")
    rk.add_argument("--severity", default="", help="Filter by severity tier (LOW, MEDIUM, HIGH)")
    rk.add_argument("--min-sample", type=int, default=1, help="Minimum lifecycle records per model cell (default: 1)")
    rk.add_argument("--since", default="", help="Include records at or after ISO date/timestamp")
    rk.add_argument("--until", default="", help="Include records before ISO date/timestamp")
    rk.add_argument("--json", action="store_true", help="Print rankings as JSON")

    eb = sub.add_parser(
        "eval-bot",
        help="Strict-Weismann advisory routing evaluator; writes only to eval_proposals.json (--dry-run prices it)",
    )
    eb.add_argument("--dry-run", action="store_true", help="Price the run and compute proposals without writing")
    eb.add_argument("--use-llm", action="store_true", help="Include optional LLM narrative synthesis cost estimate")
    eb.add_argument(
        "--record-run",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Record run outcome to standing_agents when active (default: enabled on non-dry-run)",
    )
    eb.add_argument("--json", action="store_true", help="Print proposals and cost estimate as JSON")

    ch = sub.add_parser(
        "chancellor",
        help="Leverage-prioritized human decision digest and 'Decide later' deferrals (--dry-run prices it)",
    )
    ch.add_argument("--include-deferred", action="store_true", help="Include active deferred cards in the digest")
    ch.add_argument("--dry-run", action="store_true", help="Estimate prescreen + counsel USD cost without calling models")
    ch.add_argument("--llm", action="store_true", help="Enable paid LLM counsel synthesis (ignored with --dry-run)")
    ch.add_argument(
        "--record-run",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Record run outcome to standing_agents when active (default: enabled on non-dry-run)",
    )
    ch.add_argument("--limit", type=int, default=25, help="Maximum decision cards to display (default: 25)")
    ch.add_argument("--json", action="store_true", help="Print output as JSON")

    ch_sub = ch.add_subparsers(dest="chancellor_command", required=False)

    ch_dig = ch_sub.add_parser("digest", help="Show the Chancellor human decision digest (default action)")
    ch_dig.add_argument("--include-deferred", action="store_true", default=argparse.SUPPRESS,
                        help="Include active deferred cards")
    ch_dig.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                        help="Estimate USD cost without calling models")
    ch_dig.add_argument("--llm", action="store_true", default=argparse.SUPPRESS,
                        help="Enable paid LLM counsel synthesis")
    ch_dig.add_argument(
        "--record-run",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="Record run outcome to standing_agents when active",
    )
    ch_dig.add_argument("--limit", type=int, default=argparse.SUPPRESS,
                        help="Maximum decision cards to display")
    ch_dig.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print digest as JSON")

    ch_def = ch_sub.add_parser("defer", help="Snooze a Chancellor card ('Decide later') for a preset duration")
    ch_def.add_argument("item_id", help="Canonical Chancellor item ID (pr:, adr:, harness:, approval:, eval:, or pack:)")
    ch_def.add_argument(
        "--for",
        dest="for_duration",
        choices=tuple(PRESET_DAYS.keys()),
        default="7d",
        help="Snooze duration: 3d, 7d (default), 14d, or until-change",
    )
    ch_def.add_argument("--note", default="", help="Optional reason for deferring")
    ch_def.add_argument(
        "--fingerprint",
        default="",
        help="Optional JSON object snapshot for until-change / smart auto-wake (defaults to live card snapshot)",
    )
    ch_def.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print deferral record as JSON")

    ch_und = ch_sub.add_parser("undefer", help="Clear an active deferral so a Chancellor card resurfaces")
    ch_und.add_argument("item_id", help="Canonical Chancellor item ID to clear")
    ch_und.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print result as JSON")
    _add_reject_parsers(ch_sub)


def _add_reject_parsers(ch_sub: argparse._SubParsersAction[Any]) -> None:
    rej = ch_sub.add_parser("reject", help="Turn an eval-bot routing proposal down; it returns only on new evidence")
    rej.add_argument("item_id", help="The proposal's card or own ID (eval:ep-… or ep-…)")
    rej.add_argument("--why", required=True, help="The reason, 20 characters or more")
    rej.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print the decision as JSON")
    reo = ch_sub.add_parser("reopen", help="Take back the rejection of an eval-bot routing proposal")
    reo.add_argument("item_id", help="The proposal's card or own ID (eval:ep-… or ep-…)")
    reo.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print the decision as JSON")


def _print_rankings(report: Mapping[str, Any]) -> None:
    summary = report.get("summary") or {}
    groups = report.get("groups") or []
    print(
        f"Rankings ({report.get('by', 'task_severity')}): "
        f"{summary.get('total_groups', 0)} group(s), {summary.get('total_records', 0)} record(s), "
        f"${float(summary.get('total_lifecycle_usd') or 0.0):.4f} lifecycle USD"
    )
    for group in groups:
        print(f"\n[{group.get('key')}]")
        for row in group.get("ranked_models") or []:
            upr = row.get("usd_per_resolved")
            upr_txt = f"${upr:.4f}/res" if isinstance(upr, (int, float)) else "n/a"
            trip = " [TRIPPED]" if row.get("circuit_tripped") else ""
            print(
                f"  #{row.get('rank')} {row.get('model')} ({row.get('agent')}) "
                f"n={row.get('n_total')} res={row.get('n_resolved')} ({float(row.get('resolve_rate') or 0.0):.1%}) "
                f"{upr_txt} [{row.get('confidence')}]{'' if row.get('accuracy_proven') else ' [accuracy not proven]'}{trip}"
            )


def _print_eval_bot(payload: Mapping[str, Any]) -> None:
    cost = payload.get("cost_estimate") or {}
    est_usd = float(cost.get("estimated_usd") or 0.0)
    mode = "DRY-RUN" if payload.get("dry_run") else "RUN"
    print(
        f"eval-bot [{mode}] mode={cost.get('mode', 'deterministic')} "
        f"estimated_usd=${est_usd:.6f} proposals={payload.get('proposal_count', 0)}"
    )
    for prop in payload.get("proposals") or []:
        said = " (rejected)" if prop.get("status") == "rejected" else ""
        print(f"  - [{prop.get('kind')}] {prop.get('proposal_id')}: {prop.get('summary')}{said}")


def _print_chancellor_digest(digest: Mapping[str, Any]) -> None:
    cost = digest.get("cost_estimate") or {}
    cards = digest.get("cards") or []
    mode = "DRY-RUN" if digest.get("dry_run") else "DIGEST"
    print(
        f"Chancellor [{mode}] cards={len(cards)} deferred={digest.get('deferred_count', 0)} "
        f"estimated_usd=${float(cost.get('total_usd') or 0.0):.6f} "
        f"(prescreen={digest.get('prescreen_model')}, counsel={digest.get('counsel_model')})"
    )
    for card in cards:
        tag = " [DEFERRED]" if card.get("deferred") else ""
        print(f"  - ({card.get('feed')}) {card.get('item_id')}: {card.get('title')}{tag}")
    if more := (digest.get("not_listed") or {}).get("pack_decisions"):
        from auditor.work import decision_page
        from conductor.publish import public_base_url

        print(f"  + {more} more pack(s) wait for your decision: {decision_page(public_base_url())}")
    for feed in digest.get("unread_feeds") or []:
        missed = ", ".join(feed.get("missed") or [])
        print(f"  ! {feed.get('feed')} {'read only in part' if feed.get('partial') else 'UNREAD'}: "
              f"{feed.get('reason')}{f' [{missed}]' if missed else ''}")


def run_cli(args: argparse.Namespace, output_dir: str | Path) -> None:
    """Execute ``rankings``, ``eval-bot``, or ``chancellor`` CLI subcommands."""
    as_json = bool(getattr(args, "json", False))
    try:
        if args.command == "rankings":
            report = get_rankings(
                output_dir,
                by=args.by,
                task_type=args.task_type,
                subclass=getattr(args, "subclass", ""),
                severity=args.severity,
                min_sample=args.min_sample,
                since=args.since,
                until=args.until,
            )
            if as_json:
                print(json.dumps(report, indent=2))
            else:
                _print_rankings(report)
            return

        if args.command == "eval-bot":
            is_dry = bool(args.dry_run)
            payload = run_eval_bot_surface(
                output_dir,
                dry_run=is_dry,
                use_llm=bool(args.use_llm),
                record_run=bool(getattr(args, "record_run", True)) and not is_dry,
            )
            if as_json:
                print(json.dumps(payload, indent=2))
            else:
                _print_eval_bot(payload)
            return

        if args.command == "chancellor":
            subcmd = getattr(args, "chancellor_command", None) or "digest"
            if subcmd == "defer":
                raw_fp = str(getattr(args, "fingerprint", "") or "").strip()
                parsed_fp: dict[str, Any] | None = None
                if raw_fp:
                    loaded_fp = json.loads(raw_fp)
                    if not isinstance(loaded_fp, dict):
                        raise ValueError("--fingerprint must be a JSON object")
                    parsed_fp = loaded_fp
                result = apply_chancellor_deferral(
                    output_dir,
                    item_id=args.item_id,
                    duration=args.for_duration,
                    note=args.note,
                    clear=False,
                    fingerprint=parsed_fp,
                    patient=True,
                )
                if as_json:
                    print(json.dumps(result, indent=2))
                else:
                    rec = result.get("record") or {}
                    print(f"Deferred {result['item_id']} ({rec.get('duration')}, until={rec.get('until') or 'change'})")
                    if result.get("warning"):
                        print(f"  {result['warning']}")
                return
            if subcmd == "undefer":
                result = apply_chancellor_deferral(output_dir, item_id=args.item_id, clear=True)
                if as_json:
                    print(json.dumps(result, indent=2))
                else:
                    status = "Cleared deferral for" if result.get("cleared") else "No active deferral found for"
                    print(f"{status} {result['item_id']}")
                return
            if subcmd in {"reject", "reopen"}:
                row = decide_eval_proposal(output_dir, item_id=args.item_id, reason=getattr(args, "why", ""),
                                           reopen=subcmd == "reopen", recorded_by="cli")
                print(json.dumps(row, indent=2) if as_json else f"{row['decision']}: {row['proposal_id']}")
                return
            is_dry = bool(getattr(args, "dry_run", False))
            digest = get_chancellor_digest(
                output_dir,
                include_deferred=bool(getattr(args, "include_deferred", False)),
                limit=int(getattr(args, "limit", 25)),
                dry_run=is_dry,
                llm=bool(getattr(args, "llm", False)),
                persist=not is_dry,
                patient=True,
                record_run=bool(getattr(args, "record_run", True)) and not is_dry,
            )
            if as_json:
                print(json.dumps(digest, indent=2))
            else:
                _print_chancellor_digest(digest)
            return
    except (ValueError, StandingAgentRefusedError) as exc:
        raise SystemExit(str(exc)) from exc


def main(argv: Sequence[str] | None = None) -> int:
    """Module CLI entrypoint for scheduled governance sweepers (e.g. ``dependency-sweep``)."""
    parser = argparse.ArgumentParser(prog="python -m auditor.governance_surfaces")
    sub = parser.add_subparsers(dest="subcommand", required=True)
    dep = sub.add_parser(
        "dependency-sweep",
        help="Run one deterministic ($0) pass releasing blocked-by-dev and waiting-for-pr PRs",
    )
    dep.add_argument("--dry-run", action="store_true", help="List parked PRs without releasing or recording")
    dep.add_argument(
        "--record-run",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Record run outcome to dependency-sweeper standing agent when active",
    )
    dep.add_argument("--json", action="store_true", help="Print report as JSON")
    dep.add_argument("--output-dir", default="", help="Override output directory (default: AI_AUDIT_OUTPUT_DIR or reports)")
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    out_dir = parsed.output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR", "reports")
    try:
        report = run_dependency_sweeper(
            out_dir,
            dry_run=bool(parsed.dry_run),
            record_run=bool(parsed.record_run) and not bool(parsed.dry_run),
        )
    except (ValueError, StandingAgentRefusedError) as exc:
        raise SystemExit(str(exc)) from exc
    if parsed.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"dependency-sweeper [{'DRY-RUN' if report.get('dry_run') else 'RUN'}] "
            f"released={report.get('released_count', 0)} cost_usd=$0.00"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
