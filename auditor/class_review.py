"""Class review (#360): what the embedding neighbourhood says about the finding-class taxonomy.

A class is written onto a pack only when three models agree (``pack_classes``). The rest stay unclassified on
purpose. This report asks what the neighbourhoods of active packs say:

1. ``suggestions``: an unclassed pack whose close classed neighbours mostly share one class.
2. ``new_class``: a cluster of unclassed packs that are close to each other and to no classed pack. This is a
   mistake that recurs and has no name.
3. ``split``: a class whose packs fall into two or more separate tight groups (too coarse).
4. ``boundary``: close pairs whose classes differ (too fine, or overlapping rules).

The vectors are class-free. The finding embeddings (``finding_embeddings.finding_text``) put the class in the
embedded text, which pulls same-class packs together and makes any class-agreement number circular. So this
report embeds its own text (title, finding type, short description, no class) with the same finding embedder,
caches the vectors by text hash under the output dir, and loads them into a temporary pgvector table for one
self-join. Nothing is stored in the database.

``agreement`` measures section 1 before anyone trusts it: each classed pack's class predicted from its classed
neighbours by the same vote, leave-one-out.

Evidence only: nothing here writes a class onto a pack, a class pack or a guard. A taxonomy change that follows
(``config/finding_classes.yaml``) is a classifier change, recorded with ``ai-audit harness-change add``.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_cortex.hashing import sha256_hex
from sqlalchemy import text

from auditor import finding_embeddings as fe
from auditor.fsutil import atomic_write_text

THRESHOLD = 0.12  # the loosest threshold where the neighbour vote stayed at 100% (49/49, 2026-12-05)
MIN_VOTES = 2  # classed neighbours a suggestion needs
MIN_SHARE = 2 / 3  # of the classed neighbours, the share the top class needs
MIN_CLUSTER = 3  # packs in a new-class or split group
EXAMPLES = 4
VERDICT_TEXT = {  # what the class models said about a new-class group
    "no_agreed_class": "no agreed class: a gap in the taxonomy",
    "existing_class_without_guard": "the models agree on a class that has no guard, so it is never written",
    "outside_taxonomy": "the models agree on a label outside the taxonomy",
    "agreed_guarded_class": "the models agree on a guarded class (not written yet, or a stale index)",
}
SUBDIR = "_class_review"
CACHE_NAME = "vectors.json"
REPORT_NAME = "report.json"


# --- the packs and their class-free vectors ----------------------------------------------------------------------

def review_text(pack: dict[str, Any]) -> str:
    """Title, finding type and a short description: ``finding_embeddings.finding_text`` without the class."""
    narrative = pack.get("narrative") or {}
    parts = [fe.normalise(narrative.get("title") or ""), str(narrative.get("finding_type") or ""),
             fe._clip(fe.normalise(narrative.get("description") or ""), fe.SUMMARY_CHARS)]
    return "\n".join(p for p in parts if p)


def active_packs(output_dir: str | Path, *, repo: str = "") -> list[dict[str, Any]]:
    """Active finding packs: ``{pack_id, repo, title, file_path, finding_class, text}``."""
    from auditor.agent_pack import ACTIVE_PACK_STATUSES, _index_entries, load_pack

    out = []
    for e in _index_entries(output_dir):
        if e.get("status") not in ACTIVE_PACK_STATUSES or not fe.is_finding_entry(e):
            continue
        name = str(e.get("repo") or "")
        if repo and name != repo:
            continue
        pack = load_pack(output_dir, e["id"])
        if not pack:
            continue
        t = review_text(pack)
        if t:
            out.append({"pack_id": e["id"], "repo": name, "title": str(e.get("title") or ""),
                        "file_path": str(e.get("file_path") or ""), "finding_class": str(e.get("finding_class") or ""),
                        "text": t})
    return out


def _sha(identity: str, t: str) -> str:
    return sha256_hex(f"{identity}\n{t}".encode())[:24]


def vectors(output_dir: str | Path, packs: list[dict[str, Any]], *, embedder: fe.Embedder | None = None,
            embed: Any = None) -> dict[str, list[float]]:
    """``{pack_id: vector}``, embedding only texts not in the cache. *embed* is a test seam (texts -> vectors)."""
    emb = embedder or fe.load_embedder()
    if not emb.matchable:
        raise ValueError(f"{emb.identity} vectors carry no meaning: set AI_AUDIT_FINDING_EMBEDDER (e.g. ollama)")
    path = Path(output_dir) / SUBDIR / CACHE_NAME
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    keys = {p["pack_id"]: _sha(emb.identity, p["text"]) for p in packs}
    todo = [p for p in packs if keys[p["pack_id"]] not in cache]
    live = set(keys.values())
    for i in range(0, len(todo), fe.BATCH):
        chunk = todo[i:i + fe.BATCH]
        texts = [p["text"] for p in chunk]
        if embed is not None:
            got = embed(texts)
        else:
            with fe.embedding_session(emb, caller="class review") as session:
                got = session(texts)
        for p, v in zip(chunk, got, strict=True):
            cache[keys[p["pack_id"]]] = v
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps({k: v for k, v in cache.items() if k in live}))
    return {pid: cache[k] for pid, k in keys.items()}


def close_pairs(vecs: dict[str, list[float]], threshold: float, *, engine: Any = None) -> list[tuple[str, str, float]]:
    """Every pair within *threshold* (cosine distance), from one self-join over a temporary pgvector table."""
    if not vecs:
        return []
    eng = engine or fe._engine()
    dim = len(next(iter(vecs.values())))
    with eng.begin() as conn:
        if not fe.available(conn):
            raise RuntimeError("the class review needs Postgres with pgvector (finding embeddings unavailable)")
        conn.execute(text(f"CREATE TEMP TABLE class_review_vec (pack_id text PRIMARY KEY, v vector({dim})) "
                          "ON COMMIT DROP"))
        conn.execute(text("INSERT INTO class_review_vec VALUES (:id, CAST(:v AS vector))"),
                     [{"id": pid, "v": fe._vec_literal(v)} for pid, v in vecs.items()])
        rows = conn.execute(text("SELECT a.pack_id, b.pack_id, a.v <=> b.v FROM class_review_vec a "
                                 "JOIN class_review_vec b ON b.pack_id > a.pack_id WHERE a.v <=> b.v <= :t"),
                            {"t": float(threshold)}).all()
    return [(a, b, round(float(d), 4)) for a, b, d in rows]


# --- the report -------------------------------------------------------------------------------------------------

def _vote(classes: list[str]) -> str:
    """The class the neighbours agree on, or "" when they don't (``MIN_VOTES``, ``MIN_SHARE``)."""
    c = Counter(x for x in classes if x)
    if not c:
        return ""
    top, n = c.most_common(1)[0]
    return top if n >= MIN_VOTES and n / sum(c.values()) >= MIN_SHARE else ""


