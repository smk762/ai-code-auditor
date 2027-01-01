"""Pairwise recurrence judge (#336): does a later finding report the same defect as a resolved one?

#334 showed that embedding distance finds missed recurrences (all 16 hand-labelled ones were within 0.186) but
can't tell them apart: at every threshold most close pairs were the same pattern in the same area, a different
defect. So embeddings stay the candidate source and a model reads each candidate pair and gives the verdict.

This module measures that judge on the #334 hand labels (``recurrence_labels``): one request per pair through
the Message Batches API (``wiki.batch.Runner``: stable request ids, so a rerun never pays twice; priced and
checked against the ``recurrence`` spend lane before anything is sent). The judge sees what the labeller saw
(titles, types, paths, descriptions), never the distance or the label. Finding text comes from the scanned repo,
so it is wrapped as untrusted data. An outside model (``judge_outside``, e.g. Grok) is a control that is not
correlated with Claude. It sees public repos' pairs only, through ``public_scope.PublicScope``.

The prompt is versioned (``PROMPT_VERSION``). The labels are its only measurement set: 16 positives are too few
to split. Changing the prompt after reading its errors makes the labels dev data, and the next measurement needs
fresh labels. Evidence only: nothing here links a pack or feeds a metric; promoting the judge is a later step
gated on the ``report`` below passing.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from auditor import recurrence_labels as rl
from auditor.repo_paths import rel_path
from auditor.untrusted import NOTE, block

logger = logging.getLogger(__name__)

PROMPT_VERSION = "v1"
LANE = "recurrence"
SUBDIR = rl.RECHECK_PATH.parent.name  # "_recurrence_judge": verdicts and the recheck round
MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5")
DEFAULT_MODEL = "claude-haiku-5-5"
EFFORT = "medium"
MAX_TOKENS = 4000
EST_OUTPUT_TOKENS = 700  # thinking included; the ledger's measured mean replaces this guess after a run
POSITIVE = "same_issue"

SYSTEM = f"""You compare two findings from automated code review of the same repository. The first was \
reported earlier and later marked resolved. The second was reported after that resolution. Decide whether the \
second finding reports the same defect coming back, or a different one.

Answer one of:
- same_issue: the same defect is present again. It may have moved to another file or function, been split or \
merged, or be described in different words, but fixing one would have fixed the other.
- same_area_other_issue: the same code area, component or pattern, but a distinct defect. Both could be true \
at once and each needs its own fix. A shared bug class (two different missing timeouts, two different \
unvalidated inputs) is this, not same_issue.
- unrelated: different defects in different areas.

Judge by the defect's mechanism and location, not by shared vocabulary. Similar titles are weak evidence; two \
findings about the same pattern in the same file are often different defects. Answer same_issue only when you \
would link the two in an issue tracker as "this came back". Precision matters more than recall: a wrong \
same_issue counts a fix as failed.

{NOTE}

Answer with JSON: {{"label": "same_issue" | "same_area_other_issue" | "unrelated", "reason": "<one sentence>"}}"""

SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string", "enum": list(rl.LABELS)}, "reason": {"type": "string"}},
    "required": ["label", "reason"],
    "additionalProperties": False,
}


def _side(name: str, s: dict[str, Any], repo: str) -> str:
    kind = " · ".join(x for x in (s.get("finding_type"), s.get("finding_class")) if x)
    # Stored paths are absolute mirror paths: repo-relative is what the defect is about, and it keeps this host's
    # home directory out of the prompt (an outside model's opsec gate refuses it).
    loc = f"{rel_path(repo, s.get('path') or '') or '?'}" + (f":{s['line']}" if s.get("line") else "")
    text = "\n".join(x for x in (f"Title: {s.get('title') or ''}", f"Kind: {kind}" if kind else "",
                                 f"Location: {loc}", f"Description: {s.get('description') or ''}") if x)
    return f"{name}:\n{block(text)}"


def pair_prompt(item: dict[str, Any]) -> str:
    """The user turn for one queued pair: both sides, no distance and no label."""
    repo = item.get("repo") or ""
    return "\n\n".join((_side("Earlier finding (resolved)", item["resolved"], repo),
                        _side("Later finding", item["later"], repo),
                        "Is the later finding the earlier defect coming back?"))


def build_requests(items: Iterable[dict[str, Any]], model: str, *,
                   effort: str = EFFORT) -> list[tuple[Any, list[str]]]:
    """``(Request, pair_ids)`` per distinct prompt. Two pairs can read the same (duplicate resolved packs next to
    one later pack): they share one request and its answer, since a batch refuses a repeated custom_id."""
    from wiki.batch import Request, estimate_usd, request_id

    out: dict[str, tuple[Any, list[str]]] = {}
    for it in items:
        params = {
            # One frozen system prompt for every pair: cache it (1h: batch order is arbitrary).
            "model": model, "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "messages": [{"role": "user", "content": pair_prompt(it)}],
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        }
        rid = request_id(f"rj-{PROMPT_VERSION}-{model.replace('claude-', '')}-{effort}", params)
        if rid not in out:
            out[rid] = (Request(rid, params, estimate_usd(params, EST_OUTPUT_TOKENS),
                                note=f"recurrence_judge:{PROMPT_VERSION}"), [])
        out[rid][1].append(it["pair_id"])
    return list(out.values())


def parse_answer(text: str | None) -> tuple[str, str]:
    """The judge's ``(label, reason)``, or ``("", "")`` when the reply holds no valid label."""
    decoder, text = json.JSONDecoder(), text or ""
    for brace in re.finditer(r"\{", text):
        try:
            data, _ = decoder.raw_decode(text, brace.start())
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("label") in rl.LABELS:
            return str(data["label"]), str(data.get("reason") or "")
    return "", ""


