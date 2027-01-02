"""Free the packs a dead claim holds, in every scanned repo, once a night. No model call.

An agent claims a pack, then dies, or refuses it without releasing it. The pack loop releases a stale claim only when it
picks that pack to work, so one in a repo it doesn't reach, or one it skips for its feedback, stayed claimed for good:
nobody is offered a claimed pack. On 2027-01-02, 61 packs were held that way, 14 of them refused, one since 2026-11-17.

:func:`run` sets such a pack back to ``open``, or to ``unverified`` when its fix already merged. A claim is dead when
all of these hold:

* it is stale by the loop's own rule (``pack_loop._stale``, :data:`~auditor.pack_loop.STALE_DAYS`), and no ``validate_patch`` run on the
  pack was recorded since then;
* no open PR names it. Three signs, each enough to keep the claim: the pack's ``draft_pr_url`` is open; an open PR's
  title, body or commit messages hold its id (a ``Pack:`` trailer, a table row or prose); or the claim's holder
  registered an open PR as backed by a pack and that PR names none any more, so nobody can say which it is;
* no ``validate_patch`` run is on it, in its repo or one it impacts, and no session holds the lease of its PR.

The open PRs come from GitHub's own list, not its search, which lags and answers for a repo it can't see as for an empty
one. A repo whose list, or whose PRs' commits, can't be read keeps every claim that night, and the report says so; so
does a pack whose other impacted repos can't be read. A release PR (``dev`` into ``main``) names every pack it ships and
is passed over.

``in_progress`` isn't always a claim. On a class, extraction or readiness pack the server sets it itself when a guard is
recorded or a validation passes: partly covered, and nobody holds it (:func:`is_progress`). Those are left alone.

The write is a compare-and-set under the pack lock, on the status and the time it was set: an agent that took or moved
the pack meanwhile wins. Only ``claimed`` and ``in_progress`` packs are written, so a resolve is never undone. One whose
PR was closed unmerged loses the link, as in :mod:`auditor.pre_escalation`. Feedback isn't touched, so a refused pack is
still refused, now where a person can see it.

**What pack GC does next** (:mod:`auditor.pack_gc`). It closes an ``open`` pack whose lines are gone as ``obsolete``, and
a fix that merged while the claim stood would never be credited. So a pack whose fix merged (:class:`MergedFixes`) goes to
``unverified``, which GC leaves alone and :mod:`auditor.revalidate` proves, these first. The merged PRs are
the trust metrics' list, read anew before a release; when that fails, nothing is released that night. Any other pack gets
the whole TTL from its release, once (:func:`auditor.pack_gc.release_clock`).
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import opened_pr_log, pack_feedback, pr_lease, revalidate, trust_metrics, validation_progress, work
from auditor.agent_pack import (
    AgentCodingPack,
    load_pack,
    pack_lock,
    refresh_pack_rag,
    upsert_index_entries,
    write_pack,
)
from auditor.awaiting_evidence import _PACK_ROW_RE, pack_ids
from auditor.fsutil import atomic_write_text
from auditor.pack_gc import EXPIRES_FROM, Mirror, PackView, cited_core, code_still_there, release_clock
from auditor.pack_loop import CLAIMED, STALE_DAYS, _stale
from auditor.repo_paths import mirror_paths
from auditor.trailers import pack_ids as trailer_ids
from auditor.validate_base import existing_git_dir

logger = logging.getLogger(__name__)

REPORT_NAME = "release_stuck.json"
NIGHTLY_REPORT = "nightly_repo_report.md"  # reporter.write_nightly_repo_report
PAGE = 100
# A validate_patch pass moves these to in_progress, never resolved: class_coverage.validated_progress, the evidence
# step of POST /audit/validate_patch. class_packs records a guard the same way.
PROGRESS_KINDS = frozenset({"class_guard", "extraction", "readiness"})
NOBODY = "an agent the record doesn't name"
_PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/(\d+)/?\Z")


@dataclass
class Claim:
    """A stale claim, as its pack file has it."""

    pack_id: str
    repo: str
    status: str
    holder: str  # "" when no entry of the claim names an agent
    since: str  # when the claim was made
    changed: str  # its last status change: what the compare-and-set is on
    draft_pr: str
    feedback: str  # its latest reason to stop, which stays
    pr_was: str = ""  # its own PR: merged | closed | "" (none)
    fix: str = ""  # the merged PR that holds its fix: it goes to unverified, not open
    impacted: tuple[str, ...] = ()  # the other repos it names

    @property
    def to(self) -> str:
        return "unverified" if self.fix else "open"

    @property
    def repos(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.repo, *self.impacted)))


@dataclass
class Kept:
    pack_id: str
    repo: str
    why: str


class Forge:
    """The open PRs of each repo, each read once. *hub* is a ``GitHubHub``."""

    def __init__(self, hub: Any, slug_of: Callable[[str], str]) -> None:
        self.hub, self.slug_of = hub, slug_of
        self.prs: dict[str, list[dict[str, Any]]] = {}  # repo -> its open PRs
        self.unread: dict[str, str] = {}  # repo -> why

    def read(self, repo: str) -> None:
        if repo in self.prs or repo in self.unread:
            return
        try:
            slug = self.slug_of(repo)
            if not slug:
                raise LookupError("no GitHub mirror is configured for it")
            self.prs[repo] = self._open(slug)
        except Exception as exc:  # one repo's failure leaves the others
            logger.warning("release stuck: open PRs of %s not read: %s", repo, exc, exc_info=True)
            self.unread[repo] = f"{type(exc).__name__}: {exc}"[:200]

    def _open(self, slug: str) -> list[dict[str, Any]]:
        listed: list[dict[str, Any]] = []
        page = 1
        while True:
            got = self.hub._call("GET", f"/repos/{slug}/pulls?state=open&per_page={PAGE}&page={page}")
            if not isinstance(got, list):
                raise TypeError("GitHub's list of open PRs is not a list")
            listed += [p for p in got if not _is_release(p, slug)]
            if len(got) < PAGE:
                break
            page += 1
        if not listed:
            return []
        owner, _, name = slug.partition("/")
        # one search for every PR's commit messages; a PR it leaves out (too new, or too many commits) is asked for
        messages = {p["number"]: p["messages"] for p in self.hub.open_prs(owner, "", repos={name}, tolerate_errors=True)
                    if not p.get("error")}
        out = []
        for p in listed:
            n = int(p["number"])
            said = messages.get(n)
            if said is None:
                said = [str((c.get("commit") or {}).get("message") or "") for c in self.hub._pr_commits(slug, n)]
            out.append({"url": str(p["html_url"]), "number": n, "title": str(p.get("title") or ""),
                        "body": str(p.get("body") or ""), "messages": said})
        return out

    def state(self, url: str) -> str:
        """``open``, ``closed`` or ``merged``. Raises when nobody can say."""
        m = _PR_URL.match(url)
        if not m:
            raise ValueError("not a GitHub PR's address")
        state = str(self.hub.pr_state(m[1], int(m[2])))
        if state not in ("open", "closed", "merged"):
            raise ValueError("GitHub's answer doesn't say")
        return state


def _is_release(pr: Mapping[str, Any], slug: str) -> bool:
    head = pr.get("head") or {}
    return (head.get("ref") == "dev" and (pr.get("base") or {}).get("ref") == "main"
            and str((head.get("repo") or {}).get("full_name") or "").lower() == slug.lower())


def is_progress(data: Mapping[str, Any]) -> bool:
    """Whether ``in_progress`` on the pack *data* records how far its work got, not who holds it: one of
    :data:`PROGRESS_KINDS` with a recorded guard, exemption or validation evidence. Without any, an agent set it."""
    if data.get("status") != "in_progress" or data.get("kind") not in PROGRESS_KINDS:
        return False
    gov = data.get("governance") or {}
    return bool(gov.get("class_guard") or gov.get("class_exemptions") or (data.get("verification") or {}).get("evidence"))


def stale_claim(output_dir: str | Path, data: Mapping[str, Any], *, now: datetime) -> Claim | None:
    """The stale claim on the pack *data*, or None: not held, or held by someone who may be alive."""
    before = now - timedelta(days=STALE_DAYS)
    # the loop leaves a pack with any PR link alone; whether that PR is still open is asked of GitHub in run()
    if not _stale({k: data.get(k) for k in ("status", "status_updated_at")}, before) or is_progress(data):
        return None
    attempts = (data.get("verification") or {}).get("attempts") or []
    if any((at := work._ts(a.get("at"))) and at > before
           for a in attempts if isinstance(a, dict)):
        return None
    pid = str(data.get("work_item_id") or "")
    holder, since = "", str(data.get("status_updated_at") or "")
    for e in reversed(data.get("status_history") or []):
        if not isinstance(e, dict) or e.get("status") not in CLAIMED:
            break
        holder, since = holder or str(e.get("agent") or ""), str(e.get("at") or "") or since
    said = [str(f.get("category")) for f in pack_feedback.standing(output_dir, pid, now=now)
            if f.get("category") in pack_feedback.STOP_CATEGORIES]
    return Claim(pid, str((data.get("repo") or {}).get("name") or ""), str(data["status"]), holder, since,
                 str(data.get("status_updated_at") or ""), str((data.get("repair") or {}).get("draft_pr_url") or ""),
                 said[-1] if said else "", impacted=tuple(str(x) for x in (data.get("impact") or {}).get("impacted_repos") or []))


def _names(pr: Mapping[str, Any], pack_id: str) -> bool:
    text = "\n".join([pr["title"], pr["body"], *pr["messages"]])
    return re.search(rf"(?<![\w-]){re.escape(pack_id)}(?![\w-])", text) is not None


def open_pr(claim: Claim, forge: Forge, registered: Mapping[tuple[str, int], str]) -> str:
    """Why an open PR keeps *claim*, or "". *registered*: the agent of each PR registered as backed by a pack."""
    for prs in forge.prs.values():
        for pr in prs:
            if pr["url"] == claim.draft_pr or _names(pr, claim.pack_id):
                return f"an open PR names it: {pr['url']}"
    for repo in claim.repos:
        for pr in forge.prs.get(repo, []):
            by = registered.get((repo, pr["number"]))
            if by and claim.holder in ("", by) and not pack_ids(dict(pr)):
                return f"{by} registered {pr['url']} for a pack it no longer names"
    return ""


def _removed_by(p: PackView, mirror: Path | None, git_dir: Path, base: str, merge: str) -> bool:
    """Whether the lines *p* cites were in its file at *base*, and are neither at *merge* nor on ``dev`` now."""
    core = cited_core(p.snippet, p.line)

    def there(at: Mirror) -> bool | None:
        lines = at.lines(p.path)
        return None if lines is None else code_still_there(core, lines)

    return bool(core) and there(Mirror(mirror, git_dir=git_dir, ref=base)) is True and not any(
        there(m) is not False for m in (Mirror(mirror, git_dir=git_dir, ref=merge), Mirror(mirror)))


class MergedFixes:
    """Which merged PR holds a pack's fix. *prs*: the merged agent PRs (``trust_metrics.load_prs_cache``)."""

    def __init__(self, hub: Any, prs: list[dict[str, Any]], mirrors: Mapping[str, Path], output_dir: Path) -> None:
        self.hub, self.prs, self.mirrors, self.out = hub, prs, mirrors, output_dir
        self.log = trust_metrics.mirror_git_log(dict(mirrors))
        self._claims: dict[str, set[str]] = {}  # PR address -> the packs it says it fixes

    def _says(self, pr: Mapping[str, Any]) -> set[str]:
        """The packs *pr* says it fixes: a commit's ``Pack:`` trailer or a row of its table. The saved list has every id
        in the body, those it says it did *not* fix too ("already fixed", "wontfix")."""
        url = str(pr["url"])
        if url not in self._claims:
            slug, n = str(pr["slug"]), int(pr["number"])
            body = str(self.hub._call("GET", f"/repos/{slug}/pulls/{n}").get("body") or "")
            said = {i for c in self.hub._pr_commits(slug, n)
                    for i in trailer_ids(str((c.get("commit") or {}).get("message") or ""))}
            self._claims[url] = said | set(_PACK_ROW_RE.findall(body))
        return self._claims[url]

    def of(self, claim: Claim, data: dict[str, Any]) -> str:
        """The address of the merged PR that fixed the pack, or "": it names the pack as its own (or is the pack's
        ``draft_pr_url``), merged into ``dev`` after the finding was last reported (or took out the lines that report
        cites: a scan can read code from before the merge), changed the pack's file, and was never reverted. What revalidate can't look at (:data:`revalidate.FINDING_KINDS_EXCLUDED`) has none. Raises when
        that can't be told."""
        p = trust_metrics.pack_view(data)
        named = [pr for pr in self.prs if pr.get("repo") == claim.repo and pr.get("merge_sha") and pr.get("base") == "dev"
                 and (claim.pack_id in (pr.get("pack_ids") or []) or pr.get("url") == claim.draft_pr)]
        if not named or not p.path or p.kind in revalidate.FINDING_KINDS_EXCLUDED:
            return ""
        mirror = self.mirrors.get(claim.repo)
        git_dir = existing_git_dir(mirror, self.out) if mirror else None
        if git_dir is None:
            raise LookupError(f"no mirror of {claim.repo}")
        for pr in sorted(named, key=lambda x: str(x.get("merged_at") or ""), reverse=True):
            merged = work._ts(pr.get("merged_at"))
            if merged is None or p.detected_at is None:
                continue
            if pr["url"] != claim.draft_pr and claim.pack_id not in self._says(pr):
                continue
            if not revalidate._has(git_dir, str(pr["merge_sha"])):
                raise LookupError(f"the merge of {pr['url']} isn't in the mirror yet")
            base, patch, _files = revalidate.fix_patch(git_dir, pr, p.path)
            if not patch or (merged <= p.detected_at and not _removed_by(p, mirror, git_dir, base, str(pr["merge_sha"]))):
                continue
            if not trust_metrics.classify_followups(pr, self.log(claim.repo, str(pr["merged_at"])))["reverts"]:
                return str(pr["url"])
        return ""


