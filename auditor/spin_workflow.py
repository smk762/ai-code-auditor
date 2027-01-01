"""Spin role workflow (#2327, Epic #2259): cycle-cut proposal generator and ``private_import`` pack emitter.

Closes the two structural-pipeline gaps tracked in ``docs/in-progress.md``:

1. **Scheduled / batch cycle-cut proposal generator** (:func:`generate_cycle_proposals`):
   reads ``structure.json`` (via :func:`argus_cortex.fs.safe_join` and :func:`auditor.textio.read_text_lenient`
   or an in-memory dict), existing human decisions (:func:`auditor.structure_packs.decisions_path`), and
   existing proposals (:func:`auditor.structure_proposals.proposals_path`). Skips already-decided cycles and
   cycles with a fresh (matching ``edges_key``) proposal. Uses a ``$0.00`` deterministic graph-verified cut
   solver (:func:`solve_cycle_cut`) that searches suggested cuts, 1-edge cuts, bounded 2-edge cuts for
   multi-loop SCCs, and greedy-pruned cuts for larger SCCs, always verifying
   :func:`auditor.structure.breaks_every_circle` and validating through :func:`auditor.structure_proposals.check`
   before atomic persistence. Supports ``dry_run=True``, an injectable ``llm_complete`` refiner callback with
   :func:`auditor.untrusted.block` prompt fencing, and :func:`estimate_proposal_cost` backed by
   :mod:`auditor.model_registry`.

2. **``private_import`` structural pack emitter** (:func:`run_spin_workflow`, backed by
   :mod:`auditor.structure_packs`): reconciles ``kind="private_import"`` packs matching the exact schema
   :func:`auditor.structure.judge` and :mod:`auditor.evidence` expect while preserving lifecycle status across
   re-emits.
"""
from __future__ import annotations

import itertools
import json
import logging
import re
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from argus_cortex.fs import PathRefused, safe_join

from auditor import agent_pack, model_registry, structure, structure_packs, structure_proposals, untrusted
from auditor.contracts import utc_now_iso
from auditor.decisions import load_decisions, locked, save_decisions
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

DEFAULT_AUTHOR = "spin:graph-solver"
MAX_TWO_EDGE_CANDIDATES = 24
MAX_TWO_EDGE_STEPS = 500
MAX_GREEDY_PROBE = 32
CHARS_PER_TOKEN = 4
DEFAULT_OUTPUT_TOKENS_PER_CYCLE = 350

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL)
_LEAF_CANDIDATE_STEMS = ("shared", "shared_types", "cycle_shared", "common_types")


def load_structure_report(output_dir: str | Path) -> dict[str, Any] | None:
    """Read ``<output_dir>/structure.json`` via ``safe_join`` and ``read_text_lenient``."""
    try:
        report_path = safe_join(Path(output_dir), structure.REPORT_NAME, label="structure report")
        text = read_text_lenient(report_path)
    except (OSError, PathRefused):
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        logger.warning("spin_workflow: structure report unreadable at %s: %s", report_path, exc)
        return None
    return data if isinstance(data, dict) else None


def _concrete_names(raw_names: Sequence[Any]) -> list[str]:
    """Imported symbol names that can be extracted (excluding ``(module)``, ``*``, and ``via ...``)."""
    out: list[str] = []
    for item in raw_names:
        s = str(item or "").strip()
        if not s or s in {"(module)", "*"} or s.startswith("via "):
            continue
        if s not in out:
            out.append(s)
    return out