def _labelled(output_dir: str | Path, labels: dict[str, dict[str, str]],
              labelled_only: bool) -> list[dict[str, Any]] | None:
    q = rl.load_queue(output_dir)
    if q is None:
        return None
    return [it for it in q["items"]
            if not labelled_only or (labels.get(it["pair_id"]) or {}).get("label") in rl.LABELS]


def is_outside(model: str) -> bool:
    """``<provider>/<model>`` names a non-Anthropic model (``auditor.outside_models``)."""
    return "/" in model


def judge(output_dir: str | Path, *, model: str = DEFAULT_MODEL, effort: str = EFFORT, mode: str = "batch",
          labelled_only: bool = True, dry_run: bool = False, runner: Any = None,
          labels: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """Judge the queued pairs (only the hand-labelled ones by default) with *model*. On a dry run, only the
    price. Returns ``{"model", "requests", "est_usd", "cost_usd", "failed", "preds": {pair_id: label}}``."""
    from wiki.batch import Runner

    labels = rl.load_labels() if labels is None else labels
    items = _labelled(output_dir, labels, labelled_only)
    if items is None:
        return {"status": "no_queue"}
    reqs = build_requests(items, model, effort=effort)
    est = sum(r.est_usd for r, _ in reqs) * (1 if mode == "batch" else 2)
    base = {"model": model, "effort": effort, "prompt": PROMPT_VERSION, "requests": len(reqs),
            "est_usd": round(est, 4)}
    if dry_run:
        return base | {"preds": None}
    runner = runner or Runner(output_dir, mode=mode, lane=LANE, subdir=SUBDIR, exclusive=True)
    results, stats = runner.run(f"recurrence-judge-{model}-{effort}", [r for r, _ in reqs])
    preds: dict[str, str] = {}
    reasons: dict[str, str] = {}
    failed = 0
    for req, pids in reqs:
        res = results.get(req.custom_id)
        lab, why = parse_answer(res.text) if res is not None and res.ok else ("", "")
        if not lab:
            failed += len(pids)
            continue
        preds.update(dict.fromkeys(pids, lab))
        reasons.update(dict.fromkeys(pids, why))
    return base | {"cost_usd": round(stats.cost_usd, 4), "reused": stats.reused, "failed": failed,
                   "preds": preds, "reasons": reasons}


def judge_outside(output_dir: str | Path, *, model: str, labelled_only: bool = True, dry_run: bool = False,
                  labels: dict[str, dict[str, str]] | None = None, scope: Any = None,
                  client: Any = None) -> dict[str, Any]:
    """The same judgement from a non-Anthropic model (e.g. ``xai/grok-4.7``), on public text only: a pair is
    sent only when its repo is public and both sides pass the opsec gate (``public_scope.PublicScope``, which
    fails closed). Scored on that subset, so compare it with the Claude models on the same pairs
    (``scope`` in the result)."""
    from auditor.outside_models import OutsideClient
    from auditor.public_scope import PublicScope
    from auditor.spend_ledger import BudgetExceeded, cost_usd
    from wiki.batch import CHARS_PER_TOKEN

    labels = rl.load_labels() if labels is None else labels
    items = _labelled(output_dir, labels, labelled_only)
    if items is None:
        return {"status": "no_queue"}
    scope = scope or PublicScope()
    sendable, skipped = [], {}
    for it in items:
        why = scope.refusal(it["repo"], pair_prompt(it))
        if why:
            skipped[why] = skipped.get(why, 0) + 1
        else:
            sendable.append(it)
    name = model.split("/", 1)[-1]
    est = sum(cost_usd(name, int((len(SYSTEM) + len(pair_prompt(it))) / CHARS_PER_TOKEN), EST_OUTPUT_TOKENS)
              for it in sendable)
    base = {"model": model, "prompt": PROMPT_VERSION, "requests": len(sendable), "skipped": skipped,
            "est_usd": round(est, 4), "scope": [it["pair_id"] for it in sendable]}
    if dry_run:
        return base | {"preds": None}
    client = client or OutsideClient(model, Path(output_dir) / SUBDIR, lane=LANE, pace_s=1.0)
    preds: dict[str, str] = {}
    reasons: dict[str, str] = {}
    failed, cost = 0, 0.0
    sent = len(sendable)
    for i, it in enumerate(sendable):
        try:
            text = client.complete(SYSTEM, pair_prompt(it), note=f"recurrence_judge:{PROMPT_VERSION}",
                                   max_tokens=MAX_TOKENS)
            cost += float((getattr(client, "last", None) or {}).get("cost") or 0.0)
        except BudgetExceeded:
            sent = i
            break
        except Exception:  # one failed call is a missing answer, not a failed run
            logger.warning("%s: no answer for %s", model, it["pair_id"], exc_info=True)
            text = ""
        lab, why = parse_answer(text)
        if not lab:
            failed += 1
            continue
        preds[it["pair_id"]], reasons[it["pair_id"]] = lab, why
    res = base | {"cost_usd": round(cost, 4), "failed": failed, "preds": preds, "reasons": reasons}
    if sent < len(sendable):  # out of budget: the pairs never sent aren't in scope, so they aren't scored as misses
        res |= {"scope": base["scope"][:sent], "unattempted": len(sendable) - sent}
    return res


PREDS_FILE = f"preds-{PROMPT_VERSION}.json"


def save_preds(output_dir: str | Path, run: dict[str, Any]) -> Path:
    """Keep each model's answers (label and reason per pair) for review, under the gitignored output dir:
    they quote finding text."""
    path = Path(output_dir) / SUBDIR / PREDS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    data[run["model"]] = {pid: {"label": lab, "reason": (run.get("reasons") or {}).get(pid, "")}
                          for pid, lab in (run.get("preds") or {}).items()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return path


def report(preds: dict[str, str], labels: dict[str, dict[str, str]]) -> dict[str, Any]:
    """The judge against the hand labels: same_issue is the positive class. Passes when precision reaches
    ``TARGET_PRECISION`` over at least ``MIN_AT_THRESHOLD`` positive answers (the #334 bar for a distance
    threshold). A pair the judge didn't answer counts as a negative answer: in use it would not be linked."""
    gold = {pid: v["label"] for pid, v in labels.items() if v.get("label") in rl.LABELS}
    tp = fp = fn = tn = 0
    confusion: dict[str, dict[str, int]] = {g: {p: 0 for p in (*rl.LABELS, "")} for g in rl.LABELS}
    for pid, g in gold.items():
        p = preds.get(pid, "")
        confusion[g][p if p in rl.LABELS else ""] += 1  # an off-vocabulary answer is no answer
        said, truth = p == POSITIVE, g == POSITIVE
        tp += said and truth
        fp += said and not truth
        fn += truth and not said
        tn += not said and not truth
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    passes = precision is not None and tp + fp >= rl.MIN_AT_THRESHOLD and precision >= rl.TARGET_PRECISION
    return {"n": len(gold), "answered": sum(1 for pid in gold if preds.get(pid) in rl.LABELS),
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": round(precision, 4) if precision is not None else None,
            "precision_ci95": rl.wilson(tp, tp + fp), "recall": round(recall, 4) if recall is not None else None,
            "recall_ci95": rl.wilson(tp, tp + fn),
            "exact_agreement": round(sum(1 for pid, g in gold.items() if preds.get(pid) == g) / len(gold), 4)
            if gold else None,
            "confusion": confusion, "target_precision": rl.TARGET_PRECISION, "passes": passes}


def consensus(per_model: list[dict[str, str]]) -> dict[str, str]:
    """same_issue only where every model said so; otherwise the first model's answer."""
    if not per_model:
        return {}
    first = per_model[0]
    return {pid: (POSITIVE if all(m.get(pid) == POSITIVE for m in per_model) else
                  ("same_area_other_issue" if lab == POSITIVE else lab))
            for pid, lab in first.items()}


# --- the recheck round ------------------------------------------------------------------------------------------
# The labeller re-judges, blind, the pairs where the models and the round-1 label disagree on same_issue, mixed with
# pairs everyone agreed on (controls: they show whether round 1's disagreement is noise in the labelling itself).
# The page shows the pairs in one shuffled list and never which kind a pair is. The round's labels go to their own
# file (``rl.labels_path("recheck")``), so round 1 stays as it was.

load_recheck = rl.load_recheck
RECHECK_CONTROLS = 10
RECHECK_SEED = 3362


def load_preds(output_dir: str | Path) -> dict[str, dict[str, str]]:
    """``{model: {pair id: label}}`` from ``save_preds``, or {}."""
    path = Path(output_dir) / SUBDIR / PREDS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {m: {pid: v["label"] for pid, v in d.items() if isinstance(v, dict) and v.get("label")}
            for m, d in data.items() if isinstance(d, dict)}


def build_recheck(output_dir: str | Path, labels: dict[str, dict[str, str]] | None = None, *,
                  controls: int = RECHECK_CONTROLS, seed: int = RECHECK_SEED) -> dict[str, Any]:
    """Pick the recheck pairs and write them to ``rl.RECHECK_PATH``. Disputed: the round-1 label is same_issue
    and some model that was asked disagreed, or at least two models said same_issue and the label didn't."""
    import random
    from datetime import UTC, datetime

    labels = rl.load_labels() if labels is None else labels
    preds = load_preds(output_dir)
    if not preds:
        raise ValueError("no judge verdicts yet: run `ai-audit embeddings judge` first")
    models = sorted(preds)
    disputed, agreed = [], []
    for pid in sorted(labels):
        gold = labels[pid].get("label")
        if gold not in rl.LABELS:
            continue
        asked = [m for m in models if pid in preds[m]]
        said = sum(preds[m][pid] == POSITIVE for m in asked)
        if (gold == POSITIVE and said < len(asked)) or (gold != POSITIVE and said >= 2):
            disputed.append(pid)
        elif len(asked) == len(models) and all(preds[m][pid] == gold for m in asked):
            agreed.append(pid)
    rng = random.Random(seed)
    picked_controls = rng.sample(agreed, min(controls, len(agreed)))
    pairs = disputed + picked_controls
    rng.shuffle(pairs)
    data = {"created_at": datetime.now(UTC).isoformat(), "prompt": PROMPT_VERSION, "models": models,
            "pairs": pairs, "disputed": disputed, "controls": picked_controls}
    path = Path(output_dir) / rl.RECHECK_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return data


def recheck_report(output_dir: str | Path, round1: dict[str, dict[str, str]] | None = None,
                   round2: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """Round 2 against round 1 and the models. Controls: how many calls changed (labelling noise). Disputed: how
    many moved to the models' majority, how many kept round 1, how many went elsewhere."""
    from collections import Counter

    rc = load_recheck(output_dir)
    if rc is None:
        return {"status": "no_round"}
    round1 = rl.load_labels() if round1 is None else round1
    round2 = rl.load_labels(rl.labels_path("recheck")) if round2 is None else round2
    preds = load_preds(output_dir)

    def majority(pid: str) -> str:
        c = Counter(preds[m][pid] for m in preds if pid in preds[m]).most_common()
        return c[0][0] if c and (len(c) == 1 or c[0][1] > c[1][1]) else ""

    def lab(src: dict[str, dict[str, str]], pid: str) -> str:
        return (src.get(pid) or {}).get("label", "")

    out: dict[str, Any] = {"pairs": len(rc["pairs"]),
                           "labelled": sum(1 for p in rc["pairs"] if lab(round2, p) in rl.LABELS)}
    ctl = [p for p in rc["controls"] if lab(round2, p) in rl.LABELS]
    out["controls"] = {"labelled": len(ctl), "changed": sum(lab(round2, p) != lab(round1, p) for p in ctl)}
    dis = [p for p in rc["disputed"] if lab(round2, p) in rl.LABELS]
    moved = Counter("kept round 1" if lab(round2, p) == lab(round1, p) else
                    "sided with the models" if lab(round2, p) == majority(p) else "other" for p in dis)
    out["disputed"] = {"labelled": len(dis), **{k: moved.get(k, 0) for k in
                                                ("kept round 1", "sided with the models", "other")}}
    out["same_issue"] = {"round 1": sum(lab(round1, p) == POSITIVE for p in dis),
                         "round 2": sum(lab(round2, p) == POSITIVE for p in dis),
                         "models' majority": sum(majority(p) == POSITIVE for p in dis)}
    both = dis + ctl
    out["agreement_with"] = {m: round(sum(lab(round2, p) == preds[m].get(p) for p in both) / len(both), 3)
                             if both else None for m in sorted(preds)}
    return out
