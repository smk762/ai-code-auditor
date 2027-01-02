"""Write finding classes onto packs (#53), so class packs (#54) can group them by the guard that
would eliminate them.

The writer is Haiku, Sonnet and Opus with the frozen, measured prompt, and a class is written only
when all three agree and the class has a guard. Everything else stays unclassified. These classes are
**unverified**: the classifier passed the gate on a held-out set its prompt had been shaped against,
and on a fresh blind set its written classes agreed with hand labels about 55% of the time (95% is the
gate). They stay because imperfect grouping beats none. That is safe because a class guard closes a
child only on rule evidence (``class_packs.judge_child``), never on the class alone. The pack page marks
a model-given class unverified (``by`` starts ``consensus:``). Each pack's answers are cached by a hash of its title and description in
``reports/_classes/pack_classes.json``, with the prompt version that gave them, so a pack is paid for
once and re-emits are free. A pack whose text changed is asked again, and a class that no longer holds
is removed. After a prompt version bump, only the packs whose earlier answers it must reconsider are
asked again (``finding_class_llm.RECONSIDER``).

The class goes on ``governance.finding_class`` as ``{id, guard, by, text_sha}`` and in INDEX.json.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

from auditor import finding_class_llm as llm
from auditor.finding_class import UNCLASSIFIED, taxonomy
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

CACHE = "pack_classes.json"
CONSENSUS_BY = "consensus:cls-"  # ``by`` of a class the models gave, then the prompt version
NON_FINDING_KINDS = frozenset({"world_model", "architecture", "extraction", "invariants", "class_guard",
    "module_cycle", "private_import", "readiness", "rule_fix", "cortex_dedupe", "verification"})


def enabled() -> bool:
    return os.getenv("AI_AUDIT_PACK_CLASSES", "1").strip().lower() not in {"0", "false", "no", "off"}


def text_sha(title: str, desc: str) -> str:
    return hashlib.sha256(f"{title}\n{desc}".encode()).hexdigest()[:16]


def _row(pack: dict[str, Any]) -> dict[str, Any]:
    nar = pack.get("narrative") or {}
    title, desc = str(nar.get("title") or ""), str(nar.get("description") or "")
    from auditor.finding_class import pack_rel_path

    return {"id": pack["work_item_id"], "title": title, "desc": desc, "path": pack_rel_path(pack),
            "sha": text_sha(title, desc)}


def _load_cache(output_dir: Path) -> dict[str, dict[str, Any]]:
    """The stored answers; {} when there are none, or (for a reader that only looks) none that can be read."""
    try:
        return _paid_answers(output_dir)
    except (OSError, ValueError):
        return {}


def _paid_answers(output_dir: Path) -> dict[str, dict[str, Any]]:
    """The stored answers for a run that pays for what is missing: {} only when there is no file. One that is there
    but can't be read raises, because reading it as empty would pay for every pack again."""
    p = llm.classes_dir(output_dir) / CACHE
    try:
        cache = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{p} can't be read, and every answer in it was paid for: restore it, or move it away to "
                         f"classify every pack again ({exc})") from exc
    if not isinstance(cache, dict):
        raise ValueError(f"{p} is not a mapping: restore it, or move it away to classify every pack again")
    return cache


def _save_cache(output_dir: Path, cache: dict[str, dict[str, Any]]) -> None:
    p = llm.classes_dir(output_dir) / CACHE
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(cache, indent=1, sort_keys=True))


def finding_packs(output_dir: Path) -> list[dict[str, Any]]:
    from auditor.agent_pack import _read_pack_yaml, packs_dir

    out = []
    for p in sorted(packs_dir(output_dir).glob("*.yaml")):
        d = _read_pack_yaml(p)
        if d and d.get("work_item_id") and d.get("kind") not in NON_FINDING_KINDS:
            out.append(d)
    return out


def decide(votes: dict[str, str]) -> str:
    """The class to write: the consensus, and only when that class has a guard."""
    tax = taxonomy()
    cls = llm.consensus([votes.get(m, UNCLASSIFIED) for m in llm.MODELS])
    c = tax.get(cls) if cls else None
    return cls if c and c.guard != "none" else UNCLASSIFIED


