"""Strict-Weismann introspective advisor (``eval_bot``) for routing proposals (#2268, Epic #2260).

Evaluates unified ``task_type x severity`` lifecycle rankings (:mod:`auditor.rankings`), current
routing germline configuration (``config/routing.yaml`` when present, else ``config/models.yaml``
+ ``config/comparisons.yaml``), and circuit breaker state (``<output_dir>/routing_circuit.json``)
to emit concrete, evidence-backed advisory proposals into ``<output_dir>/eval_proposals.json``.

**Strict Weismann Barrier.** This somatic advisor NEVER writes to ``config/`` or any YAML germline
file. Every proposal includes a human-reviewable ``proposed_yaml_snippet`` targeting
``config/routing.yaml``, persisted strictly under ``<output_dir>/eval_proposals.json`` via
:func:`auditor.fsutil.atomic_write_text` for Chancellor Feed 5 consumption.

**Rejections are remembered.** A proposal's id is the same on every run, so one a person turned down would come back
with the next. :func:`reject` appends the person's reason to ``<output_dir>/eval_proposal_decisions.jsonl`` with the
evidence it was decided on (:func:`_basis`), and :func:`with_decisions` marks the proposal ``rejected`` wherever
proposals are read. It returns by itself only on new evidence (:func:`_new_evidence`), saying what changed, or when a
person reopens it. There is no "approve": the reviewed PR to ``config/routing.yaml`` is the approval.

**A share snippet is the whole cell.** Applying it replaces the cell's ``regular_share``, so it is the cell's current
arms with share moved between the two models the proposal compares (:func:`_move_share`). The arms it was made from are
kept in ``replaces``: once the cell differs, or for a proposal stored without them, :func:`with_decisions` marks it
``superseded`` and it isn't offered. The next run makes it again from the cell as it is then.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from auditor import accuracy_bar, model_registry, rankings, risk, task_routing
from auditor.contracts import utc_now_iso
from auditor.fsutil import append_line, atomic_write_text
from auditor.profile import REPO_ROOT
from auditor.yamlio import safe_load

logger = logging.getLogger(__name__)

PROPOSALS_FILENAME = "eval_proposals.json"
DECISIONS_FILENAME = "eval_proposal_decisions.jsonl"
MIN_REASON_CHARS = 20
# A rejected proposal returns once its sample is this many times the one it was rejected on.
RETURN_SAMPLE_FACTOR = 2
TARGET_ROUTING_FILE = "config/routing.yaml"
PROPOSAL_KINDS: tuple[str, ...] = (
    "promote_to_regular_share",
    "rebalance_regular_share",
    "promote_subclass_share",
    "rebalance_subclass_share",
    "investigate_circuit_trip",
    "seed_proving_ground",
)

# Evidence thresholds for deterministic proposals.
MIN_PROMOTE_N = rankings.MIN_CONFIDENT_N
# A pack a lower model fails is raised to HIGH (auditor/pre_escalation.py), so its cost ends there.
ESCALATION_SEVERITY = "HIGH"
REBALANCE_COST_MULTIPLIER = 2.0
SHARE_KINDS = ("promote_to_regular_share", "rebalance_regular_share")
SUBCLASS_SHARE_KINDS = ("promote_subclass_share", "rebalance_subclass_share")
ALL_SHARE_KINDS = (*SHARE_KINDS, *SUBCLASS_SHARE_KINDS)
# What the dearer model keeps of its own share.
PROMOTE_KEEPS = 0.5
REBALANCE_KEEPS = 0.2
CLEANUP_OVERHEAD_THRESHOLD = 0.40
DEFAULT_LLM_MODEL = "claude-sonnet-5-6"
DEFAULT_LLM_INPUT_TOKENS = 8_000
DEFAULT_LLM_OUTPUT_TOKENS = 1_500


class WeismannBarrierError(PermissionError):
    """Raised when eval_bot is asked to write outside ``<output_dir>`` or inside ``config/``."""


@dataclass(frozen=True)
class EvalProposal:
    """One evidence-backed advisory routing proposal (never auto-applied)."""

    proposal_id: str
    created_at: str
    kind: str
    task_type: str
    severity: str
    target_file: str
    summary: str
    rationale: str
    evidence: dict[str, Any]
    proposed_yaml_snippet: str
    # The cell's regular_share arms the snippet was made from; empty when it changes no regular_share.
    replaces: list[dict[str, Any]] = field(default_factory=list)
    weismann_compliant: bool = True


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _assert_weismann_output_path(
    output_path: Path,
    *,
    output_dir: Path,
    config_dir: Path | None = None,
) -> Path:
    """Enforce the Strict Weismann Barrier: eval_bot may ONLY write JSON inside ``output_dir``."""
    resolved_out = output_path.resolve()
    resolved_dir = output_dir.resolve()
    repo_config = (REPO_ROOT / "config").resolve()

    if _is_within(resolved_out, repo_config):
        raise WeismannBarrierError(
            f"Weismann barrier violation: eval_bot cannot write inside germline config directory ({resolved_out})"
        )
    if config_dir is not None and _is_within(resolved_out, config_dir.resolve()):
        raise WeismannBarrierError(
            f"Weismann barrier violation: eval_bot cannot write inside config_dir ({resolved_out})"
        )
    if resolved_out.suffix.lower() in (".yaml", ".yml"):
        raise WeismannBarrierError(
            f"Weismann barrier violation: eval_bot cannot write YAML germline files ({resolved_out})"
        )
    if not _is_within(resolved_out, resolved_dir):
        raise WeismannBarrierError(
            f"Weismann barrier violation: output path {resolved_out} must stay inside output_dir {resolved_dir}"
        )
    if "config" in resolved_out.relative_to(resolved_dir).parts:
        raise WeismannBarrierError(
            f"Weismann barrier violation: eval_bot refuses config path ({resolved_out})"
        )
    return resolved_out


def _proposal_id(kind: str, task_type: str, severity: str, *subjects: str) -> str:
    payload = "|".join([kind, task_type, severity, *(s.strip() for s in subjects if s)])
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return f"ep-{digest}"


def _canonical_model_id(raw: str) -> str:
    """Normalize provider-prefixed model strings (e.g. ``openrouter/openai/gpt-5.6-luna`` -> ``gpt-5.6-luna``)."""
    text = str(raw or "").strip()
    if "/" in text:
        return text.rsplit("/", 1)[-1]
    return text


def _extract_model_list(raw: Any) -> list[str]:
    models: list[str] = []
    if isinstance(raw, str) and raw.strip():
        models.append(_canonical_model_id(raw))
    elif isinstance(raw, dict):
        if isinstance(raw.get("model"), str) and raw["model"].strip():
            models.append(_canonical_model_id(raw["model"]))
        else:
            for k, v in raw.items():
                if isinstance(k, str) and k.strip() and v is not False:
                    models.append(_canonical_model_id(k))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                models.append(_canonical_model_id(item))
            elif isinstance(item, dict) and not item.get("stop"):
                m = item.get("model") or item.get("name")
                if isinstance(m, str) and m.strip():
                    models.append(_canonical_model_id(m))
    return list(dict.fromkeys(models))


def _load_yaml_file(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, ValueError) as exc:
        logger.warning("eval_bot: skip unreadable YAML %s: %s", path, exc)
        return None


def _routing_tasks(config_dir: Path) -> Mapping[Any, Any]:
    raw = _load_yaml_file(config_dir / "routing.yaml")
    if not isinstance(raw, dict):
        return {}
    # Support structured containers (`routes`, `cells`, `tasks`) or top-level task_type mappings.
    container = raw.get("routes") or raw.get("cells") or raw.get("tasks") or raw
    return container if isinstance(container, dict) else {}


def _regular_arms(raw: Any) -> list[dict[str, Any]]:
    """A cell's ``regular_share`` arms, a stopped one included, as JSON keeps them; none when one of them has no share
    of its own, as no share can then be moved."""
    arms: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        share = item.get("share_pct") if isinstance(item, dict) else None
        if not isinstance(share, (int, float)) or isinstance(share, bool) or not item.get("model"):
            return []
        arm = {"agent": item.get("agent") or _agent_for_model(str(item["model"])), **item}
        arms.append({k: v.isoformat() if isinstance(v, date) else v for k, v in arm.items() if v is not None})
    return arms


def _load_cell_arms(config_dir: Path) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The current ``regular_share`` arms per ``(task_type, severity)`` cell of ``config/routing.yaml`` (read-only)."""
    cells: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, val in _routing_tasks(config_dir).items():
        task, sep, sev = str(key).strip().partition("|")
        if not isinstance(val, dict) or not (sep or task.lower() in rankings.TASK_TYPES):
            continue
        for sev_key, cell in [(sev, val)] if sep else val.items():
            if not sep and str(sev_key).strip() == "subclasses":
                continue
            if isinstance(cell, dict):
                cells[(rankings.classify_task_type(task_type=task), rankings.classify_severity(sev_key))] = _regular_arms(
                    cell.get("regular_share") or cell.get("primary"))
    return cells


