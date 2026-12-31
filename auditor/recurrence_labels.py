"""What does same-file matching miss? Hand labels on semantic recurrence candidates (#334, epic #333).

The current matcher (``agent_pack.link_recurrences``, ``trust_metrics.recurrence_metric``) links an issue
that comes back only in the **same file** with a similar title. This measures what it misses, before any
semantic match is allowed to count (#336, #337):

1. **Sample** ``SAMPLE`` resolved finding packs (seeded, so the queue is reproducible).
2. For each one, take its nearest **later** finding pack in the same repo by cosine distance
   (``finding_embeddings``, #335): detected after the resolution, within ``MAX_DISTANCE``, and not a pair
   the current matcher links or could link (``recurrence_of``, or same file with a reworded title).
3. A person **labels** each pair, blind to the distance:

   ============================  ===============================================================
   Label                         Meaning
   ============================  ===============================================================
   ``same_issue``                The resolved issue came back: moved, split or reworded (a miss)
   ``same_area_other_issue``     Same code or pattern, but a different defect
   ``unrelated``                 Nothing to do with each other
   ``unclear``                   Can't tell from what is shown (a skip: never counted)
   ============================  ===============================================================

4. :func:`report` gives the share of sampled resolved packs with a missed recurrence, with a 95% Wilson
   interval, split into moved/split (other file) and reworded (same file). It also gives precision by
   distance threshold, the loosest threshold that keeps ≥ 90% precision, the kill-line verdict against
   ``KILL_SHARE``, and the labelling time (the real cost). :func:`what_if` puts it in the gate's terms:
   rebuild the trust metrics with the labelled misses linked, and compare every trust unit's
   effectiveness (packs that came back, the verdict), harm run and rank.

Taking only the top-1 candidate per pack makes the share a lower bound. The queue
(``reports/recurrence_pairs.json``) and the labels (``AI_AUDIT_EVAL_DIR/recurrence_labels.json``) quote
findings, so both stay out of git. The labels are #336's first pairs.

This is a report. Nothing here changes a pack, a metric or a trust rank, and :func:`what_if` writes
nothing.
"""
from __future__ import annotations

import json
import math
import random
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import text

LABELS = ("same_issue", "same_area_other_issue", "unrelated")
UNCLEAR = "unclear"
LABEL_CHOICES = (*LABELS, UNCLEAR)
CHOICE_TEXT = {
    "same_issue": "Same issue came back (moved, split or reworded)",
    "same_area_other_issue": "Same area or pattern, different defect",
    "unrelated": "Unrelated",
    UNCLEAR: "Can't tell (skip)",
}
SAMPLE = 200
SEED = 334
MAX_DISTANCE = 0.30  # generous: the report finds the threshold; candidates past it are never labelled
TOP_K = 5  # nearest later packs fetched per resolved pack; the first one the matcher misses is queued
KILL_SHARE = 0.05
TARGET_PRECISION = 0.90
MIN_LABELS = 50
MIN_AT_THRESHOLD = 10  # labelled pairs a threshold needs before its precision is quoted
SESSION_GAP_S = 300  # labels further apart than this are separate sittings: the gap isn't labelling time
TEXT_LIMIT = 1500
QUEUE_NAME = "recurrence_pairs.json"
LABELS_NAME = "recurrence_labels.json"


# A recheck round (#336) re-labels a subset blind, against the judge's written definition, into its own file.
# The matched round (#724 follow-up) checks the matcher itself: pairs trust.regressed counts as a fix that didn't
# hold, mixed with same-file pairs it doesn't link, labelled against the recheck's definition. Its queue is its own.
ROUNDS = ("", "recheck", "matched")
MATCHED_NAME = "recurrence_matched.json"  # under the output dir: it quotes findings, so it stays out of git
# The matched round's answer key (which pairs the matcher links, and the rate they feed) lives apart from the queue
# a person labels from, and is read only to score the labels.
MATCHED_KEY_NAME = "recurrence_matched_key.json"
MATCHED_SAMPLE = 50
MATCHED_CONTROLS = 10
MATCHED_SEED = 724
RECHECK_CHOICE_TEXT = {
    "same_issue": "Same issue: fixing one would have fixed the other",
    "same_area_other_issue": "Same area or pattern, a distinct defect (each needs its own fix)",
    "unrelated": "Unrelated",
    UNCLEAR: "Can't tell (skip)",
}


