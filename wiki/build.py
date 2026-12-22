"""Build the wiki for one or more repos: notes → drafts → check-and-fix → citation pass → files.

Output, per repo, under ``reports/wiki/<repo>/``: one markdown file per page plus
``INDEX.json`` with the source SHA, the page tree and, per page, the content hash of every file
it cites (so a later rebuild can redo only pages whose cited files changed). A page whose
check-and-fix pass fails keeps its previous version rather than shipping an unchecked draft.
``reports/wiki/INDEX.json`` lists every built repo.
"""
from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from argus_cortex.fs import PathRefused, safe_join, safe_name
from argus_cortex.timestamps import utc_now_iso

from auditor import secret_screen
from auditor.fsutil import atomic_write_text
from auditor.repo_resolver import RESOLVE_ERRORS, resolve_scan_root
from auditor.spend_ledger import BudgetExceeded, get_ledger
from auditor.textio import LENIENT_TEXT
from wiki import citations, notes as notes_mod, pages as pages_mod
from wiki.batch import LANE, Request, Runner, StageStats, estimate_usd, request_id
from wiki.findings import build_findings_page
from wiki.sources import structure_block

logger = logging.getLogger(__name__)

# Output tokens (incl. thinking) per request, for pricing before submitting. From the eval:
# notes ~600-900; Opus pages and check-and-fix 3-6k at medium effort. Deliberately high.
EST_OUTPUT = {"note": 900, "draft": 7000, "verify": 7000}
EST_NOTE_CHARS = 1200  # a note's share of the page context, for dry-run estimates
FINDINGS_SLUG = "findings"


def wiki_dir(output_dir: str | Path) -> Path:
    return Path(output_dir) / "wiki"


def _git(path: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, timeout=10, **LENIENT_TEXT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


@dataclass
class RepoResult:
    repo: str
    pages_written: list[str] = field(default_factory=list)
    pages_failed: dict[str, str] = field(default_factory=dict)
    dropped_claims: int = 0
    notes_written: int = 0
    notes_cached: int = 0
    notes_failed: int = 0
    oversize: list[str] = field(default_factory=list)
    skipped: str = ""


@dataclass
class BuildReport:
    repos: dict[str, RepoResult] = field(default_factory=dict)
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)
    estimate_usd: float = 0.0
    cost_usd: float = 0.0
    stopped: str = ""
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"repos": {k: asdict(v) for k, v in self.repos.items()}, "stages": self.stages,
                "estimate_usd": round(self.estimate_usd, 4), "cost_usd": round(self.cost_usd, 4),
                "stopped": self.stopped, "dry_run": self.dry_run,
                "wiki_lane_left_usd": round(get_ledger().remaining(LANE), 2)}


def _stage(report: BuildReport, name: str, st: StageStats) -> None:
    report.stages[name] = {"requested": st.requested, "reused": st.reused, "submitted": st.submitted,
                           "est_usd": round(st.est_usd, 4), "cost_usd": round(st.cost_usd, 4),
                           "failed": st.failed, "batch_ids": st.batch_ids}
    report.cost_usd += st.cost_usd


