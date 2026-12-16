"""Quick jump: what the web app's search box offers as you type, from files and the audit DB alone.

``jump("leak repo:forge")`` finds packs by id or title words, repos, runs and wiki pages. It calls no model and no
search service, so it answers when rag-chat is down; the box asks ``GET /audit/search`` for meaning-based hits beside
it. The pack index is a 16 MB file, so its searchable part is kept in memory until the file changes.
"""
from __future__ import annotations

import difflib
import itertools
import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor.page_section import section
from auditor.ui import PACK_STATUSES, SEVERITIES

PER_KIND = 8  # rows of one kind in an answer
WIKI_TTL_S = 60.0
RECENT_RUNS = 400  # runs whose ids are searched, newest first
FILTERS = ("repo", "severity", "status")
_FILTER = re.compile(r"^(repo|severity|status):(.*)$", re.IGNORECASE)
_WORD = re.compile(r"[a-z][a-z0-9_]{3,}")
# An open pack is what a person is most likely after; a closed one is history.
_STATUS_RANK = {"in_progress": 0, "claimed": 0, "unverified": 1, "open": 1, "resolved": 2, "wontfix": 3, "obsolete": 4}


@dataclass(frozen=True)
class _Pack:
    id: str
    title: str
    repo: str
    severity: str
    status: str
    text: str  # what words are looked up in, lower case


@dataclass(frozen=True)
class _Index:
    stamp: tuple[int, int]
    packs: tuple[_Pack, ...]
    words: frozenset[str]  # every word of every title, for "did you mean"


_lock = threading.Lock()
_cached: dict[str, _Index] = {}
_wiki_cached: dict[str, tuple[float, list[tuple[str, str, str]]]] = {}


def _index(output_dir: str | Path) -> _Index:
    from auditor.agent_pack import index_path

    path = index_path(output_dir)
    try:
        st = path.stat()
    except FileNotFoundError:
        return _Index((0, 0), (), frozenset())
    stamp = (st.st_mtime_ns, st.st_size)
    with _lock:
        hit = _cached.get(str(path))
        if hit is not None and hit.stamp == stamp:
            return hit
        entries = json.loads(path.read_text(encoding="utf-8")).get("packs") or []
        packs, words = [], set()
        for e in entries:
            if not isinstance(e, dict) or not e.get("id"):
                continue
            title = " ".join(str(e.get("title") or e["id"]).split())
            packs.append(_Pack(id=str(e["id"]), title=title, repo=str(e.get("repo") or ""),
                               severity=str(e.get("severity") or "").upper(), status=str(e.get("status") or "open"),
                               text=f"{title} {e.get('file_path') or ''}".lower()))
            words.update(_WORD.findall(title.lower()))
        _cached[str(path)] = out = _Index(stamp, tuple(packs), frozenset(words))
        return out


def parse(q: str) -> tuple[list[str], dict[str, str], str]:
    """``"leak repo:forge sev"`` → its words, its filters, and its last part if that is still being typed."""
    parts = q.split()
    words, filters = [], {}
    for p in parts:
        m = _FILTER.match(p)
        if m and m.group(2):
            filters[m.group(1).lower()] = m.group(2)
        elif not m:
            words.append(p.lower())
    return words, filters, "" if not parts or q[-1:].isspace() else parts[-1]


def _packs(idx: _Index, words: list[str], filters: dict[str, str]) -> list[dict[str, Any]]:
    if not words and not filters:
        return []
    repo, sev, status = (filters.get(k, "").lower() for k in FILTERS)
    needle = " ".join(words)
    found = []
    for p in idx.packs:
        if (repo and repo not in p.repo.lower()) or (sev and not p.severity.lower().startswith(sev)) \
                or (status and not p.status.startswith(status)):
            continue
        pid = p.id.lower()
        if needle and (needle == pid or pid.endswith(f"-{needle}")):
            rank = 0
        elif needle and f"-{needle}" in pid:
            rank = 1
        elif all(w in p.text for w in words):
            rank = 2 if needle in p.text else 3
        elif needle in pid:  # last: a short word such as "add" is inside many an id's hash
            rank = 4
        else:
            continue
        sev_rank = SEVERITIES.index(p.severity) if p.severity in SEVERITIES else len(SEVERITIES)
        found.append((rank, _STATUS_RANK.get(p.status, 5), sev_rank, p.id, p))
    found.sort(key=lambda t: t[:4])
    return [{"kind": "pack", "id": p.id, "title": p.title, "note": p.repo, "url": f"/ui/packs/{quote(p.id, safe='')}",
             "severity": p.severity, "status": p.status} for *_, p in found[:PER_KIND]]