def _edge_metadata(edges: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    meta: dict[tuple[str, str], dict[str, Any]] = {}
    for edge in edges:
        src = str(edge.get("from") or "").strip()
        dst = str(edge.get("to") or "").strip()
        if not src or not dst:
            continue
        names = [str(n) for n in edge.get("names") or () if str(n)]
        sites = [str(s) for s in edge.get("sites") or () if str(s)]
        meta[(src, dst)] = {
            "names": names,
            "concrete_names": _concrete_names(names),
            "lazy": bool(edge.get("lazy", False)),
            "implicit": bool(edge.get("implicit", False)),
            "sites": sites,
        }
    return meta


def _cut_rank(
    cut: tuple[tuple[str, str], ...],
    meta: Mapping[tuple[str, str], Mapping[str, Any]],
    out_deg: Mapping[str, int],
) -> tuple[int, int, int, int, int, int, tuple[tuple[str, str], ...]]:
    """Lower tuple = better cut: fewest edges, explicit over implicit, fewest names, lazy preferred,
    concrete symbols preferred, lower importer fanout, then lexicographic tie-break."""
    ordered = tuple(sorted(cut))
    return (
        len(ordered),
        sum(1 for e in ordered if meta[e]["implicit"]),
        sum(len(meta[e]["names"]) for e in ordered),
        sum(0 if meta[e]["lazy"] else 1 for e in ordered),
        sum(0 if meta[e]["concrete_names"] else 1 for e in ordered),
        sum(out_deg.get(e[0], 0) for e in ordered),
        ordered,
    )


def _cycle_nodes(edges: set[tuple[str, str]]) -> set[str]:
    """Nodes that still participate in at least one directed cycle (iterative Tarjan SCC)."""
    graph: dict[str, list[str]] = defaultdict(list)
    nodes: set[str] = set()
    for a, b in sorted(edges):
        graph[a].append(b)
        nodes.add(a)
        nodes.add(b)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    in_cycle: set[str] = set()
    for root in sorted(nodes):
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, pos = work[-1]
            nbrs = graph.get(node, [])
            if pos < len(nbrs):
                work[-1] = (node, pos + 1)
                nxt = nbrs[pos]
                if nxt == node:
                    in_cycle.add(node)
                if nxt not in index:
                    index[nxt] = low[nxt] = len(index)
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, 0))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == index[node]:
                    comp: list[str] = []
                    while True:
                        n = stack.pop()
                        on_stack.discard(n)
                        comp.append(n)
                        if n == node:
                            break
                    if len(comp) > 1:
                        in_cycle.update(comp)
    return in_cycle


def _is_acyclic(edges: Collection[tuple[str, str]]) -> bool:
    """O(V + E) acyclicity check via Kahn's topological sort for inner search/pruning loops."""
    indeg: dict[str, int] = {}
    adj: dict[str, list[str]] = defaultdict(list)
    for a, b in edges:
        if a == b:
            return False
        adj[a].append(b)
        indeg.setdefault(a, 0)
        indeg[b] = indeg.get(b, 0) + 1
    queue = deque(node for node, deg in indeg.items() if deg == 0)
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        for nxt in adj.get(node, ()):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    return visited == len(indeg)


def _greedy_pruned_cut(
    have: set[tuple[str, str]],
    meta: Mapping[tuple[str, str], Mapping[str, Any]],
    out_deg: Mapping[str, int],
) -> tuple[tuple[str, str], ...]:
    """Deterministic fallback feedback-arc set for complex multi-loop SCCs, pruned to minimal."""
    removed: set[tuple[str, str]] = set()
    remaining = set(have)
    edge_rank = {e: _cut_rank((e,), meta, out_deg) for e in have}
    while not _is_acyclic(remaining):
        cyclic = _cycle_nodes(remaining)
        active = sorted((e for e in remaining if e[0] in cyclic and e[1] in cyclic), key=lambda e: edge_rank[e])
        if not active:
            break
        if len(remaining) <= MAX_GREEDY_PROBE * 4:
            probe = active[:MAX_GREEDY_PROBE]
            pick = min(
                probe,
                key=lambda e: (len(_cycle_nodes(remaining - {e})), edge_rank[e]),
            )
        else:
            pick = active[0]
        removed.add(pick)
        remaining.discard(pick)
    for edge in sorted(removed):
        if _is_acyclic(have - (removed - {edge})):
            removed.discard(edge)
    return tuple(sorted(removed))


def _choose_leaf_module(cut: Sequence[tuple[str, str]], all_nodes: Collection[str]) -> str:
    """Pick a collision-free leaf module path in the common package directory of *cut*'s endpoints."""
    existing = set(all_nodes)
    endpoints = sorted({node for a, b in cut for node in (a, b)})
    parent_parts = [PurePosixPath(p).parent.parts for p in endpoints]
    common: list[str] = []
    if parent_parts:
        for group in zip(*parent_parts, strict=False):
            if len(set(group)) == 1 and group[0] not in {"", "."}:
                common.append(group[0])
            else:
                break
    prefix = "/".join(common)
    for stem in _LEAF_CANDIDATE_STEMS:
        candidate = f"{prefix}/{stem}.py" if prefix else f"{stem}.py"
        if candidate not in existing:
            return candidate
    idx = 1
    while True:
        candidate = f"{prefix}/shared_{idx}.py" if prefix else f"shared_{idx}.py"
        if candidate not in existing:
            return candidate
        idx += 1


