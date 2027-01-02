"""LLM finding classifier (#53): the fallback the title rules turned out to need.

Title rules scored 84% precision and 32% coverage on the blind held-out set: the scanner phrases
findings too variously for regexes. This asks a model to pick one class per finding from the
same taxonomy (``config/finding_classes.yaml``), 20 findings per request, through the Message
Batches API (``wiki.batch.Runner``: stable request ids, so reruns never pay twice; priced and
checked against the ``classes`` spend lane before anything is sent).

The prompt is versioned (``PROMPT_VERSION``). Its few-shot examples come only from the dev gold
set, never the held-out set. Changing the prompt after seeing held-out results makes that set
dev data, so a fresh blind set is needed to measure again.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from auditor.finding_class import UNCLASSIFIED, Taxonomy, taxonomy

logger = logging.getLogger(__name__)

UNCLEAR = "unclear"
# v2 (#360): undecodable_input carved out of unhandled_error, debug_print out of logic_error. It failed the held-out
# gates (coverage fell where a decode error was one cause among several) and wrote no pack.
# v3: undecodable_input only when the decode itself is the failure; mixed or path-dependent causes stay unhandled_error.
# v4 (2026-12-10): test_quality decided by location (the item now carries its file path); resource_leak (acquired,
# never released) and unbounded_resource (no upper bound) told apart. On the v3 blind set 7 of the 20 family-level
# misses were gold test_quality on non-test code, and 3 were the resource pair. Judged on the next blind set only.
# v5 (2027-01-02): unvalidated path/branch/id segments ('/', '..') building filesystem paths routed to path_traversal
# instead of missing_validation; resource_leak restricted to OS/runtime handles (files, sockets, HTTP sessions, child
# processes, GPU memory) rather than logical claim/reservation state (logic_error / stale_state). Judged on the next
# blind set only.
PROMPT_VERSION = "v5"
# Per version, the answers an earlier version gave that this one must ask again: the classes it carved up. An
# earlier answer outside these can't have become one of the new classes, so a pack none of whose answers is in
# them keeps them (pack_classes). A version not listed here re-asks every pack.
RECONSIDER: dict[str, frozenset[str]] = {
    "v2": frozenset({"unhandled_error", "logic_error"}),
    "v3": frozenset({"unhandled_error", "logic_error", "undecodable_input"}),
    "v4": frozenset({"test_quality", "resource_leak", "unbounded_resource"}),
    "v5": frozenset({"resource_leak", "missing_validation", "logic_error"}),
}
LANE = "classes"
CHUNK = 20
DESC_CHARS = 160
# Answers the model may give beyond the taxonomy's guardable classes. logic_error is a real label
# (plain logic bugs no guard can eliminate) that the instructions define, so it is a valid answer;
# it isn't a taxonomy entry because it has no title rule and no guard.
EXTRA_LABELS = frozenset({"logic_error"})

_INSTRUCTIONS = """You classify code-review findings into classes of mistake, so that each class can later be \
eliminated with one guard (a lint rule, a shared helper, an import contract) instead of fixing findings one by one.

Rules:
- Pick exactly one class id per finding from the list below.
- Classify by the root mechanism, not the consequence. A race that leaks a stream is race_condition; \
a crash on an empty list is unhandled_error, but a crash on bytes that aren't valid UTF-8 is undecodable_input (only when the decode itself is the failure: \
when it is one of several ways bad input fails, or which error surfaces depends on the path, it is unhandled_error); \
a print() left in from debugging is debug_print, not logic_error; a value that is accepted unchecked is missing_validation \
even if it later crashes, except when an unvalidated name, id, branch or archive entry is joined or interpolated into a \
filesystem path so '/' or '..' can create nested directories or leave the intended root — that is path_traversal, not \
missing_validation.
- Each finding starts with its file path in brackets. test_quality is only for a finding in a test file whose test \
cannot detect what it claims; a gap in non-test code is classed by its mechanism, even when it reads as cases the code \
misses.
- An OS or runtime handle — a file, socket, HTTP session, child process, thread or GPU allocation — that is never closed \
or released, or is left running after a stop or an error, is resource_leak (logical application state such as a task \
claim, status flag, reservation or map entry left set after an error is logic_error or stale_state, never resource_leak); \
unbounded_resource is input or work with no upper bound the code sets.
- logic_error is for plain logic bugs (wrong computation, wrong condition, wrong mapping) that fit no other class.
- If you genuinely cannot tell, answer "unclear". Precision matters more than coverage: a wrong class sends a \
guard after the wrong thing.