def _item(kind: str, ident: str, title: str, note: str, url: str) -> dict[str, Any]:
    return {"kind": kind, "id": ident, "title": title, "note": note, "url": url, "severity": "", "status": ""}


def _repo_names() -> list[str]:
    from auditor.config import load_ecosystem_config

    return sorted(r.name for r in load_ecosystem_config().repos)


def _runs(words: list[str]) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from auditor import ui
    from auditor.db import AuditRun

    with ui._db_session() as s:
        rows = s.execute(select(AuditRun.run_id, AuditRun.pipeline, AuditRun.status)
                         .order_by(AuditRun.started_at.desc()).limit(RECENT_RUNS)).all()
    return [_item("run", r, r, f"{p} · {str(st).replace('_', ' ')}", f"/ui/runs/{quote(r, safe='')}")
            for r, p, st in rows if all(w in f"{r} {p}".lower() for w in words)][:PER_KIND]


def _wiki_pages(output_dir: str | Path) -> list[tuple[str, str, str]]:
    """(repo, slug, title) of every built wiki page. Kept for ``WIKI_TTL_S``: reading them also checks how far each
    wiki is behind its repo, about a tenth of a second the box would spend on every key."""
    from auditor.ui_wiki import wiki_repos

    key, now = str(output_dir), time.monotonic()
    with _lock:
        hit = _wiki_cached.get(key)
    if hit is not None and now - hit[0] < WIKI_TTL_S:
        return hit[1]
    pages = [(r["repo"], p["slug"], p["title"]) for r in wiki_repos(output_dir)["repos"] for p in r["pages"]]
    with _lock:
        _wiki_cached[key] = (now, pages)
    return pages


def _wiki(output_dir: str | Path, words: list[str], repo: str) -> list[dict[str, Any]]:
    return [_item("wiki", f"{name}/{slug}", title, name, f"/ui/wiki/{quote(name, safe='')}/{quote(slug, safe='')}")
            for name, slug, title in _wiki_pages(output_dir)
            if repo in name.lower() and all(w in f"{name} {title} {slug}".lower() for w in words)][:PER_KIND]


def _completions(last: str, repos: list[str]) -> list[str]:
    """What the part being typed could become: ``sev`` → ``severity:``, ``repo:for`` → ``repo:forge``."""
    m = _FILTER.match(last)
    if not m:
        return [f"{f}:" for f in FILTERS if len(last) > 1 and f.startswith(last.lower())]
    key, typed = m.group(1).lower(), m.group(2).lower()
    values = {"repo": repos, "severity": [s.lower() for s in SEVERITIES], "status": PACK_STATUSES}[key]
    if typed in values:
        return []
    return [f"{key}:{v}" for v in sorted(values, key=lambda v: not v.lower().startswith(typed)) if typed in v.lower()][:PER_KIND]


def _nearest(idx: _Index, words: list[str], filters: dict[str, str], repos: list[str]) -> str:
    """The nearest query that finds something: the same words with no filter, or with each unknown word replaced by a
    known one it resembles. "" when there is none."""
    if filters and _packs(idx, words, {}):
        return " ".join(words)
    known = idx.words | {r.lower() for r in repos}
    vocabulary = sorted(known)
    options = [[w] if w in known else difflib.get_close_matches(w, vocabulary, n=4, cutoff=0.7) or [w] for w in words]
    for guess in itertools.islice(itertools.product(*options), 32):
        if list(guess) != words and (_packs(idx, list(guess), {}) or any(" ".join(guess) in r.lower() for r in repos)):
            return " ".join(guess)
    return ""


def jump(output_dir: str | Path, q: str) -> dict[str, Any]:
    """Rows to jump to for *q*, best first within each kind. One source that can't be read is named in ``errors``
    and the rest still answer."""
    words, filters, last = parse(q)
    errors: list[str] = []
    none: list[str] = []
    repos = section("repos", _repo_names, none, errors, page="jump")
    idx = section("packs", lambda: _index(output_dir), _Index((0, 0), (), frozenset()), errors, page="jump")
    in_repo = filters.get("repo", "").lower()
    items: list[dict[str, Any]] = []
    if words and set(filters) <= {"repo"}:
        items += [_item("repo", r, r, "", f"/ui/repos?q={quote(r, safe='')}") for r in repos
                  if in_repo in r.lower() and all(w in r.lower() for w in words)][:PER_KIND]
    items += _packs(idx, words, filters)
    if words and not filters:
        items += section("runs", lambda: _runs(words), [], errors, page="jump")
    if words and set(filters) <= {"repo"}:
        items += section("wiki", lambda: _wiki(output_dir, words, in_repo), [], errors, page="jump")
    return {"q": q, "items": items, "complete": _completions(last, repos),
            "did_you_mean": "" if items or not words else _nearest(idx, words, filters, repos), "errors": errors}