def _format_names(names: Sequence[str], limit: int = 5) -> str:
    shown = list(names[:limit])
    extra = len(names) - len(shown)
    joined = ", ".join(shown)
    return f"{joined} (+{extra} more)" if extra > 0 else joined


def _assess_confidence(
    cut: tuple[tuple[str, str], ...],
    meta: Mapping[tuple[str, str], Mapping[str, Any]],
    have: set[tuple[str, str]],
) -> str:
    """Principled confidence rating for a deterministic graph-verified cut."""
    if len(cut) >= 3 or any(meta[e]["implicit"] for e in cut):
        return "low"
    if len(cut) == 2:
        return "medium"
    edge = cut[0]
    info = meta[edge]
    if not info["concrete_names"]:
        return "medium"
    others = [meta[e] for e in have if e != edge]
    if info["lazy"]:
        return "high"
    if others and len(info["names"]) < min(len(o["names"]) for o in others):
        return "high"
    return "medium"


def _synthesize_note_and_why(
    cut: tuple[tuple[str, str], ...],
    leaf: str,
    meta: Mapping[tuple[str, str], Mapping[str, Any]],
    member_count: int,
) -> tuple[str, str]:
    """Produce a concrete architectural note (``NOTE_MIN..NOTE_MAX``) and graph-verification rationale."""
    edge_labels = [f"{a} -> {b}" for a, b in cut]
    all_concrete: list[str] = []
    for e in cut:
        for sym in meta[e]["concrete_names"]:
            if sym not in all_concrete:
                all_concrete.append(sym)
    if leaf and len(cut) == 1:
        a, b = cut[0]
        syms = _format_names(meta[cut[0]]["concrete_names"])
        note = (
            f"Extract {syms} from {b} into {leaf} and import from {leaf} in both {a} and {b} "
            f"to remove the cycle edge {a} -> {b}."
        )
    elif leaf:
        syms = _format_names(all_concrete)
        note = (
            f"Extract shared symbols ({syms}) into {leaf} and remove cycle edges "
            f"{', '.join(edge_labels)} so each module imports only from {leaf}."
        )
    elif len(cut) == 1:
        a, b = cut[0]
        if meta[cut[0]]["implicit"]:
            note = (
                f"Break the implicit package-init edge {a} -> {b} by moving the shared dependency "
                f"out of {b} or importing from a leaf module so {a} no longer triggers {b}."
            )
        else:
            note = (
                f"Break the cycle edge {a} -> {b} by extracting the shared dependency from {b} "
                f"into a leaf module or inverting control so {a} no longer imports {b}."
            )
    else:
        note = (
            f"Break the {member_count}-module cycle by removing {', '.join(edge_labels)} and moving "
            f"shared helpers or types into a lower-layer leaf module."
        )
    if len(note) > structure_proposals.NOTE_MAX:
        note = note[: structure_proposals.NOTE_MAX - 3].rstrip() + "..."
    traits: list[str] = []
    total_names = sum(len(meta[e]["names"]) for e in cut)
    traits.append(f"{total_names} imported name(s)")
    if all(meta[e]["lazy"] for e in cut):
        traits.append("lazy back-edge(s)")
    if any(meta[e]["implicit"] for e in cut):
        traits.append("includes implicit package-init edge")
    why = (
        f"Graph-verified {len(cut)}-edge cut removing {', '.join(edge_labels)} "
        f"({'; '.join(traits)}) breaks every cycle in the {member_count}-module SCC."
    )
    if len(why) > structure_proposals.NOTE_MAX:  # cut the way the note is cut, so a reader can see it was cut
        why = why[: structure_proposals.NOTE_MAX - 3].rstrip() + "..."
    return note, why