def _in_use(out: Path, claim: Claim, leases: Mapping[str, Any]) -> str:
    if any(validation_progress._validating(out, repo, [claim.pack_id]) for repo in claim.repos):
        return "validate_patch is running on it"
    return "a session holds its PR" if claim.draft_pr and claim.draft_pr in leases else ""


def note(claim: Claim) -> str:
    pr = f"its PR {claim.draft_pr} was {claim.pr_was}" if claim.pr_was else "no open PR names it"
    if claim.fix:
        pr = f"{claim.fix} merged its fix, and no proof of it is on record: prove it with validate_patch"
    return (f"the nightly step released a stale {claim.status} claim held by {claim.holder or NOBODY} since "
            f"{claim.since[:16]} (no change for {STALE_DAYS}+ days; {pr})")


def _release(out: Path, claim: Claim, *, now: datetime, public_base_url: str) -> dict[str, Any] | None:
    """To ``claim.to``, or None when the pack is no longer as *claim* read it."""
    with pack_lock(out):  # the status alone can't tell this claim from one made since: the time it was set can
        data = load_pack(out, claim.pack_id)
        fresh = stale_claim(out, data, now=now) if data else None
        if fresh is None or (fresh.status, fresh.changed, fresh.draft_pr) != (claim.status, claim.changed, claim.draft_pr):
            return None
        if _in_use(out, claim, pr_lease.leases(out)):
            return None
        pack = AgentCodingPack.from_dict(data or {}, fallback_id=claim.pack_id)
        start = release_clock(pack.status_history, trust_metrics.pack_view(data or {}).detected_at)
        pack.apply_status(claim.to, note(claim))
        pack.status_history[-1][EXPIRES_FROM] = (start or now).isoformat()
        if claim.pr_was == "closed":
            pack.repair["draft_pr_url"] = ""
        write_pack(pack, out, preserve_status=False)
        upsert_index_entries(out, [pack], public_base_url=public_base_url)
        return pack.to_dict()


