"""The hunter eval's numbers (#210): single-shot vs tool-loop hunters, judged blind, and the price.

Report only. Nothing that resolves, closes or measures packs reads these results, and they never move a pack
(``tests/test_hunter_eval_stats.py::test_nothing_that_resolves_closes_or_measures_packs_reads_it``).

**Arms.** ``single`` is today's worker (one ``completion()`` call, :func:`conductor.workers.run_worker`), ``loop``
the read-only tool loop (:mod:`conductor.hunter_loop`), on the same model, effort and mission prompt, so the
comparison is the loop, not the model. Every finding of both arms on a task is judged together and blind by
``scripts/model_eval.py``'s Opus judge, given the code each finding cites (``real`` / ``false_positive`` /
``unclear``, and an ``issue_key`` shared by findings about one issue).

**Metrics**, per mission and arm: judged precision (real / (real + false positive); unclear counts on neither
side), real findings per task, findings and real findings per dollar, turns and tool calls per task, and the
tasks that hit the loop's budget. ``loop_only_real`` counts real issues (by the judge's key) the loop found on a
task where the single-shot arm found no real finding with that key.

**Minimum sample.** A paired verdict needs :data:`MIN_TASKS` tasks per mission that both arms ran; below it
the comparison reads ``insufficient`` and gives no delta. Precision over a handful of findings swings by tens of
points on one verdict, so a pilot of a few tasks prices the run and checks the plumbing, nothing more.

**Price.** :func:`estimate` prices a run before it starts. Single-shot: the ledger's measured mean of the
conductor's bughunt calls (lane ``conductor``, note ``bughunt:``), re-priced at the arm's model. Loop: measured
from earlier hunter-eval loop tasks on the arm's model when at least :data:`MIN_MEASURED` exist, else
:data:`LOOP_ASSUMPTION`. Judge: measured likewise on the judge's model, else :data:`JUDGE_ASSUMPTION`. The ledger
keeps no turn or byte limit, so a measured loop price is for whatever limits those tasks ran with.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from auditor.spend_ledger import CACHE_READ_MULT, bare_model, model_rates

MIN_TASKS = 30
MIN_MEASURED = 5
ARMS = ("single", "loop")
VERDICTS = ("real", "false_positive", "unclear")

# Fallback for the single-shot arm when the ledger has no conductor bughunt rows.
SINGLE_ASSUMPTION = {"input_tokens": 400, "output_tokens": 700}
# The tool loop, per task, before any has been measured. The fixer eval's Sonnet Claude Code runs measured
# $0.038/run over ~27 s (#167), but those fixed one cited file; a hunter starts from nothing, so this assumes
# 8 turns, half the tool-byte budget read (4 bytes a token), 3k tokens of prompt and 1.5k output tokens a turn
# (thinking included). Each token enters the prompt cache once (write, 1.25x input) and is re-read every later
# turn (cache read). "pessimistic": every turn used, all the bytes, 3k output a turn and no cache.
LOOP_ASSUMPTION = {"turns": 8, "tool_share": 0.5, "prompt_tokens": 3000, "output_per_turn": 1500,
                   "pessimistic_output_per_turn": 3000}
# The judge, per task: ~6 findings citing ~1.5k tokens of code each, plus 1k of instructions; 4k output
# (model_eval's own figure for its judge).
JUDGE_ASSUMPTION = {"input_tokens": 10_000, "output_tokens": 4000}


def _usd(model: str, inp: float, out: float) -> float:
    i, o = model_rates(model)
    return (inp * i + out * o) / 1e6


def loop_task_usd(model: str, max_turns: int, max_tool_bytes: int) -> tuple[float, float]:
    """(expected, pessimistic) USD for one loop task under :data:`LOOP_ASSUMPTION`."""
    a = LOOP_ASSUMPTION
    i, o = model_rates(model)
    read_mult = CACHE_READ_MULT.get(bare_model(model), 0.1)
    turns = min(a["turns"], max_turns + 1)
    final_ctx = a["prompt_tokens"] + a["tool_share"] * max_tool_bytes / 4 + turns * a["output_per_turn"]
    reads = turns * final_ctx / 2
    expected = (final_ctx * 1.25 * i + reads * read_mult * i + turns * a["output_per_turn"] * o) / 1e6
    t = max_turns + 1
    p_out = a["pessimistic_output_per_turn"]
    peak = a["prompt_tokens"] + max_tool_bytes / 4 + t * p_out
    pessimistic = (t * (a["prompt_tokens"] + peak) / 2 * i + t * p_out * o) / 1e6
    return expected, pessimistic


def estimate(*, n_tasks: int, model: str, judge_model: str, max_turns: int, max_tool_bytes: int,
             single_measured: dict[str, float] | None, loop_measured: list[float] | None,
             judge_measured: list[float] | None) -> dict[str, Any]:
    """The run's price, per task and in total, with where each figure comes from."""
    if single_measured and single_measured.get("n"):
        single = _usd(model, single_measured["input_tokens"], single_measured["output_tokens"])
        single_src = (f"measured: mean of {int(single_measured['n'])} conductor bughunt calls "
                      f"({single_measured['input_tokens']:.0f} in / {single_measured['output_tokens']:.0f} out "
                      f"tokens) priced at {bare_model(model)}")
    else:
        single = _usd(model, SINGLE_ASSUMPTION["input_tokens"], SINGLE_ASSUMPTION["output_tokens"])
        single_src = f"assumed {SINGLE_ASSUMPTION} (no conductor bughunt rows in the ledger)"
    exp, pess = loop_task_usd(model, max_turns, max_tool_bytes)
    if loop_measured and len(loop_measured) >= MIN_MEASURED:
        loop = sum(loop_measured) / len(loop_measured)
        loop_src = f"measured: mean of {len(loop_measured)} earlier hunter-eval loop tasks on {bare_model(model)}"
    else:
        loop = exp
        loop_src = (f"assumed {LOOP_ASSUMPTION} with max_turns={max_turns}, max_tool_bytes={max_tool_bytes} "
                    f"(fixer eval reference: $0.038/run for Sonnet Claude Code, which reads one cited file)")
    if judge_measured and len(judge_measured) >= MIN_MEASURED:
        judge = sum(judge_measured) / len(judge_measured)
        judge_src = f"measured: mean of {len(judge_measured)} earlier hunter-eval judge calls on {bare_model(judge_model)}"
    else:
        judge = _usd(judge_model, JUDGE_ASSUMPTION["input_tokens"], JUDGE_ASSUMPTION["output_tokens"])
        judge_src = f"assumed {JUDGE_ASSUMPTION}"
    per_task = single + loop + judge
    return {
        "n_tasks": n_tasks,
        "per_task": {"single": round(single, 4), "loop": round(loop, 4), "judge": round(judge, 4)},
        "sources": {"single": single_src, "loop": loop_src, "judge": judge_src},
        "expected_total": round(n_tasks * per_task, 2),
        "pessimistic_total": round(n_tasks * (single + max(loop, pess) + judge), 2),
        "loop_pessimistic_per_task": round(pess, 4),
    }