def solve_cycle_cut(
    edges: Sequence[Mapping[str, Any]],
    *,
    suggested_cuts: Sequence[Mapping[str, Any]] | None = None,
    members: Sequence[str] | None = None,
    author: str = DEFAULT_AUTHOR,
) -> dict[str, Any] | None:
    """Deterministic, ``$0.00``, graph-verified cycle-cut solver.

    Searches suggested cuts, all 1-edge cuts, bounded 2-edge cuts for multi-loop SCCs, and a
    greedy-pruned fallback for larger SCCs. Returns a proposal dict that passes
    :func:`auditor.structure_proposals.check`, or ``None`` if *edges* has no cycle.
    """
    edge_list = [dict(e) for e in edges]
    meta = _edge_metadata(edge_list)
    have = set(meta)
    if not have or _is_acyclic(have):
        return None
    out_deg: dict[str, int] = defaultdict(int)
    all_nodes: set[str] = {str(m) for m in (members or ()) if str(m)}
    for a, b in have:
        out_deg[a] += 1
        all_nodes.add(a)
        all_nodes.add(b)

    suggested_valid: tuple[tuple[str, str], ...] | None = None
    if suggested_cuts:
        sug = tuple(sorted({
            (str(c.get("from") or ""), str(c.get("to") or ""))
            for c in suggested_cuts
            if (str(c.get("from") or ""), str(c.get("to") or "")) in have
        }))
        if sug and _is_acyclic(have - set(sug)):
            suggested_valid = sug

    # The solver considers cuts of different cardinalities, so keep the chosen
    # cut's variable-length tuple type explicit for type checkers.
    chosen: tuple[tuple[str, str], ...] | None = None

    # A complete bidirected SCC has a useful closed-form cut: retain the forward
    # direction of a deterministic node ordering and remove the reverse half.
    # Besides avoiding thousands of repeated graph traversals, this is optimal
    # because every antiparallel pair contributes at least one required removal.
    complete_nodes = sorted({node for edge in have for node in edge})
    if len(have) == len(complete_nodes) * (len(complete_nodes) - 1) and all(
        (a, b) in have for i, a in enumerate(complete_nodes) for b in complete_nodes[i + 1 :]
    ) and all(
        (b, a) in have for i, a in enumerate(complete_nodes) for b in complete_nodes[i + 1 :]
    ):
        # For a two-node complete SCC, either direction is a minimum cut, so
        # retain the normal metadata preference (in particular, explicit over
        # implicit).  Larger complete SCCs use the closed-form reverse half.
        if len(complete_nodes) == 2:
            a, b = complete_nodes
            chosen = min(((a, b),), ((b, a),), key=lambda c: _cut_rank(c, meta, out_deg))
        else:
            chosen = tuple(
                (b, a) for i, a in enumerate(complete_nodes) for b in complete_nodes[i + 1 :]
            )
    else:
        # 1. Search all single-edge cuts first (minimal cardinality = 1).
        one_edge_cuts: list[tuple[tuple[str, str], ...]] = [
            (edge,) for edge in sorted(have) if _is_acyclic(have - {edge})
        ]
        if suggested_valid and len(suggested_valid) == 1 and suggested_valid not in one_edge_cuts:
            one_edge_cuts.append(suggested_valid)

        chosen = None
        if one_edge_cuts:
            chosen = min(one_edge_cuts, key=lambda c: _cut_rank(c, meta, out_deg))
        else:
            # 2. Multi-loop SCC: bounded 2-edge cut search prioritizing choke-point and low-coupling edges.
            edge_rank = {e: _cut_rank((e,), meta, out_deg) for e in have}
            probe_pool = sorted(have, key=lambda e: edge_rank[e])[:MAX_GREEDY_PROBE]
            ranked_edges = sorted(
                probe_pool,
                key=lambda e: (len(_cycle_nodes(have - {e})), edge_rank[e]),
            )[:MAX_TWO_EDGE_CANDIDATES]
            two_edge_cuts: list[tuple[tuple[str, str], ...]] = []
            if suggested_valid and len(suggested_valid) == 2:
                two_edge_cuts.append(suggested_valid)
            for steps, (e1, e2) in enumerate(itertools.combinations(ranked_edges, 2), start=1):
                if steps > MAX_TWO_EDGE_STEPS:
                    break
                pair = (e1, e2) if e1 < e2 else (e2, e1)
                if _is_acyclic(have - {e1, e2}):
                    two_edge_cuts.append(pair)
            if two_edge_cuts:
                chosen = min(two_edge_cuts, key=lambda c: _cut_rank(c, meta, out_deg))
            else:
                # 3. 3+ loop SCC: compare suggested cut (if valid) against greedy-pruned feedback-arc set.
                greedy = _greedy_pruned_cut(have, meta, out_deg)
                candidates = [c for c in (suggested_valid, greedy) if c]
                chosen = min(candidates, key=lambda c: _cut_rank(c, meta, out_deg))

    # Every cyclic graph has a cut: the complete-SCC shortcut, a searched cut,
    # or the greedy fallback above must have selected one before proposal assembly.
    assert chosen is not None
    has_concrete = any(bool(meta[e]["concrete_names"]) for e in chosen)
    leaf = _choose_leaf_module(chosen, all_nodes) if has_concrete else ""
    add_pairs: list[tuple[str, str]] = []
    if leaf:
        seen_add: set[tuple[str, str]] = set()
        for a, b in chosen:
            if not meta[(a, b)]["concrete_names"]:
                continue
            for end in (a, b):
                add_edge = (end, leaf)
                if add_edge not in seen_add:
                    seen_add.add(add_edge)
                    add_pairs.append(add_edge)
        add_pairs.sort()

    if not structure.breaks_every_circle((have - set(chosen)) | set(add_pairs)):
        raise RuntimeError(f"internal cut verification failed for {chosen!r}")

    note, why = _synthesize_note_and_why(chosen, leaf, meta, max(len(all_nodes), 2))
    confidence = _assess_confidence(chosen, meta, have)
    raw = {
        "verdict": "fix",
        "confidence": confidence,
        "note": note,
        "why": why,
        "author": author or DEFAULT_AUTHOR,
        "edges_key": structure_proposals.edges_key(edge_list),
        "remove": [{"from": a, "to": b} for a, b in chosen],
        "add": [{"from": a, "to": b} for a, b in add_pairs],
    }
    validated = structure_proposals.check(raw, edge_list, structure_packs.NOTE_MIN)
    return {**validated, "leaf_module": leaf, "cut_size": len(chosen)}