def _load_subclass_arms(config_dir: Path) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Current ``regular_share`` arms per explicitly configured ``(subclass, severity)`` under ``tasks.bug_security.subclasses``."""
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    bs = _routing_tasks(config_dir).get("bug_security")
    if not isinstance(bs, Mapping):
        return out
    subs = bs.get("subclasses")
    if not isinstance(subs, Mapping):
        return out
    for sub_raw, sub_tiers in subs.items():
        sub = str(sub_raw).strip().lower()
        if sub not in risk.BUG_SECURITY_SUBCLASSES or not isinstance(sub_tiers, Mapping):
            continue
        for sev_key, cell in sub_tiers.items():
            if isinstance(cell, Mapping):
                out[(sub, rankings.classify_severity(sev_key))] = _regular_arms(
                    cell.get("regular_share") or cell.get("primary")
                )
    return out


def _load_bug_security_cell_templates(config_dir: Path) -> dict[str, dict[str, Any]]:
    """Read-only template metadata (``standby_pct``, ``standby``) per ``bug_security`` tier for seeding new subclass cells."""
    out: dict[str, dict[str, Any]] = {}
    bs = _routing_tasks(config_dir).get("bug_security")
    if not isinstance(bs, Mapping):
        return out
    for sev_key, cell in bs.items():
        if str(sev_key).strip() == "subclasses" or not isinstance(cell, Mapping):
            continue
        sev = rankings.classify_severity(sev_key)
        raw_spct = cell.get("standby_pct")
        spct = float(raw_spct) if isinstance(raw_spct, (int, float)) and not isinstance(raw_spct, bool) else 0.0
        standby_arms: list[dict[str, Any]] = []
        raw_standby = cell.get("standby")
        for item in raw_standby if isinstance(raw_standby, list) else ():
            if isinstance(item, Mapping) and item.get("model"):
                arm = {"agent": item.get("agent") or _agent_for_model(str(item["model"])), **item}
                standby_arms.append({k: v.isoformat() if isinstance(v, date) else v for k, v in arm.items() if v is not None})
        out[sev] = {
            "standby_pct": int(spct) if spct.is_integer() else spct,
            "standby": standby_arms,
        }
    return out


def _load_subclass_routing_state(
    config_dir: Path,
    base_cells: Mapping[tuple[str, str], dict[str, list[str]]],
) -> dict[tuple[str, str], dict[str, list[str]]]:
    """Effective ``regular_share`` and ``standby`` model lists per ``(subclass, severity)`` (falling back to parent ``bug_security``)."""
    out: dict[tuple[str, str], dict[str, list[str]]] = {}
    for sub in risk.BUG_SECURITY_SUBCLASSES:
        for sev in rankings.SEVERITY_TIERS:
            parent = base_cells.get(("bug_security", sev)) or {"regular_share": [], "standby": []}
            out[(sub, sev)] = {
                "regular_share": list(parent.get("regular_share") or []),
                "standby": list(parent.get("standby") or []),
            }
    bs = _routing_tasks(config_dir).get("bug_security")
    subs = bs.get("subclasses") if isinstance(bs, Mapping) else None
    if isinstance(subs, Mapping):
        for sub_raw, sub_tiers in subs.items():
            sub_name = str(sub_raw).strip().lower()
            if sub_name not in risk.BUG_SECURITY_SUBCLASSES or not isinstance(sub_tiers, Mapping):
                continue
            for sev_key, sev_val in sub_tiers.items():
                if not isinstance(sev_val, Mapping):
                    continue
                sev = rankings.classify_severity(sev_key)
                reg = _extract_model_list(sev_val.get("regular_share") or sev_val.get("primary"))
                standby = (
                    _extract_model_list(sev_val.get("standby"))
                    + _extract_model_list(sev_val.get("trial"))
                    + _extract_model_list(sev_val.get("proving_ground"))
                )
                out[(sub_name, sev)] = {
                    "regular_share": list(dict.fromkeys(reg)),
                    "standby": list(dict.fromkeys(standby)),
                }
    return out


def _last_resort_models(config_dir: Path) -> set[str]:
    """The models ``config/routing.yaml`` keeps to HIGH packs: its loader refuses one as an arm of a lower tier."""
    raw = _load_yaml_file(config_dir / "routing.yaml")
    return set(_extract_model_list(raw.get("last_resort"))) if isinstance(raw, dict) else set()


def _arm_of(arms: list[dict[str, Any]], row: Mapping[str, Any]) -> dict[str, Any] | None:
    """The arm of *row*'s model: one that isn't stopped, and its own agent's, where there is a choice."""
    same = [a for a in arms if _canonical_model_id(a["model"]) == _canonical_model_id(row["model"])]
    return min(same, key=lambda a: ("stop" in a, a["agent"] != row["agent"]), default=None)


def _move_share(arms: list[dict[str, Any]], giver: Mapping[str, Any], taker: Mapping[str, Any], *,
                keeps: float) -> tuple[list[dict[str, Any]], float]:
    """*arms* with all but *keeps* of *giver*'s share moved to *taker*, and the points moved. Every other arm, and the
    total, stay as they are. No arms when *giver* has none here."""
    out = [dict(a) for a in arms]
    source = _arm_of(out, giver)
    if source is None:
        return [], 0.0
    left = round(source["share_pct"] * keeps, 4)
    moved = round(source["share_pct"] - left, 4)
    target = _arm_of(out, taker)
    if target is None:
        target = {"agent": taker["agent"], "model": taker["model"], "share_pct": 0}
        out.append(target)
    target.pop("stop", None)  # it is given packs again
    source["share_pct"] = left
    target["share_pct"] = round(target["share_pct"] + moved, 4)
    for arm in (source, target):
        if float(arm["share_pct"]).is_integer():
            arm["share_pct"] = int(arm["share_pct"])
    return out, moved