def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


def _accumulate(rows: list[dict[str, Any]], verdict_of: dict[tuple[str, str, int], tuple[str, str]]):
    """Per (mission, arm) counters over *rows*, the real issue keys per (task, arm), and the tasks each ran."""
    cells: dict[tuple[str, str], dict[str, Any]] = defaultdict(lambda: {
        "tasks": 0, "findings": 0, "real": 0, "false_positive": 0, "unclear": 0, "unjudged": 0, "cost_usd": 0.0,
        "turns": 0, "tool_calls": 0, "budget_hits": 0, "statuses": defaultdict(int)})
    real_keys: dict[tuple[str, str], set[str]] = defaultdict(set)
    ran: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r in rows:
        mission, arm, tid = r["mission"], r["arm"], r["task_id"]
        c = cells[(mission, arm)]
        c["tasks"] += 1
        c["statuses"][r.get("status", "?")] += 1
        c["cost_usd"] += float(r.get("cost_usd") or 0.0)
        tr = r.get("trace") or {}
        c["turns"] += int(tr.get("turns_used") or 0)
        c["tool_calls"] += int(tr.get("tool_calls") or 0)
        c["budget_hits"] += 1 if tr.get("budget_hit") else 0
        if r.get("status") != "SKIPPED":
            ran[(mission, arm)].add(tid)
        for i, _ in enumerate(r.get("findings") or []):
            c["findings"] += 1
            v = verdict_of.get((tid, arm, i))
            if v is None:
                c["unjudged"] += 1
                continue
            c[v[0]] += 1
            if v[0] == "real" and v[1] and v[1] != "fp":
                real_keys[(tid, arm)].add(v[1])
    return cells, real_keys, ran