def build_refiner_prompt(repo: str, cycle: Mapping[str, Any], draft: Mapping[str, Any]) -> str:
    """Build an LLM refinement prompt with all scanned-repo identifiers fenced in ``untrusted.block``."""
    payload = {
        "repo": str(repo),
        "cycle_id": str(cycle.get("id") or ""),
        "members": list(cycle.get("members") or []),
        "edges": [
            {
                "from": str(e.get("from") or ""),
                "to": str(e.get("to") or ""),
                "names": list(e.get("names") or []),
                "lazy": bool(e.get("lazy", False)),
                "implicit": bool(e.get("implicit", False)),
                "sites": list(e.get("sites") or []),
            }
            for e in cycle.get("edges") or ()
        ],
        "deterministic_draft": {
            "verdict": str(draft.get("verdict") or "fix"),
            "confidence": str(draft.get("confidence") or "medium"),
            "note": str(draft.get("note") or ""),
            "why": str(draft.get("why") or ""),
            "remove": list(draft.get("remove") or []),
            "add": list(draft.get("add") or []),
        },
    }
    fenced = untrusted.block(json.dumps(payload, indent=2, sort_keys=True))
    return "\n".join([
        untrusted.NOTE,
        "",
        "You are reviewing a Python module-import cycle and a graph-verified draft cut.",
        "Return ONLY a single JSON object with keys:",
        '  "verdict": "fix" or "leave",',
        '  "confidence": "high", "medium", or "low",',
        f'  "note": concrete architectural guidance ({structure_packs.NOTE_MIN}..{structure_proposals.NOTE_MAX} chars),',
        '  "why": brief rationale,',
        '  "remove": [{"from": "<path>", "to": "<path>"}, ...],',
        '  "add": [{"from": "<path>", "to": "<path>"}, ...].',
        "Every edge in remove must exist in the cycle, and (edges - remove) | add must be acyclic.",
        "",
        fenced,
    ])