def _load_routing_state(config_dir: Path) -> dict[tuple[str, str], dict[str, list[str]]]:
    """Read current routing assignments per ``(task_type, severity)`` cell (read-only).

    Prefers ``config/routing.yaml`` when present; otherwise synthesizes the active cell routing
    from ``config/models.yaml`` (``pack_loop_tiers``) and ``config/comparisons.yaml``.
    """
    cells: dict[tuple[str, str], dict[str, list[str]]] = {}

    for key, val in _routing_tasks(config_dir).items():
        if not isinstance(val, dict):
            continue
        if "|" in str(key):
            t_part, _, s_part = str(key).partition("|")
            t_norm = rankings.classify_task_type(task_type=t_part)
            s_norm = rankings.classify_severity(s_part)
            cells[(t_norm, s_norm)] = {
                "regular_share": _extract_model_list(val.get("regular_share") or val.get("primary")),
                "standby": _extract_model_list(
                    val.get("standby") or val.get("trial") or val.get("proving_ground")
                ),
            }
        elif str(key).strip().lower() in rankings.TASK_TYPES:
            t_norm = str(key).strip().lower()
            for sev_key, sev_val in val.items():
                if str(sev_key).strip() == "subclasses" or not isinstance(sev_val, dict):
                    continue
                s_norm = rankings.classify_severity(sev_key)
                reg = _extract_model_list(sev_val.get("regular_share") or sev_val.get("primary"))
                standby = _extract_model_list(sev_val.get("standby")) + _extract_model_list(
                    sev_val.get("trial")
                ) + _extract_model_list(sev_val.get("proving_ground"))
                cells[(t_norm, s_norm)] = {
                    "regular_share": list(dict.fromkeys(reg)),
                    "standby": list(dict.fromkeys(standby)),
                }
    if cells:
        return cells

    # Fallback: derive tier baselines from config/models.yaml + active arms from config/comparisons.yaml.
    models_cfg = _load_yaml_file(config_dir / "models.yaml")
    tier_defaults: dict[str, str] = {}
    if isinstance(models_cfg, dict) and isinstance(models_cfg.get("pack_loop_tiers"), dict):
        for tier, mod in models_cfg["pack_loop_tiers"].items():
            if isinstance(mod, str) and mod.strip():
                tier_defaults[rankings.classify_severity(tier)] = _canonical_model_id(mod)
    else:
        tier_defaults = {
            rankings.classify_severity(t): _canonical_model_id(m)
            for t, m in model_registry.REGISTRY.pack_loop_tiers.items()
        }

    comp_cfg = _load_yaml_file(config_dir / "comparisons.yaml")
    tier_regular: dict[str, list[str]] = {t: [m] for t, m in tier_defaults.items()}
    tier_standby: dict[str, list[str]] = {t: [] for t in rankings.SEVERITY_TIERS}
    if isinstance(comp_cfg, dict) and isinstance(comp_cfg.get("comparisons"), list):
        for comp in comp_cfg["comparisons"]:
            if not isinstance(comp, dict):
                continue
            tier = rankings.classify_severity(comp.get("tier") or "")
            is_sample = bool(comp.get("sample"))
            for arm in comp.get("arms") or []:
                if not isinstance(arm, dict) or arm.get("stop"):
                    continue
                mod = _canonical_model_id(str(arm.get("model") or ""))
                if not mod:
                    continue
                share = arm.get("share_pct")
                if not is_sample and isinstance(share, (int, float)) and float(share) >= 20.0:
                    if mod not in tier_regular.setdefault(tier, []):
                        tier_regular[tier].append(mod)
                    if mod in tier_standby.get(tier, []):
                        tier_standby[tier].remove(mod)
                elif mod not in tier_regular.get(tier, []) and mod not in tier_standby.setdefault(tier, []):
                    tier_standby[tier].append(mod)

    for task_type in rankings.TASK_TYPES:
        for severity in rankings.SEVERITY_TIERS:
            cells[(task_type, severity)] = {
                "regular_share": list(tier_regular.get(severity, [])),
                "standby": list(tier_standby.get(severity, [])),
            }
    return cells


def _model_unit_price(model: str) -> float | None:
    """Blended list price (1M input + 1M output USD) from :mod:`auditor.model_registry`, or None."""
    rates = model_registry.REGISTRY.prices.get(_canonical_model_id(model))
    if not rates:
        return None
    return round(rates[0] + rates[1], 6)


def _listed_candidate_models() -> list[tuple[str, str, float]]:
    """Listed models from ``model_registry.REGISTRY`` as ``(model, agent, unit_price)``, sorted cheapest first."""
    candidates: list[tuple[str, str, float]] = []
    seen: set[str] = set()
    for _name, agent, _line in model_registry.REGISTRY.listed_models:
        _tool, _, model_part = agent.partition(":")
        # Normalize claude dotted versions (e.g. claude-haiku-5.5 -> claude-haiku-5-5) against registry prices.
        mod = model_part if model_part in model_registry.REGISTRY.prices else model_part.replace(".", "-")
        if mod in seen or mod not in model_registry.REGISTRY.prices:
            continue
        seen.add(mod)
        price = _model_unit_price(mod)
        if price is not None:
            candidates.append((mod, agent, price))
    candidates.sort(key=lambda entry: (entry[2], entry[0]))
    return candidates


def _agent_for_model(model: str) -> str:
    """Resolve canonical agent id for *model* from ``model_registry`` or default ``fix-loop:<model>``."""
    canon = _canonical_model_id(model)
    for mod, agent, _price in _listed_candidate_models():
        if mod == canon:
            return agent
    return f"fix-loop:{canon}"


def _yaml_snippet(doc: dict[str, Any]) -> str:
    return yaml.safe_dump(doc, sort_keys=False).strip()


def estimate_eval_cost(
    *,
    use_llm: bool = False,
    model: str = DEFAULT_LLM_MODEL,
    input_tokens: int = DEFAULT_LLM_INPUT_TOKENS,
    output_tokens: int = DEFAULT_LLM_OUTPUT_TOKENS,
) -> dict[str, Any]:
    """Estimate USD spend for an eval_bot run.

    Deterministic mode (``use_llm=False``, the default) spends ``$0.00``. When ``use_llm=True``
    is requested for optional narrative synthesis, token cost is computed from
    ``auditor.model_registry.REGISTRY.prices``.
    """
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("input_tokens and output_tokens must be >= 0")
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
    usd = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
    return {
        "mode": "llm_synthesis",
        "use_llm": True,
        "model": canon,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "input_rate_per_1m": in_rate,
        "output_rate_per_1m": out_rate,
        "estimated_usd": round(usd, 6),
    }


def _usd_to_finish(row: Mapping[str, Any], escalation_usd: float | None) -> float | None:
    """What a pack given to *row*'s model costs until it is resolved, a failed try's escalation included: the cost of
    one try, plus *escalation_usd* (what a resolve costs one tier up) for the share it fails. A correct verdict
    (``wontfix``) ends the pack, so it isn't a failure. A try is priced over the API-billed packs alone: plan-billed
    ones count in the rates but carry no cost. Its own cost per resolve when no escalation price is known."""
    upr = row["usd_per_resolved"]
    if upr is None:
        return None
    if escalation_usd is None:
        return float(upr)
    usd_per_try = float(row["total_lifecycle_usd"]) / (row["n_total"] - row.get("n_plan", 0))
    return round(usd_per_try + (1.0 - float(row["success_rate"])) * escalation_usd, 4)