def _metrics(c: dict[str, Any]) -> dict[str, Any]:
    """One arm's rates from its :func:`_accumulate` counters."""
    judged = c["real"] + c["false_positive"]
    n = c["tasks"] or 1
    return {
        **{k: c[k] for k in ("tasks", "findings", "real", "false_positive", "unclear", "unjudged", "budget_hits")},
        "statuses": dict(c["statuses"]),
        "cost_usd": round(c["cost_usd"], 4),
        "precision": round(c["real"] / judged, 4) if judged else None,
        "real_per_task": round(c["real"] / n, 4),
        "findings_per_usd": _ratio(c["findings"], c["cost_usd"]),
        "real_per_usd": _ratio(c["real"], c["cost_usd"]),
        "usd_per_real": _ratio(c["cost_usd"], c["real"]),
        "turns_per_task": round(c["turns"] / n, 2),
        "tool_calls_per_task": round(c["tool_calls"] / n, 2),
    }


def summarize(rows: list[dict[str, Any]], judgements: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Per mission and arm metrics, and each mission's paired comparison (or ``insufficient``).

    *rows*: one per (task, arm): ``task_id, mission, arm, status, findings, cost_usd`` and, for the loop,
    ``trace`` counters (``turns_used, tool_calls, budget_hit``). *judgements*: per task, ``labels``
    (label id -> [arm, finding index]) and ``judgement`` (the judge's JSON, or None when it failed)."""
    verdict_of: dict[tuple[str, str, int], tuple[str, str]] = {}
    for task_id, j in judgements.items():
        by_id = {f.get("id"): f for f in ((j.get("judgement") or {}).get("findings") or [])}
        for label, (arm, idx) in (j.get("labels") or {}).items():
            f = by_id.get(label)
            if f and f.get("verdict") in VERDICTS:
                verdict_of[(task_id, arm, int(idx))] = (f["verdict"], str(f.get("issue_key") or ""))

    cells, real_keys, ran = _accumulate(rows, verdict_of)
    arms: dict[str, dict[str, Any]] = {}
    for (mission, arm), c in sorted(cells.items()):
        arms.setdefault(mission, {})[arm] = _metrics(c)

    comparisons: dict[str, dict[str, Any]] = {}
    for mission in sorted({m for m, _ in cells}):
        paired = ran[(mission, "single")] & ran[(mission, "loop")]
        mission_tasks = {r["task_id"] for r in rows if r.get("mission") == mission}
        skipped_pairs = len(mission_tasks - paired)
        loop_only = sum(len(real_keys[(t, "loop")] - real_keys[(t, "single")]) for t in paired)
        single_only = sum(len(real_keys[(t, "single")] - real_keys[(t, "loop")]) for t in paired)
        comp: dict[str, Any] = {"paired_tasks": len(paired), "skipped_pairs": skipped_pairs, "min_tasks": MIN_TASKS,
                                "loop_only_real": loop_only, "single_only_real": single_only}
        if len(paired) < MIN_TASKS:
            comp["verdict"] = "insufficient"
        else:
            # The deltas are over the paired tasks only: a task one arm lacks (a failed run, a budget
            # error) would otherwise move that arm's rates and mix the task sets into the arm effect.
            both, _, _ = _accumulate([r for r in rows if r["mission"] == mission and r["task_id"] in paired],
                                     verdict_of)
            s, lp = _metrics(both[(mission, "single")]), _metrics(both[(mission, "loop")])
            comp["verdict"] = "measured"
            comp["precision_delta"] = (round(lp["precision"] - s["precision"], 4)
                                       if lp.get("precision") is not None and s.get("precision") is not None
                                       else None)
            comp["real_per_task_delta"] = round(lp["real_per_task"] - s["real_per_task"], 4)
            comp["usd_per_real_ratio"] = (_ratio(lp["usd_per_real"], s["usd_per_real"])
                                          if lp.get("usd_per_real") and s.get("usd_per_real") else None)
        comparisons[mission] = comp
    return {"arms": arms, "comparisons": comparisons}