def run(output_dir: str | Path, *, dry_run: bool = False, hub: Any = None, slugs: Mapping[str, str] | None = None,
        now: datetime | None = None, public_base_url: str = "", mirrors: Mapping[str, Path] | None = None,
        refresh: Callable[[Path], list[dict[str, Any]]] = trust_metrics.refresh_prs) -> dict[str, Any]:
    """Release every dead claim. *dry_run* writes nothing and goes by the saved list of merged PRs, whatever its age; a
    real run has *refresh* read it anew. *slugs*: each scanned repo's GitHub ``owner/name`` (default: the mirror
    config), *mirrors* its mirror."""
    from auditor import profile

    if profile.active() is not None:  # its packs are of somebody else's repo: nothing here is asked about them
        return {"skipped": "a profile is active"}
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    claims: list[Claim] = []
    kept: list[Kept] = []
    packs: dict[str, dict[str, Any]] = {}
    for e in work.work_entries(out):
        if e.get("status") not in CLAIMED:
            continue
        pid, repo = str(e.get("id") or ""), str(e["repo"])
        try:
            data = load_pack(out, pid)
            if data and (claim := stale_claim(out, data, now=now)):
                claims.append(claim)
                packs[pid] = data
        except Exception as exc:  # one broken pack leaves the others
            logger.warning("release stuck: %s not read: %s", pid, exc, exc_info=True)
            kept.append(Kept(pid, repo, f"not read: {exc}"[:200]))
    released: list[Claim] = []
    unread: dict[str, str] = {}
    if claims:
        if slugs is None:
            from auditor.merge_poll import list_poll_targets

            slugs = dict(list_poll_targets())
        if hub is None:
            from auditor.awaiting_evidence import GitHubHub

            hub = GitHubHub()
        forge = Forge(hub, lambda r: slugs.get(r, ""))
        for repo in sorted({*slugs, *(c.repo for c in claims)}):  # every repo: a fix may be in another one's PR
            forge.read(repo)
        registered = {(r["repo"], r["pr"]): r["agent"] for r in opened_pr_log.records(out) if r["pack_backed"]}
        leases = pr_lease.leases(out)
        merged: list[dict[str, Any]] | None = None
        try:
            merged = trust_metrics.load_prs_cache(out) if dry_run else refresh(out)
        except Exception as exc:  # the saved list may miss the very merge that fixed a pack: wait a night
            logger.warning("release stuck: the merged PRs weren't read: %s", exc, exc_info=True)
        fixes = MergedFixes(hub, merged or [], mirror_paths() if mirrors is None else mirrors, out)
        unread = {r: why for r, why in forge.unread.items() if r in {c.repo for c in claims}}
        for c in claims:
            try:
                blind = [r for r in c.repos if r in forge.unread]
                why = (f"the open PRs of {blind[0]} can't be read" if blind
                       else "the merged PRs can't be read" if merged is None else open_pr(c, forge, registered) or _in_use(out, c, leases))
                if not why and c.draft_pr:
                    c.pr_was = forge.state(c.draft_pr)
                    why = f"its PR is open: {c.draft_pr}" if c.pr_was == "open" else ""
                if not why:
                    c.fix = fixes.of(c, packs[c.pack_id])
                if not why and not dry_run:
                    updated = _release(out, c, now=now, public_base_url=public_base_url)
                    why = "" if updated else "it changed meanwhile"
                    if updated:
                        refresh_pack_rag(out, updated)
            except Exception as exc:  # one pack's failure doesn't stop the rest
                logger.warning("release stuck: %s kept: %s", c.pack_id, exc, exc_info=True)
                why = f"failed: {exc}"[:200]
            if why:
                kept.append(Kept(c.pack_id, c.repo, why))
            else:
                released.append(c)
    report = {"at": now.isoformat(), "dry_run": dry_run, "stale": len(claims), "released": [{**asdict(c), "to": c.to} for c in released],
              "kept": [asdict(k) for k in kept], "unread": unread, "merged_read": not claims or merged is not None}
    if not dry_run:
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1))
    return report


