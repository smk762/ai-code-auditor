"""A fresh blind held-out set for the finding classifier (#53, #360).

Once a prompt has been changed after its held-out results were seen, that set is dev data (``finding_class_llm``), so
measuring again needs findings nobody has labelled. This samples finding packs that are in no gold file and that a
static rule doesn't already class, in a fixed order (sha256 of a seed and the pack id), and snapshots their title and
description, so a later edit to a pack can't change what was labelled.

A person labels them on ``/ui/class-gold``, seeing the finding's text and its file path (repo-relative, so
``test_quality`` can be decided by location, v4): no class, no model answer, no repo. Each
label is written as a gold row of the queue's own set (``test2``, then ``test3``, ...) to ``finding_classes_<set>.jsonl``
in the eval dir, so the gold loader and ``ai-audit eval classes`` score it as its own set while labelling goes on. When
it is complete, every earlier ``test`` row becomes ``dev`` and these become ``test`` (``promote``). Each new queue takes
the next unused name, so a promoted set's rows are never in the file the next set writes.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import tempfile
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_name

from auditor.finding_class import eval_dir
from auditor.fsutil import atomic_write_text
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

_SAVE = threading.Lock()

SET = "test2"  # the first blind set's name; a queue written before set names rotated has no other
QUEUE_NAME = "class_blind_queue.json"
SIZE = 100


def queue_path(directory: Path | None = None) -> Path:
    return (directory or eval_dir()) / QUEUE_NAME


def current_set(directory: Path | None = None) -> str:
    """The set the current queue labels into."""
    return (load_queue(directory) or {}).get("set") or SET


def labels_path(directory: Path | None = None, name: str | None = None) -> Path:
    """The gold file of set *name* (default: the queue's). A set name read from the queue file is data: one that
    isn't a single safe file-name segment raises ``PathRefused`` (a ``ValueError``)."""
    return (directory or eval_dir()) / f"finding_classes_{safe_name(name or current_set(directory), label='set')}.jsonl"


def _next_set(directory: Path) -> str:
    """``test<k>`` for the first k >= 2 that no gold file and no queue has used."""
    used = {p.name.removeprefix("finding_classes_").split(".")[0] for p in directory.glob("finding_classes_*.jsonl*")}
    used.add(current_set(directory) if queue_path(directory).exists() else "")
    k = 2
    while f"test{k}" in used:
        k += 1
    return f"test{k}"


def _unpromoted(directory: Path | None = None) -> bool:
    """Whether the current queue has labels still in its own set (not yet promoted to ``test``)."""
    name = current_set(directory)
    return any(r.get("set") == name for r in load_labels(directory).values())


def _order(seed: str, pid: str) -> str:
    return hashlib.sha256(f"{seed}:{pid}".encode()).hexdigest()


def build_queue(output_dir: str | Path, *, n: int = SIZE, directory: Path | None = None, force: bool = False,
                seed: str = "") -> dict[str, Any]:
    """Sample *n* finding packs no gold file holds. Refuses to replace a queue that already has labels."""
    from auditor import finding_class_review as review
    from auditor import pack_classes

    path = queue_path(directory)
    if path.exists() and _unpromoted(directory) and not force:
        raise FileExistsError(f"{path} has labels not yet promoted; pass force to start a new set")
    name = current_set(directory) if path.exists() and not load_labels(directory) else _next_set(directory or eval_dir())
    gold = {r["id"] for r in review.load_gold(directory, reviewed=False)}
    cands = []
    for p in pack_classes.finding_packs(Path(output_dir)):
        row = pack_classes._row(p)
        if row["id"] in gold or not row["title"].strip() or pack_classes.static_class(p):
            continue
        cands.append({"id": row["id"], "title": row["title"], "desc": row["desc"], "path": row["path"]})
    seed = seed or name
    cands.sort(key=lambda r: _order(seed, r["id"]))
    q = {"set": name, "seed": seed, "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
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
    out: dict[str, dict[str, Any]] = {}
    # One torn or hand-mangled line must not hide the others. A file with no readable row still raises, so a
    # wholly corrupt labels file is not mistaken for an empty set (the overview says it could not be read).
    failed: Exception | None = None
    for n, line in enumerate(read_text_lenient(p).splitlines(), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            out[r["id"]] = r
        except json.JSONDecodeError as exc:
            failed = exc
            logger.warning("%s:%d: skipping unparseable label line", p, n)
        except (KeyError, TypeError) as exc:
            failed = exc
            logger.warning("%s:%d: skipping label line without an id", p, n)
    if not out and failed is not None:
        raise failed
    return out


def page_queue(directory: Path | None = None) -> dict[str, Any] | None:
    """The queue with each item's saved label. Text only: what the labeller may see."""
    q = load_queue(directory)
    if q is None:
        return None
    labels = load_labels(directory)
    return {"set": q["set"], "generated_at": q["generated_at"],
            "items": [{**it, "label": (labels.get(it["id"]) or {}).get("label", "")} for it in q["items"]]}


@contextmanager
def _file_lock(p: Path) -> Iterator[None]:
    """Process-level exclusive lock beside *p*. Callers must already hold ``_SAVE``."""
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _write_jsonl(p: Path, rows: list[dict[str, Any]]) -> None:
    """Whole-file atomic write: a crash mid-write never leaves half a gold file."""
    atomic_write_text(p, "".join(json.dumps(r) + "\n" for r in rows))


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
    p = labels_path(directory)
    # one lock for threads in this process and for other processes: two saves used to read the same snapshot
    # and the later write dropped the earlier label, and they shared one ``.tmp`` path
    with _SAVE, _file_lock(p):
        labels = load_labels(directory)
        if label:
            labels[pid] = {"id": pid, "title": item["title"], "desc": item["desc"],
                           "path": item.get("path", ""), "label": label, "set": current_set(directory),
                           "at": datetime.now(UTC).isoformat(timespec="seconds")}
        else:
            labels.pop(pid, None)
        _write_jsonl(p, list(labels.values()))
    return {"id": pid, "label": label, "labelled": len(labels), "total": len(q["items"])}


def _require_complete(q: dict[str, Any] | None, labels: dict[str, dict[str, Any]]) -> None:
    """Every queued item has a label. A count can't tell: a stale label would stand in for a missing one."""
    ids = [it["id"] for it in (q or {}).get("items", [])]
    missing = [pid for pid in ids if pid not in labels]
    # a present queue with no items is vacuously labelled; that is not a complete blind set
    if not q or not ids or missing:
        raise ValueError(f"the blind set isn't complete ({len(ids) - len(missing)} of {len(ids)} labelled; "
                         f"missing: {', '.join(missing[:10])}{' ...' if len(missing) > 10 else ''})")


def _claim_bak(p: Path, tmp: Path) -> Path:
    """Name ``tmp`` as the first free backup of ``p``, atomically and without overwriting anything.

    ``dest.exists()`` and then ``os.replace`` was a check-then-act: another auditor that claimed the same free
    name in between had its backup silently replaced and lost. ``os.link`` creates the name only if it is free
    and fails on one that isn't, so the check and the claim are one step; the loser of that race advances to the
    next name instead of replacing the winner. The temp name goes once the backup name is claimed: the backup
    keeps the bytes alone."""
    n = 1
    while True:
        dest = p.with_suffix(".jsonl.bak" if n == 1 else f".jsonl.bak.{n}")
        try:
            os.link(tmp, dest)
        except FileExistsError:
            n += 1
            continue
        with suppress(OSError):
            tmp.unlink()
        return dest


def _backup(p: Path) -> Path:
    """Copy ``p`` to the first free ``.jsonl.bak``, ``.jsonl.bak.2``, ... An earlier backup is never overwritten.

    The copy is the source bytes, newline endings included. They land in a temp file in the same directory, are
    fsynced, then linked to the backup name (:func:`_claim_bak`), so a failed write removes the partial file and
    does not claim the backup name, and a backup another process named at the same moment is not replaced."""
    fd, tmp_name = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.bak.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(p.read_bytes())
            out.flush()
            os.fchmod(out.fileno(), p.stat().st_mode & 0o777)
            os.fsync(out.fileno())
        return _claim_bak(p, tmp)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def promote(directory: Path | None = None) -> dict[str, int]:
    """Make the blind set the held-out set: every other gold file's ``test`` rows become ``dev``, these become
    ``test``. Each rewritten file is kept beside it first as ``.bak`` (``.bak.2``, ... on later runs).

    The blind rows are known by the queue's ids, not by their ``set`` field (which this rewrites), so a second run or
    a retry after a partial one leaves them ``test`` instead of demoting them with the rest."""
    directory = directory or eval_dir()
    q = load_queue(directory)
    if not q:
        _require_complete(q, {})
    name = (q or {}).get("set") or SET
    mine_path = labels_path(directory, name)
    mine = mine_path.name
    blind = {it["id"] for it in (q or {}).get("items", [])}
    moved = {"test_to_dev": 0, "blind_to_test": 0}
    with _SAVE, ExitStack() as stack:
        paths = sorted(set(directory.glob("finding_classes_*.jsonl")) | {mine_path})
        for p in paths:
            stack.enter_context(_file_lock(p))
        labels = load_labels(directory)
        _require_complete(q, labels)
        for p in paths:
            if not p.exists():
                continue
            rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
            changed = False
            for r in rows:
                if p.name == mine and r.get("id") in blind:
                    if r.get("set") != "test":
                        r["set"], changed = "test", True
                        moved["blind_to_test"] += 1
                elif r.get("set") == "test":
                    r["set"], changed = "dev", True
                    moved["test_to_dev"] += 1
            if changed:
                _backup(p)
                _write_jsonl(p, rows)
    return moved


# ── re-check against the written definitions ─────────────────────────────────
# A labeller can read a class more widely than its definition (by the consequence, not the mechanism). Then a person
# re-checks every row of the set whose label is one of RECHECK, on the same page with the definitions beside it. They see
# their first label but no model answer. The rows are picked by the labels alone. Each answer is a ``relabel`` entry in
# ``review_classes.jsonl``, which outranks the first label when the gold set loads (``finding_class_review``).
RECHECK = ("data_integrity", "silent_failure")


def _round(directory: Path | None = None) -> str:
    return f"recheck-{current_set(directory)}"


def recheck_queue(directory: Path | None = None) -> list[dict[str, Any]]:
    """Rows of the set first labelled with a RECHECK class, each with its re-checked label ("" until checked)."""
    from auditor import finding_class_review as review

    reviews = review.load_reviews(directory)
    rows = sorted((r for r in load_labels(directory).values() if r["label"] in RECHECK),
                  key=lambda r: _order(_round(directory), r["id"]))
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
    review._append(directory, {"id": pid, "relabel": label, "round": _round(directory)})
    q = recheck_queue(directory)
    return {"id": pid, "label": label, "labelled": sum(1 for it in q if it["label"]), "total": len(q)}


# ── settling a scored set ───────────────────────────────────────────────────
# Once a complete set is scored, a miss is either the classifier's or the label's. A person re-picks every finding the
# consensus missed (by family), mixed in a fixed order with as many it got right, and is told neither which is which nor
# what they or any model said first. Re-checking the misses alone could only raise the score: the others show how often
# a label moves anyway. Each answer is a ``final`` entry in ``review_classes.jsonl``, which replaces the label.
SETTLE_NAME = "class_settle_queue.json"


def build_settle(output_dir: str | Path, *, directory: Path | None = None) -> dict[str, Any]:
    """Pick the rows to settle in the current, complete, scored set. One round per set: the same one if built before."""
    from auditor import finding_class_llm as llm
    from auditor.finding_class import taxonomy

    directory = directory or eval_dir()
    if (q := load_settle(directory)) is not None:
        return q
    queue, labels, name = load_queue(directory), load_labels(directory), current_set(directory)
    _require_complete(queue, labels)
    predict, tax = llm.consensus_predictor(output_dir), taxonomy()
    got = {pid: predict(r) for pid, r in labels.items() if r["label"] != "unclear"} if predict else {}
    got = {pid: p for pid, p in got.items() if p}
    if not got:
        raise ValueError(f"{name} has no stored answers: score it first (ai-audit eval classes --llm ... --set {name})")
    order = sorted(got, key=lambda pid: _order(f"settle-{name}", pid))
    missed = [pid for pid in order if tax.family(got[pid]) != tax.family(labels[pid]["label"])]
    missed_set = set(missed)
    agreed = [pid for pid in order if pid not in missed_set][:len(missed)]
    ids = sorted(missed + agreed, key=lambda pid: _order(f"settle-show-{name}", pid))
    q = {"set": name, "generated_at": datetime.now(UTC).isoformat(timespec="seconds"), "ids": ids}
    (directory / SETTLE_NAME).write_text(json.dumps(q, indent=1), encoding="utf-8")
    return q


def load_settle(directory: Path | None = None) -> dict[str, Any] | None:
    """The settle round of the current set, or None."""
    try:
        q = json.loads(((directory or eval_dir()) / SETTLE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # valid JSON that isn't an object (a list, string, number, null) is as unusable as a missing round: no q.get
    if not isinstance(q, dict):
        return None
    return q if q.get("set") == current_set(directory) else None


def settle_queue(directory: Path | None = None) -> list[dict[str, Any]]:
    """The round's findings as the labeller may see them: text, path, and their re-pick ("" until made)."""
    from auditor import finding_class_review as review

    q = load_settle(directory) or {"ids": []}
    rows, reviews = load_labels(directory), review.load_reviews(directory)
    return [{**{k: rows[pid].get(k, "") for k in ("id", "title", "desc", "path")},
             "label": (reviews.get(pid) or {}).get("final", "")} for pid in q["ids"] if pid in rows]


def save_settle(pid: str, label: str, *, directory: Path | None = None) -> dict[str, Any]:
    """Record one re-pick. Only a queued row, only a valid label; picking again replaces it."""
    from auditor import finding_class_review as review
    from auditor.finding_class import taxonomy

    if pid not in {it["id"] for it in settle_queue(directory)}:
        raise KeyError(pid)
    if label not in review._choices(taxonomy()):
        raise ValueError(f"not a class: {label!r}")
    review._append(directory, {"id": pid, "final": label, "round": f"settle-{current_set(directory)}"})
    q = settle_queue(directory)
    return {"id": pid, "label": label, "labelled": sum(1 for it in q if it["label"]), "total": len(q)}
