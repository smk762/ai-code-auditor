"""Keep the wiki fresh: rebuild only pages a change made wrong, at a set interval per repo, then export + publish.

A page is rebuilt only for a critical change (wiki/critical.py): code it cites changed in substance (not
whitespace, comments, import order or a move, which are tracked; a move renumbers the page's citations for
free), a cited file is gone, or the public surface the page documents changed. Never because some other file
changed. Its cited lines are ``cited_ranges`` in the repo's INDEX (older entries get them from the mirror's
history, or fall back to whole-file hashes in ``cited_files``). A page older than ``wiki.max_page_age_days`` is
rebuilt whatever changed. Each run records, per page, why it was rebuilt or kept (``reasons`` and ``kept``).

Pages are checked only when the mirror moved past the SHA the repo was built from, and at most once every
``wiki.min_interval_days`` days (config/limits.yaml), or ``wiki.internal_min_interval_days`` for internal pages
that never reach the public site, unless forced. A page that has never been attempted is built on the next run.
A page whose last build failed is not waiting on new code, so a retry does not wait for the mirror to move, but
it still waits out the interval: a page that keeps failing is not rebuilt every run. Both variants are kept: the internal wiki
and, for public argus repos, the public one, built in that order so the public pages read the internal pages'
cached repo context (wiki/pages.py ``context_blocks``).

``wiki.refresh_paused`` stops a refresh before it plans or spends (the weekly timer then exits cleanly);
``ignore_pause`` (``ai-audit wiki refresh --ignore-pause``) is a person running it anyway, and a dry run is
never paused: it spends nothing.

After building, the public bundle is re-exported and published to the private docs repo; the
publish step only commits when the bundle's content hash changed, and dragonhound-site's pin
bump stays the review gate. One run at a time (a lock file); the last run is recorded in
``reports/wiki/_refresh.json`` for the API and UI.
"""
from __future__ import annotations

import fcntl
import json
import logging
import subprocess
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from argus_cortex import fs

from auditor import limits
from auditor.fsutil import atomic_write_text
from auditor.repo_resolver import RESOLVE_ERRORS
from wiki import pages as pages_mod
from wiki.citations import range_hash
from wiki.sources import content_hash, read_text

logger = logging.getLogger(__name__)


def min_interval(*, private: bool = False) -> timedelta:
    """How long a built variant waits before it is rebuilt for new code.

    ``private`` is an internal build whose pages never reach the public site (the repo has its
    own public variant, or isn't published). Agents seldom read those, so they can wait longer:
    ``wiki.internal_min_interval_days`` in config/limits.yaml, defaulting to the shared interval."""
    days = limits.number("wiki.min_interval_days")
    if private and limits.get("wiki.internal_min_interval_days") is not None:
        days = limits.number("wiki.internal_min_interval_days")
    return timedelta(days=days)


def _wiki(out: Path) -> Path:
    return out / "wiki"