def summary(rep: Mapping[str, Any]) -> str:
    """One line: what was released, and what couldn't be judged."""
    done = [f"{c['pack_id']} ({c['repo']}{', unverified' if c['to'] == 'unverified' else ''})" for c in rep["released"]]
    line = (f"Stuck claims {'to release' if rep['dry_run'] else 'released'}: {len(done)} of {rep['stale']} stale"
            + (f": {', '.join(done)}" if done else ""))
    if rep["unread"]:
        line += f". Nothing released in {', '.join(sorted(rep['unread']))}: open PRs not read"
    if not rep["merged_read"]:
        line += ". Nothing released: the merged PRs were not read"
    return line


def run_quietly(output_dir: str | Path) -> str:
    """Pipeline step: the summary line, which the night's report gets too. Never fails the caller."""
    from conductor.publish import public_base_url

    try:
        rep = run(output_dir, public_base_url=public_base_url())
        if "skipped" in rep:
            return f"skipped: {rep['skipped']}"
        line = summary(rep)
        if (report := Path(output_dir) / NIGHTLY_REPORT).is_file():
            with report.open("a", encoding="utf-8") as fh:
                fh.write(f"\n## Stuck claims\n\n- {line}\n")
        return line
    except Exception as exc:  # pipeline step: never fail the caller over housekeeping
        logger.warning("release stuck failed: %s", exc, exc_info=True)
        return f"failed: {exc}"[:300]
