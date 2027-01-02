"""Re-check merged fixes that were resolved on a waiver or left unverified (#58).

A fix is waived or left ``unverified`` when validate_patch couldn't show a test proving it,
often because the validator's environment couldn't import the project's tests at the time.
Once that is fixed (declared test deps, CI extras), the same merged fix can usually be proven.
Nothing else revisits it: a waived pack stays resolved, and the only later check is recurrence.

For each candidate pack this finds the agent PR that names it (the PR cache from
``trust_metrics``), takes the PR's change to the files its commits touched alongside the pack's
file, and sends it to ``POST /audit/validate_patch`` with ``base_ref`` = the commit the PR merged
onto (#91) and ``revalidate=true``. The API runs the evidence bar as usual. With ``revalidate``
it only records stronger evidence (a reproducing test, tests run, a test-only or non-code change)
and never demotes: a pack whose re-check finds nothing better is left exactly as it was.

A PR is matched by naming the pack, else (batch PRs often list fixes without ids) as an agent PR
in the pack's repo, merged after work on it started, that changes its file; ``matched`` says which.
The patch can carry other packs' fixes to the same files. The evidence then says "this PR's
change to these files makes a test go from failing to passing", which is what it is.

Git objects come from validate_base's fetch cache, never the mirror. ``run()`` writes
``revalidate.json`` with each pack's outcome. A dry run fetches and writes nothing: it reads the PR
list and the git cache as the last run left them (else the mirror), so it can miss a fix merged since then.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor import limits, yamlio
from auditor.fsutil import atomic_write_text
from auditor.pack_gc import EXPIRES_FROM
from auditor.repo_paths import mirror_paths, rel_path
from auditor.validate_client import Poster, api_poster, request_timeout_s  # moved out to break an import cycle (#546)

logger = logging.getLogger(__name__)

REPORT_NAME = "revalidate.json"
FINDING_KINDS_EXCLUDED = frozenset({"world_model", "architecture", "extraction", "invariants", "class_guard",
    "module_cycle", "private_import", "readiness", "rule_fix", "cortex_dedupe", "verification"})
_TEST_HINTS = ("test", "tests/", "__tests__", ".spec.", ".test.")


@dataclass
class Candidate:
    pack_id: str
    repo: str
    path: str  # relative to the repo root
    status: str
    evidence: str  # kind recorded on the pack ("waiver", "none", "")
    since: str = ""  # when work on it started (first status change): a fix merges after this
    released: bool = False  # the nightly release of dead claims found its fix merged (release_stuck): checked first


@dataclass
class Outcome:
    pack_id: str
    repo: str
    result: str  # upgraded | unchanged | no_pr | no_patch | error
    detail: str = ""
    pr: str = ""
    matched: str = ""  # "named": the PR names the pack; "file": an agent PR in its repo changed its file
    base: str = ""
    evidence: str = ""
    files: list[str] = field(default_factory=list)


def _rel(repo: str, path: str) -> str:
    return rel_path(repo, path)


def _map(value: Any) -> dict[str, Any]:
    """*value* if it is a mapping, else {}: a hand-edited or truncated pack may hold anything."""
    return value if isinstance(value, dict) else {}


def candidates(output_dir: str | Path, *, repo: str = "", ids: list[str] | None = None) -> list[Candidate]:
    """Finding packs resolved on a waiver, or unverified; with *ids*, only those, reading no other pack's file (each
    is named for its id). A pack that can't be read or isn't a
    mapping (not UTF-8, bad YAML, a list or scalar at the top) is skipped, not fatal to the scan."""
    out = []
    wanted = None if ids is None else set(ids)
    for f in sorted(Path(output_dir, "agent_packs").glob("pack-*.yaml")):
        if wanted is not None and f.stem not in wanted:
            continue
        try:
            d = yamlio.safe_load(f.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(d, dict):
            logger.warning("revalidate: skipping %s: not a mapping", f.name)
            continue
        if d.get("kind") in FINDING_KINDS_EXCLUDED:
            continue
        name = str(_map(d.get("repo")).get("name") or "")
        if repo and name != repo:
            continue
        status = str(d.get("status") or "")
        kind = str(_map(_map(d.get("verification")).get("evidence")).get("kind") or "")
        if not ((status == "resolved" and kind == "waiver") or status == "unverified"):
            continue
        path = str(_map(d.get("location")).get("file_path") or "")
        pack_id = str(d.get("work_item_id") or "")
        if not path or not pack_id:
            continue
        history = d.get("status_history")
        hist = [str(h.get("at") or "") for h in (history if isinstance(history, list) else [])
                if isinstance(h, dict) and h.get("at")]
        last = history[-1] if isinstance(history, list) and history and isinstance(history[-1], dict) else {}
        out.append(Candidate(pack_id, name, _rel(name, path), status, kind, min(hist, default=""),
                             released=status == "unverified" and bool(last.get(EXPIRES_FROM))))
    return out


def prs_by_pack(prs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Merged PRs naming each pack, newest first."""
    by: dict[str, list[dict[str, Any]]] = {}
    for pr in sorted(prs, key=lambda p: p.get("merged_at") or "", reverse=True):
        if not pr.get("merge_sha"):
            continue
        for pid in pr.get("pack_ids") or []:
            by.setdefault(pid, []).append(pr)
    return by