def static_class(pack: dict[str, Any]) -> str:
    """A static tool's rule names the class outright (suite rules, #55): no model needed."""
    from auditor.finding_class import classify, static_rule_id

    prov = pack.get("provenance") or {}
    source = str(prov.get("source") or "")
    rid = static_rule_id(str(prov.get("finding_id") or ""), source)
    if not rid:
        return UNCLASSIFIED
    m = classify("", source=source, rule_id=rid)
    return m.cls if m.rule.startswith("static:") else UNCLASSIFIED


def _version(entry: dict[str, Any] | None) -> str:
    return str((entry or {}).get("v") or "v1")  # entries from before versioning are v1's


def _votes(entry: dict[str, Any] | None, sha: str) -> dict[str, str]:
    """The answers cached for this text: empty when the text changed since, or when an earlier prompt gave them and
    the current one must ask again (``finding_class_llm.RECONSIDER``: some model named a class it carved up, the
    earlier answers are incomplete, or the version lists nothing it keeps)."""
    if (entry or {}).get("sha") != sha:
        return {}
    votes = dict((entry or {}).get("votes") or {})
    if _version(entry) == llm.PROMPT_VERSION:
        return votes
    carved = llm.RECONSIDER.get(llm.PROMPT_VERSION)
    if carved is None or not all(votes.get(m) for m in llm.MODELS) or carved & set(votes.values()):
        return {}
    return votes


def _kept(entry: dict[str, Any] | None, sha: str) -> dict[str, str] | None:
    """The class an earlier, complete consensus gave this same text, held while a newer prompt is asked again (#650):
    ``{"class", "v"}``, or None. A pack keeps it until a complete new consensus replaces it, so a version bump or a
    batch that fails part-way never strips a class it had. Text that changed since keeps nothing."""
    e = entry or {}
    if e.get("sha") != sha:
        return None
    if e.get("class"):
        return {"class": str(e["class"]), "v": _version(e)}
    k = e.get("kept")
    return {"class": str(k["class"]), "v": str(k.get("v") or "v1")} if isinstance(k, dict) and k.get("class") else None


def _held(cur: dict[str, Any], sha: str) -> dict[str, str] | None:
    """The consensus class a pack already carries for this same text, as :func:`_kept` gives it: what is left to hold
    on to when the cache has lost the pack's answers. A static rule's class isn't kept: the rule gives it again."""
    by = str(cur.get("by") or "")
    if cur.get("id") and cur.get("text_sha") == sha and by.startswith(CONSENSUS_BY):
        return {"class": str(cur["id"]), "v": by.removeprefix(CONSENSUS_BY)}
    return None