def labels_path(round_: str = "") -> Path:
    from auditor.finding_class import eval_dir

    if round_ not in ROUNDS:
        raise ValueError(f"unknown labelling round {round_!r}")
    return eval_dir() / (f"recurrence_labels_{round_}.json" if round_ else LABELS_NAME)


RECHECK_PATH = Path("_recurrence_judge") / "recheck.json"  # under the output dir; written by recurrence_judge


def load_recheck(output_dir: str | Path) -> dict[str, Any] | None:
    """The recheck round (``recurrence_judge.build_recheck``): ``{"pairs", "disputed", "controls", ...}``."""
    try:
        data = json.loads((Path(output_dir) / RECHECK_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("pairs"), list) else None


def _round_pairs(output_dir: str | Path, round_: str) -> list[str] | None:
    """The round's pair ids in page order, or None for round 1 (the whole queue)."""
    if round_ != "recheck":
        return None
    rc = load_recheck(output_dir)
    return list(rc["pairs"]) if rc else []


# --- the queue --------------------------------------------------------------------------------------------------

def _matcher_links(new: dict[str, Any], old: dict[str, Any]) -> bool:
    """Whether today's matcher links, or could link, *new* as a return of *old*."""
    from auditor.finding_match import reworded_score

    if new.get("recurrence_of") == old["id"] or new.get("duplicate_of") == old["id"]:
        return True
    return (new.get("file_path") == old.get("file_path")
            and reworded_score(str(new.get("title") or ""), str(old.get("title") or ""),
                               new.get("line"), old.get("line")) > 0)


def _side(entry: dict[str, Any], pack: dict[str, Any]) -> dict[str, Any]:
    narrative = pack.get("narrative") or {}
    return {
        "pack_id": entry["id"], "title": entry.get("title") or "", "status": entry.get("status") or "",
        "path": entry.get("file_path") or "", "line": entry.get("line") or 0,
        "finding_type": narrative.get("finding_type") or "", "finding_class": entry.get("finding_class") or "",
        "detected_at": entry.get("detected_at") or "",
        "resolved_at": entry.get("status_updated_at") if entry.get("status") == "resolved" else "",
        "description": str(narrative.get("description") or "")[:TEXT_LIMIT],
    }


_CANDIDATES = text("""
    SELECT r.pack_id AS rid, c.pack_id AS nid, c.d
    FROM finding_embeddings r
    CROSS JOIN LATERAL (
        SELECT f.pack_id, f.embedding <=> r.embedding AS d
        FROM finding_embeddings f
        WHERE f.profile = r.profile AND f.embedder = r.embedder AND f.repo = r.repo AND f.pack_id <> r.pack_id
          AND f.detected_at > COALESCE(r.resolved_at, r.detected_at)
        ORDER BY d
        LIMIT :k) c
    WHERE r.profile = :p AND r.embedder = :emb AND r.pack_id = ANY(:ids) AND c.d <= :cap
    ORDER BY r.pack_id, c.d""")


def build_queue(output_dir: str | Path, *, engine: Any = None, embedder: Any = None, sample: int = SAMPLE,
                seed: int = SEED, max_distance: float = MAX_DISTANCE, write: bool = True) -> dict[str, Any]:
    """Sample resolved packs, find each one's nearest later pack the matcher misses, and write the queue.

    Labels already saved stay valid: a pair's id is ``<resolved id>><later id>``. Rebuilding with the same seed
    and data gives the same queue."""
    from auditor import finding_embeddings as fe
    from auditor.agent_pack import _index_entries, load_pack

    eng = engine or fe._engine()
    emb = embedder or fe.load_embedder()
    if not emb.matchable:
        raise ValueError(f"{emb.identity} vectors carry no meaning: set AI_AUDIT_FINDING_EMBEDDER=ollama")
    entries = {e["id"]: e for e in _index_entries(output_dir) if fe.is_finding_entry(e)}
    with eng.connect() as conn:
        if not fe.available(conn):
            raise RuntimeError("no finding_embeddings table: run `ai-audit embeddings init` and `backfill` first")
        embedded = {r[0] for r in conn.execute(
            text(f"SELECT pack_id FROM {fe.TABLE} WHERE profile = :p AND embedder = :e AND status = 'resolved'"),
            {"p": fe._profile(), "e": emb.identity})}
        pool = sorted(pid for pid in embedded if pid in entries)
        picked = sorted(random.Random(seed).sample(pool, min(sample, len(pool))))
        rows = conn.execute(_CANDIDATES, {"p": fe._profile(), "emb": emb.identity, "ids": picked, "k": TOP_K,
                                          "cap": float(max_distance)}).all()
    first: dict[str, tuple[str, float]] = {}
    for row in rows:  # nearest first per resolved pack
        rid, nid, d = str(row[0]), str(row[1]), cast(float, row[2])
        if rid in first or nid not in entries or _matcher_links(entries[nid], entries[rid]):
            continue
        first[rid] = (nid, float(d))
    items = []
    for rid, (nid, d) in sorted(first.items(), key=lambda kv: kv[0]):
        old, new = entries[rid], entries[nid]
        items.append({
            "pair_id": f"{rid}>{nid}", "repo": old.get("repo") or "", "distance": round(d, 4),
            "same_file": (old.get("file_path") or "") == (new.get("file_path") or ""),
            "resolved": _side(old, load_pack(output_dir, rid) or {}),
            "later": _side(new, load_pack(output_dir, nid) or {}),
        })
    random.Random(seed).shuffle(items)  # not sorted by repo or distance: the order mustn't hint at the answer
    queue = {"generated_at": datetime.now(UTC).isoformat(), "embedder": emb.identity, "seed": seed,
             "max_distance": max_distance, "top_k": TOP_K, "pool": len(pool), "sampled": picked,
             "items": items}
    if write:
        from auditor.fsutil import atomic_write_text

        atomic_write_text(Path(output_dir) / QUEUE_NAME, json.dumps(queue, indent=1))
    return queue


def load_queue(output_dir: str | Path, round_: str = "") -> dict[str, Any] | None:
    """The pair queue: round 1's (the recheck reorders a subset of it), or the matched round's own."""
    try:
        name = MATCHED_NAME if round_ == "matched" else QUEUE_NAME
        data = json.loads((Path(output_dir) / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("items"), list) else None


# --- labels -----------------------------------------------------------------------------------------------------

def load_labels(path: Path | None = None) -> dict[str, dict[str, str]]:
    """``{pair id: {"label", "at"}}``, or {} when there are none or the file can't be read."""
    try:
        data = json.loads((path or labels_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = data.get("labels") if isinstance(data, dict) else None
    return {k: v for k, v in (raw or {}).items() if isinstance(v, dict) and v.get("label") in LABEL_CHOICES}


def page_queue(output_dir: str | Path, labels: dict[str, dict[str, str]] | None = None, *,
               round_: str = "") -> dict[str, Any] | None:
    """What the labelling page shows: the queue without distances (labelling is blind to them). A recheck round
    shows only its pairs, in its shuffled order, with its own labels: never round 1's label, the models'
    verdicts, or which pairs are disputed."""
    q = load_queue(output_dir, round_)
    if q is None:
        return None
    labels = load_labels(labels_path(round_)) if labels is None else labels
    order = _round_pairs(output_dir, round_)
    raw = q["items"]
    if order is not None:
        by_id = {it["pair_id"]: it for it in raw}
        raw = [by_id[p] for p in order if p in by_id]
    items = [{k: v for k, v in it.items() if k not in ("distance", "matched")}
             | {"label": (labels.get(it["pair_id"]) or {}).get("label", "")} for it in raw]
    text = RECHECK_CHOICE_TEXT if round_ else CHOICE_TEXT
    return {"generated_at": q.get("generated_at"), "items": items, "round": round_,
            "choices": [{"id": c, "label": text[c]} for c in LABEL_CHOICES],
            "labelled": sum(1 for it in items if it["label"] in LABELS),
            "min_sample": len(items) if round_ else MIN_LABELS,
            "sampled": len(q.get("sampled") or [])}


def save_label(pair_id: str, label: str, *, output_dir: str | Path, path: Path | None = None,
               now: datetime | None = None, round_: str = "") -> dict[str, Any]:
    """Record one hand label with its time (``""`` removes it). The pair must be in the queue (and in the
    round, for a recheck). Locked, so two tabs can't drop each other's labels."""
    import fcntl

    from argus_cortex.fs import safe_join

    from auditor.fsutil import atomic_write_text

    if label and label not in LABEL_CHOICES:
        raise ValueError(f"unknown label {label!r}")
    q = load_queue(output_dir, round_)
    if q is None or pair_id not in {it.get("pair_id") for it in q["items"]}:
        raise KeyError(pair_id)
    order = _round_pairs(output_dir, round_)
    if order is not None and pair_id not in order:
        raise KeyError(pair_id)
    target = path or labels_path(round_)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = safe_join(target.parent, f".{target.name}.lock", label="labels lock")
    with lock_path.open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict) or not isinstance(data.get("labels") or {}, dict):
            raise ValueError(f"{target} is not a labels file ({{\"labels\": {{pair id: ...}}}}): fix it by hand")
        labels = dict(data.get("labels") or {})
        if label:
            labels[pair_id] = {"label": label, "at": (now or datetime.now(UTC)).isoformat()}
        else:
            labels.pop(pair_id, None)
        atomic_write_text(target, json.dumps({**data, "labels": labels}, indent=1, sort_keys=True))
    return {"pair_id": pair_id, "label": label,
            "labelled": sum(1 for v in labels.values() if isinstance(v, dict) and v.get("label") in LABELS)}


# --- the report -------------------------------------------------------------------------------------------------

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval for k successes in n."""
    if n <= 0:
        return None
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return round(max(0.0, mid - half), 4), round(min(1.0, mid + half), 4)


def labelling_seconds(labels: dict[str, dict[str, str]]) -> int:
    """Time spent labelling: the gaps between consecutive labels, leaving out breaks over ``SESSION_GAP_S``."""
    times = sorted(t for v in labels.values() if (t := _ts(v.get("at"))))
    return int(sum(g for a, b in zip(times[:-1], times[1:], strict=True) if (g := (b - a).total_seconds()) <= SESSION_GAP_S))


def _ts(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw))
    except ValueError:
        return None


def report(output_dir: str | Path, labels: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """The #334 numbers. ``insufficient`` below ``MIN_LABELS`` counted labels. A sampled pack with no candidate
    has no missed recurrence; an ``unclear`` or unlabelled pair is left out of the hit rate."""
    q = load_queue(output_dir)
    if q is None:
        return {"status": "no_queue"}
    labels = load_labels() if labels is None else labels
    items = {it["pair_id"]: it for it in q["items"]}
    # a partially written entry (no "label", or a label that isn't a choice) is an unlabelled pair, not a crash
    in_queue = {pid: v for pid, v in labels.items() if pid in items and isinstance(v, dict)}
    got = {pid: lab for pid, v in in_queue.items() if (lab := v.get("label")) in LABEL_CHOICES}
    counts = Counter(got.values())
    counted = {pid: lab for pid, lab in got.items() if lab in LABELS}
    sampled = len(q.get("sampled") or [])
    out: dict[str, Any] = {
        "informational": True, "embedder": q.get("embedder"), "pool": q.get("pool"), "sampled": sampled,
        "candidates": len(items), "labels": {c: counts[c] for c in LABEL_CHOICES}, "n": len(counted),
        "min_sample": MIN_LABELS,
        "labelling_minutes": round(labelling_seconds(in_queue) / 60, 1),
    }
    if len(counted) < MIN_LABELS or not sampled:
        # no sampled list (missing or empty) is not a measured share of zero: that would read as "stop"
        return {**out, "status": "insufficient"}
    # share of sampled packs with a missed recurrence = P(the pack has a candidate) x P(same issue | a labelled
    # pair). The first factor is known exactly; the labelled pairs are a random subset (the queue is shuffled), so
    # the interval is the hit rate's, scaled. Counting the candidate-less packs whole while only some pairs are
    # labelled would bias the share down.
    hits = [items[pid] for pid, lab in counted.items() if lab == "same_issue"]
    with_candidate = len(items) / sampled if sampled else 0.0
    share = with_candidate * len(hits) / len(counted)
    hit_ci = wilson(len(hits), len(counted))
    ci = (round(with_candidate * hit_ci[0], 4), round(with_candidate * hit_ci[1], 4)) if hit_ci else None
    verdict = ("stop" if ci and ci[1] < KILL_SHARE else "continue" if ci and ci[0] >= KILL_SHARE
               else "inconclusive")
    pairs = sorted(((items[pid]["distance"], lab == "same_issue") for pid, lab in counted.items()))
    curve, best = [], None
    for i, (d, _) in enumerate(pairs):
        if i + 1 < len(pairs) and pairs[i + 1][0] == d:
            continue
        upto = pairs[: i + 1]
        tp = sum(1 for _, ok in upto if ok)
        prec = tp / len(upto)
        curve.append({"max_distance": d, "pairs": len(upto), "same_issue": tp, "precision": round(prec, 4)})
        if len(upto) >= MIN_AT_THRESHOLD and prec >= TARGET_PRECISION:
            best = curve[-1]
    return {**out, "status": "measured", "with_candidate": round(with_candidate, 4),
            "hit_rate": round(len(hits) / len(counted), 4), "hit_rate_ci95": hit_ci,
            "missed_share": round(share, 4), "missed_share_ci95": ci, "kill_share": KILL_SHARE,
            "verdict": verdict,
            "missed": {"other_file": sum(1 for h in hits if not h["same_file"]),
                       "same_file_reworded": sum(1 for h in hits if h["same_file"])},
            "precision_curve": curve, "threshold_at_target": best, "target_precision": TARGET_PRECISION}


# --- the matched round: does the matcher's "came back" mean the same defect? ----------------------------------

def build_matched(output_dir: str | Path, *, sample: int = MATCHED_SAMPLE, controls: int = MATCHED_CONTROLS,
                  seed: int = MATCHED_SEED, write: bool = True, report_: dict[str, Any] | None = None,
                  came_back: dict[str, dict[str, Any]] | None = None,
                  packs: list[Any] | None = None) -> dict[str, Any]:
    """Sample the pairs ``trust.regressed`` counts (a resolved pack and the later pack that matched it) and mix in
    same-file pairs the matcher doesn't link, so a pair's presence doesn't give its answer away. Both kinds come from
    the gate's rule over the last ``trust_metrics.TREND_DAYS`` days, not its own shorter window: the share is applied to
    later weeks, and one week is a thin, uneven sample. Built from the
    trust report's own inputs (``trust_metrics.build``), unless *report_*, *came_back* and *packs* are given.

    Scan-finding evidence has no later pack to show and is left out (2 of 373 on 2026-12-12)."""
    from auditor import trust_metrics as tm
    from auditor.agent_pack import _index_entries, load_pack
    from auditor.finding_match import came_back_score

    if report_ is None or came_back is None or packs is None:
        came_back, packs = {}, []
        report_ = tm.build(output_dir, came_back_out=came_back, packs_out=packs)
    rec = report_.get("recurrence") or {}
    rec = rec.get("recent_30") or rec
    built = datetime.now(UTC)

    def recent(fixed: datetime | None, seen: datetime | None) -> bool:
        return bool(fixed and seen and tm.fix_in_window(fixed, built, tm.TREND_DAYS) and tm.soon_back(fixed, seen))

    entries = {e["id"]: e for e in _index_entries(output_dir)}
    rng = random.Random(seed)

    def counted(c: dict[str, Any]) -> str:
        """The later pack to judge this return by: the best match when it came back within the week the gate looks at,
        else the earliest, which is what made the gate count it. A weak early match shown in place of a clear one would
        read as "not the same defect" when it did come back in time. "" when there is no pack to show."""
        fixed = tm._parse_ts(c.get("fixed_at"))
        for later, at in (("later", "at"), ("first_later", "first_at")):
            if c.get(later) and recent(fixed, tm._parse_ts(c.get(at))):
                return str(c[later])
        return ""

    matched = sorted((pid, shown) for pid, c in came_back.items()
                     if c.get("kind") == "regressed" and pid in entries and (shown := counted(c)) in entries)
    picked = rng.sample(matched, min(sample, len(matched)))
    by_file: dict[tuple[str, str], list[Any]] = {}
    for q in packs:
        if q.is_finding and not q.duplicate_of and q.detected_at:
            by_file.setdefault((q.repo, q.path), []).append(q)
    pool = []
    for p in packs:
        t = p.resolved_since() if p.is_finding and p.status == "resolved" and p.path else None
        if t is None or p.id in came_back or p.id not in entries:
            continue
        later = [q for q in by_file.get((p.repo, p.path), []) if q.id != p.id and q.run_id != p.run_id
                 and q.detected_at > t and recent(t, q.detected_at) and q.id in entries and came_back_score(p.title, q.title, p.line, q.line) == 0]
        if later:
            pool.append((p.id, min(later, key=lambda q: q.detected_at).id))
    pool.sort()
    picked_controls = rng.sample(pool, min(controls, len(pool)))
    items = []
    for (rid, nid), is_match in [(x, True) for x in picked] + [(x, False) for x in picked_controls]:
        old, new = entries[rid], entries[nid]
        items.append({"pair_id": f"{rid}>{nid}", "repo": old.get("repo") or "", "matched": is_match,
                      "same_file": (old.get("file_path") or "") == (new.get("file_path") or ""),
                      "resolved": _side(old, load_pack(output_dir, rid) or {}),
                      "later": _side(new, load_pack(output_dir, nid) or {})})
    rng.shuffle(items)
    now = built.isoformat()
    key = {"generated_at": now, "seed": seed, "observed": rec.get("observed"), "regressed": rec.get("regressed"),
           "rate": rec.get("rate"), "matched_pool": len(matched), "control_pool": len(pool),
           "matched": {it["pair_id"]: it["matched"] for it in items}}
    blind = {"generated_at": now, "sampled": [i["pair_id"] for i in items],
             "items": [{k: v for k, v in it.items() if k != "matched"} for it in items]}
    if write:
        from auditor.fsutil import atomic_write_text

        atomic_write_text(Path(output_dir) / MATCHED_KEY_NAME, json.dumps(key, indent=1))
        atomic_write_text(Path(output_dir) / MATCHED_NAME, json.dumps(blind, indent=1))
    return {**key, **blind, "items": items}


def load_matched_key(output_dir: str | Path) -> dict[str, Any]:
    """The matched round's answer key, or {} when there is none. A queue written before the key had its own file
    carried it inline (``matched`` per item, the rate at the top): that is read as the key."""
    try:
        data = json.loads((Path(output_dir) / MATCHED_KEY_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("matched"), dict):
            return data
    except (OSError, ValueError):
        pass
    q = load_queue(output_dir, "matched") or {}
    # a legacy item may carry "matched" but no pair_id, or not be a record at all: it is skipped, not fatal
    items = [it for it in q.get("items") or [] if isinstance(it, dict) and "pair_id" in it]
    if not any("matched" in it for it in items):
        return {}
    return {k: q.get(k) for k in ("observed", "regressed", "rate")} | {
        "matched": {it["pair_id"]: bool(it.get("matched")) for it in items}}


def fresh_round_refusal(output_dir: str | Path, seed: int, labels: Path | None = None) -> str:
    """Why a matched round with *seed* can't be drawn yet, or "". A new seed means a fresh blind sample (#754): saved
    labels would pre-fill any pair it draws again, so they must be archived first. The same seed redraws the same
    round, where keeping its labels is the point."""
    queue = load_queue(output_dir, "matched")
    # the seed lives in the key file, not the blinded queue (it would let a labeller redraw the answers);
    # a queue written before the split still carries it inline
    old_seed = load_matched_key(output_dir).get("seed", (queue or {}).get("seed"))
    target = labels or labels_path("matched")
    if queue is None or old_seed == seed or not target.exists():
        return ""
    return (f"seed {seed} draws a fresh round, but {target} holds the last one's labels: move it aside first, "
            "so no pair is shown already labelled")


def matched_report(output_dir: str | Path, labels: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """How often the matcher's "came back" is the same defect (precision), and ``trust.regressed`` corrected by it,
    under both readings: same defect only, or same defect or same area. Controls: same-file pairs it didn't link
    that were labelled the same defect (misses, or labelling noise)."""
    q = load_queue(output_dir, "matched")
    if q is None:
        return {"status": "no_queue"}
    key = load_matched_key(output_dir)
    if not key:
        return {"status": "no_key"}
    labels = load_labels(labels_path("matched")) if labels is None else labels
    is_match = key["matched"]
    got = {it["pair_id"]: (bool(is_match.get(it["pair_id"])), (labels.get(it["pair_id"]) or {}).get("label", ""))
           for it in q["items"] if it["pair_id"] in is_match}
    m = [lab for is_m, lab in got.values() if is_m and lab in LABELS]
    c = [lab for is_m, lab in got.values() if not is_m and lab in LABELS]
    rate = key.get("rate")
    out: dict[str, Any] = {"informational": True, "rate": rate, "regressed": key.get("regressed"),
                           "observed": key.get("observed"), "matched_labelled": len(m), "controls_labelled": len(c),
                           "labels": dict(Counter(m)), "control_labels": dict(Counter(c)),
                           "labelling_minutes": round(labelling_seconds(
                               {p: v for p, v in labels.items() if p in got}) / 60, 1)}
    if not m:
        return {**out, "status": "insufficient"}
    for name, ok in (("same_issue", {"same_issue"}), ("same_area", {"same_issue", "same_area_other_issue"})):
        k = sum(1 for lab in m if lab in ok)
        ci = wilson(k, len(m))
        out[name] = {"precision": round(k / len(m), 4), "precision_ci95": ci,
                     "corrected_rate": round(rate * k / len(m), 4) if rate is not None else None,
                     "corrected_rate_ci95": [round(rate * b, 4) for b in ci] if rate is not None and ci else None}
    return {**out, "status": "measured" if len(m) >= MIN_AT_THRESHOLD else "insufficient"}


# --- in the gate's terms ----------------------------------------------------------------------------------------

def missed_links(output_dir: str | Path, labels: dict[str, dict[str, str]] | None = None) -> dict[str, str]:
    """``{later pack id: resolved pack id}`` for every pair labelled ``same_issue``."""
    q = load_queue(output_dir) or {"items": []}
    labels = load_labels() if labels is None else labels
    return {it["later"]["pack_id"]: it["resolved"]["pack_id"] for it in q["items"]
            if (labels.get(it["pair_id"]) or {}).get("label") == "same_issue"}


def what_if(output_dir: str | Path, links: dict[str, str] | None = None, *, build: Any = None,
            now: datetime | None = None) -> dict[str, Any]:
    """Would the labelled misses move a trust rank? Rebuild the trust metrics twice, as they are and with each miss
    linked by ``recurrence_of``, and compare every (agent, tier) unit's effectiveness (packs that came back and the
    verdict), harm run and rank under the autonomy policy (``autonomy.compute``). Writes nothing.

    *build* is ``trust_metrics.build`` (injectable for tests); it is called with ``packs_hook``."""
    import dataclasses

    from auditor import autonomy, trust_metrics

    links = missed_links(output_dir) if links is None else links
    build = build or trust_metrics.build
    now = now or datetime.now(UTC)

    def linked(packs: list[Any]) -> list[Any]:
        return [dataclasses.replace(p, recurrence_of=links[p.id]) if p.id in links and not p.recurrence_of else p
                for p in packs]

    before = build(output_dir, now=now)
    after = build(output_dir, now=now, packs_hook=linked)
    cfg = autonomy.load_config()
    ub, ua = (autonomy.compute(r.get("by_unit") or {}, cfg, now) for r in (before, after))
    changed = []
    for key in sorted(set(ub) | set(ua)):
        b, a = ub.get(key) or {}, ua.get(key) or {}
        eb, ea = b.get("effectiveness") or {}, a.get("effectiveness") or {}
        pair = {"came_back": [eb.get("came_back"), ea.get("came_back")],
                "verdict": [eb.get("verdict"), ea.get("verdict")],
                **{k: [b.get(k), a.get(k)] for k in ("run", "rank", "eligible_for")}}
        if all(x == y for x, y in pair.values()):
            continue
        changed.append({"unit": key, **pair,
                        "verdict_flips": (b.get("rank"), b.get("eligible_for")) != (a.get("rank"), a.get("eligible_for"))})
    rec_b, rec_a = before.get("recurrence") or {}, after.get("recurrence") or {}
    return {"links": len(links), "effectiveness_signal": cfg.effectiveness_signal,
            "overall_rate": [rec_b.get("rate"), rec_a.get("rate")],
            "overall_regressed": [rec_b.get("regressed"), rec_a.get("regressed")],
            "units_changed": changed,
            "verdict_flips": [c["unit"] for c in changed if c["verdict_flips"]]}
