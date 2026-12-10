"""A fresh blind held-out set for the finding classifier (#53, #360).

Once a prompt has been changed after its held-out results were seen, that set is dev data (``finding_class_llm``), so
measuring again needs findings nobody has labelled. This samples finding packs that are in no gold file and that a
static rule doesn't already class, in a fixed order (sha256 of a seed and the pack id), and snapshots their title and
description, so a later edit to a pack can't change what was labelled.

A person labels them on ``/ui/class-gold``, seeing the finding's text and its file path (repo-relative, so
``test_quality`` can be decided by location, v4): no class, no model answer, no repo. Each
label is written as a gold row (``set: test2``) to ``finding_classes_test2.jsonl`` in the eval dir, so the gold loader
and ``ai-audit eval classes`` score it as its own set while labelling goes on. When it is complete, the earlier
``test`` rows become ``dev`` and these become ``test`` (``promote``).
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor.finding_class import eval_dir

SET = "test2"
QUEUE_NAME = "class_blind_queue.json"
LABELS_NAME = f"finding_classes_{SET}.jsonl"
SIZE = 100


def queue_path(directory: Path | None = None) -> Path:
    return (directory or eval_dir()) / QUEUE_NAME


def labels_path(directory: Path | None = None) -> Path:
    return (directory or eval_dir()) / LABELS_NAME


def _order(seed: str, pid: str) -> str:
    return hashlib.sha256(f"{seed}:{pid}".encode()).hexdigest()


def build_queue(output_dir: str | Path, *, n: int = SIZE, directory: Path | None = None, force: bool = False,
                seed: str = SET) -> dict[str, Any]:
    """Sample *n* finding packs no gold file holds. Refuses to replace a queue that already has labels."""
    from auditor import finding_class_review as review
    from auditor import pack_classes

    path = queue_path(directory)
    if path.exists() and load_labels(directory) and not force:
        raise FileExistsError(f"{path} already has labels; pass force to start a new set")
    gold = {r["id"] for r in review.load_gold(directory, reviewed=False)}
    cands = []
    for p in pack_classes.finding_packs(Path(output_dir)):
        row = pack_classes._row(p)
        if row["id"] in gold or not row["title"].strip() or pack_classes.static_class(p):
            continue
        cands.append({"id": row["id"], "title": row["title"], "desc": row["desc"], "path": row["path"]})
    cands.sort(key=lambda r: _order(seed, r["id"]))
    q = {"set": SET, "seed": seed, "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
         "candidates": len(cands), "items": cands[:n]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(q, indent=1), encoding="utf-8")
    return q


def load_queue(directory: Path | None = None) -> dict[str, Any] | None:
    try:
        return json.loads(queue_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_labels(directory: Path | None = None) -> dict[str, dict[str, Any]]:
    p = labels_path(directory)
    if not p.exists():
        return {}
    out = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[r["id"]] = r
    return out


def page_queue(directory: Path | None = None) -> dict[str, Any] | None:
    """The queue with each item's saved label. Text only: what the labeller may see."""
    q = load_queue(directory)
    if q is None:
        return None
    labels = load_labels(directory)
    return {"set": q["set"], "generated_at": q["generated_at"],
            "items": [{**it, "label": (labels.get(it["id"]) or {}).get("label", "")} for it in q["items"]]}


def save_label(pid: str, label: str, *, directory: Path | None = None) -> dict[str, Any]:
    """Write one label as a gold row (``""`` removes it). Only a queued finding, and only a valid label."""
    from auditor import finding_class_review as review
    from auditor.finding_class import taxonomy

    q = load_queue(directory)
    item = next((it for it in (q or {}).get("items", []) if it["id"] == pid), None)
    if item is None:
        raise KeyError(pid)
    if label and label not in review._choices(taxonomy()):
        raise ValueError(f"not a class: {label!r}")
    labels = load_labels(directory)
    if label:
        labels[pid] = {"id": pid, "title": item["title"], "desc": item["desc"], "path": item.get("path", ""),
                       "label": label, "set": SET,
                       "at": datetime.now(UTC).isoformat(timespec="seconds")}
    else:
        labels.pop(pid, None)
    p = labels_path(directory)
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in labels.values()), encoding="utf-8")
    tmp.replace(p)  # whole file at once: a crash mid-write never leaves half a gold file
    return {"id": pid, "label": label, "labelled": len(labels), "total": len(q["items"])}


def promote(directory: Path | None = None) -> dict[str, int]:
    """Make the blind set the held-out set: every other gold file's ``test`` rows become ``dev``, these become
    ``test``. Each rewritten file is kept beside it as ``.bak`` first."""
    directory = directory or eval_dir()
    q = load_queue(directory)
    labels = load_labels(directory)
    if not q or len(labels) < len(q["items"]):
        raise ValueError(f"the blind set isn't complete ({len(labels)} of {len((q or {}).get('items', []))})")
    moved = {"test_to_dev": 0, "test2_to_test": 0}
    for p in sorted(directory.glob("finding_classes_*.jsonl")):
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
        changed = False
        for r in rows:
            if p.name == LABELS_NAME and r.get("set") == SET:
                r["set"], changed = "test", True
                moved["test2_to_test"] += 1
            elif p.name != LABELS_NAME and r.get("set") == "test":
                r["set"], changed = "dev", True
                moved["test_to_dev"] += 1
        if changed:
            p.with_suffix(".jsonl.bak").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
            p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return moved


# ── re-check against the written definitions ─────────────────────────────────
# A labeller can read a class more widely than its definition (by the consequence, not the mechanism). Then a person
# re-checks every row of the set whose label is one of RECHECK, on the same page with the definitions beside it. They see
# their first label but no model answer. The rows are picked by the labels alone. Each answer is a ``relabel`` entry in
# ``review_classes.jsonl``, which outranks the first label when the gold set loads (``finding_class_review``).
RECHECK = ("data_integrity", "silent_failure")
ROUND = f"recheck-{SET}"


def recheck_queue(directory: Path | None = None) -> list[dict[str, Any]]:
    """Rows of the set first labelled with a RECHECK class, each with its re-checked label ("" until checked)."""
    from auditor import finding_class_review as review

    reviews = review.load_reviews(directory)
    rows = sorted((r for r in load_labels(directory).values() if r["label"] in RECHECK),
                  key=lambda r: _order(ROUND, r["id"]))
    return [{"id": r["id"], "title": r["title"], "desc": r["desc"], "first": r["label"],
             "label": (reviews.get(r["id"]) or {}).get("relabel", "")} for r in rows]


def save_recheck(pid: str, label: str, *, directory: Path | None = None) -> dict[str, Any]:
    """Record one re-check (``""`` clears it; the first label counts as kept). Only a queued row, only a valid label."""
    from auditor import finding_class_review as review
    from auditor.finding_class import taxonomy

    if pid not in {it["id"] for it in recheck_queue(directory)}:
        raise KeyError(pid)
    if label and label not in review._choices(taxonomy()):
        raise ValueError(f"not a class: {label!r}")
    review._append(directory, {"id": pid, "relabel": label, "round": ROUND})
    q = recheck_queue(directory)
    return {"id": pid, "label": label, "labelled": sum(1 for it in q if it["label"]), "total": len(q)}