def _pr_key(pr: dict[str, Any]) -> tuple[str, str] | None:
    """A PR's identity for dedup: its URL, else repo#number, else its merge sha. ``None`` when the PR
    carries none of them, so such a PR is never collapsed onto another one."""
    if url := str(pr.get("url") or ""):
        return ("url", url)
    number = pr.get("number")
    if number not in (None, ""):
        return ("number", f"{pr.get('repo') or ''}#{number}")
    if sha := str(pr.get("merge_sha") or ""):
        return ("sha", sha)
    return None


def prs_for(c: Candidate, named: dict[str, list[dict[str, Any]]], prs: list[dict[str, Any]]) -> list[tuple[str, dict]]:
    """PRs that may hold *c*'s fix: those naming it, then (many batch PRs list fixes without pack
    ids) agent PRs in its repo merged after work on it started, oldest first. ``fix_patch`` drops
    any that don't change the pack's file."""
    out = [("named", pr) for pr in named.get(c.pack_id, [])]
    seen = {k for _, pr in out if (k := _pr_key(pr)) is not None}
    if c.since:
        since = _ts(c.since)
        if since is None:
            return out
    else:
        since = None
    for pr in sorted(prs, key=lambda p: p.get("merged_at") or ""):
        key = _pr_key(pr)
        if not (pr.get("repo") == c.repo and pr.get("merge_sha") and (key is None or key not in seen)):
            continue
        if since is not None:
            merged = _ts(pr.get("merged_at"))
            if merged is None or merged < since:
                continue
        out.append(("file", pr))
        if key is not None:
            seen.add(key)  # the same PR listed twice (overlapping pages) is tried once
    return out