def _components(nodes: set[str], edges: list[tuple[str, str, float]]) -> list[list[str]]:
    parent = {n: n for n in nodes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, _ in edges:
        if a in parent and b in parent:
            parent[find(a)] = find(b)
    groups: dict[str, list[str]] = defaultdict(list)
    for n in nodes:
        groups[find(n)].append(n)
    return sorted((sorted(g) for g in groups.values()), key=lambda g: (-len(g), g[0]))


def model_answers(output_dir: str | Path) -> dict[str, str]:
    """``{pack id: label}`` where the three class models agreed (``pack_classes`` cache), guarded class or not.
    A pack stays unclassed on the page when its agreed class has no guard: this tells that apart from no answer."""
    from auditor import pack_classes

    out = {}
    for pid, row in pack_classes._load_cache(Path(output_dir)).items():
        # A partial cache row, or a row of failed (None / "") answers, is not three models agreeing.
        votes_dict = (row or {}).get("votes") or {}
        vals = [v for v in votes_dict.values() if isinstance(v, str) and v]
        if len(vals) == 3 and len(set(vals)) == 1:
            out[pid] = vals[0]
    return out


def guarded_classes() -> set[str]:
    from auditor.finding_class import taxonomy

    return {c.id for c in taxonomy().classes if c.guard and c.guard != "none"}


def _group_verdict(said: list[str], guarded: set[str], known: set[str]) -> tuple[str, str]:
    """What the class models said about a cluster of unclassed packs: (verdict, the class they agreed on)."""
    c = Counter(x for x in said if x)
    if not said or not c:
        return "no_agreed_class", ""
    top, n = c.most_common(1)[0]
    if n / len(said) < MIN_SHARE:
        return "no_agreed_class", ""
    if top in guarded:
        return "agreed_guarded_class", top  # written on the next pack_classes pass, or a stale index
    if top in known:
        return "existing_class_without_guard", top
    return "outside_taxonomy", top


def build(packs: list[dict[str, Any]], pairs: list[tuple[str, str, float]], *,
          threshold: float = THRESHOLD, said: dict[str, str] | None = None,
          guarded: set[str] | None = None, known: set[str] | None = None) -> dict[str, Any]:
    """*said*: the class models' agreed answers (``model_answers``); *guarded* / *known*: the taxonomy's classes
    with a guard / all of them. Without them a new-class group's verdict is "no_agreed_class"."""
    said, guarded, known = said or {}, guarded or set(), known or set()
    by_id = {p["pack_id"]: p for p in packs}
    cls = {pid: p["finding_class"] for pid, p in by_id.items()}
    nbrs: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for a, b, d in pairs:
        if a in by_id and b in by_id:
            nbrs[a].append((b, d))
            nbrs[b].append((a, d))

    def show(pid: str, d: float | None = None) -> dict[str, Any]:
        p = by_id[pid]
        return {"pack_id": pid, "repo": p["repo"], "title": p["title"], "finding_class": p["finding_class"],
                "models_said": said.get(pid, ""), "file_path": p["file_path"],
                **({"distance": d} if d is not None else {})}

    # agreement: would the vote have named each classed pack's own class? (leave-one-out)
    predicted = right = 0
    for pid, c in cls.items():
        if not c:
            continue
        v = _vote([cls[n] for n, _ in nbrs[pid]])
        if v:
            predicted += 1
            right += v == c
    classed = sum(1 for c in cls.values() if c)

    suggestions = []
    for pid, c in cls.items():
        if c:
            continue
        near = sorted(nbrs[pid], key=lambda x: x[1])
        v = _vote([cls[n] for n, _ in near])
        if v:
            votes = Counter(cls[n] for n, _ in near if cls[n])
            suggestions.append({"pack": show(pid), "suggested": v, "votes": dict(votes),
                                "neighbours": [show(n, d) for n, d in near if cls[n]][:EXAMPLES]})
    suggestions.sort(key=lambda s: (-s["votes"][s["suggested"]], s["pack"]["pack_id"]))

    lonely = {pid for pid, c in cls.items() if not c and not any(cls[n] for n, _ in nbrs[pid])}
    new_class = []
    for g in _components(lonely, [(a, b, d) for a, b, d in pairs if a in lonely and b in lonely]):
        if len(g) < MIN_CLUSTER:
            continue
        verdict, agreed = _group_verdict([said.get(pid, "") for pid in g], guarded, known)
        new_class.append({"size": len(g), "verdict": verdict, "models_agreed": agreed,
                          "models_said": dict(Counter(said.get(pid) or "(no agreement)" for pid in g)),
                          "packs": [show(pid) for pid in g][:EXAMPLES + 2]})

    split = []
    for c in sorted({c for c in cls.values() if c}):
        members = {pid for pid, x in cls.items() if x == c}
        # Connected components already put every pack of the class in exactly one group.
        # A split is two or more tight groups, but packs outside those clusters still belong
        # to the class: dropping them makes ``packs`` disagree with the sum of the sizes.
        # The listed packs are the whole group, not a sample, so a size is never a count
        # the list does not back.
        components = _components(members, [(a, b, d) for a, b, d in pairs if a in members and b in members])
        if sum(1 for g in components if len(g) >= MIN_CLUSTER) >= 2:
            split.append({"finding_class": c, "packs": len(members),
                          "groups": [{"size": len(g), "packs": [show(pid) for pid in g]} for g in components]})

    cross: dict[tuple[str, str], list[tuple[str, str, float]]] = defaultdict(list)
    for a, b, d in pairs:
        ca, cb = cls.get(a, ""), cls.get(b, "")
        if ca and cb and ca != cb:
            cross[tuple(sorted((ca, cb)))].append((a, b, d))
    boundary = [{"classes": list(k), "pairs": len(v),
                 "examples": [{"a": show(a), "b": show(b), "distance": d} for a, b, d in sorted(v, key=lambda x: x[2])
                              [:EXAMPLES]]}
                for k, v in sorted(cross.items(), key=lambda kv: -len(kv[1]))]

    return {"generated_at": datetime.now(UTC).isoformat(), "threshold": threshold, "evidence_only": True,
            "packs": len(packs), "classed": classed, "unclassed": len(packs) - classed, "pairs": len(pairs),
            "agreement": {"classed_packs": classed, "predicted": predicted, "right": right,
                          "precision": round(right / predicted, 4) if predicted else None,
                          "coverage": round(predicted / classed, 4) if classed else None},
            "suggestions": suggestions, "new_class": new_class, "split": split, "boundary": boundary}


def run(output_dir: str | Path, *, threshold: float = THRESHOLD, repo: str = "", engine: Any = None,
        embedder: fe.Embedder | None = None, embed: Any = None, save: bool = True) -> dict[str, Any]:
    """Build the report and keep it (``SUBDIR/REPORT_NAME``) for the page and the API to read."""
    packs = active_packs(output_dir, repo=repo)
    from auditor.finding_class import taxonomy

    vecs = vectors(output_dir, packs, embedder=embedder, embed=embed)
    res = build(packs, close_pairs(vecs, threshold, engine=engine), threshold=threshold,
                said=model_answers(output_dir), guarded=guarded_classes(),
                known={c.id for c in taxonomy().classes}) | {"repo": repo or None}
    if save:
        path = Path(output_dir) / SUBDIR / REPORT_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(res, indent=1), encoding="utf-8")
    return res


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        return json.loads((Path(output_dir) / SUBDIR / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def markdown(res: dict[str, Any]) -> str:
    """The report as markdown, finding titles wrapped as untrusted repo data."""
    from auditor import untrusted

    a = res["agreement"]
    lines = [f"# Class review (threshold {res['threshold']})", "",
             (f"{res['packs']} active packs ({res['classed']} classed, {res['unclassed']} unclassed), {res['pairs']} "
              "close pairs. Class-free vectors. Evidence only."), "",
             (f"**Neighbour vote, leave-one-out on classed packs:** {a['right']}/{a['predicted']} right "
              f"(precision {a['precision']}, coverage {a['coverage']})."), ""]

    def titles(ps: list[dict[str, Any]]) -> str:
        return untrusted.block("\n".join(f"- [{p['finding_class'] or 'unclassed'}] {p['repo']}: "
                                         f"{' '.join(p['title'].split())}" for p in ps))

    lines += [f"## 1. Suggestions ({len(res['suggestions'])})", ""]
    for s in res["suggestions"]:
        lines += [f"- `{s['pack']['pack_id']}` → **{s['suggested']}** (votes {s['votes']})",
                  titles([s["pack"], *s["neighbours"]])]
    lines += ["", f"## 2. New class candidates ({len(res['new_class'])})", ""]
    for g in res["new_class"]:
        lines += [f"- {g['size']} unclassed packs, close to each other and to no classed pack: "
                  f"**{VERDICT_TEXT.get(g.get('verdict', ''), g.get('verdict', ''))}**"
                  + (f" (`{g['models_agreed']}`)" if g.get("models_agreed") else ""), titles(g["packs"])]
    lines += ["", f"## 3. Split candidates ({len(res['split'])})", ""]
    for s in res["split"]:
        lines.append(f"- **{s['finding_class']}** ({s['packs']} packs): groups of "
                     f"{', '.join(str(g['size']) for g in s['groups'])}")
        for g in s["groups"][:3]:
            lines.append(titles(g["packs"]))
    lines += ["", f"## 4. Boundary candidates ({len(res['boundary'])})", ""]
    for b in res["boundary"]:
        lines += [f"- **{b['classes'][0]}** / **{b['classes'][1]}**: {b['pairs']} close pairs",
                  titles([x for e in b["examples"] for x in (e["a"], e["b"])])]
    return "\n".join(lines) + "\n"
