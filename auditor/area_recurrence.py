"""Area recurrence (#336, re-scoped): a new finding in the same file as one resolved before it, close in meaning.

The pairwise judge (``recurrence_judge``) showed that the strict question, "fixing one would have fixed the
other", almost never comes up. Four models found about one such pair in 186. The labeller's positives were
something else: the same spot had the same kind of problem again after a fix. Ten of their eleven were in the
same file, and all were within cosine distance 0.19. That signal needs no model. It comes from the same file plus
a pgvector distance, and it says a fix should have been a sweep, not a patch.

Pieces:

- ``gate``: precision of the rule on the hand labels. Round 1 is used with the blind recheck laid over it. A hit
  is ``same_issue`` or ``same_area_other_issue``. It passes at ``rl.TARGET_PRECISION`` over at least
  ``rl.MIN_AT_THRESHOLD`` labelled pairs, the bar #334 set for a distance threshold. ``curve`` gives the same
  numbers at each threshold. The labelled pairs are ones the same-file matcher didn't link, so precision here is
  for what the rule adds.
- ``scan``: one pgvector query for active packs with a close, earlier-resolved pack in the same file.
- ``annotate``: marks the matches that meet the rule in a ``finding_embeddings.similar`` result for the pack page,
  only while the gate passes.

Evidence only, like the rest of #336: nothing here moves a pack status, a metric, dedupe or an autonomy level, and
no agent brief reads it.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

from auditor import finding_embeddings as fe
from auditor import recurrence_labels as rl

THRESHOLD = 0.14  # 14/14 labelled same-file pairs at or under it were same issue or same area (2026-12-05)
HITS = ("same_issue", "same_area_other_issue")
CURVE = (0.06, 0.08, 0.10, 0.12, 0.14, 0.16, 0.18, 0.20, 0.25, 0.30)


def merged_labels() -> dict[str, dict[str, str]]:
    """Round 1 with the blind recheck's calls laid over it."""
    return rl.load_labels() | rl.load_labels(rl.labels_path("recheck"))


def _same_file_pairs(output_dir: str | Path, labels: dict[str, dict[str, str]]) -> list[tuple[float, bool]]:
    q = rl.load_queue(output_dir)
    out = []
    for it in (q or {}).get("items") or []:
        lab = (labels.get(it["pair_id"]) or {}).get("label")
        if it.get("same_file") and lab in rl.LABELS and it.get("distance") is not None:
            out.append((float(it["distance"]), lab in HITS))
    return out


def _row(pairs: list[tuple[float, bool]], t: float) -> dict[str, Any]:
    sel = [hit for d, hit in pairs if d <= t]
    n, hits = len(sel), sum(sel)
    precision = hits / n if n else None
    return {"threshold": t, "n": n, "hits": hits, "precision": round(precision, 4) if precision is not None else None,
            "precision_ci95": rl.wilson(hits, n),
            "passes": n >= rl.MIN_AT_THRESHOLD and precision is not None and precision >= rl.TARGET_PRECISION}


def curve(output_dir: str | Path, labels: dict[str, dict[str, str]] | None = None,
          thresholds: tuple[float, ...] = CURVE) -> list[dict[str, Any]]:
    pairs = _same_file_pairs(output_dir, merged_labels() if labels is None else labels)
    return [_row(pairs, t) for t in thresholds]


def gate(output_dir: str | Path, labels: dict[str, dict[str, str]] | None = None, *,
         threshold: float = THRESHOLD) -> dict[str, Any]:
    """The rule's precision at *threshold* on the labels, and the loosest threshold on ``CURVE`` that passes."""
    pairs = _same_file_pairs(output_dir, merged_labels() if labels is None else labels)
    passing = [t for t in CURVE if _row(pairs, t)["passes"]]
    return _row(pairs, threshold) | {"labelled_same_file": len(pairs), "loosest_passing": max(passing, default=None),
                                     "target_precision": rl.TARGET_PRECISION, "min_pairs": rl.MIN_AT_THRESHOLD}


def _when(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    try:
        return datetime.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


def meets(match: dict[str, Any], anchor_detected_at: Any, *, threshold: float = THRESHOLD) -> bool:
    """A ``similar`` match meets the rule: same file, within *threshold*, and resolved before the anchor was found."""
    resolved, found = _when(match.get("resolved_at")), _when(anchor_detected_at)
    return bool(match.get("same_file") and match.get("status") == "resolved" and resolved and found
                and resolved < found and float(match.get("distance", 9)) <= threshold)


def annotate(res: dict[str, Any], gate_res: dict[str, Any], *, threshold: float = THRESHOLD) -> dict[str, Any]:
    """Mark each match in a ``similar`` result with ``area_recurrence``. It is never true while the gate fails."""
    anchor = (res.get("query") or {}).get("before")
    on = bool(gate_res.get("passes"))
    for m in res.get("matches") or []:
        m["area_recurrence"] = on and meets(m, anchor, threshold=threshold)
    res["area_recurrence"] = {"threshold": threshold, "gate_passes": on, "precision": gate_res.get("precision"),
                              "n": gate_res.get("n"), "evidence_only": True,
                              "any": any(m["area_recurrence"] for m in res.get("matches") or [])}
    return res


_SCAN = text(f"""
    SELECT l.pack_id AS pack_id, l.title AS title, l.status AS status, l.detected_at AS detected_at,
           r.pack_id AS resolved_pack_id, r.title AS resolved_title, r.resolved_at AS resolved_at,
           l.repo AS repo, l.file_path AS file_path, l.embedding <=> r.embedding AS distance
    FROM {fe.TABLE} l
    JOIN {fe.TABLE} r
      ON r.profile = l.profile AND r.embedder = l.embedder AND r.repo = l.repo AND r.file_path = l.file_path
     AND r.pack_id <> l.pack_id AND r.status = 'resolved' AND r.resolved_at < l.detected_at
    WHERE l.profile = :p AND l.status = ANY(:active) AND l.embedder NOT LIKE 'local-hash/%'
      AND l.file_path <> '' AND (CAST(:repo AS text) IS NULL OR l.repo = CAST(:repo AS text))
      AND l.embedding <=> r.embedding <= :maxd
    ORDER BY l.repo, l.file_path, distance
""")


def scan(*, engine: Any = None, repo: str = "", threshold: float = THRESHOLD) -> dict[str, Any]:
    """Active packs with a close, earlier-resolved pack in the same file: one row per pair, nearest first."""
    from auditor.agent_pack import ACTIVE_PACK_STATUSES

    eng = engine or fe._engine()
    with eng.connect() as conn:
        if not fe.available(conn):
            return {"available": False, "dialect": conn.dialect.name, "pairs": []}
        rows = conn.execute(_SCAN, {"p": fe._profile(), "active": list(ACTIVE_PACK_STATUSES),
                                  "repo": repo or None, "maxd": float(threshold)}).all()
    pairs = []
    for r in rows:
        d = r._asdict()
        d["distance"] = round(float(d["distance"]), 4)
        for f in ("detected_at", "resolved_at"):
            d[f] = d[f].isoformat() if d[f] else None
        pairs.append(d)
    return {"available": True, "threshold": threshold, "repo": repo or None, "evidence_only": True,
            "packs": len({p["pack_id"] for p in pairs}), "pairs": pairs}