Answer with JSON only, no prose: {"labels": [{"i": <number>, "class": "<class id>"}, ...]} with one entry per finding."""


EXAMPLES_HEAD = "\n\nExamples (title → class):"


def build_system(tax: Taxonomy, examples: dict[str, str]) -> str:
    lines = [_INSTRUCTIONS, "", "Classes:"]
    for c in tax.classes:
        lines.append(f"- {c.id}: {c.description}")
    lines.append(f"- {UNCLEAR}: none of the above can be told from the text")
    if examples:
        lines[-1] += EXAMPLES_HEAD
        lines += [f"- {title} → {cid}" for cid, title in examples.items()]
    return "\n".join(lines)


def few_shot(rows: list[dict[str, Any]], tax: Taxonomy) -> dict[str, str]:
    """One example title per class, from the dev set only, chosen deterministically (shortest title)."""
    out: dict[str, str] = {}
    for cid in tax.ids:
        cands = sorted((r["title"] for r in rows if r.get("set", "dev") == "dev" and r["label"] == cid), key=len)
        if cands:
            out[cid] = cands[0]
    return out


def _item(i: int, row: dict[str, Any]) -> str:
    desc = " ".join(str(row.get("desc") or "").split())[:DESC_CHARS]
    # one line per finding: a path or title from the scanned repo with a newline in it would read as further items
    path = " ".join(str(row.get("path") or "").split())
    title = " ".join(str(row["title"]).split())
    return f"{i}. " + (f"[{path}] " if path else "") + title + (f" — {desc}" if desc else "")


def with_paths(rows: list[dict[str, Any]], output_dir: str | Path) -> list[dict[str, Any]]:
    """*rows* with ``path`` filled from each one's pack where it has none (gold rows from before v4 carry no path).
    A row whose pack can't be read is left without one."""
    from auditor.agent_pack import load_pack
    from auditor.finding_class import pack_rel_path

    out = []
    for r in rows:
        if r.get("path"):
            out.append(r)
            continue
        try:
            pk = load_pack(output_dir, str(r.get("id") or "")) or {}
        except (OSError, ValueError):
            pk = {}
        out.append({**r, "path": pack_rel_path(pk)} if pk else r)
    return out