def estimate_proposal_cost(
    cycles: Sequence[Mapping[str, Any]],
    *,
    model: str = "",
    output_tokens_per_cycle: int = DEFAULT_OUTPUT_TOKENS_PER_CYCLE,
    input_tokens_per_cycle: int | None = None,
) -> dict[str, Any]:
    """Estimate USD cost for generating/refining proposals for *cycles*.

    Returns ``$0.00`` in deterministic mode (``model=""``). When *model* is named, prices it from
    :data:`auditor.model_registry.REGISTRY` and raises ``ValueError`` for unknown models.
    """
    count = len(cycles)
    if not model.strip():
        return {
            "model": "",
            "mode": "deterministic",
            "cycles": count,
            "estimated_input_tokens": 0,
            "estimated_output_tokens": 0,
            "estimated_cost_usd": 0.0,
            "rates_per_1m": {"input": 0.0, "output": 0.0},
        }
    model_name = model.strip()
    rates = model_registry.REGISTRY.prices.get(model_name)
    if rates is None:
        raise ValueError(f"unknown model in registry: {model_name!r}")
    in_rate, out_rate = rates
    if input_tokens_per_cycle is not None:
        total_in = max(0, int(input_tokens_per_cycle)) * count
    else:
        total_in = 0
        for item in cycles:
            raw_draft = item.get("draft")
            draft: Mapping[str, Any] = raw_draft if isinstance(raw_draft, Mapping) else {}
            prompt = build_refiner_prompt(str(item.get("repo") or ""), item, draft)
            total_in += max(1, (len(prompt) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)
    total_out = max(0, int(output_tokens_per_cycle)) * count
    cost_usd = round((total_in / 1_000_000.0) * in_rate + (total_out / 1_000_000.0) * out_rate, 6)
    return {
        "model": model_name,
        "mode": "llm_refiner",
        "cycles": count,
        "estimated_input_tokens": total_in,
        "estimated_output_tokens": total_out,
        "estimated_cost_usd": cost_usd,
        "rates_per_1m": {"input": in_rate, "output": out_rate},
    }


def _parse_llm_json(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("LLM refiner output must be a JSON object")
    return parsed


def _resolved_cycles(output_dir: str | Path | None, decisions: Mapping[str, Mapping[str, Any]]) -> set[str]:
    if output_dir is None:
        return set()
    return {
        cid
        for cid, dec in decisions.items()
        if dec.get("status") == "approved"
        and (agent_pack.load_pack(output_dir, structure_packs.pack_id(cid)) or {}).get("status") == "resolved"
    }


def generate_cycle_proposals(
    output_dir: str | Path | None = None,
    *,
    report: dict[str, Any] | None = None,
    decisions_file: str | Path | None = None,
    proposals_file: str | Path | None = None,
    repos: Collection[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    force: bool = False,
    model: str = "",
    llm_complete: Callable[[str], str] | None = None,
    author: str = "",
) -> dict[str, Any]:
    """Generate and validate cycle-cut proposals for undecided, stale/unproposed module cycles.

    * Skips cycles already decided (``approved`` or ``dismissed``) and cycles that already carry a
      fresh (matching ``edges_key``) stored proposal (unless *force* is True).
    * Always validates every candidate through :func:`auditor.structure_proposals.check`.
    * With ``dry_run=True``, skips LLM calls and disk writes, returning the deterministic proposals
      and the :func:`estimate_proposal_cost` breakdown.
    * A rejected refinement, including a transient backend error from ``llm_complete``, falls back
      to the deterministic cut. Proposals already generated are persisted even if a later candidate
      raises.
    """
    prop_path = Path(proposals_file or structure_proposals.proposals_path())
    dec_path = Path(decisions_file or structure_packs.decisions_path())
    scan = report if report is not None else (load_structure_report(output_dir) if output_dir is not None else None)
    if scan is None:
        return {
            "status": "no_report",
            "dry_run": dry_run,
            "persisted": False,
            "proposals_path": str(prop_path),
            "generated": 0,
            "llm_refined": 0,
            "llm_fallbacks": 0,
            "skipped_decided": 0,
            "skipped_fresh": 0,
            "skipped_unsolvable": 0,
            "cost_estimate": estimate_proposal_cost([], model=model),
            "proposals": [],
        }

    decisions = load_decisions(dec_path)
    stored = load_decisions(prop_path, "proposals")
    resolved = _resolved_cycles(output_dir, decisions)
    all_rows = structure_packs.rows(scan, decisions, resolved)
    repo_filter = set(repos) if repos is not None else None

    skipped_decided = 0
    skipped_fresh = 0
    skipped_unsolvable = 0
    llm_refined = 0
    llm_fallbacks = 0

    candidates: list[dict[str, Any]] = []
    for row in all_rows:
        if not row.get("reported"):
            continue
        if repo_filter is not None and row["repo"] not in repo_filter:
            continue
        if row.get("decision") is not None:
            skipped_decided += 1
            continue
        existing = stored.get(row["id"])
        existing_view = structure_proposals.view(existing, row["edges"])
        if not force and existing_view is not None and not existing_view["stale"]:
            skipped_fresh += 1
            continue
        if limit is not None and len(candidates) >= limit:
            break
        candidates.append(row)

    pricing_items: list[dict[str, Any]] = []
    generated_items: list[dict[str, Any]] = []
    to_persist: dict[str, dict[str, Any]] = {}
    base_author = author.strip() or DEFAULT_AUTHOR
    llm_author = author.strip() or (f"spin:{model.strip()}" if model.strip() else "spin:llm-refiner")
    persisted = False

    try:
        for row in candidates:
            edges = list(row["edges"])
            solved = solve_cycle_cut(edges, suggested_cuts=row["cuts"], members=row["members"], author=base_author)
            if solved is None:
                skipped_unsolvable += 1
                continue
            validated = structure_proposals.check(solved, edges, structure_packs.NOTE_MIN)
            pricing_items.append({**row, "draft": validated})

            used_llm = False
            if llm_complete is not None and not dry_run:
                prompt = build_refiner_prompt(row["repo"], row, validated)
                try:
                    raw_reply = llm_complete(prompt)
                    parsed = _parse_llm_json(raw_reply)
                    candidate = {
                        **parsed,
                        "author": llm_author,
                        "edges_key": str(parsed.get("edges_key") or validated["edges_key"]),
                    }
                    validated = structure_proposals.check(candidate, edges, structure_packs.NOTE_MIN)
                    llm_refined += 1
                    used_llm = True
                except Exception as exc:
                    logger.warning("spin_workflow: LLM refiner rejected for %s (%s); keeping deterministic cut",
                                   row["id"], exc, exc_info=True)
                    llm_fallbacks += 1

            entry = {**validated, "repo": row["repo"], "at": utc_now_iso()}
            to_persist[row["id"]] = entry
            viewed = structure_proposals.view(entry, edges) or {}
            generated_items.append({"id": row["id"], "llm_refined": used_llm, **viewed})
    finally:
        # A later candidate must not discard proposals already generated (they exist only here
        # until this write).
        if not dry_run and to_persist:
            with locked(prop_path):
                latest = load_decisions(prop_path, "proposals")
                latest.update(to_persist)
                save_decisions(prop_path, latest, "proposals")
            persisted = True

    cost_estimate = estimate_proposal_cost(pricing_items, model=model)

    return {
        "status": "ok",
        "dry_run": dry_run,
        "persisted": persisted,
        "proposals_path": str(prop_path),
        "generated": len(generated_items),
        "llm_refined": llm_refined,
        "llm_fallbacks": llm_fallbacks,
        "skipped_decided": skipped_decided,
        "skipped_fresh": skipped_fresh,
        "skipped_unsolvable": skipped_unsolvable,
        "cost_estimate": cost_estimate,
        "proposals": generated_items,
    }


def run_spin_workflow(
    output_dir: str | Path,
    *,
    report: dict[str, Any] | None = None,
    decisions_file: str | Path | None = None,
    proposals_file: str | Path | None = None,
    private_import_decisions_file: str | Path | None = None,
    repos: Collection[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    force: bool = False,
    model: str = "",
    llm_complete: Callable[[str], str] | None = None,
    author: str = "",
    public_base_url: str = "",
    run_id: str = "",
    auto_emit_private_imports: bool = False,
) -> dict[str, Any]:
    """Run both Spin structural passes: cycle-cut proposal generation and ``private_import`` pack sync."""
    scan = report if report is not None else load_structure_report(output_dir)
    cycle_summary = generate_cycle_proposals(
        output_dir,
        report=scan,
        decisions_file=decisions_file,
        proposals_file=proposals_file,
        repos=repos,
        limit=limit,
        dry_run=dry_run,
        force=force,
        model=model,
        llm_complete=llm_complete,
        author=author,
    )
    private_summary = structure_packs.sync_private_import_packs(
        output_dir,
        public_base_url=public_base_url,
        run_id=run_id,
        path=private_import_decisions_file,
        report=scan,
        auto_emit_unapproved=auto_emit_private_imports,
        repos=repos,
        dry_run=dry_run,
    )
    return {
        "dry_run": dry_run,
        "cycles": cycle_summary,
        "private_imports": private_summary,
    }