def _index(out: Path, repo: str, public: bool) -> dict[str, Any] | None:
    root = _wiki(out) / "_public" if public else _wiki(out)
    try:
        p = fs.safe_join(root, f"{repo}/INDEX.json", label="wiki repo")
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _head(path: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _text_at(repo, sha: str, path: str) -> str | None:
    """A file as it was at ``sha`` in the mirror (scan-root-relative path), or None."""
    sub = (getattr(repo, "subpath", "") or "").strip("/")
    try:
        r = subprocess.run(["git", "-C", repo.path, "show", f"{sha}:{'/'.join(p for p in (sub, path) if p)}"],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # decoded as read_text() decodes the live file, so a stray byte can't raise or skew the range hash
    return r.stdout if r.returncode == 0 else None


def _ranges_from_history(repo, entry: dict[str, Any], page_dir: Path | None) -> dict[str, dict[str, Any]] | None:
    """cited_ranges for an entry built before they were recorded: the page's citations, hashed
    against the cited files as they were at the entry's source SHA (read from the mirror)."""
    from wiki.citations import _ranges

    sha = entry.get("source_sha")
    if not sha or page_dir is None:
        return None
    md = read_text(page_dir / entry.get("file", ""))
    if md is None:
        return None
    out: dict[str, dict[str, Any]] = {}
    for path, ranges in _ranges(md).items():
        if _inside(Path("/"), path) is None:
            return None  # not a repo-relative path: use the whole-file check instead
        old = _text_at(repo, sha, path)
        h = range_hash(old.splitlines(), ranges) if old is not None else None
        if h is None:
            return None  # can't reconstruct: use the whole-file check instead
        out[path] = {"ranges": ranges, "hash": h}
    return out


def _inside(root: Path, path: str) -> Path | None:
    """``root / path`` resolved, when the index-supplied ``path`` is relative, has no ``..`` and resolves
    under ``root`` (symlinks included): ``argus_cortex.fs.safe_join`` (#771). None otherwise, so a crafted
    citation can't read outside."""
    if ".." in Path(path).parts:
        return None
    try:
        return fs.safe_join(root, path, label="cited path")
    except fs.PathRefused:
        return None


def _read_cited(root: Path, path: str) -> tuple[str | None, str]:
    """(text, why-if-missing) for a cited path: outside the root counts as unreadable."""
    full = _inside(root, path)
    if full is None:
        return None, f"cited path outside the repo: {path}"
    return read_text(full), f"cited file removed: {path}"


def paused() -> str | None:
    """Why a refresh is paused (``wiki.refresh_paused`` in config/limits.yaml), or None."""
    if limits.flag("wiki.refresh_paused"):
        return ("paused on purpose (wiki.refresh_paused in config/limits.yaml): set it to false to resume, "
                "or run `ai-audit wiki refresh --ignore-pause`")
    return None


def max_page_age() -> timedelta | None:
    days = limits.get("wiki.max_page_age_days")
    return timedelta(days=float(days)) if days is not None else None


@dataclass
class PageCheck:
    """One page's verdict: rebuilt (``why``) or kept (``kept``), and the citations to renumber if kept."""
    why: dict[str, str] = field(default_factory=dict)
    kept: dict[str, str] = field(default_factory=dict)
    moves: dict[str, dict[str, dict[tuple[int, int], tuple[int, int]]]] = field(default_factory=dict)


def _page_age(e: dict[str, Any], now: datetime) -> timedelta | None:
    try:
        return now - _aware(datetime.fromisoformat(e.get("generated_at") or ""))
    except (TypeError, ValueError):
        return None


def critical_share() -> float:
    """``wiki.critical_share``: the share of a page's cited ranges that must have changed in substance before the
    page is rebuilt for it (0 = any one)."""
    return float(limits.get("wiki.critical_share") or 0.0)


def _check_ranges(repo, e: dict[str, Any], ranges: dict[str, dict[str, Any]], root: Path,
                  moves: dict[str, dict[tuple[int, int], tuple[int, int]]]) -> tuple[str | None, list[str]]:
    """(why the page must be rebuilt, or None; what changed that isn't critical) from its cited ranges.

    A cited file or range that is gone is critical on its own (the claim citing it can't stand). Ranges whose code
    changed in substance are counted: the page is rebuilt once more than ``critical_share()`` of its cited ranges
    have, and kept (with the count) below that, so one edited function out of fifty cited doesn't buy a page.
    Changes accumulate against the text the page was built from, so a page kept now is rebuilt once enough has
    changed. Moves are renumbered (``moves``) only on a page none of whose cited code changed in substance:
    renumbering re-baselines the page on the code as it is now."""
    from wiki import critical

    notes: list[str] = []
    total = sum(len(info["ranges"]) for info in ranges.values())
    changed: list[str] = []
    page_moves: dict[str, dict[tuple[int, int], tuple[int, int]]] = {}
    for path, info in ranges.items():
        text, missing = _read_cited(root, path)
        if text is None:
            return missing, notes
        if range_hash(text.splitlines(), info["ranges"]) == info["hash"]:
            continue  # the cited text is exactly as built
        sha = e.get("source_sha")
        old = _text_at(repo, sha, path) if sha else None
        if old is None or range_hash(old.splitlines(), info["ranges"]) != info["hash"]:
            # the text the page was built from can't be read back: only an exact match vouches for it
            changed += [f"{path} (built text unreadable)"] * len(info["ranges"])
            continue
        verdicts = critical.classify_file(path, old, text, info["ranges"])
        if gone := [v for v in verdicts if v.kind == "gone"]:
            return f"cited lines gone: {path} L{gone[0].old[0]}-L{gone[0].old[1]}", notes
        changed += [f"{path} L{v.old[0]}-L{v.old[1]}" for v in verdicts if v.kind == "changed"]
        if not any(v.critical for v in verdicts):
            notes.append(critical.describe(path, verdicts))
        if moved := {v.old: v.new for v in verdicts if v.kind == "moved" and v.new}:
            page_moves[path] = moved
    if changed:
        share, limit = len(changed) / max(total, 1), critical_share()
        summary = f"cited code changed in substance: {len(changed)} of {total} cited ranges ({share:.0%}"
        first = ", ".join(changed[:3]) + (" …" if len(changed) > 3 else "")
        if share > limit:
            return f"{summary}, over {limit:.0%}): {first}", notes
        notes.insert(0, f"{summary}, at most {limit:.0%} keeps the page): {first}")
    else:
        moves.update(page_moves)
    return None, notes


def stale_pages(repo, idx: dict[str, Any] | None, page_dir: Path | None = None, *, now: datetime | None = None,
                surfaces=None) -> PageCheck:
    """Each page's verdict: rebuilt for a critical change (wiki/critical.py), or kept and why."""
    from auditor.repo_resolver import resolve_scan_root
    from wiki import critical

    out = PageCheck()
    if idx is None:
        out.why = {p: "never built" for p in pages_mod.PAGES}
        return out
    now = _aware(now or datetime.now(timezone.utc))
    root = resolve_scan_root(repo)
    entries = {p["slug"]: p for p in idx.get("pages", [])}
    cache = surfaces or critical.SurfaceCache()
    head = _head(repo.path)
    oldest = max_page_age()
    for page in pages_mod.PAGES:
        e = entries.get(page)
        if e is None:
            out.why[page] = "no page yet"
            continue
        if e.get("stale"):
            out.why[page] = "last build failed"
            continue
        age = _page_age(e, now)
        if oldest is not None and age is not None and age >= oldest:
            out.why[page] = f"older than {oldest.days}d (max-age backstop; built {age.days}d ago)"
            continue
        notes: list[str] = []
        moves: dict[str, dict[tuple[int, int], tuple[int, int]]] = {}
        if ranges := (e.get("cited_ranges") or _ranges_from_history(repo, e, page_dir)):
            why, notes = _check_ranges(repo, e, ranges, root, moves)
        else:
            why = None
            for path, h in (e.get("cited_files") or {}).items():  # older entries: whole-file hashes
                text, missing = _read_cited(root, path)
                if text is None:
                    why = missing
                    break
                if content_hash(text) != h:
                    why = f"cited file changed: {path}"
                    break
        sha = e.get("source_sha")
        if why is None and critical.PAGE_SURFACE.get(page) and sha and head and sha != head:
            why = critical.surface_change(page, cache.get(repo, sha), cache.get(repo, head))
        if why is not None:
            out.why[page] = why
            continue
        out.kept[page] = "no critical change" + (f" ({'; '.join(notes)})" if notes else ": cited lines as built")
        if moves:
            out.moves[page] = moves
    return out


@dataclass
class PlanItem:
    repo: str
    variant: str  # internal | public
    pages: list[str]
    reasons: dict[str, str]
    kept: dict[str, str] = field(default_factory=dict)  # pages not rebuilt: why not


@dataclass
class Plan:
    items: list[PlanItem] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # "repo/variant" → why
    kept: dict[str, dict[str, str]] = field(default_factory=dict)  # "repo/variant" → page → why not rebuilt
    # "repo/variant" → page → path → old range → new range: cited code that only moved (renumbered, not rebuilt)
    moves: dict[str, dict[str, dict[str, dict[tuple[int, int], tuple[int, int]]]]] = field(default_factory=dict)


def _aware(t: datetime) -> datetime:
    """``t`` with a timezone: a naive stamp (an older or hand-edited index) is taken as UTC."""
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _refused_by_last_export(out: Path) -> set[str]:
    try:
        rep = json.loads((out / "wiki_public_report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {r["repo"] for r in rep.get("refused") or []}


def plan(output_dir: str | Path, repo_names: list[str] | None = None, *, force: bool = False,
         all_public: bool = False, now: datetime | None = None) -> Plan:
    """What a refresh would rebuild.

    The public variant (scrubbed inputs) costs as much as the internal one, so by default it is
    kept only where it's needed: repos that already have one, and repos whose internal pages the
    last export refused. Other public repos ship their internal pages, which pass the same gate
    on every export. ``all_public`` builds it for every public argus repo."""
    from auditor.config import load_ecosystem_config
    from wiki.critical import SurfaceCache
    from wiki.sources import source_files

    out, now = Path(output_dir), _aware(now or datetime.now(timezone.utc))
    surfaces = SurfaceCache()  # both variants of a repo read the same surfaces
    oldest = max_page_age()
    repos = [r for r in load_ecosystem_config().repos if r.enabled and (not repo_names or r.name in repo_names)]
    result = Plan()
    refused, live = _refused_by_last_export(out), _live_repos(out)
    for repo in repos:
        try:
            if not source_files(repo):
                result.skipped[repo.name] = "no Python/JS/TS source"
                continue
        except RESOLVE_ERRORS as exc:  # a missing or unreadable mirror: expected, skips just this repo
            logger.warning("wiki refresh: can't scan %s: %s", repo.name, exc)
            result.skipped[repo.name] = f"cannot scan: {type(exc).__name__}"
            continue
        except Exception as exc:  # anything else is a bug; it still skips just this repo
            logger.warning("wiki refresh: can't scan %s: %s", repo.name, exc, exc_info=True)
            result.skipped[repo.name] = f"cannot scan: {type(exc).__name__}"
            continue
        head = _head(repo.path)
        for variant in ("internal", "public") if repo.name.startswith("argus-") else ("internal",):
            key = f"{repo.name}/{variant}"
            idx = _index(out, repo.name, variant == "public")
            if variant == "public" and idx is None and not all_public and repo.name not in refused:
                result.skipped[key] = "internal pages pass the gate (no public variant needed)"
                continue
            have = {p["slug"]: p for p in (idx or {}).get("pages", [])}
            # a page named here was tried (and may have failed without leaving an entry)
            attempted = idx.get("attempted_at") if isinstance(idx, dict) else None
            attempted = attempted if isinstance(attempted, dict) else {}
            # never attempted: no entry and no attempt stamp. A retry (stale, or missing after an attempt)
            # is not waiting on new code, but it still waits out the interval.
            unattempted = any(p not in have and p not in attempted for p in pages_mod.PAGES)
            failed = any((p in have and have[p].get("stale")) or (p not in have and p in attempted)
                         for p in pages_mod.PAGES)
            # past the max-age backstop: rebuilt whatever changed, so a quiet mirror doesn't hold it back
            overdue = oldest is not None and any(
                (age := _page_age(have[p], now)) is not None and age >= oldest for p in pages_mod.PAGES if p in have)
            # Never-attempted pages and overdue pages skip both gates. A failed page skips only the
            # mirror-HEAD gate (it isn't waiting on new code) and still waits out min_interval(), so a
            # page that keeps failing is not rebuilt every run. stale_pages() still runs over every page
            # once a build is due: the build stamps the repo with the mirror's HEAD, so a page with a
            # critical change has to be rebuilt in the same build or the stamp would hide it.
            if idx is not None and not force and not unattempted and not overdue:
                if not failed and head and idx.get("source_sha") == head:
                    result.skipped[key] = "up to date with the mirror"
                    continue
                try:
                    built = _aware(datetime.fromisoformat(idx.get("built_at") or ""))
                except (TypeError, ValueError):
                    built = None
                # internal pages reach the site when the repo is published without a public variant
                private = variant == "internal" and (repo.name not in live or _index(out, repo.name, True) is not None)
                if built and now - built < (wait := min_interval(private=private)):
                    result.skipped[key] = f"built {(now - built).days}d ago (every {wait.days}d at most)"
                    continue
            if force:
                check = PageCheck(why={p: "forced" for p in pages_mod.PAGES})
            else:
                check = stale_pages(repo, idx, _wiki(out) / ("_public" if variant == "public" else "") / repo.name,
                                    now=now, surfaces=surfaces)
            if check.kept:
                result.kept[key] = check.kept
            if check.moves:
                result.moves[key] = check.moves
            if not check.why:
                result.skipped[key] = "mirror moved, but no page has a critical change"
                continue
            result.items.append(PlanItem(repo.name, variant, sorted(check.why), check.why, check.kept))
    return result


def _live_repos(out: Path) -> set[str]:
    """Repos whose pages are in the published bundle (their rebuilds reach the public site)."""
    try:
        return set(json.loads((out / "wiki_public" / "manifest.json").read_text(encoding="utf-8")).get("repos") or {})
    except (OSError, ValueError):
        return set()


def select_within_budget(items: list[PlanItem], estimates: dict[tuple[str, str], float], budget: float,
                         live: set[str], built_at: dict[tuple[str, str], str]) -> tuple[list[PlanItem], list[PlanItem]]:
    """(items to build, items deferred) so the total estimate fits ``budget``.

    Pages that reach the public bundle go first: the public variant, and the internal pages of
    published repos that have no public variant. Then everything else. Within a tier, the
    oldest build first. An item too big for what's left is deferred, and smaller ones after it
    can still fit.
    """
    variants = {(i.repo, i.variant) for i in items}

    def tier(i: PlanItem) -> int:
        reaches_site = i.variant == "public" or (i.repo in live and (i.repo, "public") not in variants
                                                 and not built_at.get((i.repo, "public")))
        return 0 if reaches_site else 1

    chosen, deferred, spent = [], [], 0.0
    for i in sorted(items, key=lambda i: (tier(i), built_at.get((i.repo, i.variant)) or "", i.repo)):
        cost = estimates.get((i.repo, i.variant), 0.0)
        if spent + cost <= budget:
            chosen.append(i)
            spent += cost
        else:
            deferred.append(i)
    return chosen, deferred


LOCK_WAIT_S = 1.0  # outlasts an is_running() probe; a real refresh holds the lock for minutes


@contextmanager
def _lock(out: Path) -> Iterator[None]:
    _wiki(out).mkdir(parents=True, exist_ok=True)
    f = open(_wiki(out) / ".refresh.lock", "a")
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                # a status probe holds the lock for an instant; only a lock that stays held is a run
                if time.monotonic() >= deadline:
                    raise RuntimeError("a wiki refresh is already running") from exc
                time.sleep(0.05)
        yield
    finally:
        f.close()


def is_running(output_dir: str | Path) -> bool:
    """Whether a refresh holds the lock. Probes with a shared lock, released at once."""
    p = _wiki(Path(output_dir)) / ".refresh.lock"
    if not p.exists():
        return False
    with open(p, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


def last_run(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        return json.loads((_wiki(Path(output_dir)) / "_refresh.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _half_done(md: str, e: dict[str, Any], page_moves: dict[str, dict[tuple[int, int], tuple[int, int]]]) -> str:
    """How far an earlier run that stopped between a page and its index got: "" when the page still cites the lines its
    entry *e* records, "renumbered" when it already cites the ones they moved to, "unknown" when it cites neither."""
    from wiki.citations import _ranges

    built = {path: [tuple(r) for r in (e.get("cited_ranges") or {}).get(path, {}).get("ranges", [])] for path in page_moves}
    cited = {path: [tuple(r) for r in ranges] for path, ranges in _ranges(md).items()}
    if all(not was or cited.get(path) == was for path, was in built.items()):
        return ""
    moved = {path: sorted({page_moves[path].get(r, r) for r in was}) for path, was in built.items() if was}
    return "renumbered" if all(cited.get(path) == now for path, now in moved.items()) else "unknown"


def _renumber(out: Path, moves: dict[str, dict[str, dict[str, dict[tuple[int, int], tuple[int, int]]]]],
              *, dry_run: bool) -> dict[str, list[str]]:
    """Point kept pages' citations at the lines their code moved to, and re-baseline those pages' cited ranges
    against the mirror as it is now (no model call). Returns "repo/variant" → pages renumbered (or, in a dry
    run, that would be)."""
    from auditor.config import load_ecosystem_config
    from auditor.repo_resolver import resolve_scan_root
    from wiki import critical
    from wiki.citations import cited_files, cited_ranges

    repos = {r.name: r for r in load_ecosystem_config().repos}
    done: dict[str, list[str]] = {}
    for key, per_page in sorted(moves.items()):
        name, variant = key.split("/", 1)
        if dry_run:
            done[key] = sorted(per_page)
            continue
        d = _wiki(out) / ("_public" if variant == "public" else "") / name
        idx = _index(out, name, variant == "public")
        if idx is None or name not in repos:
            continue
        root, head = resolve_scan_root(repos[name]), _head(repos[name].path)
        changed = False
        for e in idx.get("pages", []):
            page_moves = per_page.get(e.get("slug"))
            f = _inside(d, e.get("file") or "")
            if not page_moves or f is None or (md := read_text(f)) is None:
                continue
            changed = True
            if (before := _half_done(md, e, page_moves)) == "unknown":
                logger.warning("wiki refresh: %s page %s cites neither the old nor the new lines: to be rebuilt", key, e["slug"])
                e["stale"] = True
                continue
            done.setdefault(key, []).append(e["slug"])
            if not before:  # renumbering twice would point a citation at other code
                md = critical.reanchor(md, page_moves)
                atomic_write_text(f, md)
            e |= {"cited_ranges": cited_ranges(md, root), "cited_files": cited_files(md, root),
                  "renumbered_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if head:
                e["source_sha"] = head  # the baseline is now: what changed since was checked and isn't critical
        if key in done:
            done[key].sort()
        if changed:
            atomic_write_text(d / "INDEX.json", json.dumps(idx, indent=2))
    return done


def refresh(output_dir: str | Path, repo_names: list[str] | None = None, *, force: bool = False,
            mode: str = "batch", dry_run: bool = False, publish: bool = True, push: bool = True,
            all_public: bool = False, runner=None, ignore_pause: bool = False) -> dict[str, Any]:
    from auditor.profile import refuse

    refuse("a wiki refresh (rebuild, export and publish)")  # public or suite-only (auditor/profile.py)
    from wiki.build import build

    out = Path(output_dir)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record: dict[str, Any] = {"started_at": started, "repos": repo_names, "force": force, "dry_run": dry_run}
    if not dry_run and not ignore_pause and (why := paused()):
        # before the lock, the plan and the budget: nothing is read from the API, nothing is spent or written
        logger.info("wiki refresh: %s", why)
        return record | {"paused": why, "plan": [], "skipped": {}, "kept": {}, "builds": {}, "cost_usd": 0.0,
                         "estimate_usd": 0.0, "deferred": []}
    with _lock(out):
        pl = plan(out, repo_names, force=force, all_public=all_public)
        record |= {"plan": [asdict(i) for i in pl.items], "skipped": pl.skipped, "kept": pl.kept, "builds": {},
                   "cost_usd": 0.0, "estimate_usd": 0.0, "deferred": []}
        if pl.moves:
            record["renumbered"] = _renumber(out, pl.moves, dry_run=dry_run)
        # price each item, and if the lot won't fit the wiki lane, build the most valuable part
        # (a busy week then defers some pages instead of the budget check refusing everything)
        from auditor.spend_ledger import get_ledger

        estimates = {(i.repo, i.variant): build([i.repo], out, mode=mode, dry_run=True, public=i.variant == "public",
                                                pages={i.repo: set(i.pages)}).estimate_usd for i in pl.items}
        built_at = {(i.repo, i.variant): (_index(out, i.repo, i.variant == "public") or {}).get("built_at") or ""
                    for i in pl.items} | {(i.repo, "public"): (_index(out, i.repo, True) or {}).get("built_at") or ""
                                          for i in pl.items}
        budget = get_ledger().remaining("wiki") * 0.95  # estimates run a little high; keep a margin anyway
        selected, deferred = select_within_budget(pl.items, estimates, budget, _live_repos(out), built_at)
        record["deferred"] = [asdict(i) | {"estimate_usd": round(estimates[(i.repo, i.variant)], 4)} for i in deferred]
        record["budget_usd"] = round(budget, 2)
        for variant in ("internal", "public"):
            items = [i for i in selected if i.variant == variant]
            if not items:
                continue
            pages = {i.repo: set(i.pages) for i in items}
            rep = build(sorted(pages), out, mode=mode, dry_run=dry_run, runner=runner,
                        public=variant == "public", pages=pages)
            d = rep.to_dict()
            record["builds"][variant] = {"stopped": d["stopped"], "cost_usd": d["cost_usd"],
                                         "estimate_usd": d["estimate_usd"],
                                         "repos": {k: {f: v[f] for f in ("pages_written", "pages_failed", "skipped")}
                                                   for k, v in d["repos"].items()}}
            record["cost_usd"] += d["cost_usd"]
            record["estimate_usd"] += d["estimate_usd"]
        # rebuilt internal pages go to the audit RAG collection (AI_AUDIT_WIKI_RAG_INGEST=0 to skip)
        written = {repo: set(r.get("pages_written") or [])
                   for repo, r in (record["builds"].get("internal") or {}).get("repos", {}).items()}
        written = {repo: pages for repo, pages in written.items() if pages}
        if written and not dry_run:
            from wiki.rag import ingest as rag_ingest

            try:
                record["rag"] = rag_ingest(out, written)
            except Exception as exc:  # retrieval is a bonus; pages are built
                logger.warning("wiki RAG ingest failed: %s", exc, exc_info=True)
                record["rag"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        if publish and not dry_run:
            from wiki.public import export
            from wiki.publish import publish as do_publish

            try:
                ex = export(out)
                pub = do_publish(out / "wiki_public", push=push)
                record["publish"] = {"exported": len(ex.exported), "refused": len(ex.refused),
                                     "changed": pub["changed"], "pushed": pub["pushed"], "pin": pub["pin"]}
            except Exception as exc:  # pages are built; publishing can be retried
                logger.warning("wiki publish failed: %s", exc, exc_info=True)
                record["publish"] = {"error": f"{type(exc).__name__}: {exc}"[:400]}
        record["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if not dry_run:
            (_wiki(out) / "_refresh.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record