def run(output_dir: str | Path, *, dry_run: bool = False, mode: str = "batch", runner_factory: Any = None,
        public_base_url: str = "") -> dict[str, Any]:
    from auditor.agent_pack import AgentCodingPack, load_pack, pack_lock, rebuild_index, write_pack

    out = Path(output_dir)
    system = llm.frozen_system(out)
    packs = finding_packs(out)
    static = {d["work_item_id"]: static_class(d) for d in packs}
    if system is None and not any(static.values()):
        return {"skipped": "no frozen prompt (run `ai-audit eval classes --llm` once where the gold set is)"}
    cache = _paid_answers(out)
    rows = [_row(p) for p in packs]
    todo = [] if system is None else sorted(
        (r for r in rows if not static[r["id"]]
         and ("class" not in (cache.get(r["id"]) or {}) or not _votes(cache.get(r["id"]), r["sha"]))),
        key=lambda r: r["id"])
    # Per model, only the rows it hasn't answered yet: answers are cached as each model returns,
    # so a run that fails part-way keeps what it already paid for.
    need = {m: [r for r in todo if not _votes(cache.get(r["id"]), r["sha"]).get(m)] for m in llm.MODELS}
    priced = [llm.classify_rows(need[m], m, out, system=system, mode=mode, dry_run=True)
              for m in llm.MODELS if need[m]]
    est = round(sum(p["est_usd"] for p in priced), 4)
    if dry_run:
        return {"packs": len(rows), "to_classify": len(todo), "est_usd": est}
    cost = 0.0
    if todo:
        for m in llm.MODELS:
            if not need[m]:
                continue
            res = llm.classify_rows(need[m], m, out, system=system, mode=mode,
                                    runner=runner_factory() if runner_factory else None)
            cost += res.get("cost_usd") or 0.0
            preds = list(res.get("preds") or [])
            # A short or long reply was still paid for. The overlapping prefix lines up with the packs
            # sent first (a truncation) and extras past the packs have no row, so keep that prefix.
            # Packs with no answer here are asked again; a cached vote is not sent again next run.
            if len(preds) != len(need[m]):
                logger.warning("pack classes: %s returned %d answers for %d packs; keeping the aligned prefix",
                               m, len(preds), len(need[m]))
            n = min(len(preds), len(need[m]))
            for r, v in zip(need[m][:n], preds[:n], strict=True):
                if not v:
                    continue  # a failed request: ask again next run rather than cache a non-answer
                prev = cache.get(r["id"])
                votes = _votes(prev, r["sha"])
                votes[m] = v
                cache[r["id"]] = {"sha": r["sha"], "votes": votes, "v": llm.PROMPT_VERSION}
                if kept := _kept(prev, r["sha"]):
                    cache[r["id"]]["kept"] = kept
            _save_cache(out, cache)
        for r in todo:
            votes = _votes(cache.get(r["id"]), r["sha"])
            if votes and all(votes.get(m) for m in llm.MODELS):
                cache[r["id"]] = {"sha": r["sha"], "votes": votes, "class": decide(votes), "v": llm.PROMPT_VERSION}
        _save_cache(out, cache)
    tax = taxonomy()
    written = removed = 0
    by_class: dict[str, int] = {}
    # The model calls above can take hours: each pack is re-read under the pack lock and only its
    # finding_class changes, so a status or edit made meanwhile is never overwritten.
    with pack_lock(out):
        for r in rows:
            data = load_pack(out, r["id"])
            if data is None or _row(data)["sha"] != r["sha"]:
                continue  # gone, or its text changed since: the next run classifies the new text
            hit = cache.get(r["id"]) or {}
            cur = ((data.get("governance") or {}).get("finding_class") or {})
            by = f"{CONSENSUS_BY}{_version(hit)}"  # a kept earlier answer says which prompt gave it
            if static[r["id"]]:
                cls, by = static[r["id"]], f"static:{(data.get('provenance') or {}).get('source', '')}"
            elif _votes(hit, r["sha"]) and "class" in hit:  # a complete consensus for the current prompt
                cls = hit["class"]
            elif kept := _kept(hit, r["sha"]) or _held(cur, r["sha"]):  # asked again, not all answers in yet: keep it
                cls, by = kept["class"], f"{CONSENSUS_BY}{kept['v']}"
            else:
                cls = UNCLASSIFIED
            want = ({"id": cls, "guard": tax.get(cls).guard, "by": by, "text_sha": r["sha"]}  # type: ignore[union-attr]
                    if cls and tax.get(cls) else None)
            if cls:
                by_class[cls] = by_class.get(cls, 0) + 1
            if (cur or None) == want:
                continue
            pack = AgentCodingPack.from_dict(data)
            if want:
                pack.governance["finding_class"] = want
                written += 1
            else:
                pack.governance.pop("finding_class", None)
                removed += 1
            write_pack(pack, out, preserve_status=False)
        if written or removed:
            rebuild_index(out, public_base_url=public_base_url)
    return {"packs": len(rows), "classified_now": len(todo), "est_usd": est, "cost_usd": round(cost, 4),
            "written": written, "removed": removed, "with_class": sum(by_class.values()), "by_class": by_class}


def run_quietly(output_dir: str | Path, **kw: Any) -> dict[str, Any]:
    """Nightly step: never fails the run."""
    if not enabled():
        return {"skipped": "AI_AUDIT_PACK_CLASSES=0"}
    try:
        from conductor.publish import public_base_url

        return run(output_dir, public_base_url=public_base_url(), **kw)
    except Exception as exc:  # a classification failure must not fail the audit
        logger.exception("pack classes failed")
        return {"error": str(exc)}
