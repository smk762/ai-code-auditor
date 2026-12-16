"""The wiki viewer: repo list, per-repo page tree, pages rendered server-side.

Pages come from ``reports/wiki/<repo>/`` (written by ``wiki.build``). Citations
``[path:Lx-Ly]`` become links to the GitHub blob at the SHA the page was built from, so a
reader lands on the exact lines the claim was checked against even after ``dev`` moves on.
The "behind" badge compares that SHA with the ``dev`` tip from the merge-poll state.
"""
from __future__ import annotations

import html
import json
import logging
import posixpath
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from auditor import ui

logger = logging.getLogger(__name__)

CITE = re.compile(r"\[([\w./@+-]+?\.\w+):L(\d+)(?:-L?(\d+))?\]")
# A citation the model wrote as a link to the file ("[a.py:L3](a.py)", "[a.py:L3](#)") is the same citation: the
# address leads nowhere on these pages, so it is taken with it.
_LINKED_CITE = re.compile(CITE.pattern + r"(?:\((?!https?:)[^()\s]*\))?")
_FENCE = re.compile(r"^\s*(```|~~~)")


def _wiki_root(output_dir: str | Path) -> Path:
    return Path(output_dir) / "wiki"


_REPO_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def _repo_dir(output_dir: str | Path, repo: str) -> Path | None:
    """``wiki/<repo>``, or None unless *repo* is one plain path segment (it comes from the URL)."""
    if not isinstance(repo, str) or not _REPO_NAME.fullmatch(repo) or set(repo) == {"."}:
        return None
    return _wiki_root(output_dir) / repo


def page_entries(idx: dict[str, Any]) -> list[dict[str, Any]]:
    """The index's page entries that have a slug and a title (a malformed one is skipped, not fatal)."""
    pages = idx.get("pages")
    return [p for p in pages if isinstance(p, dict) and p.get("slug") and p.get("title")] \
        if isinstance(pages, list) else []