def build_requests(rows: list[dict[str, Any]], model: str, system: str) -> list[tuple[Any, list[int]]]:
    """``(Request, row indexes)`` per chunk of CHUNK findings."""
    from wiki.batch import Request, estimate_usd, request_id

    out = []
    for start in range(0, len(rows), CHUNK):
        idx = list(range(start, min(start + CHUNK, len(rows))))
        user = "Findings:\n" + "\n".join(_item(k, rows[i]) for k, i in enumerate(idx))
        params = {
            # The frozen system prompt is the same for every chunk: cache it (1h, batch order).
            "model": model, "max_tokens": 4000,
            "system": [{"type": "text", "text": system,
                        "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "messages": [{"role": "user", "content": user}],
            "output_config": {"effort": "low"},
        }
        rid = request_id(f"cls-{PROMPT_VERSION}-{model.replace('claude-', '')}", params)
        out.append((Request(rid, params, estimate_usd(params, 600), note=f"classes:{PROMPT_VERSION}"), idx))
    return out


def parse_labels(text: str, n: int, valid: set[str]) -> list[str]:
    """Class per finding from the model's JSON; anything missing or invalid is unclassified."""
    labels = [UNCLASSIFIED] * n
    # Decode at each '{' in turn: a greedy brace match spans any prose or second JSON block
    # around the payload, fails to parse, and drops every label.
    decoder, text = json.JSONDecoder(), text or ""
    entries = None
    for brace in re.finditer(r"\{", text):
        try:
            data, _ = decoder.raw_decode(text, brace.start())
        except ValueError:
            continue
        if isinstance(data, dict) and "labels" in data:
            entries = data["labels"]
            break
    if not isinstance(entries, list):
        return labels
    for e in entries:
        try:
            i, c = int(e.get("i")), str(e.get("class") or "")
        except (TypeError, ValueError, AttributeError):
            continue
        if 0 <= i < n and c in valid:
            labels[i] = c
    return labels


def classify_rows(rows: list[dict[str, Any]], model: str, output_dir: str | Path, *,
                  examples_from: list[dict[str, Any]] | None = None, system: str | None = None,
                  mode: str = "batch", dry_run: bool = False, runner: Any = None) -> dict[str, Any]:
    """Classify *rows* with *model*. Returns ``{"preds": [...], "est_usd", "cost_usd", "failed"}``;
    on a dry run, only the price. *system* (a frozen prompt) wins over building one from
    *examples_from*."""
    from wiki.batch import Runner

    tax = taxonomy()
    system = system or build_system(tax, few_shot(examples_from or [], tax))
    reqs = build_requests(rows, model, system)
    est = sum(r.est_usd for r, _ in reqs) * (1 if mode == "batch" else 2)
    if dry_run:
        return {"model": model, "requests": len(reqs), "est_usd": round(est, 4), "preds": None}
    runner = runner or Runner(output_dir, mode=mode, lane=LANE, subdir="_classes", exclusive=True)
    results, stats = runner.run(f"classify-{model}", [r for r, _ in reqs])
    preds = [UNCLASSIFIED] * len(rows)
    valid = set(tax.ids) | EXTRA_LABELS
    failed = 0
    for req, idx in reqs:
        res = results.get(req.custom_id)
        if res is None or not res.ok:
            failed += len(idx)
            continue
        for k, lab in enumerate(parse_labels(res.text or "", len(idx), valid)):
            preds[idx[k]] = lab
    return {"model": model, "requests": len(reqs), "est_usd": round(est, 4), "cost_usd": round(stats.cost_usd, 4),
            "reused": stats.reused, "failed": failed, "preds": preds}


MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5")
SYSTEM_FILE = f"system-cls-{PROMPT_VERSION}.txt"
GOLD_PREDS_FILE = f"gold_preds-cls-{PROMPT_VERSION}.json"


def consensus(labels: list[str]) -> str:
    """The class when every model gave the same one, else unclassified (#53: the only
    classifier that met the precision gate on the held-out set)."""
    return labels[0] if labels and labels[0] and all(x == labels[0] for x in labels) else UNCLASSIFIED


def classes_dir(output_dir: str | Path) -> Path:
    return Path(output_dir) / "_classes"


def frozen_system(output_dir: str | Path, gold: list[dict[str, Any]] | None = None, *,
                  freeze: bool = True) -> str | None:
    """The exact prompt the eval measured. Its few-shot examples come from the private dev gold
    set, so it is frozen under ``reports/_classes/`` (gitignored, mounted in the container) the
    first time the gold set is at hand. Without either, there's no prompt: a different one would
    be an unmeasured classifier.

    A frozen prompt whose instructions and classes are still the current ones is kept, examples and
    all: promoting a blind set changes which rows are dev, and new examples would be a new,
    unmeasured classifier under the same ``PROMPT_VERSION``. Without gold to rebuild from, a frozen
    prompt whose instructions or classes no longer match is not returned: that would be the same
    unmeasured classifier, and the caller cannot tell it from the measured one.

    ``freeze=False`` builds the prompt from *gold* without writing it: a dry run that only prices
    the eval measures nothing, so it must not replace the prompt the pack classifier uses."""
    path = classes_dir(output_dir) / SYSTEM_FILE
    if gold:
        if path.exists():
            frozen = path.read_text(encoding="utf-8")
            if frozen.split(EXAMPLES_HEAD)[0] == build_system(taxonomy(), {}):
                return frozen
        system = build_system(taxonomy(), few_shot(gold, taxonomy()))
        if not freeze:
            return system
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="utf-8") != system:
            path.write_text(system, encoding="utf-8")
        return system
    if not path.exists():
        return None
    frozen = path.read_text(encoding="utf-8")
    if frozen.split(EXAMPLES_HEAD)[0] != build_system(taxonomy(), {}):
        return None
    return frozen


def save_gold_preds(output_dir: str | Path, rows: list[dict[str, Any]], model: str, preds: list[str]) -> None:
    """Store *model*'s gold-set answers next to the other models'. The file holds every model,
    so the read-modify-write is locked against a concurrent run and the write is atomic: an
    interrupted save leaves the previous file whole."""
    import fcntl

    path = classes_dir(output_dir) / GOLD_PREDS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        # Merged: scoring one set keeps the answers for the others. The file is one prompt version's.
        data[model] = {**data.get(model, {}), **{r["id"]: p for r, p in zip(rows, preds, strict=True)}}
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def consensus_predictor(output_dir: str | Path) -> Callable[[dict[str, Any]], str] | None:
    """Predict the gold set from stored answers (no API call); None unless every model has them."""
    path = classes_dir(output_dir) / GOLD_PREDS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not all(m in data for m in MODELS):
        return None
    return lambda row: consensus([data[m].get(row["id"], UNCLASSIFIED) for m in MODELS])


def predictor(rows: list[dict[str, Any]], preds: list[str]) -> Callable[[dict[str, Any]], str]:
    by_id = {r["id"]: p for r, p in zip(rows, preds, strict=True)}
    return lambda row: by_id.get(row["id"], UNCLASSIFIED)