def _escalation_prices(groups: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """By task type, the cheapest proven cost per resolve at the tier a failed pack is raised to."""
    prices: dict[str, float] = {}
    for group in groups:
        if group.get("severity") != ESCALATION_SEVERITY or not group.get("task_type"):
            continue
        usable = [float(r["usd_per_resolved"]) for r in group.get("ranked_models") or []
                  if r["accuracy_proven"] and not r["circuit_tripped"] and r["usd_per_resolved"] is not None]
        if usable:
            prices[str(group["task_type"])] = min(usable)
    return prices


def _build_proposals(
    rank_report: dict[str, Any],
    routing_cells: dict[tuple[str, str], dict[str, list[str]]],
    tripped_circuits: list[dict[str, Any]],
    *,
    created_at: str,
    min_confident_n: int = MIN_PROMOTE_N,
    cell_arms: Mapping[tuple[str, str], list[dict[str, Any]]],
    last_resort: Collection[str] = (),
    subclass_groups: Sequence[Mapping[str, Any]] = (),
    subclass_routing_cells: Mapping[tuple[str, str], dict[str, list[str]]] | None = None,
    subclass_arms: Mapping[tuple[str, str], list[dict[str, Any]]] | None = None,
    bug_security_templates: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[EvalProposal]:
    proposals: list[EvalProposal] = []
    seen_ids: set[str] = set()

    def _add(prop: EvalProposal) -> None:
        if prop.proposal_id not in seen_ids:
            seen_ids.add(prop.proposal_id)
            proposals.append(prop)

    def _shares(cell: tuple[str, str], giver: Mapping[str, Any], taker: Mapping[str, Any], keeps: float,
                ) -> tuple[str, str, list[dict[str, Any]]]:
        """The snippet that moves *giver*'s share to *taker* in *cell*, what it does, and the arms it replaces."""
        now = cell_arms.get(cell) or []
        arms, moved = _move_share(now, giver, taker, keeps=keeps)
        if not arms:
            return "", f" No snippet: {TARGET_ROUTING_FILE} gives {giver['model']} no share_pct in this cell.", []
        return (_yaml_snippet({"tasks": {cell[0]: {cell[1]: {"regular_share": arms}}}}),
                f" The snippet is the cell's whole regular_share: it moves {moved:g} points from "
                f"{_canonical_model_id(giver['model'])} to {_canonical_model_id(taker['model'])} and leaves the rest.", now)

    tripped_model_names = {
        _canonical_model_id(c["model"] or c["agent"] or c["key"]) for c in tripped_circuits if c
    }
    group_by_cell: dict[tuple[str, str], dict[str, Any]] = {}
    for group in rank_report.get("groups") or []:
        t = group.get("task_type")
        s = group.get("severity")
        if t and s:
            group_by_cell[(str(t), str(s))] = group
    escalation_prices = _escalation_prices(group_by_cell.values())

    # 1. Circuit trip investigations (from routing_circuit.json + rankings context).
    for trip in tripped_circuits:
        mod = _canonical_model_id(trip["model"] or trip["agent"] or trip["key"])
        t_type = trip["task_type"] or "all"
        sev = trip["severity"] or "ALL"
        matched_stats: dict[str, Any] = {}
        if t_type != "all" and sev != "ALL" and (t_type, sev) in group_by_cell:
            for row in group_by_cell[(t_type, sev)]["ranked_models"]:
                if _canonical_model_id(row["model"]) == mod or row["agent"] == trip["agent"]:
                    matched_stats = {
                        "n_total": row["n_total"],
                        "resolve_rate": row["resolve_rate"],
                        "usd_per_resolved": row["usd_per_resolved"],
                        "cleanup_overhead_ratio": row["cleanup_overhead_ratio"],
                    }
                    break
        trip_agent = trip["agent"] or _agent_for_model(mod)
        snippet = _yaml_snippet(
            {
                "tasks": {
                    t_type: {
                        sev: {
                            "quarantine": [
                                {
                                    "agent": trip_agent,
                                    "model": mod,
                                    "action": "review_before_reset",
                                    "reason": trip["reason"],
                                }
                            ]
                        }
                    }
                }
            }
        )
        _add(
            EvalProposal(
                # The circuit's key: the breaker's entries name their tier only there and in `tier`, so without it a
                # trip in another tier has the same id and a rejection of the first hides it.
                proposal_id=_proposal_id("investigate_circuit_trip", t_type, sev, mod, trip["key"]),
                created_at=created_at,
                kind="investigate_circuit_trip",
                task_type=t_type,
                severity=sev,
                target_file=TARGET_ROUTING_FILE,
                summary=f"Investigate circuit-tripped model {mod} ({t_type}/{sev}) before reset or removal",
                rationale=(
                    f"routing_circuit.json marks {mod} as tripped ({trip['key']}: {trip['reason']}). "
                    "A human reviewer should verify the root cause before resetting the circuit or removing it from routing."
                ),
                evidence={
                    "model": mod,
                    "agent": trip["agent"] or None,
                    "circuit_key": trip["key"],
                    "circuit_reason": trip["reason"],
                    "tripped_at": trip["tripped_at"] or None,
                    "consecutive_failures": trip["consecutive_failures"],
                    **matched_stats,
                },
                proposed_yaml_snippet=snippet,
            )
        )

    # 2 & 3. Promote standby/trial challengers & rebalance expensive / high-cleanup incumbents.
    for (t_type, sev), group in sorted(group_by_cell.items()):
        escalation_usd = escalation_prices.get(t_type)
        no_price_note = "" if escalation_usd is not None else (
            f" Escalations are not priced in: {t_type} has no proven {ESCALATION_SEVERITY} model to price them by.")
        ranked = [{**r, "usd_to_finish": _usd_to_finish(r, escalation_usd)} for r in group.get("ranked_models") or []]
        cell_cfg = routing_cells.get((t_type, sev)) or {"regular_share": [], "standby": []}
        regular_set = {_canonical_model_id(m) for m in cell_cfg.get("regular_share") or []}
        standby_set = {_canonical_model_id(m) for m in cell_cfg.get("standby") or []}

        regular_rows = [r for r in ranked if _canonical_model_id(r["model"]) in regular_set]
        challenger_rows = [
            r
            for r in ranked
            if _canonical_model_id(r["model"]) not in regular_set
            and (_canonical_model_id(r["model"]) in standby_set or bool(regular_set))
        ]

        high_only = set(last_resort) if sev in task_routing.BELOW_HIGH_TIERS else set()

        # 2. promote_to_regular_share
        for challenger in challenger_rows:
            c_mod = _canonical_model_id(challenger["model"])
            if (
                c_mod in high_only
                or challenger["n_total"] < min_confident_n
                or challenger["harm_events"] > 0
                or challenger["circuit_tripped"]
                or not challenger["accuracy_proven"]
                or challenger["usd_per_resolved"] is None
            ):
                continue
            beaten_incumbents = [
                inc
                for inc in regular_rows
                if inc["usd_per_resolved"] is not None
                and challenger["usd_to_finish"] < inc["usd_to_finish"]
                and accuracy_bar.not_less_accurate(challenger["resolve_rate"], inc["resolve_rate"])
            ]
            if not beaten_incumbents:
                continue
            # Compare against the most expensive beaten incumbent.
            incumbent = max(beaten_incumbents, key=lambda r: float(r["usd_to_finish"]))
            inc_mod = _canonical_model_id(incumbent["model"])
            savings_pct = round(
                (1.0 - challenger["usd_to_finish"] / incumbent["usd_to_finish"]) * 100.0, 1
            )
            snippet, change, replaces = _shares((t_type, sev), incumbent, challenger, PROMOTE_KEEPS)
            _add(
                EvalProposal(
                    # Not the incumbent: the costliest one beaten changes from run to run, and a new id would ask a
                    # rejected promotion again.
                    proposal_id=_proposal_id("promote_to_regular_share", t_type, sev, c_mod),
                    created_at=created_at,
                    kind="promote_to_regular_share",
                    task_type=t_type,
                    severity=sev,
                    target_file=TARGET_ROUTING_FILE,
                    summary=(
                        f"Promote {c_mod} to regular_share for {t_type}/{sev} "
                        f"({savings_pct}% lower cost to finish a pack than {inc_mod})"
                    ),
                    rationale=(
                        f"{c_mod} achieved {challenger['resolve_rate']:.1%} resolve rate "
                        f"(n={challenger['n_total']}, 95% CI [{challenger['resolve_ci_low']:.2f}, "
                        f"{challenger['resolve_ci_high']:.2f}]) with 0 harm events and 0 circuit trips "
                        f"at ${challenger['usd_per_resolved']:.4f}/resolved vs {inc_mod}'s "
                        f"${incumbent['usd_per_resolved']:.4f}/resolved ({incumbent['resolve_rate']:.1%})."
                        + (no_price_note or f" With failed packs escalated: ${challenger['usd_to_finish']:.4f} against "
                                            f"${incumbent['usd_to_finish']:.4f} a pack.")
                        + change
                    ),
                    evidence={
                        "challenger": {
                            "model": c_mod,
                            "agent": challenger["agent"],
                            "n_total": challenger["n_total"],
                            "resolve_rate": challenger["resolve_rate"],
                            "resolve_ci": [challenger["resolve_ci_low"], challenger["resolve_ci_high"]],
                            "usd_per_resolved": challenger["usd_per_resolved"],
                            "usd_to_finish": challenger["usd_to_finish"],
                            "cleanup_overhead_ratio": challenger["cleanup_overhead_ratio"],
                            "harm_events": challenger["harm_events"],
                        },
                        "incumbent": {
                            "model": inc_mod,
                            "agent": incumbent["agent"],
                            "n_total": incumbent["n_total"],
                            "resolve_rate": incumbent["resolve_rate"],
                            "resolve_ci": [incumbent["resolve_ci_low"], incumbent["resolve_ci_high"]],
                            "usd_per_resolved": incumbent["usd_per_resolved"],
                            "usd_to_finish": incumbent["usd_to_finish"],
                            "cleanup_overhead_ratio": incumbent["cleanup_overhead_ratio"],
                        },
                        "savings_pct": savings_pct,
                        "escalation_usd": escalation_usd,
                    },
                    proposed_yaml_snippet=snippet,
                    replaces=replaces,
                )
            )

        # 3. rebalance_regular_share
        healthy_confident = [
            r
            for r in ranked
            if _canonical_model_id(r["model"]) not in high_only
            and not r["circuit_tripped"]
            and r["harm_events"] == 0
            and r["n_total"] >= min_confident_n
            and r["accuracy_proven"]
            and r["usd_to_finish"] is not None
        ]

        for inc in regular_rows:
            if inc["n_total"] < min_confident_n or inc["usd_per_resolved"] is None:
                continue
            inc_mod = _canonical_model_id(inc["model"])
            # Only a model that costs less to the end and isn't less accurate may take the share. With none, a high
            # cleanup ratio alone says nothing: the cheapest model of a tier can spend half its cents on CI.
            better = [
                r
                for r in healthy_confident
                if _canonical_model_id(r["model"]) != inc_mod
                and r["usd_to_finish"] < inc["usd_to_finish"]
                and accuracy_bar.not_less_accurate(r["resolve_rate"], inc["resolve_rate"])
            ]
            if not better:
                continue
            best = min(better, key=lambda r: float(r["usd_to_finish"]))
            cost_ratio = round(inc["usd_to_finish"] / best["usd_to_finish"], 2) if best["usd_to_finish"] > 0.0 else None
            expensive_vs_best = cost_ratio is not None and cost_ratio >= REBALANCE_COST_MULTIPLIER
            high_cleanup = inc["cleanup_overhead_ratio"] >= CLEANUP_OVERHEAD_THRESHOLD

            if not (expensive_vs_best or high_cleanup):
                continue

            reasons: list[str] = []
            if expensive_vs_best:
                reasons.append(
                    f"{cost_ratio:.2f}x higher cost to finish a pack (${inc['usd_to_finish']:.4f}) "
                    f"than {_canonical_model_id(best['model'])} (${best['usd_to_finish']:.4f})"
                )
            if high_cleanup:
                reasons.append(
                    f"high cleanup overhead ({inc['cleanup_overhead_ratio']:.1%} of lifecycle spend "
                    f"is follow-up/CI cleanup: ${inc['cleanup_usd']:.4f} of ${inc['total_lifecycle_usd']:.4f})"
                )

            snippet, change, replaces = _shares((t_type, sev), inc, best, REBALANCE_KEEPS)
            _add(
                EvalProposal(
                    proposal_id=_proposal_id("rebalance_regular_share", t_type, sev, inc_mod),
                    created_at=created_at,
                    kind="rebalance_regular_share",
                    task_type=t_type,
                    severity=sev,
                    target_file=TARGET_ROUTING_FILE,
                    summary=f"Rebalance regular_share for {inc_mod} on {t_type}/{sev}",
                    rationale=f"At n={inc['n_total']}, {inc_mod} exhibits " + " and ".join(reasons) + "." + no_price_note
                              + change,
                    evidence={
                        "incumbent": {
                            "model": inc_mod,
                            "agent": inc["agent"],
                            "n_total": inc["n_total"],
                            "resolve_rate": inc["resolve_rate"],
                            "resolve_ci": [inc["resolve_ci_low"], inc["resolve_ci_high"]],
                            "initial_usd": inc["initial_usd"],
                            "cleanup_usd": inc["cleanup_usd"],
                            "total_lifecycle_usd": inc["total_lifecycle_usd"],
                            "usd_per_resolved": inc["usd_per_resolved"],
                            "usd_to_finish": inc["usd_to_finish"],
                            "cleanup_overhead_ratio": inc["cleanup_overhead_ratio"],
                        },
                        "best_alternative": {
                            "model": _canonical_model_id(best["model"]),
                            "usd_per_resolved": best["usd_per_resolved"],
                            "usd_to_finish": best["usd_to_finish"],
                            "resolve_rate": best["resolve_rate"],
                            "n_total": best["n_total"],
                        },
                        "cost_ratio": cost_ratio,
                        "escalation_usd": escalation_usd,
                        "high_cleanup_overhead": high_cleanup,
                    },
                    proposed_yaml_snippet=snippet,
                    replaces=replaces,
                )
            )

    # 4. seed_proving_ground: cells with 0 active standby challengers while cheaper listed models exist.
    listed_cheapest = _listed_candidate_models()
    all_cells = sorted(set(routing_cells.keys()) | set(group_by_cell.keys()))
    for t_type, sev in all_cells:
        cell_cfg = routing_cells.get((t_type, sev)) or {"regular_share": [], "standby": []}
        standby_list = [_canonical_model_id(m) for m in cell_cfg.get("standby") or []]
        if standby_list:
            continue
        regular_list = [_canonical_model_id(m) for m in cell_cfg.get("regular_share") or []]
        if not regular_list:
            continue
        inc_prices = [p for m in regular_list if (p := _model_unit_price(m)) is not None]
        if not inc_prices:
            continue
        min_inc_price = min(inc_prices)
        cheaper = [
            (mod, agent, price)
            for mod, agent, price in listed_cheapest
            if mod not in regular_list and mod not in tripped_model_names and price < min_inc_price
        ]
        if not cheaper:
            continue
        pick_mod, pick_agent, pick_price = cheaper[0]
        snippet = _yaml_snippet(
            {
                "tasks": {
                    t_type: {
                        sev: {
                            "standby": [
                                # the pool's only arm: how much goes to the pool is the cell's standby_pct
                                {"agent": pick_agent, "model": pick_mod, "share_pct": 100},
                            ]
                        }
                    }
                }
            }
        )
        _add(
            EvalProposal(
                proposal_id=_proposal_id("seed_proving_ground", t_type, sev, pick_mod),
                created_at=created_at,
                kind="seed_proving_ground",
                task_type=t_type,
                severity=sev,
                target_file=TARGET_ROUTING_FILE,
                summary=f"Seed proving ground for {t_type}/{sev} with cheaper challenger {pick_mod}",
                rationale=(
                    f"{t_type}/{sev} currently has 0 active standby challengers alongside regular_share "
                    f"({', '.join(regular_list)}; min list price ${min_inc_price:.2f}/1M in+out), "
                    f"while listed candidate {pick_mod} lists at ${pick_price:.2f}/1M."
                ),
                evidence={
                    "regular_share": regular_list,
                    "regular_min_unit_price_usd": min_inc_price,
                    "candidate_model": pick_mod,
                    "candidate_unit_price_usd": pick_price,
                    "active_standby_count": 0,
                },
                proposed_yaml_snippet=snippet,
            )
        )

    # 5 & 6. Sub-class routing proposals (tasks.bug_security.subclasses.<subclass>.<TIER>).
    # Emitted only for specialized bug_security sub-classes (or an explicitly configured general override)
    # when BOTH challenger/alternative AND beaten incumbent have n_total >= min_confident_n.
    sub_arms_map = subclass_arms or {}
    sub_cells_map = subclass_routing_cells or {}
    bs_templates = bug_security_templates or {}
    escalation_usd_bs = escalation_prices.get("bug_security")
    no_price_note_bs = "" if escalation_usd_bs is not None else (
        f" Escalations are not priced in: bug_security has no proven {ESCALATION_SEVERITY} model to price them by."
    )

    def _subclass_shares(
        sub_cls: str,
        sev: str,
        giver: Mapping[str, Any],
        taker: Mapping[str, Any],
        keeps: float,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        explicit_sub_arms = sub_arms_map.get((sub_cls, sev))
        now = list(explicit_sub_arms if explicit_sub_arms is not None else (cell_arms.get(("bug_security", sev)) or ()))
        arms, moved = _move_share(now, giver, taker, keeps=keeps)
        if not arms:
            return (
                "",
                f" No snippet: {TARGET_ROUTING_FILE} gives {giver['model']} no share_pct in bug_security/{sub_cls}/{sev}.",
                [],
            )
        if explicit_sub_arms is not None:
            cell_doc: dict[str, Any] = {"regular_share": arms}
        else:
            tmpl = bs_templates.get(sev) or {}
            standby_list = list(tmpl.get("standby") or [])
            spct = tmpl.get("standby_pct", 0) if standby_list else 0
            cell_doc = {
                "salt": f"bug-security-{sub_cls.replace('_', '-')}-{sev.lower()}-v1",
                "standby_pct": spct,
                "regular_share": arms,
                "standby": standby_list,
            }
        return (
            _yaml_snippet({"tasks": {"bug_security": {"subclasses": {sub_cls: {sev: cell_doc}}}}}),
            f" The snippet targets tasks.bug_security.subclasses.{sub_cls}.{sev}: it moves {moved:g} points from "
            f"{_canonical_model_id(giver['model'])} to {_canonical_model_id(taker['model'])} and leaves the rest.",
            now,
        )

    for sgroup in subclass_groups:
        sub_cls = str(sgroup.get("subclass") or "").strip().lower()
        sev = str(sgroup.get("severity") or "").strip().upper()
        if not sub_cls or not sev:
            continue
        if sub_cls not in risk.SPECIALIZED_BUG_SECURITY_SUBCLASSES and (sub_cls, sev) not in sub_arms_map:
            continue
        ranked = [
            {**r, "usd_to_finish": _usd_to_finish(r, escalation_usd_bs)}
            for r in sgroup.get("ranked_models") or []
        ]
        scfg = sub_cells_map.get((sub_cls, sev)) or routing_cells.get(("bug_security", sev)) or {
            "regular_share": [],
            "standby": [],
        }
        regular_set = {_canonical_model_id(m) for m in scfg.get("regular_share") or []}
        standby_set = {_canonical_model_id(m) for m in scfg.get("standby") or []}
        regular_rows = [r for r in ranked if _canonical_model_id(r["model"]) in regular_set]
        challenger_rows = [
            r
            for r in ranked
            if _canonical_model_id(r["model"]) not in regular_set
            and (_canonical_model_id(r["model"]) in standby_set or bool(regular_set))
        ]
        high_only = set(last_resort) if sev in task_routing.BELOW_HIGH_TIERS else set()

        # 5. promote_subclass_share (both challenger and beaten incumbent require n_total >= min_confident_n)
        for challenger in challenger_rows:
            c_mod = _canonical_model_id(challenger["model"])
            if (
                c_mod in high_only
                or challenger["n_total"] < min_confident_n
                or challenger["harm_events"] > 0
                or challenger["circuit_tripped"]
                or not challenger["accuracy_proven"]
                or challenger["usd_per_resolved"] is None
            ):
                continue
            beaten_incumbents = [
                inc
                for inc in regular_rows
                if inc["n_total"] >= min_confident_n
                and inc["usd_per_resolved"] is not None
                and challenger["usd_to_finish"] < inc["usd_to_finish"]
                and accuracy_bar.not_less_accurate(challenger["resolve_rate"], inc["resolve_rate"])
            ]
            if not beaten_incumbents:
                continue
            incumbent = max(beaten_incumbents, key=lambda r: float(r["usd_to_finish"]))
            inc_mod = _canonical_model_id(incumbent["model"])
            savings_pct = round(
                (1.0 - challenger["usd_to_finish"] / incumbent["usd_to_finish"]) * 100.0, 1
            )
            snippet, change, replaces = _subclass_shares(sub_cls, sev, incumbent, challenger, PROMOTE_KEEPS)
            _add(
                EvalProposal(
                    proposal_id=_proposal_id("promote_subclass_share", "bug_security", sev, sub_cls, c_mod),
                    created_at=created_at,
                    kind="promote_subclass_share",
                    task_type="bug_security",
                    severity=sev,
                    target_file=TARGET_ROUTING_FILE,
                    summary=(
                        f"Promote {c_mod} in bug_security/{sub_cls}/{sev} "
                        f"({savings_pct}% lower cost to finish a pack than {inc_mod})"
                    ),
                    rationale=(
                        f"On sub-class {sub_cls} ({sev}), {c_mod} achieved {challenger['resolve_rate']:.1%} resolve rate "
                        f"(n={challenger['n_total']}, 95% CI [{challenger['resolve_ci_low']:.2f}, "
                        f"{challenger['resolve_ci_high']:.2f}]) with 0 harm events and 0 circuit trips "
                        f"at ${challenger['usd_per_resolved']:.4f}/resolved vs {inc_mod}'s "
                        f"${incumbent['usd_per_resolved']:.4f}/resolved (n={incumbent['n_total']}, {incumbent['resolve_rate']:.1%})."
                        + (
                            no_price_note_bs
                            or f" With failed packs escalated: ${challenger['usd_to_finish']:.4f} against "
                            f"${incumbent['usd_to_finish']:.4f} a pack."
                        )
                        + change
                    ),
                    evidence={
                        "subclass": sub_cls,
                        "challenger": {
                            "model": c_mod,
                            "agent": challenger["agent"],
                            "n_total": challenger["n_total"],
                            "resolve_rate": challenger["resolve_rate"],
                            "resolve_ci": [challenger["resolve_ci_low"], challenger["resolve_ci_high"]],
                            "usd_per_resolved": challenger["usd_per_resolved"],
                            "usd_to_finish": challenger["usd_to_finish"],
                            "cleanup_overhead_ratio": challenger["cleanup_overhead_ratio"],
                            "harm_events": challenger["harm_events"],
                        },
                        "incumbent": {
                            "model": inc_mod,
                            "agent": incumbent["agent"],
                            "n_total": incumbent["n_total"],
                            "resolve_rate": incumbent["resolve_rate"],
                            "resolve_ci": [incumbent["resolve_ci_low"], incumbent["resolve_ci_high"]],
                            "usd_per_resolved": incumbent["usd_per_resolved"],
                            "usd_to_finish": incumbent["usd_to_finish"],
                            "cleanup_overhead_ratio": incumbent["cleanup_overhead_ratio"],
                        },
                        "savings_pct": savings_pct,
                        "escalation_usd": escalation_usd_bs,
                    },
                    proposed_yaml_snippet=snippet,
                    replaces=replaces,
                )
            )

        # 6. rebalance_subclass_share
        healthy_confident = [
            r
            for r in ranked
            if _canonical_model_id(r["model"]) not in high_only
            and not r["circuit_tripped"]
            and r["harm_events"] == 0
            and r["n_total"] >= min_confident_n
            and r["accuracy_proven"]
            and r["usd_to_finish"] is not None
        ]
        for inc in regular_rows:
            if inc["n_total"] < min_confident_n or inc["usd_per_resolved"] is None:
                continue
            inc_mod = _canonical_model_id(inc["model"])
            better = [
                r
                for r in healthy_confident
                if _canonical_model_id(r["model"]) != inc_mod
                and r["usd_to_finish"] < inc["usd_to_finish"]
                and accuracy_bar.not_less_accurate(r["resolve_rate"], inc["resolve_rate"])
            ]
            if not better:
                continue
            best = min(better, key=lambda r: float(r["usd_to_finish"]))
            cost_ratio = round(inc["usd_to_finish"] / best["usd_to_finish"], 2) if best["usd_to_finish"] > 0.0 else None
            expensive_vs_best = cost_ratio is not None and cost_ratio >= REBALANCE_COST_MULTIPLIER
            high_cleanup = inc["cleanup_overhead_ratio"] >= CLEANUP_OVERHEAD_THRESHOLD
            if not (expensive_vs_best or high_cleanup):
                continue
            reasons = []
            if expensive_vs_best:
                reasons.append(
                    f"{cost_ratio:.2f}x higher cost to finish a pack (${inc['usd_to_finish']:.4f}) "
                    f"than {_canonical_model_id(best['model'])} (${best['usd_to_finish']:.4f})"
                )
            if high_cleanup:
                reasons.append(
                    f"high cleanup overhead ({inc['cleanup_overhead_ratio']:.1%} of lifecycle spend "
                    f"is follow-up/CI cleanup: ${inc['cleanup_usd']:.4f} of ${inc['total_lifecycle_usd']:.4f})"
                )
            snippet, change, replaces = _subclass_shares(sub_cls, sev, inc, best, REBALANCE_KEEPS)
            _add(
                EvalProposal(
                    proposal_id=_proposal_id("rebalance_subclass_share", "bug_security", sev, sub_cls, inc_mod),
                    created_at=created_at,
                    kind="rebalance_subclass_share",
                    task_type="bug_security",
                    severity=sev,
                    target_file=TARGET_ROUTING_FILE,
                    summary=f"Rebalance regular_share for {inc_mod} on bug_security/{sub_cls}/{sev}",
                    rationale=(
                        f"On sub-class {sub_cls} ({sev}) at n={inc['n_total']}, {inc_mod} exhibits "
                        + " and ".join(reasons)
                        + "."
                        + no_price_note_bs
                        + change
                    ),
                    evidence={
                        "subclass": sub_cls,
                        "incumbent": {
                            "model": inc_mod,
                            "agent": inc["agent"],
                            "n_total": inc["n_total"],
                            "resolve_rate": inc["resolve_rate"],
                            "resolve_ci": [inc["resolve_ci_low"], inc["resolve_ci_high"]],
                            "initial_usd": inc["initial_usd"],
                            "cleanup_usd": inc["cleanup_usd"],
                            "total_lifecycle_usd": inc["total_lifecycle_usd"],
                            "usd_per_resolved": inc["usd_per_resolved"],
                            "usd_to_finish": inc["usd_to_finish"],
                            "cleanup_overhead_ratio": inc["cleanup_overhead_ratio"],
                        },
                        "best_alternative": {
                            "model": _canonical_model_id(best["model"]),
                            "usd_per_resolved": best["usd_per_resolved"],
                            "usd_to_finish": best["usd_to_finish"],
                            "resolve_rate": best["resolve_rate"],
                            "n_total": best["n_total"],
                        },
                        "cost_ratio": cost_ratio,
                        "escalation_usd": escalation_usd_bs,
                        "high_cleanup_overhead": high_cleanup,
                    },
                    proposed_yaml_snippet=snippet,
                    replaces=replaces,
                )
            )

    return proposals


def run_eval_bot(
    output_dir: str | Path,
    *,
    config_dir: str | Path | None = None,
    proposals_path: str | Path | None = None,
    dry_run: bool = False,
    use_llm: bool = False,
    llm_model: str = DEFAULT_LLM_MODEL,
    llm_input_tokens: int = DEFAULT_LLM_INPUT_TOKENS,
    llm_output_tokens: int = DEFAULT_LLM_OUTPUT_TOKENS,
    min_confident_n: int = MIN_PROMOTE_N,
    since: str = "",
    until: str = "",
) -> dict[str, Any]:
    """Run the Strict-Weismann advisory eval_bot and persist ``<output_dir>/eval_proposals.json``.

    Raises :class:`WeismannBarrierError` if *proposals_path* points outside *output_dir* or inside
    any ``config/`` directory or YAML file. With ``dry_run=True``, computes proposals and pricing
    estimates without writing any file.
    """
    out_dir = Path(output_dir)
    cfg_dir = Path(config_dir) if config_dir is not None else (REPO_ROOT / "config")
    target_path = Path(proposals_path) if proposals_path is not None else (out_dir / PROPOSALS_FILENAME)

    # Enforce Strict Weismann Barrier up-front (even in dry_run mode).
    safe_target = _assert_weismann_output_path(target_path, output_dir=out_dir, config_dir=cfg_dir)

    cost_estimate = estimate_eval_cost(
        use_llm=use_llm,
        model=llm_model,
        input_tokens=llm_input_tokens,
        output_tokens=llm_output_tokens,
    )

    created_at = utc_now_iso()
    rank_report = rankings.compute_rankings(
        out_dir,
        by="task_severity",
        min_confident_n=min_confident_n,
        since=since,
        until=until,
    )
    sub_rank_report = rankings.compute_rankings(
        out_dir,
        by="subclass_severity",
        min_confident_n=min_confident_n,
        since=since,
        until=until,
    )
    subclass_groups = [
        g
        for g in (sub_rank_report.get("groups") or [])
        if isinstance(g, Mapping) and str(g.get("subclass") or "") in risk.BUG_SECURITY_SUBCLASSES
    ]
    routing_cells = _load_routing_state(cfg_dir)
    subclass_routing_cells = _load_subclass_routing_state(cfg_dir, routing_cells)
    tripped_circuits = rankings.load_routing_circuit(out_dir)

    proposals = _build_proposals(
        rank_report,
        routing_cells,
        tripped_circuits,
        created_at=created_at,
        min_confident_n=min_confident_n,
        cell_arms=_load_cell_arms(cfg_dir),
        last_resort=_last_resort_models(cfg_dir),
        subclass_groups=subclass_groups,
        subclass_routing_cells=subclass_routing_cells,
        subclass_arms=_load_subclass_arms(cfg_dir),
        bug_security_templates=_load_bug_security_cell_templates(cfg_dir),
    )

    payload: dict[str, Any] = {
        "generated_at": created_at,
        "weismann_compliant": True,
        "target_file": TARGET_ROUTING_FILE,
        "output_path": str(safe_target),
        "dry_run": dry_run,
        "cost_estimate": cost_estimate,
        "rankings_summary": rank_report["summary"],
        "proposal_count": len(proposals),
        "proposals": with_decisions(out_dir, (asdict(p) for p in proposals), config_dir=cfg_dir),
    }

    if not dry_run:
        safe_target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(safe_target, json.dumps(payload, indent=2) + "\n")

    return payload


# ── a person's decisions ─────────────────────────────────────────────────────


def _basis(proposal: Mapping[str, Any]) -> dict[str, Any]:
    """What a decision on *proposal* rests on: ``n``, its sample, and the facts that make it another question when
    they change. Figures that move every night (rates, costs) are left out, or no rejection would last a day."""
    ev = proposal.get("evidence")
    ev = ev if isinstance(ev, Mapping) else {}
    kind = proposal.get("kind")
    if kind in ALL_SHARE_KINDS:
        is_promote = kind in ("promote_to_regular_share", "promote_subclass_share")
        side = ev.get("challenger" if is_promote else "incumbent")
        n = side.get("n_total") if isinstance(side, Mapping) else None
        basis: dict[str, Any] = {"n": n} if isinstance(n, int) else {}
        if not is_promote:  # the model that takes the share isn't in the id
            alt = ev.get("best_alternative")
            basis["best_alternative"] = alt.get("model") if isinstance(alt, Mapping) else None
        if kind in SUBCLASS_SHARE_KINDS and ev.get("subclass"):
            basis["subclass"] = str(ev["subclass"])
        return basis
    if kind == "investigate_circuit_trip":
        return {"tripped_at": ev.get("tripped_at"), "circuit_reason": ev.get("circuit_reason")}
    if kind == "seed_proving_ground":
        return {"regular_share": sorted(str(m) for m in ev.get("regular_share") or []),
                "candidate_unit_price_usd": ev.get("candidate_unit_price_usd")}
    return {}


def _new_evidence(then: Mapping[str, Any], now: Mapping[str, Any]) -> str:
    """What changed since a rejection that makes the proposal worth asking again, or ""."""
    n0, n1 = then.get("n"), now.get("n")
    if isinstance(n0, int) and isinstance(n1, int) and n1 >= max(n0, 1) * RETURN_SAMPLE_FACTOR:
        return f"its sample grew from {n0} to {n1}"
    keys = (set(now) | set(then)) - {"n"}
    changed = sorted(k for k in keys if now.get(k) != then.get(k))
    return f"changed since: {', '.join(changed)}" if changed else ""


_NAMED_PROPOSAL = re.compile(r'"proposal_id":\s*"(ep-[\w.:-]+)"')


def _last_decisions(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Each proposal's latest decision. A line that can't be read takes back what its proposal had before, where the
    line still names one: that proposal is asked again, never hidden by a decision the line may have replaced."""
    try:
        text = (Path(output_dir) / DECISIONS_FILENAME).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        logger.warning("eval_bot: unreadable decisions log: %s", exc)
        return {}
    last: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            named = _NAMED_PROPOSAL.search(line)
            if named:
                last.pop(named.group(1), None)
            logger.warning("eval_bot: an unreadable line of %s, about %s", DECISIONS_FILENAME,
                           named.group(1) if named else "no proposal it still names")
            continue
        if isinstance(row, dict) and row.get("proposal_id"):
            last[str(row["proposal_id"])] = row
    return last


def _superseded(
    proposal: Mapping[str, Any],
    cell_arms: Mapping[tuple[str, str], list[dict[str, Any]]],
    subclass_arms: Mapping[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> str:
    """Why *proposal*'s snippet must not be applied to its cell as the cell is now, or ""."""
    kind = proposal.get("kind")
    if kind not in ALL_SHARE_KINDS or not proposal.get("proposed_yaml_snippet"):
        return ""
    made_from = proposal.get("replaces")
    if made_from is None:
        return "its snippet leaves out the cell's other models; the next run makes it again with them"
    sev = str(proposal.get("severity") or "")
    if kind in SUBCLASS_SHARE_KINDS:
        ev = proposal.get("evidence")
        sub_cls = str(ev.get("subclass") or "") if isinstance(ev, Mapping) else ""
        sub_map = subclass_arms or {}
        current = sub_map.get((sub_cls, sev)) if (sub_cls, sev) in sub_map else cell_arms.get(("bug_security", sev))
    else:
        current = cell_arms.get((str(proposal.get("task_type")), sev))
    if made_from != current:
        return f"the cell's shares in {TARGET_ROUTING_FILE} changed after it was made; the next run looks at them again"
    return ""


def with_decisions(output_dir: str | Path, proposals: Iterable[Mapping[str, Any]], *,
                   config_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """*proposals* with a person's rejections applied: ``status`` ``rejected`` and the ``decision``, or, once there
    is new evidence, ``pending`` with ``returned_because`` and ``prior_decision``. Any other proposal keeps what it
    had. A status this function overwrites is kept in ``base_status`` and put back once no rejection is in effect.
    One that isn't rejected and whose snippet no longer fits its cell in *config_dir* is ``superseded``, with
    ``superseded_because``."""
    last = _last_decisions(output_dir)
    cfg_path = Path(config_dir) if config_dir is not None else REPO_ROOT / "config"
    cell_arms = _load_cell_arms(cfg_path)
    subclass_arms = _load_subclass_arms(cfg_path)
    out: list[dict[str, Any]] = []
    missing = object()
    for p in proposals:
        row = dict(p)
        was_superseded = bool(row.pop("superseded_because", None))
        if was_superseded:  # worked out by an earlier read and saved: work it out again
            row.pop("status", None)
        # A decision or return on the row was put on by an earlier read and saved. ``base_status``, when it was
        # recorded, is what the proposal had before the status written beside that decision. Work both out again here.
        had_decision = row.pop("decision", None) is not None
        had_return = row.pop("returned_because", None) is not None
        had_prior = row.pop("prior_decision", None) is not None
        base_status = row.pop("base_status", missing)
        was_decided = had_decision or had_return or had_prior or was_superseded or base_status is not missing
        # A missing ``base_status`` was never recorded: the status on the row is the proposal's own, so keep it.
        # A recorded None means it had no status. Those are not the same. Only strip the status written beside a
        # saved decision or superseded marker when a recorded base_status is there to put back, and never replace a
        # recorded one with None.
        if was_decided and base_status is not missing:
            row.pop("status", None)
            if base_status is not None:
                row["status"] = base_status
        proposal_id = row.get("proposal_id")
        d = last.get(str(proposal_id)) if proposal_id else None
        if d is not None and d.get("decision") == "rejected":
            then = d.get("basis")
            why = _new_evidence(then if isinstance(then, Mapping) else {}, _basis(row))
            if base_status is missing:
                base_status = row.get("status")
            row["base_status"] = base_status
            decided = {k: d.get(k) for k in ("decision", "reason", "at", "recorded_by")}
            if why:
                row["status"] = "pending"
                row["returned_because"] = why
                row["prior_decision"] = decided
            else:
                row["decision"] = decided
                row["status"] = "rejected"
        if row.get("status") != "rejected" and (stale := _superseded(row, cell_arms, subclass_arms)):
            if base_status is missing:
                base_status = row.get("status")
            row["base_status"] = base_status
            row.update(status="superseded", superseded_because=stale)
        out.append(row)
    return out


def returned_note(proposal: Mapping[str, Any]) -> str:
    """The sentence that says *proposal* was rejected before and why it is back, or "" when it isn't one of those."""
    back = proposal.get("returned_because")
    if not back:
        return ""
    prior = proposal.get("prior_decision") or proposal.get("decision") or {}
    was = (prior.get("reason") if isinstance(prior, Mapping) else None) or "no reason kept"
    return f" It was rejected before ({was}) and is back because {back}."


def _bare_id(item_id: str) -> str:
    """The proposal's own id, from it or its Chancellor card's (``eval:ep-…``)."""
    pid = str(item_id or "").strip().removeprefix("eval:")
    if not pid.startswith("ep-"):
        raise ValueError(f"{item_id!r} is not an eval-bot proposal id (ep-… or eval:ep-…)")
    return pid


def _record(output_dir: str | Path, row: dict[str, Any]) -> dict[str, Any]:
    append_line(Path(output_dir) / DECISIONS_FILENAME, json.dumps(row, sort_keys=True))
    return row


def reject(output_dir: str | Path, item_id: str, *, reason: str, recorded_by: str) -> dict[str, Any]:
    """Record that a person turned a current proposal down, and why. ``ValueError`` for a short reason or a proposal
    that isn't in the last run: there would be no evidence to hold the rejection to."""
    pid, why = _bare_id(item_id), " ".join(str(reason or "").split())
    if len(why) < MIN_REASON_CHARS:
        raise ValueError(f"a rejection needs a reason of at least {MIN_REASON_CHARS} characters")
    found = next((p for p in load_proposals(output_dir).get("proposals") or [] if p.get("proposal_id") == pid), None)
    if found is None:
        raise ValueError(f"no proposal {pid} in the last eval-bot run")
    return _record(output_dir, {
        "proposal_id": pid, "decision": "rejected", "reason": why[:1000], "at": utc_now_iso(),
        "recorded_by": recorded_by, "kind": found.get("kind"), "summary": found.get("summary"),
        "basis": _basis(found)})


def reopen(output_dir: str | Path, item_id: str, *, recorded_by: str) -> dict[str, Any]:
    """Take a rejection back. ``ValueError`` when the proposal isn't rejected."""
    pid = _bare_id(item_id)
    if (_last_decisions(output_dir).get(pid) or {}).get("decision") != "rejected":
        raise ValueError(f"{pid} is not rejected")
    return _record(output_dir, {"proposal_id": pid, "decision": "reopened", "at": utc_now_iso(),
                                "recorded_by": recorded_by})


def load_proposals(output_dir: str | Path, *, config_dir: str | Path | None = None) -> dict[str, Any]:
    """Read ``<output_dir>/eval_proposals.json`` (for Chancellor Feed 5), returning an empty shell if absent."""
    path = Path(output_dir) / PROPOSALS_FILENAME
    if not path.is_file():
        return {"generated_at": None, "weismann_compliant": True, "proposal_count": 0, "proposals": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("eval_bot: unreadable proposals file %s: %s", path, exc)
        return {"generated_at": None, "weismann_compliant": True, "proposal_count": 0, "proposals": []}
    if not isinstance(data, dict):
        return {"generated_at": None, "weismann_compliant": True, "proposal_count": 0, "proposals": []}
    rows = data.get("proposals")
    data["proposals"] = with_decisions(
        output_dir, (p for p in rows if isinstance(p, Mapping)) if isinstance(rows, list) else (),
        config_dir=config_dir)
    data["proposal_count"] = len(data["proposals"])
    return data