def _write_top_index(output_dir: str | Path) -> None:
    root = wiki_dir(output_dir)
    repos = {}
    for idx_path in sorted(root.glob("*/INDEX.json")):
        if idx_path.parent.name.startswith("_"):
            continue
        try:
            idx = json.loads(idx_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        # an older-format or foreign file must not stop every other repo's entry: a truthy
        # non-string repo (a list or dict) is unhashable and would abort before the write
        if not isinstance(idx, dict):
            continue
        repo, pages = idx.get("repo"), idx.get("pages")
        built_at, source_sha, branch = idx.get("built_at"), idx.get("source_sha"), idx.get("branch")
        if (not isinstance(repo, str) or not repo
                or (pages is not None and not isinstance(pages, list))
                or any(v is not None and not isinstance(v, str) for v in (built_at, source_sha, branch))):
            continue
        repos[repo] = {"built_at": built_at, "source_sha": source_sha,
                       "branch": branch, "pages": len(pages or [])}
    atomic_write_text(root / "INDEX.json", json.dumps({"updated_at": utc_now_iso(), "repos": repos}, indent=2))


def build(repo_names: list[str] | None, output_dir: str | Path, *, mode: str = "batch",
          dry_run: bool = False, runner: Runner | None = None, public: bool = False,
          denylist_path: str | Path | None = None, visibility=None,
          pages: dict[str, set[str]] | None = None) -> BuildReport:
    """Build the internal wiki, or with ``public=True`` the public variant of each public argus
    repo: same notes, but every model input scrubbed (wiki/public.py), publication rules added
    to the prompts, output under reports/wiki/_public/ and no findings page.

    ``pages`` limits the build to some pages per repo (incremental rebuilds, wiki/refresh.py);
    pages not listed keep their current version and index entry."""
    from auditor.profile import refuse

    refuse("a wiki build")  # public or suite-only (auditor/profile.py)
    from auditor.config import load_ecosystem_config

    out = Path(output_dir)
    enabled = {r.name: r for r in load_ecosystem_config().repos if r.enabled}
    unknown = sorted(set(repo_names or []) - set(enabled))
    if unknown:
        raise ValueError(f"unknown or disabled repos: {', '.join(unknown)}")
    repos = [enabled[n] for n in (repo_names or sorted(enabled))]
    report = BuildReport(dry_run=dry_run)
    scrub = lambda s: s
    eco_text = None
    if public:
        from wiki.public import public_inputs

        scrub, eco_text, vis = public_inputs(denylist_path, visibility)
        for r in repos:
            if not r.name.startswith("argus-") or vis.get(r.name) != "public":
                report.repos[r.name] = RepoResult(r.name, skipped="not a public argus repo")
    runner = runner or Runner(out, mode=mode)
    batch = mode == "batch"

    # ── 1. notes ─────────────────────────────────────────────────────────────
    jobs_by_repo: dict[str, list[notes_mod.NoteJob]] = {}
    for repo in repos:
        res = report.repos.setdefault(repo.name, RepoResult(repo.name))
        if res.skipped:  # e.g. not a public argus repo: no notes to pay for
            continue
        try:
            jobs, cached, oversize = notes_mod.scan_notes(repo, out)
        except RESOLVE_ERRORS as exc:  # e.g. mirror missing or unreadable: expected; other repos go on
            logger.warning("wiki build: can't scan %s: %s", repo.name, exc)
            res.skipped = f"cannot scan: {type(exc).__name__}: {exc}"[:300]
            continue
        except Exception as exc:  # anything else is a bug; other repos still go on
            logger.warning("wiki build: can't scan %s: %s", repo.name, exc, exc_info=True)
            res.skipped = f"cannot scan: {type(exc).__name__}: {exc}"[:300]
            continue
        res.notes_cached, res.oversize = cached, oversize
        jobs_by_repo[repo.name] = jobs
    note_reqs = [Request(j.custom_id, p := notes_mod.note_params(j), estimate_usd(p, EST_OUTPUT["note"], batch=batch),
                         f"wiki-notes:{j.repo}")
                 for jobs in jobs_by_repo.values() for j in jobs]
    by_cid = {j.custom_id: j for jobs in jobs_by_repo.values() for j in jobs}

    if dry_run:
        report.estimate_usd = sum(r.est_usd for r in note_reqs) + _estimate_pages(repos, report, out, jobs_by_repo, batch, pages)
        report.stages["notes"] = {"requested": len(note_reqs), "est_usd": round(sum(r.est_usd for r in note_reqs), 4)}
        return report

    try:
        results, st = runner.run("notes", note_reqs)
    except BudgetExceeded as exc:
        report.stopped = str(exc)
        return report
    _stage(report, "notes", st)
    for cid, r in results.items():
        job = by_cid[cid]
        ok = r.ok and notes_mod.save_note(job, r.text or "", out)
        if ok:
            report.repos[job.repo].notes_written += 1
        else:
            report.repos[job.repo].notes_failed += 1
    # saved notes are on disk now; unusable replies are dropped so the next run retries them
    runner.forget(list(results))

    # ── 2. drafts ────────────────────────────────────────────────────────────
    ctx: dict[str, dict[str, Any]] = {}
    draft_reqs: list[Request] = []
    for repo in repos:
        res = report.repos[repo.name]
        if res.skipped:
            continue
        repo_notes = notes_mod.load_notes(repo, out)
        if not repo_notes:
            res.skipped = "no file notes"
            continue
        raw_structure = structure_block(repo)
        structure = scrub(raw_structure)
        # scrubbed block by block, so a block scrubbing leaves alone stays byte-identical to the internal one
        context = pages_mod.context_blocks(repo, repo_notes, raw_structure, ecosystem_text=eco_text, scrub=scrub)
        wanted = [p for p in pages_mod.PAGES if pages is None or p in pages.get(repo.name, set())]
        ctx[repo.name] = {"repo": repo, "structure": structure, "root": resolve_scan_root(repo), "drafts": {},
                          "requested": set(wanted)}
        for page in wanted:
            params = pages_mod.draft_params(page, context, public=public)
            cid = request_id(f"{'pd' if public else 'd'}-{repo.name}-{page}", params)
            ctx[repo.name]["drafts"][page] = cid
            draft_reqs.append(Request(cid, params, estimate_usd(params, EST_OUTPUT["draft"], batch=batch), f"wiki:{repo.name}"))
    try:
        drafts, st = runner.run("drafts", draft_reqs)
    except BudgetExceeded as exc:
        report.stopped = str(exc)
        return report
    _stage(report, "drafts", st)
    # an unusable draft (cut short, refused) is stored by the runner like any reply: drop it, as the notes stage
    # does, or every rerun would be served the same failure from the store instead of asking again
    runner.forget([cid for cid, d in drafts.items() if not d.ok and not d.unpaid])  # an uncharged one stays owed

    # ── 3. check-and-fix ─────────────────────────────────────────────────────
    verify_reqs: list[Request] = []
    for name, c in ctx.items():
        c["verify"] = {}
        for page, dcid in c["drafts"].items():
            d = drafts.get(dcid)
            if d is None:
                report.repos[name].pages_failed[page] = "draft: missing result"
                continue
            if not d.ok:
                report.repos[name].pages_failed[page] = f"draft: {d.error or d.stop_reason}"
                continue
            cited = scrub(citations.cited_code(d.text or "", c["root"]))  # code can hold LAN URLs too
            params = pages_mod.verify_params(page, d.text or "", c["structure"], cited, public=public)
            cid = request_id(f"{'pv' if public else 'v'}-{name}-{page}", params)
            c["verify"][page] = cid
            verify_reqs.append(Request(cid, params, estimate_usd(params, EST_OUTPUT["verify"], batch=batch), f"wiki:{name}"))
    try:
        checked, st = runner.run("verify", verify_reqs)
    except BudgetExceeded as exc:
        report.stopped = str(exc)
        return report
    _stage(report, "verify", st)
    runner.forget([cid for cid, r in checked.items() if not r.ok and not r.unpaid])  # a failed check: asked again

    # ── 4. citation pass + write ─────────────────────────────────────────────
    for name, c in ctx.items():
        written = _write_repo(name, c, checked, report, out, public=public)
        # a page's paid-for draft is kept until its checked version is written
        runner.forget([cid for page in written for cid in (c["drafts"][page], c["verify"][page])])
    if not public:
        _write_top_index(out)
    return report


def _estimate_pages(repos, report: BuildReport, out: Path, jobs_by_repo, batch: bool,
                    pages: dict[str, set[str]] | None = None) -> float:
    """Dry-run price of drafts + check-and-fix, from the context each repo would send."""
    total = 0.0
    for repo in repos:
        if report.repos[repo.name].skipped:
            continue
        repo_notes = notes_mod.load_notes(repo, out)
        structure = structure_block(repo)
        blocks = pages_mod.context_blocks(repo, repo_notes, structure)
        blocks[1] += "x" * (EST_NOTE_CHARS * len(jobs_by_repo.get(repo.name, [])))
        context = "".join(blocks)
        for page in pages_mod.PAGES:
            if pages is not None and page not in pages.get(repo.name, set()):
                continue
            # priced as uncached input: what a build costs with no cache hit at all (estimates run high)
            total += estimate_usd(pages_mod.draft_params(page, blocks), EST_OUTPUT["draft"], batch=batch)
            # check-and-fix sends structure + cited code (~1/3 of the context) + the draft
            fake = pages_mod.verify_params(page, "x" * 24_000, structure, "x" * (len(context) // 3))
            total += estimate_usd(fake, EST_OUTPUT["verify"], batch=batch)
    return total


def _write_repo(name: str, c: dict[str, Any], checked: dict, report: BuildReport, out: Path,
                *, public: bool = False) -> list[str]:
    """Write the repo's pages and INDEX.json; returns the LLM pages written this run."""
    repo, root, res = c["repo"], c["root"], report.repos[name]
    repo_name = safe_name(name, label="repo")
    d = safe_join(wiki_dir(out) / "_public" if public else wiki_dir(out), repo_name, label="wiki repo")
    d.mkdir(parents=True, exist_ok=True)
    try:
        prev_idx = json.loads((d / "INDEX.json").read_text(encoding="utf-8"))
        prev_pages = prev_idx.get("pages", []) if isinstance(prev_idx, dict) else []
        # only entries naming a slug and a file can be reused; a malformed index counts as none
        previous = {p["slug"]: p for p in prev_pages
                    if isinstance(p, dict) and isinstance(p.get("slug"), str) and isinstance(p.get("file"), str)}
        prev_attempted = prev_idx.get("attempted_at") if isinstance(prev_idx, dict) else None
    except (OSError, ValueError, AttributeError, TypeError):
        previous, prev_attempted = {}, None
    base = Path(repo.path) if "://" not in (repo.path or "") else root
    sha, branch = _git(base, "rev-parse", "HEAD"), _git(base, "rev-parse", "--abbrev-ref", "HEAD")
    entries: dict[str, dict[str, Any]] = {}
    written: list[str] = []  # this call's pages: ``res`` is shared by every call for this repo

    for page, (title, _brief) in pages_mod.PAGES.items():
        if page not in c.get("requested", set(pages_mod.PAGES)):
            try:
                kept = page in previous and safe_join(d, previous[page]["file"], label="page file").is_file()
            except PathRefused:
                kept = False
            if kept:
                entries[page] = previous[page]  # not part of this (incremental) build: unchanged
            continue
        cid = c["verify"].get(page)
        r = checked.get(cid) if cid else None
        if r is None or not r.ok:
            if r is not None:
                res.pages_failed[page] = f"check-and-fix: {r.error or r.stop_reason}"
            else:  # no verification result (its draft failed, or the id is gone): still a failure
                res.pages_failed.setdefault(page, "check-and-fix: no verification result")
            try:
                kept = page in previous and safe_join(d, previous[page]["file"], label="page file").is_file()
            except PathRefused:
                kept = False
            if kept:
                entries[page] = previous[page] | {"stale": True}
            continue
        # keep the checked text before the citation pass, so a checker change can be
        # re-applied later without paying for the model calls again. The public tree
        # gets only the citation-checked page: the raw draft and the dropped claim
        # strings are internal.
        # model prose, served and exported: a credential that slipped past the request screen stops here (#759)
        raw_text = secret_screen.redact(r.text or "", where=f"wiki {name}/{page}")
        if not public:
            raw_dir = safe_join(wiki_dir(out) / "_raw", repo_name, label="wiki raw repo")
            raw_dir.mkdir(parents=True, exist_ok=True)
            safe_join(raw_dir, f"{page}.md", label="wiki raw page").write_text(raw_text, encoding="utf-8")
        md, dropped = citations.drop_failed_claims(raw_text, root)
        rep = citations.check(md, root)
        (d / f"{page}.md").write_text(md, encoding="utf-8")
        written.append(page)
        res.pages_written.append(page)
        res.dropped_claims += len(dropped)
        entries[page] = {"slug": page, "title": title, "file": f"{page}.md", "generated_at": utc_now_iso(),
                         "source_sha": sha, "words": len(md.split()), "citations": rep.to_dict(),
                         "dropped_claims": [] if public else dropped[:30],
                         "dropped_claim_count": len(dropped),
                         "cited_files": citations.cited_files(md, root),
                         "cited_ranges": citations.cited_ranges(md, root),
                         "generator": "llm", "model": pages_mod.PAGE_MODEL}

    if not public:  # findings are internal only
        fmd = build_findings_page(name, out)
        (d / f"{FINDINGS_SLUG}.md").write_text(fmd, encoding="utf-8")
        entries[FINDINGS_SLUG] = {"slug": FINDINGS_SLUG, "title": "Notable findings", "file": f"{FINDINGS_SLUG}.md",
                                  "generated_at": utc_now_iso(), "source_sha": sha, "generator": "data",
                                  "citations": citations.check(fmd, root).to_dict(), "cited_files": {}}
    order = list(pages_mod.PAGES) + [FINDINGS_SLUG]
    # every page this build tried, including one that failed and left no entry: a retry waits out the interval
    attempted = {k: v for k, v in (prev_attempted or {}).items()
                 if isinstance(k, str) and isinstance(v, str)} if isinstance(prev_attempted, dict) else {}
    tried = utc_now_iso()
    for page in c.get("requested", set(pages_mod.PAGES)):
        attempted[page] = tried
    index = {
        "repo": name, "branch": branch, "source_sha": sha, "built_at": tried, "attempted_at": attempted,
        "variant": "public" if public else "internal",
        "models": {"notes": notes_mod.NOTES_MODEL, "pages": pages_mod.PAGE_MODEL, "effort": pages_mod.PAGE_EFFORT},
        "notes": {"cached": res.notes_cached, "written": res.notes_written, "failed": res.notes_failed,
                  "oversize_skipped": res.oversize},
        "pages": [entries[s] for s in order if s in entries],
    }
    atomic_write_text(d / "INDEX.json", json.dumps(index, indent=2))
    return written