def _load(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _repo_configs() -> dict[str, Any]:
    from auditor.config import CONFIG_ERRORS, load_ecosystem_config

    try:
        return {r.name: r for r in load_ecosystem_config().repos}
    except CONFIG_ERRORS:  # the viewer still works without config details
        return {}


def _poll(output_dir: str | Path) -> dict[str, Any]:
    from auditor.merge_poll import load_state, merge_poll_state_path

    try:
        return load_state(merge_poll_state_path(output_dir)).get("repos") or {}
    except OSError:  # an unreadable state reads as empty already; only its existence check raises
        return {}


def _behind(repo_cfg: Any, built_sha: str | None, tip_sha: str | None) -> dict[str, Any]:
    """How far the built SHA trails the dev tip. ``commits`` is None when the mirror doesn't
    have the tip yet (mirrors sync nightly), but ``behind`` is still known from the SHAs."""
    if not built_sha or not tip_sha:
        return {"behind": None, "commits": None, "tip_sha": tip_sha}
    if built_sha == tip_sha:
        return {"behind": False, "commits": 0, "tip_sha": tip_sha}
    commits = None
    raw = getattr(repo_cfg, "path", None)
    path = Path(raw) if raw else None  # Path("") is the cwd, which would count the wrong repo
    if path is not None and path.is_dir():
        try:
            r = subprocess.run(["git", "-C", str(path), "rev-list", "--count", f"{built_sha}..{tip_sha}"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip().isdigit():
                commits = int(r.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            pass
    # git's count wins when known: 0 means the build already has the tip (an abbreviated SHA,
    # or a build newer than the recorded tip); the SHAs differing is only a fallback
    return {"behind": commits > 0 if commits is not None else True, "commits": commits, "tip_sha": tip_sha}


def _github(slug: str | None, sha: str | None, subpath: str, path: str, a: int, b: int) -> str | None:
    if not slug or not sha:
        return None
    full = "/".join(p for p in ((subpath or "").strip("/"), path) if p)
    anchor = f"#L{a}" if a == b else f"#L{a}-L{b}"
    return f"https://github.com/{slug}/blob/{sha}/{full}{anchor}"


def link_citations(md: str, slug: str | None, sha: str | None, subpath: str = "") -> str:
    """Turn [path:Lx-Ly] citations into markdown links to GitHub (outside code fences)."""
    out, in_fence = [], False
    for line in md.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            def repl(m: re.Match) -> str:
                a = int(m.group(2))
                b = int(m.group(3) or a)
                label = f"{m.group(1)}:L{a}" + (f"-L{b}" if b != a else "")
                url = _github(slug, sha, subpath, m.group(1), a, b)
                return f"[`{label}`]({url})" if url else f"`{label}`"
            line = _LINKED_CITE.sub(repl, line)
        out.append(line)
    return "\n".join(out)


def _render(d: dict[str, Any]) -> str:
    """A page's HTML. Its citations, and its links to the repo's own files, lead to GitHub at the SHA it was built
    from: the wiki serves no such file. A link to another page of this wiki ("interfaces.md") leads to that page."""
    idx, entry = d["index"], d["page"]
    sha, slug = entry.get("source_sha") or idx.get("source_sha"), idx.get("github_slug")
    subpath = getattr(_repo_configs().get(d["repo"]), "subpath", "") or ""
    pages = {p["slug"] for p in page_entries(idx)}

    def link(href: str) -> str:
        parts = urlsplit(href)
        if parts.scheme or parts.netloc or not parts.path or parts.path.startswith("/"):
            return href
        tail = f"#{parts.fragment}" if parts.fragment else ""
        if (page := parts.path.removeprefix("./").removesuffix(".md")) in pages:
            return f"/ui/wiki/{d['repo']}/{page}{tail}"
        path = posixpath.normpath(posixpath.join(subpath.strip("/"), parts.path))
        return href if not slug or not sha or path.startswith("..") else f"https://github.com/{slug}/blob/{sha}/{path}{tail}"

    return ui.render_markdown(link_citations(d["markdown"], slug, sha, subpath), link=link)


# ── data ─────────────────────────────────────────────────────────────────────

def wiki_repos(output_dir: str | Path) -> dict[str, Any]:
    """Every built repo with freshness, plus enabled repos that have no wiki (and why)."""
    root = _wiki_root(output_dir)
    top = _load(root / "INDEX.json") or {"repos": {}}
    cfgs, poll = _repo_configs(), _poll(output_dir)
    repos = []
    for name in sorted(top.get("repos") or {}):
        d = _repo_dir(output_dir, name)
        idx = _load(d / "INDEX.json") if d is not None else None
        if not idx:
            continue
        llm = [p for p in page_entries(idx) if p.get("generator") == "llm"]
        tip = (poll.get(name) or {}).get("sha")
        repos.append({
            "repo": name,
            "built_at": idx.get("built_at"),
            "source_sha": idx.get("source_sha"),
            "branch": idx.get("branch"),
            "pages": [{"slug": p["slug"], "title": p["title"], "stale": bool(p.get("stale"))} for p in page_entries(idx)],
            "citations": sum((p.get("citations") or {}).get("total", 0) for p in llm),
            "dropped_claims": sum(len(p.get("dropped_claims") or []) for p in llm),
            "github_url": f"https://github.com/{poll[name]['slug']}" if (poll.get(name) or {}).get("slug") else None,
            **_behind(cfgs.get(name), idx.get("source_sha"), tip),
        })
    built = {r["repo"] for r in repos}
    missing = [{"repo": n, "reason": _missing_reason(c)} for n, c in sorted(cfgs.items())
               if getattr(c, "enabled", True) and n not in built]
    return {"repos": repos, "missing": missing, "updated_at": top.get("updated_at")}


def _missing_reason(cfg: Any) -> str:
    """Why an enabled repo has no wiki: usually it has no code the generator reads."""
    from auditor.repo_resolver import RESOLVE_ERRORS

    try:
        from wiki.sources import source_files

        if not source_files(cfg):
            return "no Python, JS or TS source to document (the generator reads only those)"
    except RESOLVE_ERRORS:  # e.g. mirror missing: expected
        return "mirror not available"
    except Exception:  # anything else is one repo's problem, never the whole wiki index's
        logger.warning("wiki index: %s: can't scan its mirror", getattr(cfg, "name", cfg), exc_info=True)
        return "mirror not available"
    return "not built yet"


def repo_index(output_dir: str | Path, repo: str) -> dict[str, Any] | None:
    d = _repo_dir(output_dir, repo)
    idx = _load(d / "INDEX.json") if d is not None else None
    if idx is None:
        return None
    tip = (_poll(output_dir).get(repo) or {})
    return idx | {"github_slug": tip.get("slug"), **_behind(_repo_configs().get(repo), idx.get("source_sha"), tip.get("sha"))}


def pages_about(output_dir: str | Path, repo: str, path: str) -> list[dict[str, Any]]:
    """The repo's wiki pages that cite the file *path*, else its first page (``cites`` says which). [] with no wiki."""
    d = _repo_dir(output_dir, repo)
    idx = _load(d / "INDEX.json") if d is not None else None
    pages = page_entries(idx or {})
    hits = [p for p in pages if isinstance(p.get("cited_files"), dict) and path in p["cited_files"]]
    return [{"slug": str(p["slug"]), "title": str(p["title"]), "cites": bool(hits)} for p in hits or pages[:1]]


def page_data(output_dir: str | Path, repo: str, slug: str) -> dict[str, Any] | None:
    """Markdown and metadata for one page; None if repo or page isn't in the index."""
    idx = repo_index(output_dir, repo)
    if idx is None:
        return None
    entry = next((p for p in page_entries(idx) if p["slug"] == slug), None)
    d = _repo_dir(output_dir, repo)
    if entry is None or d is None or not isinstance(entry.get("file"), str) or not entry["file"]:
        return None
    # resolved, so neither "..", an absolute name nor a link can lead out of the repo's wiki dir
    try:
        base, path = d.resolve(), (d / entry["file"]).resolve()
    except (OSError, RuntimeError):
        return None
    if path.parent != base or not path.is_file():
        return None
    return {"repo": repo, "page": entry, "markdown": path.read_text(encoding="utf-8"), "index": idx}


def page_view(output_dir: str | Path, repo: str, slug: str) -> dict[str, Any] | None:
    """One page as the web app shows it: rendered, with the repo's page list and how it was checked."""
    d = page_data(output_dir, repo, slug)
    if d is None:
        return None
    idx, entry = d["index"], d["page"]
    sha, gh = entry.get("source_sha") or idx.get("source_sha"), idx.get("github_slug")
    cites = entry.get("citations") or {}
    return {
        "repo": repo, "slug": slug, "title": entry["title"],
        "html": _render(d),
        "pages": [{"slug": p["slug"], "title": p["title"], "stale": bool(p.get("stale"))} for p in page_entries(idx)],
        "source_sha": sha,
        "github_url": f"https://github.com/{gh}/tree/{sha}" if gh and sha else None,
        "generated_at": entry.get("generated_at"),
        "from_data": entry.get("generator") == "data",
        "model": entry.get("model"),
        "citations": cites.get("total", 0), "named": cites.get("named", 0),
        "dropped": [{"claim": str(x.get("claim") or "")[:300], "reason": str(x.get("reason") or "")}
                    for x in entry.get("dropped_claims") or []],
        **{k: idx[k] for k in ("behind", "commits", "tip_sha")},
    }


def last_regenerate(last: dict[str, Any] | None, repo: str) -> dict[str, Any] | None:
    """The last refresh (``wiki.refresh.last_run``) if it was asked for this repo by name, else None: the weekly one
    names none, and its cost is the whole suite's."""
    if not last or repo not in (last.get("repos") or []) or not last.get("finished_at"):
        return None
    builds = list((last.get("builds") or {}).values())
    mine = [(b.get("repos") or {}).get(repo) or {} for b in builds]
    written = list(dict.fromkeys(p for r in mine for p in r.get("pages_written") or []))
    failed = sorted({p for r in mine for p in r.get("pages_failed") or {}})
    deferred = sorted({p for d in last.get("deferred") or [] if d.get("repo") == repo for p in d.get("pages") or []})
    skipped = last.get("skipped") or {}
    why = [f"failed: {', '.join(failed)}"] if failed else []
    if deferred:
        why.append(f"left for a later run, over the wiki budget: {', '.join(deferred)}")
    why += dict.fromkeys(f"stopped early: {b['stopped']}" for b in builds if b.get("stopped"))
    # the internal pages' reason: the public ones are often skipped because they aren't needed
    if not written and not why and (skip := skipped.get(repo) or skipped.get(f"{repo}/internal")):
        why.append(str(skip))
    return {"finished_at": last["finished_at"], "pages_written": written, "not_rebuilt": why,
            "cost_usd": float(last.get("cost_usd") or 0)}


def search_view(query: str, repo: str, limit: int) -> dict[str, Any]:
    """Wiki sections that match *query*, for a person to read. An agent searches through ``GET /audit/search``, which
    marks the same text as untrusted; here the app shows it as plain text."""
    from auditor import rag_client

    res = rag_client.search(query, repo=repo or None, kind="wiki", top_k=limit)
    hits = []
    for h in res.get("hits") or []:
        # indexed with the address of the time: only the path is this site's
        parts = urlsplit(str(h.get("url") or ""))
        if not parts.path.startswith("/ui/wiki/"):
            continue
        tags = [str(t) for t in h.get("tags") or []]
        hits.append({"title": str(h.get("title") or ""), "text": str(h.get("text") or "")[:600],
                     "url": parts.path + (f"#{parts.fragment}" if parts.fragment else ""),
                     "repo": next((t[5:] for t in tags if t.startswith("repo:")), ""), "score": h.get("score")})
    return {"query": query, "hits": hits}


# ── rendering ────────────────────────────────────────────────────────────────

def _ago(iso: str | None) -> str:
    if not iso:
        return "unknown"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    s = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("min", 60)):
        if s >= n:
            return f"{int(s // n)} {unit} ago"
    return "just now"


def _behind_badge(b: dict[str, Any]) -> str:
    if b.get("behind") is None:
        return ""
    if not b["behind"]:
        return '<span class="badge ok-badge">up to date with dev</span>'
    n = b.get("commits")
    text = f"{n} commit{'s' if n != 1 else ''} behind dev" if n is not None else "behind dev"
    return f'<span class="badge warn-badge" title="dev tip {html.escape(str(b.get("tip_sha") or "")[:10])}">{html.escape(text)}</span>'


def render_wiki_home(output_dir: str | Path) -> str:
    data = wiki_repos(output_dir)
    cards = []
    for r in data["repos"]:
        first = r["pages"][0]["slug"] if r["pages"] else "overview"
        links = " · ".join(f'<a href="/ui/wiki/{html.escape(r["repo"])}/{html.escape(p["slug"])}">{html.escape(p["title"])}</a>'
                           for p in r["pages"])
        cards.append(
            f'<article class="card span-4 wiki-card"><h2><a href="/ui/wiki/{html.escape(r["repo"])}/{html.escape(first)}">'
            f'{html.escape(r["repo"])}</a></h2>'
            f'<p class="muted"><span class="mono">{html.escape(str(r["source_sha"] or "")[:8])}</span> · built {_ago(r["built_at"])} '
            f'{_behind_badge(r)}</p><p class="pages">{links}</p>'
            f'<p class="muted small">{r["citations"]:,} citations checked · {r["dropped_claims"]} claims dropped</p></article>')
    missing = "".join(f'<li><b>{html.escape(m["repo"])}</b>: {html.escape(m["reason"])}</li>' for m in data["missing"])
    body = ('<section class="grid">' + ("".join(cards) or '<div class="card span-12 empty">No wiki built yet. '
            'Run <code>ai-audit wiki build --dry-run</code>.</div>') + "</section>")
    if missing:
        body += f'<section class="card" style="margin-top:12px"><h2>Without a wiki</h2><ul class="missing">{missing}</ul></section>'
    sub = f"{len(data['repos'])} repos · generated from the code, every claim cited and checked · updated {_ago(data['updated_at'])}"
    return ui.render_page("wiki_home.html", "/ui/wiki", {"sub": html.escape(sub), "body": body})


def render_wiki_page(output_dir: str | Path, repo: str, slug: str) -> str | None:
    d = page_data(output_dir, repo, slug)
    if d is None:
        return None
    idx, entry = d["index"], d["page"]
    sha = entry.get("source_sha") or idx.get("source_sha")
    current, stale = ' aria-current="page"', ' <span class="badge">stale</span>'
    nav = "".join(
        f'<li><a href="/ui/wiki/{html.escape(repo)}/{html.escape(p["slug"])}"'
        f'{current if p["slug"] == slug else ""}>{html.escape(p["title"])}'
        f'{stale if p.get("stale") else ""}</a></li>'
        for p in page_entries(idx))
    gh = idx.get("github_slug")
    meta = [f'<span class="mono">{html.escape(repo)} @ {html.escape(str(sha or "")[:8])}</span>']
    if gh and sha:
        meta.append(f'<a href="https://github.com/{html.escape(gh)}/tree/{html.escape(sha)}">GitHub</a>')
    meta.append(f"built {_ago(entry.get('generated_at'))}")
    badge = _behind_badge(idx)
    c = entry.get("citations") or {}
    dropped = entry.get("dropped_claims") or []
    if entry.get("generator") == "data":
        foot = "Built from the audit data (findings, packs, violations), not by a model."
    else:
        foot = (f"Written by {html.escape(str(entry.get('model') or 'a model'))} from file notes, then checked against the "
                f"cited code. {c.get('total', 0)} citations, all pointing at real lines"
                + (f"; {c.get('named', 0)} name a symbol found in the cited lines" if c.get("named") else "") + ".")
        if dropped:
            items = "".join(f"<li><span class=\"badge\">{html.escape(x.get('reason', ''))}</span> {html.escape(x.get('claim', '')[:300])}</li>"
                            for x in dropped)
            foot += (f'<details><summary>{len(dropped)} claim{"s" if len(dropped) != 1 else ""} dropped by the citation check</summary>'
                     f'<ul class="dropped">{items}</ul></details>')
    return ui.render_page("wiki_page.html", "/ui/wiki", {
        "title": html.escape(f"{entry['title']} · {repo}"),
        "repo": html.escape(repo),
        "pages": nav,
        "meta": " · ".join(meta) + (" " + badge if badge else ""),
        "content": _render(d),
        "foot": foot,
    })