def _ts(value: Any) -> datetime | None:
    """An ISO timestamp as an aware datetime, offsets honoured; naive means UTC. None if unparsable."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _git(git_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", f"--git-dir={git_dir}", *args], capture_output=True, text=True,
                          timeout=120, check=False, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})


def _has(git_dir: Path, sha: str) -> bool:
    return _git(git_dir, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _files(git_dir: Path, command: str, *args: str) -> list[str]:
    """The files a ``diff`` *command* names, spelled as on disk (``-z``: git quotes any name that isn't plain ASCII).
    Raises when git fails: read as "no files", it would say the PR changed nothing."""
    r = _git(git_dir, command, "-z", "--name-only", *args)
    if r.returncode:
        raise RuntimeError(f"git {command} failed: {r.stderr.strip()[-200:]}")
    return [x for x in r.stdout.split("\0") if x]


def _patch_id(git_dir: Path, sha: str) -> str | None:
    """Stable patch-id of *sha*'s change, ``""`` for an empty commit, or ``None`` when git fails or
    the diff has no patch-id (merge commit, mode change, empty file). A hung ``patch-id`` returns
    ``""`` (not fatal; message fallback still runs). The diff is hashed as bytes: ``text=True`` with
    no encoding uses the process locale, so a C/ASCII locale mis-reads a non-ASCII patch as ``""``."""
    # Bytes, not text=True. LC_ALL=C keeps git's own messages stable; it must not select Python's codec.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    shown = subprocess.run(
        ["git", f"--git-dir={git_dir}", "diff-tree", "-r", "-p", "--binary", "--root", "--no-ext-diff", sha],
        capture_output=True, timeout=120, check=False, env=env)
    if shown.returncode != 0:
        return None
    # An empty commit prints nothing, or only its sha, depending on git. Either is "", so a hung
    # patch-id on a sibling still falls back to messages. A merge prints nothing without -m/-c/--cc
    # and stays unidentifiable (None), as do non-empty diffs patch-id cannot hash.
    if not shown.stdout.strip() or len(shown.stdout.splitlines()) <= 1:
        parents = _git(git_dir, "rev-list", "--parents", "-n", "1", sha).stdout.split()
        return "" if 1 <= len(parents) <= 2 else None
    try:
        r = subprocess.run(["git", "patch-id", "--stable"], input=shown.stdout, capture_output=True,
                           timeout=120, check=False, env=env)
    except subprocess.TimeoutExpired:
        return ""  # hung: not fatal; "" keeps message fallback, same as an empty commit
    if r.returncode != 0:
        return None
    parts = r.stdout.split()
    try:
        return parts[0].decode("ascii") if parts else None
    except UnicodeDecodeError:
        return None


def _commit_message(git_dir: Path, sha: str) -> str:
    r = _git(git_dir, "log", "-1", "--format=%B", sha)
    return r.stdout.strip() if r.returncode == 0 else ""


def _pair_matches(git_dir: Path, chain_sha: str, chain_id: str | None, pr_sha: str, pr_id: str | None) -> bool:
    if chain_id is None or pr_id is None:
        return False
    if chain_id or pr_id:
        return bool(chain_id and pr_id and chain_id == pr_id)
    chain_msg = _commit_message(git_dir, chain_sha)
    pr_msg = _commit_message(git_dir, pr_sha)
    return bool(chain_msg and pr_msg and chain_msg == pr_msg)


def _rebase_chain_matches(git_dir: Path, chain_shas: list[str], pr_shas: list[str]) -> bool | None:
    """Whether *chain_shas* (newest first) are *pr_shas* (oldest first) replayed in order. None when a
    PR commit isn't in the cache, so the replay can't be checked — a rebase merge's originals are
    rarely fetched, and the chain is then still the only record of what landed."""
    if len(chain_shas) != len(pr_shas) or not pr_shas:
        return False
    if not all(_has(git_dir, sha) for sha in pr_shas):
        return None
    # *chain_shas* come from rev-list, newest first; GitHub's ``commit_shas`` are oldest first. A rebase
    # merge replays the PR in its order, so compare in that one order: the PR's commits landed in any
    # other order are not its replay.
    oldest_first = list(reversed(chain_shas))
    chain_ids = [_patch_id(git_dir, sha) for sha in oldest_first]
    pr_ids = [_patch_id(git_dir, sha) for sha in pr_shas]
    # patch-id is the replay check per commit; fall back to messages only at positions where both lack an id
    return all(_pair_matches(git_dir, c_sha, c_id, p_sha, p_id)
               for c_sha, c_id, p_sha, p_id in zip(oldest_first, chain_ids, pr_shas, pr_ids, strict=True))


def _merge_base_of_pr(git_dir: Path, merge: str, pr: dict[str, Any]) -> tuple[str, list[str]]:
    """``(base, rebased_shas)``: the commit *pr* merged onto, and for a rebase merge the commits it
    landed as. ``("", [])`` when that can't be told from the cache.

    A merge commit's first parent is the base; so is a squash commit's. GitHub's "rebase and merge"
    instead replays the PR's N commits onto dev, and ``merge_sha`` is the last of them, so the base
    is N first-parent steps back. A one-parent merge of a multi-commit PR is a squash when its
    subject ends with GitHub's ``(#<number>)``. Otherwise those N commits are a rebase only when each
    one's patch-id (or message, if the diff has no id) matches the corresponding commit in
    ``commit_shas``. A mismatch — an edited squash subject, whose walk is unrelated dev history —
    is unknown. When those commits aren't in the cache the replay can't be checked, and the chain
    is still taken as the rebase.
    """
    line = _git(git_dir, "rev-list", "--parents", "-n", "1", merge).stdout.split()
    parents = line[1:]
    if not parents:
        return "", []
    n = len(pr.get("commit_shas") or [])
    number = pr.get("number")
    if len(parents) > 1 or n <= 1 or not number:
        return parents[0], []
    subject = _git(git_dir, "log", "-1", "--format=%s", merge).stdout.strip()
    if subject.endswith(f"(#{number})"):
        return parents[0], []
    chain = [ln.split() for ln in
             _git(git_dir, "rev-list", "--first-parent", "--parents", "-n", str(n), merge).stdout.splitlines()]
    if any(len(c) > 2 for c in chain):
        return parents[0], []  # a merge commit among them: not a rebase merge of these N commits
    if len(chain) < n or len(chain[-1]) < 2:
        return "", []  # the cache's history is too short to reach the PR's base
    chain_shas = [c[0] for c in chain]
    # An edited squash subject has no (#N) suffix. Trust the walk only if these commits are the PR's.
    if _rebase_chain_matches(git_dir, chain_shas, [str(s) for s in (pr.get("commit_shas") or [])]) is False:
        return "", []
    return chain[-1][1], chain_shas


def fix_patch(git_dir: Path, pr: dict[str, Any], path: str) -> tuple[str, str, list[str]]:
    """``(base_sha, patch, files)`` for *pr*'s fix to *path*: the PR's change, from the commit it
    merged onto, to the files of every PR commit that touched *path* (else *path* and the PR's
    test files). ``("", "", [])`` when the PR's merge isn't in the cache or doesn't touch *path*. Raises when git
    can't list what changed."""
    merge = str(pr.get("merge_sha") or "")
    if not merge or not _has(git_dir, merge):
        return "", "", []
    base, rebased = _merge_base_of_pr(git_dir, merge, pr)
    if not base:
        return "", "", []
    # --no-renames: a rename is its old path deleted and its new one added, or the patch would add
    # the new file and leave the old one in place (diff-tree below never pairs renames either)
    changed = set(_files(git_dir, "diff", "--no-renames", base, merge))
    if path not in changed:
        return "", "", []
    files: set[str] = set()
    # A rebase merge's original commits are rarely in the cache; the commits it landed as are.
    for sha in rebased or pr.get("commit_shas") or []:
        if not _has(git_dir, sha):
            continue
        touched = _files(git_dir, "diff-tree", "--no-commit-id", "-r", "--root", sha)
        if path in touched:
            files.update(touched)
    if not files:
        files = {path} | {f for f in changed if any(h in f.lower() for h in _TEST_HINTS)}
    files &= changed  # the PR's net change: a file a later commit reverted has none
    # :(literal): a name holding * ? or [ is that file, not a glob that pulls in others
    patch = _git(git_dir, "diff", "--no-renames", "--binary", "--full-index", base, merge, "--",
                 *(f":(literal){f}" for f in sorted(files))).stdout
    return base, patch, sorted(files)


def revalidate_one(c: Candidate, prs: list[tuple[str, dict[str, Any]]], git_dir: Path | None, post: Poster, *,
                   timeout_s: int | None = None, dry_run: bool = False) -> Outcome:
    if not prs:
        return Outcome(c.pack_id, c.repo, "no_pr", "no merged agent PR names this pack or followed it in its repo")
    if git_dir is None:
        return Outcome(c.pack_id, c.repo, "error", "no git cache for the repo")
    for how, pr in prs:
        base, patch, files = fix_patch(git_dir, pr, c.path)
        if not patch:
            continue
        o = Outcome(c.pack_id, c.repo, "unchanged", pr=str(pr.get("url") or ""), matched=how, base=base, files=files)
        if dry_run:
            o.detail = f"would send {len(files)} file(s)"
            return o
        try:
            body = post({"repo": c.repo, "patch": patch, "pack_id": c.pack_id, "base_ref": base,
                         "revalidate": True, "timeout_s": timeout_s})
        except (urllib.error.URLError, OSError, ValueError) as exc:
            detail = exc.read().decode(errors="replace")[:300] if isinstance(exc, urllib.error.HTTPError) else str(exc)
            # no answer in time is an attempt like a run that timed out: it waits retry_days, never every night
            timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
            o.result, o.detail = ("timeout" if timed_out else "error"), detail
            return o
        pk = body.get("pack") or {}
        o.evidence = str(pk.get("evidence") or "")
        if not body.get("passed"):
            why = (body.get("failure_summary") or [])[:3] or (body.get("errors") or [])[:2] or \
                [str(body.get("skipped_reason") or "")]
            o.detail = "validation did not pass: " + "; ".join(str(w) for w in why)
        elif pk.get("updated"):
            o.result, o.detail = "upgraded", str(pk.get("reason") or "")
        else:
            o.detail = str(pk.get("reason") or "")
        o.detail = f"tool={body.get('tool')}: {o.detail}"[:500]
        return o
    return Outcome(c.pack_id, c.repo, "no_patch", f"none of {len(prs)} PR(s) changed {c.path}")


def _never_sent(body: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("a dry run sends nothing")


def _attempts(out: Path) -> dict[str, str]:
    try:
        return dict(json.loads((out / REPORT_NAME).read_text(encoding="utf-8")).get("attempts") or {})
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def batch(output_dir: str | Path, *, repo: str = "", limit: int = 0, retry_days: float = 0,
          ids: list[str] | None = None) -> tuple[list[Candidate], int]:
    """The candidates a run re-checks, and how many it skips as sent too recently (*retry_days*). *ids*: only
    these packs (the batch :func:`reserve` set aside)."""
    out = Path(output_dir)
    cands = candidates(out, repo=repo, ids=ids)
    skipped = 0
    if retry_days:
        attempts = _attempts(out)
        cutoff = (datetime.now(UTC) - timedelta(days=retry_days)).isoformat()
        keep = [c for c in cands if attempts.get(c.pack_id, "") < cutoff]
        skipped, cands = len(cands) - len(keep), keep
    # the list is in file order and longer than the limit: what a dead claim held back has waited, and has a PR
    cands.sort(key=lambda c: not c.released)
    if limit:
        cands = cands[:limit]
    return cands, skipped


# Tonight's batch, set aside before the pack loop starts (auditor/night_start.py): the loop leaves these packs to
# revalidate, so the two never run validate_patch on one pack. A run clears it; one older than PENDING_HOURS (a
# pipeline that died between the two) is ignored.
PENDING_NAME = "revalidate_pending.json"
PENDING_HOURS = 12


def reserve(output_dir: str | Path, *, limit: int, retry_days: float) -> list[str]:
    """Write tonight's batch (the packs :func:`run` will re-check) to :data:`PENDING_NAME`; its pack ids."""
    cands, _ = batch(output_dir, limit=limit, retry_days=retry_days)
    ids = [c.pack_id for c in cands]
    atomic_write_text(Path(output_dir) / PENDING_NAME,
                      json.dumps({"at": datetime.now(UTC).isoformat(timespec="seconds"), "ids": ids}))
    return ids


def _pending(output_dir: str | Path, now: datetime | None = None) -> list[str] | None:
    """The reserved batch (possibly empty), or None when nothing is reserved or the reservation is stale.

    A naive *now* is UTC (:func:`_ts`), so it can be subtracted from an aware ``at`` instead of raising.
    """
    try:
        doc = json.loads((Path(output_dir) / PENDING_NAME).read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(doc["at"]))
        # outside this try, aware-minus-naive raises TypeError and escapes instead of returning None
        clock = _ts(now) if now is not None else datetime.now(UTC)
        if clock is None or at.tzinfo is None or clock - at > timedelta(hours=PENDING_HOURS):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return [str(i) for i in doc.get("ids") or []]


def reserved(output_dir: str | Path, *, now: datetime | None = None) -> set[str]:
    """The pack ids tonight's revalidate has set aside and not yet re-checked: empty when none, or stale."""
    return set(_pending(output_dir, now) or ())


def _nightly_kw() -> dict[str, Any]:
    return {"limit": limits.count("nightly.revalidate_packs"),
            "retry_days": float(os.getenv("AI_AUDIT_REVALIDATE_RETRY_DAYS", "7"))}


def reserve_quietly(output_dir: str | Path) -> dict[str, Any]:
    """Pipeline: :func:`reserve` with the nightly settings, before the pack loop starts. Never raises."""
    if not enabled():
        return {"skipped": "AI_AUDIT_REVALIDATE=0"}
    try:
        return {"packs": len(reserve(output_dir, **_nightly_kw()))}
    except Exception as exc:  # the loop then works without the reservation; revalidate still runs
        logger.warning("revalidate: batch not reserved: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}


def run(output_dir: str | Path, *, repo: str = "", limit: int = 0, dry_run: bool = False,
        refresh_prs: bool = False, post: Poster | None = None, timeout_s: int | None = None,
        mirrors_path: str | Path | None = None,
        git_dirs: dict[str, Path | None] | None = None, retry_days: float = 0,
        ids: list[str] | None = None) -> dict[str, Any]:
    """Re-check every candidate (or *limit*; *ids*: only those). With *retry_days*, skip packs whose PR was sent
    less than that many days ago and nothing came of it: re-running the same tests on the same code only changes
    once the repo's test env does. The report's ``not_candidates`` names the *ids* that are no candidate (unknown,
    another repo's, or resolved on more than a waiver). A dry run writes nothing (see the module docstring)."""
    return _run(output_dir, repo=repo, limit=limit, dry_run=dry_run, refresh_prs=refresh_prs, post=post,
                timeout_s=timeout_s, mirrors_path=mirrors_path, git_dirs=git_dirs, retry_days=retry_days, ids=ids)


def _run(output_dir: str | Path, *, repo: str, limit: int, dry_run: bool, refresh_prs: bool, post: Poster | None,
         timeout_s: int | None, mirrors_path: str | Path | None, git_dirs: dict[str, Path | None] | None,
         retry_days: float, ids: list[str] | None) -> dict[str, Any]:
    from auditor import trust_metrics as tm

    out = Path(output_dir)
    attempts = _attempts(out)
    prs = tm.load_prs_cache(out) or []
    if refresh_prs and dry_run:
        logger.warning("revalidate: a dry run doesn't refresh the agent PR list (that replaces the saved one)")
    elif refresh_prs:
        try:
            prs = tm.refresh_prs(out, mirrors_path=mirrors_path)
        except Exception as exc:  # fall back to the cache, say why
            logger.warning("agent PR refresh failed, using cache: %s", exc, exc_info=True)
    by_pack = prs_by_pack(prs)
    cands, skipped = batch(out, repo=repo, limit=limit, retry_days=retry_days, ids=ids)
    known = {c.pack_id for c in candidates(out, repo=repo, ids=ids)} if ids else set()
    if post is None:  # a dry run never sends, so it needs no API base and reads no token
        post = _never_sent if dry_run else api_poster(timeout_s=request_timeout_s(timeout_s))
    dirs = git_dirs if git_dirs is not None else {}
    if git_dirs is None:
        paths = mirror_paths(mirrors_path)
        from auditor.validate_base import existing_git_dir, resolve_base

        for r in sorted({c.repo for c in cands}):
            p = paths.get(r)
            try:
                if p is None:
                    dirs[r] = None
                else:  # a dry run fetches nothing: resolve_base writes the cache repo
                    dirs[r] = existing_git_dir(p, out) if dry_run else resolve_base(p, output_dir=out).git_dir
            except Exception as exc:  # that repo's packs report an error
                logger.warning("revalidate: no git cache for %s: %s", r, exc, exc_info=True)
                dirs[r] = None
    outcomes: list[Outcome] = []
    for c in cands:
        try:
            outcomes.append(revalidate_one(c, prs_for(c, by_pack, prs), dirs.get(c.repo), post,
                                           timeout_s=timeout_s, dry_run=dry_run))
        except Exception as exc:  # one pack's failure is its own outcome: the packs already sent keep their attempt
            logger.warning("revalidate: %s failed: %s", c.pack_id, exc, exc_info=True)
            outcomes.append(Outcome(c.pack_id, c.repo, "error", f"{type(exc).__name__}: {exc}"[:300]))
    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o.result] = counts.get(o.result, 0) + 1
    now = datetime.now(UTC).isoformat()
    for o in outcomes:
        if o.result in ("unchanged", "timeout"):  # sent: don't resend before retry_days (an error retries next run)
            attempts[o.pack_id] = now
        else:
            attempts.pop(o.pack_id, None)
    report = {"at": now, "dry_run": dry_run, "repo": repo, "candidates": len(cands), "skipped_recent": skipped,
              "not_candidates": [i for i in dict.fromkeys(ids or []) if i not in known],
              "counts": counts, "outcomes": [asdict(o) for o in outcomes], "attempts": attempts}
    if not dry_run:
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1))
    return report


def enabled() -> bool:
    return os.getenv("AI_AUDIT_REVALIDATE", "1").strip().lower() not in ("0", "false", "no", "off")


def run_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Pipeline tail: a bounded nightly pass (``nightly.revalidate_packs`` in config/limits.yaml; a
    pack is re-sent at most every ``AI_AUDIT_REVALIDATE_RETRY_DAYS``, default 7). Never raises."""
    if not enabled():
        return {"skipped": "AI_AUDIT_REVALIDATE=0"}
    try:
        out = output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
        # tonight's reserved batch when there is one, so the packs re-checked are the ones the loop left alone; only
        # this run lets go of it (a run by hand meanwhile mustn't hand those packs to the loop)
        try:
            r = run(out, refresh_prs=True, ids=_pending(out), **_nightly_kw())
        finally:
            (Path(out) / PENDING_NAME).unlink(missing_ok=True)
        return {k: r[k] for k in ("candidates", "skipped_recent", "counts")}
    except Exception as exc:  # pipeline tail: never raises, the error is in the result
        logger.warning("revalidate failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
