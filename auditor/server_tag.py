"""The server-side tags (#608 task 1): ``POST /audit/autonomy/tag {repo, level}`` creates a tag itself, or refuses why.

Three levels above ``merge`` (``auditor/tag_grants.py``), each granted per repo by a person, with a reason and an
expiry; a grant at a level includes those below it. The server never grants itself a level, and nothing here merges
anything: the only GitHub writes are ``POST git/tags`` and ``POST git/refs`` (:meth:`GitHubTagHub.create_tag`).

=========  =====================================  =================================================================
Level      The server tags                        Checked here, at the moment of the tag
=========  =====================================  =================================================================
nightly    ``dev``'s tip ``nightly-YYYY-MM-DD``   a live grant; CI green on that commit; ``dev`` restricted
           (UTC)                                  (``merge_enforcement.check_repo``); no recent confirmed harm in
                                                  the repo; no tag for that day yet
rc         an aged nightly-tagged commit          a live grant at rc or above; the nightly at least
           ``vX.Y.Z-rc.N`` (N: the next unused)   ``tag.rc_age_nights`` old; no confirmed harm since, on a PR merged
                                                  at or before it; ``X.Y.Z`` is ``tag.next_version`` for the repo
release    ``vX.Y.Z`` on ``main``'s tip           a live grant at release; ``main``'s tip is the merge commit of a
                                                  merged dev → main PR, merged by a person (not the server's merge
                                                  identity); its head is, or contains, an rc-tagged commit of
                                                  ``X.Y.Z`` (a head past it: green CI on the head); no confirmed
                                                  harm found since that head, on a PR merged at or before it; no
                                                  ``vX.Y.Z`` tag yet
=========  =====================================  =================================================================

Every level also needs the forge to restrict ``nightly-*`` and ``v*`` tags (``merge_enforcement.check_tags``: a tag
ruleset whose creation, update and deletion rules only its bypass list passes), as nightly needs ``dev`` restricted.

:func:`nightly` is the nightly step (``ai-audit tag nightly``, timer ``ai-audit-tag-nightly``): for each repo with a
live grant it asks :func:`tag` for every level the grant covers, lowest first, and writes ``tag_nightly.json``.

Every condition is read at call time from the forge and the server's own records (the grants, ``config/
autonomy.yaml``, the trust report and the harm labels), never from what the caller says: the request names only a
repo and a level. Every refusal has a code (:data:`CONDITIONS`) and a reason in words.

**Harm.** A harm event in a repo is one of its agent PRs (the trust report's ``by_unit`` rows, ``reports/trust.json``)
that was reverted, or whose fix-forward a person labelled ``harmful`` (``autonomy.harm``), or a pack of it that came
back under the trust ranks' own ``effectiveness.signal`` (``autonomy.came_back_counts``), or that has a fix-forward no
person has labelled yet. Each event has a time: the revert commit's (read on GitHub), the fix-forward's, or when the
pack came back; an event whose time can't be read counts as recent.

Only **confirmed** harm blocks a tag (:data:`BLOCKING_HARM`: a revert, or a fix-forward a person labelled
``harmful``), at nightly and rc alike (the owner, 2026-12-09: came-back packs ran at about ten a day, so a gate on them
never let a tag through). A pack that came back and a fix-forward waiting for a label (:data:`SHOWN_HARM`) are counted
in the same window and shown in the answer (``facts.harm`` and the text), with where to look; they never refuse.

- ``nightly`` (*open* harm): confirmed harm in the last ``tag.rc_age_nights`` nights. The block lifts by itself after
  the aging period; nothing else closes one. (Shown, not blocking: packs that came back in that window, and every
  fix-forward still waiting for a label.)
- ``rc``: confirmed harm found after the nightly was tagged, on a PR merged at or before it: the nightly holds a
  change found harmful since. (Harm found before the nightly was tagged is in it already: the revert or fix-forward
  is on dev too.)
- ``release``: the same rule at the release PR's head, which may be past its rc and so hold PRs no rc judged:
  confirmed harm found after the head was committed, on a PR merged at or before it. A revert or fix-forward dated
  before the head counts as found after it unless the head holds that commit (a merge keeps its branch's dates).

**The credential** is the merge route's (``github_auth.merge_credential``): the static token, or the GitHub App's
installation token minted for the one repo, whose ``contents: write`` (``merge_app.PERMISSIONS``) is what creating a
tag object and its ref needs. No permission is added. ``dev`` restricted is read with the read token, as
``merge_enforcement`` always reads it.

**Tags are annotated**, as ``v0.1.0`` to ``v0.3.0`` were made by hand (``git tag -a``, message ``<repo> vX.Y.Z``): a
tag object with a tagger and a date says who tagged and when, which a lightweight tag can't, and the rc age reads it.

:func:`decide` answers ahead of time for ``GET /audit/autonomy/tag/decide``, by the same steps on the forge read with
the read token: it mints and creates nothing, and lists what only the act checks (:data:`NOT_PREVIEWED`). Every
:func:`tag` call, tagged or refused, is written onto the request's action-log line and as one line of
``reports/server_tags.jsonl``. A new entry point is suite-only (``profile.refuse``): in a profile nothing tags. This
file is merge policy (``autonomy.POLICY_PATHS``).
"""
from __future__ import annotations

import functools
import json
import logging
import os
import re
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from auditor import server_merge
from auditor.tag_grants import LEVELS

logger = logging.getLogger(__name__)

LOG_NAME = "server_tags.jsonl"
DEV, MAIN = "dev", "main"
NIGHTLY_PREFIX = "nightly-"
REF_PAGES = 10  # matching-refs pages of 100 read at most (a nightly a day: years of them)
_NIGHTLY = re.compile(r"^nightly-(\d{4})-(\d{2})-(\d{2})$")
_VTAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-rc\.([1-9]\d*))?$")

# Every refusal the route gives, by its code (the action log keeps the codes; the policy page lists these).
# test_server_tag checks each code the route can give is here.
CONDITIONS: dict[str, str] = {
    "suite_only": "No profile is active: server tags are a suite target (profile.refuse).",
    "unknown_level": f"The level is one of {', '.join(LEVELS)}.",
    "no_grant": "A person's live tag grant covers the repo at this level or above (ai-audit tag-grant add).",
    "no_credential": "The server has its own GitHub identity (AI_AUDIT_MERGE_TOKEN, or the GitHub App); never the "
                     "read token.",
    "credential_misconfigured": "One kind of credential is configured, whole: not the static token and the GitHub "
                                "App together, not an App missing its ID or key file.",
    "credential_failed": "The GitHub App's installation token for this repo is minted; a failed mint never falls back "
                         "to another token.",
    "no_github_mirror": "The repo has a GitHub mirror in the mirror config.",
    "forge_unreadable": "What the level needs can be read from GitHub (branch tips, tags, CI, the release PR).",
    "already_tagged": "The tag doesn't exist yet: one nightly a day, a new rc only on a commit no rc of the version "
                      "tags, one vX.Y.Z.",
    "ci_not_green": "nightly: the check rollup on dev's tip reads SUCCESS; release: on a release PR's head past its "
                    "rc, too. Pending, missing or unreadable is not green.",
    "dev_not_restricted": "nightly: updates to dev are restricted on the forge (merge-enforcement reads it "
                          "restricted, not open or unknown).",
    "tags_not_restricted": "nightly, rc, release: creating, moving and deleting nightly-* and v* tags is restricted on "
                           "the forge, by a tag ruleset (merge-enforcement check reads it restricted, not open or "
                           "unknown).",
    "no_harm_record": "nightly, rc: the trust report (reports/trust.json, by_unit) and the harm labels can be read, "
                      "so harm can be ruled out.",
    "harm_record_stale": "nightly, rc: the trust report was computed, from an agent PR list fetched from GitHub, within "
                         "tag.trust_max_age_hours (config/autonomy.yaml, default 1h) of the tag, so a revert or harm "
                         "since the last recompute isn't missed (#641). "
                         "`ai-audit trust recompute` (an admin's command) refreshes it; the nightly step's unit runs it "
                         "first, so decide answers for after that recompute and lists this under not_checked.",
    "harm_open": "nightly: no confirmed harm in the repo (a revert, or a fix-forward a person labelled harmful) in the "
                 "last tag.rc_age_nights nights. Packs that came back and fix-forwards waiting for a label are counted "
                 "and shown, and don't block.",
    "no_next_version": "rc, release: tag.next_version in config/autonomy.yaml names this repo's next version.",
    "version_not_next": "rc, release: the next version is above every vX.Y.Z already tagged.",
    "no_aged_nightly": "rc: a nightly tag at least tag.rc_age_nights nights old exists.",
    "harm_in_nightly": "rc: no confirmed harm (a revert, or a fix-forward a person labelled harmful) found after that "
                       "nightly was tagged, on a PR merged at or before it. Packs that came back and fix-forwards "
                       "waiting for a label are counted and shown, and don't block.",
    "harm_in_release": "release: no confirmed harm (a revert, or a fix-forward a person labelled harmful) found after "
                       "the release PR's head was committed, on a PR merged at or before it: the head may be past its "
                       "rc, so it can hold PRs no rc judged. Packs that came back and fix-forwards waiting for a label "
                       "are counted and shown, and don't block.",
    "main_not_release_merge": "release: main's tip is the merge commit of a merged PR from dev into main.",
    "merged_by_server": "release: a person merged that PR (GitHub names who), not the server's merge identity or "
                        "another bot.",
    "head_not_rc": "release: the merged PR's head is, or contains, a commit an rc tag of that version points to "
                  "(dev keeps merging while an rc ages, so the release PR's head is usually past it).",
    "tag_refused": "GitHub accepts the tag (a tag that appeared in between, or a permission or ruleset refusal, is "
                   "refused).",
    "tag_error": "The tag call answers; one that fails is recorded as error (it may or may not have been created).",
    "policy_untracked": "The tag thresholds load from the checkout's config/autonomy.yaml (in a profile, the "
                        "profile's own): an AI_AUDIT_AUTONOMY_CONFIG naming any other file refuses every tag.",
    "internal_error": "Nothing unexpected happens on the way; anything that does refuses.",
}

# The codes each level can give beyond the ones every level shares (the policy page groups them so).
LEVEL_CODES: dict[str, tuple[str, ...]] = {
    "nightly": ("already_tagged", "ci_not_green", "dev_not_restricted", "tags_not_restricted", "no_harm_record",
                "harm_record_stale", "harm_open"),
    "rc": ("no_next_version", "version_not_next", "no_aged_nightly", "already_tagged", "tags_not_restricted",
           "no_harm_record", "harm_record_stale", "harm_in_nightly"),
    "release": ("no_next_version", "version_not_next", "already_tagged", "main_not_release_merge",
                "merged_by_server", "head_not_rc", "ci_not_green", "tags_not_restricted", "no_harm_record",
                "harm_record_stale", "harm_in_release"),
}

# What each level tags, in words (the trust page and the nightly step show these beside LEVEL_CODES' conditions).
LEVEL_TAGS: dict[str, str] = {
    "nightly": "dev's tip, as nightly-YYYY-MM-DD (the UTC date)",
    "rc": "the newest nightly-tagged commit at least tag.rc_age_nights old, as vX.Y.Z-rc.N (N the next unused)",
    "release": "main's tip, the merge commit of a person-merged dev to main PR whose head is or contains an rc of "
               "X.Y.Z, as vX.Y.Z",
}

# What :func:`decide` leaves to the act: the App's mint, and whether GitHub accepts the create.
NOT_PREVIEWED: dict[str, str] = {code: CONDITIONS[code] for code in ("credential_failed", "tag_refused")}


class TagHub(Protocol):
    """The GitHub calls the tag route makes; :class:`GitHubTagHub` is the real one. There is no merge here."""

    def branch_tip(self, slug: str, branch: str) -> str: ...
    def tags(self, slug: str, prefix: str) -> list[dict[str, str]]: ...
    def peel(self, slug: str, ref: dict[str, str]) -> dict[str, str]: ...
    def rollup(self, slug: str, sha: str) -> Any: ...
    def commit_date(self, slug: str, sha: str) -> str: ...
    def pulls_for_commit(self, slug: str, sha: str) -> list[int]: ...
    def pull(self, slug: str, number: int) -> dict[str, Any]: ...
    def contains(self, slug: str, head: str, base: str) -> bool: ...
    def create_tag(self, slug: str, name: str, sha: str, message: str) -> dict[str, str]: ...


class GitHubTagHub(server_merge.GitHubRest):
    """The tag route's reads and its one write, an annotated tag (``POST git/tags``, then ``POST git/refs``)."""

    USER_AGENT = "ai-code-auditor-tag-route"

    def branch_tip(self, slug: str, branch: str) -> str:
        got = self._call("GET", f"/repos/{slug}/git/ref/heads/{quote(branch, safe='')}") or {}
        sha = str((got.get("object") or {}).get("sha") or "")
        if not sha:
            raise ValueError(f"{branch} has no tip")
        return sha

    def tags(self, slug: str, prefix: str) -> list[dict[str, str]]:
        """Every tag whose name starts with *prefix*: ``[{name, sha, type}]`` (the ref's object: a tag object or a
        commit)."""
        out: list[dict[str, str]] = []
        for page in range(1, REF_PAGES + 1):
            got = self._call("GET", f"/repos/{slug}/git/matching-refs/tags/{quote(prefix, safe='')}"
                                    f"?per_page=100&page={page}") or []
            if not isinstance(got, list):
                raise ValueError("matching-refs didn't answer a list")
            for r in got:
                obj = (r or {}).get("object") or {}
                out.append({"name": str(r.get("ref") or "").removeprefix("refs/tags/"), "sha": str(obj.get("sha") or ""),
                            "type": str(obj.get("type") or "")})
            if len(got) < 100:
                return out
        raise ValueError(f"more than {REF_PAGES * 100} tags start with {prefix!r}")

    def peel(self, slug: str, ref: dict[str, str]) -> dict[str, str]:
        """``{commit, at}``: the commit a tag points to, and when it was tagged (the tag object's tagger date; a
        lightweight tag's commit date)."""
        sha, kind, at = ref["sha"], ref.get("type") or "commit", ""
        for _ in range(4):
            if kind != "tag":
                break
            got = self._call("GET", f"/repos/{slug}/git/tags/{sha}") or {}
            at = at or str((got.get("tagger") or {}).get("date") or "")
            obj = got.get("object") or {}
            sha, kind = str(obj.get("sha") or ""), str(obj.get("type") or "")
        if kind != "commit" or not sha:
            raise ValueError(f"tag {ref.get('name')} doesn't point to a commit")
        return {"commit": sha, "at": at or self.commit_date(slug, sha)}

    def commit_date(self, slug: str, sha: str) -> str:
        got = self._call("GET", f"/repos/{slug}/git/commits/{quote(sha, safe='')}") or {}
        return str((got.get("committer") or {}).get("date") or "")

    def pulls_for_commit(self, slug: str, sha: str) -> list[int]:
        got = self._call("GET", f"/repos/{slug}/commits/{quote(sha, safe='')}/pulls?per_page=100") or []
        return [int(p["number"]) for p in got if isinstance(p, dict) and isinstance(p.get("number"), int)]

    def pull(self, slug: str, number: int) -> dict[str, Any]:
        m = self._call("GET", f"/repos/{slug}/pulls/{int(number)}") or {}
        return {"number": int(number), "merged": bool(m.get("merged")), "base": str((m.get("base") or {}).get("ref") or ""),
                "head_ref": str((m.get("head") or {}).get("ref") or ""),
                "head_sha": str((m.get("head") or {}).get("sha") or ""),
                "head_repo": str(((m.get("head") or {}).get("repo") or {}).get("full_name") or ""),
                "merge_commit_sha": str(m.get("merge_commit_sha") or ""),
                "merged_by": str((m.get("merged_by") or {}).get("login") or ""),
                "merged_by_type": str((m.get("merged_by") or {}).get("type") or "")}

    def contains(self, slug: str, head: str, base: str) -> bool:
        """Whether *head* has *base* in its history (the compare API: *head* is ahead of *base*, or is it)."""
        # per_page=1: only the status is read, so no need for GitHub to page out the commits in between.
        got = self._call("GET", f"/repos/{slug}/compare/{quote(base, safe='')}...{quote(head, safe='')}"
                                "?per_page=1") or {}
        status = str(got.get("status") or "")
        if status in ("ahead", "identical"):
            return True
        if status in ("behind", "diverged"):
            return False
        raise ValueError(f"compare answered no status for {base[:12]}...{head[:12]}")

    def create_tag(self, slug: str, name: str, sha: str, message: str) -> dict[str, str]:
        obj = self._call("POST", f"/repos/{slug}/git/tags",
                         {"tag": name, "message": message, "object": sha, "type": "commit"}) or {}
        tag_sha = str(obj.get("sha") or "")
        if not tag_sha:
            raise ValueError("GitHub made no tag object")
        ref = self._call("POST", f"/repos/{slug}/git/refs", {"ref": f"refs/tags/{name}", "sha": tag_sha}) or {}
        return {"ref": str(ref.get("ref") or ""), "tag_object": tag_sha}


@dataclass
class Outcome:
    """One call of the tag route (or its decide): what was checked and what happened."""
    repo: str
    level: str
    caller: str = ""
    outcome: str = "refused"  # tagged | refused | error
    tag: str = ""
    sha: str = ""  # the commit tagged, or that would be
    tag_object: str = ""
    grant: str | None = None
    codes: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)
    preview: bool = False  # decide: nothing is tagged, and a stale trust report is noted, not refused
    notes: dict[str, str] = field(default_factory=dict)  # code -> what a preview left to the act

    @property
    def tagged(self) -> bool:
        return self.outcome == "tagged"

    def refuse(self, code: str, reason: str) -> None:
        self.outcome = "refused"
        self.tag = ""
        self.tag_object = ""
        if code not in self.codes:
            self.codes.append(code)
        self.reasons.append(server_merge._scrub(reason)[:server_merge.REASON_MAX])

    def as_dict(self) -> dict[str, Any]:
        return {"tagged": self.tagged, "outcome": self.outcome, "repo": self.repo, "level": self.level,
                "caller": self.caller or None, "tag": self.tag or None, "sha": self.sha or None,
                "tag_object": self.tag_object or None, "grant": self.grant, "codes": list(self.codes),
                "reasons": list(self.reasons), "facts": dict(self.facts)}


def _when(v: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _version(v: str) -> tuple[int, int, int]:
    a, b, c = (int(x) for x in v.split("."))
    return a, b, c


def _gate(o: Outcome, output_dir: str | Path | None, now: datetime) -> bool:
    """What needs no GitHub read: not in a profile, a known level, and the grant. False when nothing more can be
    worked out (a profile, an unknown level); a missing grant is a refusal that still lets :func:`decide` go on."""
    from auditor import profile, tag_grants

    try:
        profile.refuse("server tags (nightly, rc and release tags on GitHub)")
    except profile.ProfileRefused as exc:
        o.refuse("suite_only", str(exc))
        return False
    if o.level not in LEVELS:
        o.refuse("unknown_level", f"{o.level!r} is not a tag level: {', '.join(LEVELS)}")
        return False
    g = tag_grants.covering(o.repo, o.level, output_dir=output_dir, now=now)
    if g:
        o.grant = str(g["id"])
        o.facts["grant"] = {"id": g["id"], "level": g["level"], "by": g.get("by"), "expires": g.get("expires")}
    else:
        o.refuse("no_grant", f"no live tag grant covers {o.repo} at {o.level} or above: a person grants one "
                             "(ai-audit tag-grant add, or the policy page); the server never grants itself")
    return True


def _credential(o: Outcome) -> str | None:
    """The repo's GitHub slug once the server's credential is known to be set up, from its settings alone (nothing
    minted), or None, refused."""
    from auditor import github_auth, merge_trust

    cred = github_auth.merge_credential()
    if cred.kind == github_auth.MISCONFIGURED:
        o.refuse("credential_misconfigured", f"the server's GitHub credential is misconfigured: {cred.problem}")
        return None
    if cred.kind == github_auth.NONE:
        o.refuse("no_credential", "the server has no GitHub identity of its own (neither AI_AUDIT_MERGE_TOKEN nor a "
                                  "GitHub App is set), so nothing is tagged")
        return None
    slug = merge_trust.github_slug(o.repo)
    if not slug:
        o.refuse("no_github_mirror", f"{o.repo} has no GitHub mirror in the mirror config")
        return None
    return slug


def _source(o: Outcome, slug: str) -> str | server_merge.TokenSource | None:
    """The credential for *slug*, an App token minted now; None, refused, when the mint fails."""
    from auditor import github_auth, merge_app

    if github_auth.merge_credential().kind == github_auth.STATIC:
        return github_auth.merge_token()
    settings = merge_app.settings_from_env()
    if settings is None:
        o.refuse("credential_misconfigured", "the GitHub App settings vanished while the call read them")
        return None
    source = merge_app.AppTokenSource(merge_app.tokens_for(settings), slug)
    try:
        source.get()
    except merge_app.MintError as exc:
        o.refuse("credential_failed", f"the GitHub App's token for {slug} couldn't be minted [{exc.reason}]: {exc}; "
                                      "nothing is tagged and no other token is tried")
        return None
    return source


def _read(o: Outcome, what: str, fn: Callable[[], Any]) -> Any:
    """*fn*'s answer, or None with ``forge_unreadable`` naming *what* couldn't be read."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — anything that stops a read refuses: nothing is established
        o.refuse("forge_unreadable", f"GitHub: {what} couldn't be read: {type(exc).__name__}: {exc}")
        return None


def _tag_names(o: Outcome, hub: TagHub, slug: str, prefix: str) -> list[dict[str, str]] | None:
    return _read(o, f"the tags starting {prefix!r}", lambda: hub.tags(slug, prefix))


# ── harm ─────────────────────────────────────────────────────────────────────

BLOCKING_HARM = ("revert", "harmful")  # confirmed harm: the only kinds that refuse a tag (owner, 2026-12-09)
SHOWN_HARM = ("came_back", "unlabelled")  # counted and shown in the answer, never refusing
HARM_WHERE = {"came_back": "the trust gates page (/ui/trust/gates#recur, Regressed after a fix)",
              "unlabelled": "the harm review (/ui/harm-labels), where a person labels them"}

def _trust_report(output_dir: str | Path | None) -> dict[str, Any] | None:
    from auditor import autonomy

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    try:
        report = json.loads((out / autonomy.TRUST_REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def harm_events(repo: str, output_dir: str | Path | None, cfg: Any, revert_date: Callable[[str], str],
                report: dict[str, Any] | None = None) -> list[dict[str, Any]] | None:
    """Every harm event on *repo*'s agent PRs, from the trust report and the harm labels (module docstring): ``[{pr,
    merged_at, kind, why, at}]``, ``kind`` one of revert, harmful, came_back, unlabelled; ``at`` "" when unknown;
    a revert or harmful event also carries ``sha``, the revert or fix-forward commit.
    None when the trust report (or its ``by_unit``), or an existing harm label file, can't be read. *revert_date*
    reads a revert commit's date; *report* is the trust report when the caller read it already."""
    from auditor import autonomy, harm_labels

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    report = report if report is not None else _trust_report(output_dir)
    by_unit = report.get("by_unit") if isinstance(report, dict) else None
    if not isinstance(by_unit, dict):
        return None
    try:
        labels = harm_labels.harm_map(out, strict=True)
    except OSError as exc:  # unread labels would read every harmful label as none: harm can't be ruled out
        logger.warning("tag route: the harm labels can't be read (%s): no tag", type(exc).__name__)
        return None
    seen: set[str] = set()
    events: list[dict[str, Any]] = []
    rows = [pr for unit in by_unit.values() if isinstance(unit, dict) for pr in unit.get("prs") or []]
    for i, pr in enumerate(rows):
        if not isinstance(pr, dict) or pr.get("repo") != repo:
            continue
        ident = pr.get("url") or pr.get("number")
        # A row with neither can't be deduped against another row, so it stands alone, keyed by its place: mapping
        # it (and every other such row) to the one key "None" would drop all but the first of them, silently losing
        # their reverts, fix-forwards and came-back packs. It is named in the answer too, never left as None.
        key = str(ident) if ident is not None else f"{repo}#row-{i}"
        if key in seen:
            continue
        seen.add(key)
        name = ident if ident is not None else f"an unnumbered {repo} PR (merged {pr.get('merged_at') or 'unknown'})"
        base = {"pr": name, "merged_at": str(pr.get("merged_at") or "")}
        why, pending = autonomy.harm(pr, labels)
        fixes = {harm_labels.candidate_id(str(pr.get("url") or ""), str(fc.get("sha") or "")): str(fc.get("at") or "")
                 for fc in pr.get("fix_commits") or [] if isinstance(fc, dict)}
        for sha in pr.get("reverts") or []:
            try:
                at = revert_date(str(sha))
            except Exception as exc:  # noqa: BLE001 — a revert whose date can't be read counts as recent
                logger.info("tag route: revert %s's date unread (%s): counted as recent", str(sha)[:12], type(exc).__name__)
                at = ""
            events.append({**base, "kind": "revert", "why": why or "reverted", "at": at, "sha": str(sha)})
        if why and not pr.get("reverts"):
            for cid, at in fixes.items():
                if labels.get(cid) == "harmful":
                    events.append({**base, "kind": "harmful", "why": why, "at": at, "sha": cid.rsplit("@", 1)[-1]})
        for cid in pending:
            events.append({**base, "kind": "unlabelled", "at": fixes.get(cid, ""),
                           "why": f"fix-forward {cid.rsplit('@', 1)[-1][:9]} waits for a person's harm label"})
        for c in pr.get("came_back") or []:
            if isinstance(c, dict) and autonomy.came_back_counts(c, cfg.effectiveness_signal):
                events.append({**base, "kind": "came_back", "at": str(c.get("at") or ""),
                               "why": f"pack {c.get('pack')} came back ({c.get('kind')}, {c.get('source')})"})
    return events


def _describe(ev: dict[str, Any]) -> str:
    return f"{ev['pr']}: {ev['why']}" + (f" at {ev['at']}" if ev.get("at") else " (when: unknown)")


def _shown(o: Outcome, events: list[dict[str, Any]], window: str) -> None:
    """``facts.harm``: the events in the gate's window that don't block (:data:`SHOWN_HARM`), counted, with where a
    person looks; the text (:func:`text`) says it in words."""
    counts = {k: sum(e["kind"] == k for e in events) for k in SHOWN_HARM}
    parts = [f"{counts['came_back']} pack(s) that came back"] if counts["came_back"] else []
    if counts["unlabelled"]:
        parts.append(f"{counts['unlabelled']} fix-forward(s) waiting for a person's harm label")
    note = (f"Not blocking ({window}): " + " and ".join(parts) + "; only a revert or a fix-forward labelled harmful "
            "blocks a tag. See " + "; ".join(HARM_WHERE[k] for k in SHOWN_HARM if counts[k]) + ".") if parts else ""
    o.facts["harm"] = {"blocking_kinds": list(BLOCKING_HARM), "window": window, **counts,
                       "where": {k: HARM_WHERE[k] for k in SHOWN_HARM}, "note": note}


MERGED_AT_SLACK = timedelta(minutes=1)  # GitHub's merged_at runs a second or so past the merge commit's own date
FUTURE_SLACK = timedelta(minutes=5)  # a report dated further ahead than this has no age that can be trusted
# A preview's note is a reason and what the answer stands for instead: longer than a reason, and never cut mid-sentence
NOTE_MAX = 2 * server_merge.REASON_MAX


def _age(report: dict[str, Any], key: str, now: datetime) -> timedelta | None:
    at = _when(report.get(key)) if report.get(key) else None
    return now - at if at else None


def _fresh(o: Outcome, report: dict[str, Any], now: datetime, cfg: Any = None) -> bool:
    """The trust report's age against ``tag.trust_max_age_hours`` (#641, ``config/autonomy.yaml``): harm judged on a
    report computed hours before the tag would miss a revert since. The age of the agent PR list it was built from
    (``prs_fetched_at``) counts too: a build whose GitHub listing failed keeps the cached list under a new
    ``generated_at``. Refuses ``harm_record_stale`` when either is older, or when the report doesn't say.
    ``facts.trust_age_minutes`` and ``facts.prs_age_minutes`` record the ages read.

    A preview (:func:`decide`) notes it instead (``not_checked``, #825): the report is stale most of the day, and
    the nightly tags' unit recomputes it first, so a refusal there would hide what that run will do."""
    from auditor import autonomy

    limit = timedelta(hours=float(getattr(cfg, "tag_trust_max_age_hours", autonomy.DEFAULT_TRUST_MAX_AGE_HOURS)))
    age, prs_age = _age(report, "generated_at", now), _age(report, "prs_fetched_at", now)
    o.facts["trust_age_minutes"] = round(age.total_seconds() / 60, 1) if age is not None else None
    o.facts["prs_age_minutes"] = round(prs_age.total_seconds() / 60, 1) if prs_age is not None else None
    ok = [a is not None and -FUTURE_SLACK <= a <= limit for a in (age, prs_age)]
    if all(ok):
        return True
    hours = f"{limit.total_seconds() / 3600:g}h"
    if age is None:
        why = "the trust report doesn't say when it was computed (generated_at)"
    elif age < -FUTURE_SLACK:
        why = f"the trust report is dated {report.get('generated_at')}, ahead of now"
    elif not ok[0]:
        why = f"the trust report was computed {age.total_seconds() / 3600:.1f}h ago ({report.get('generated_at')})"
    elif prs_age is None:
        why = "the trust report doesn't say when its agent PR list was fetched from GitHub (prs_fetched_at)"
    elif prs_age < -FUTURE_SLACK:
        why = f"the trust report's agent PR list is dated {report.get('prs_fetched_at')}, ahead of now"
    else:
        why = (f"the trust report's agent PR list was fetched from GitHub {prs_age.total_seconds() / 3600:.1f}h ago "
               f"({report.get('prs_fetched_at')})")
    o.facts["harm_record_stale"] = True
    why = f"{why}, over the {hours} limit (tag.trust_max_age_hours), so harm since then can't be ruled out"
    if o.preview:
        o.notes["harm_record_stale"] = server_merge._scrub(
            f"{why}: a tag asked for now is refused until the trust report is recomputed. This answer is for after "
            "that recompute, which the nightly tags' unit runs first (`ai-audit trust recompute`, an admin's "
            "command), and it doesn't know of harm since the report")[:NOTE_MAX]
        return False
    o.refuse("harm_record_stale", f"{why}: `ai-audit trust recompute` (an admin's command; the nightly tags' unit "
                                  "runs it first) refreshes it")
    return False


def _harms(o: Outcome, repo: str, output_dir: str | Path | None, cfg: Any, hub: TagHub, slug: str,
           now: datetime) -> list[dict[str, Any]] | None:
    """The repo's harm events, or None (refused) when the trust report can't be read. A report too old to judge on
    is refused too, and its events are still counted, so the answer shows the harm it does know of."""
    report = _trust_report(output_dir)
    events = harm_events(repo, output_dir, cfg, lambda sha: hub.commit_date(slug, sha), report=report)
    if events is None:
        o.refuse("no_harm_record", "the trust report (reports/trust.json, by_unit) or the harm labels "
                                   "(reports/harm_labels.jsonl) can't be read, so harm in the repo can't be ruled "
                                   "out: refresh the trust metrics, or repair the label file")
        return None
    _fresh(o, report or {}, now, cfg)
    return events


# ── the levels ───────────────────────────────────────────────────────────────

def _green_ci(o: Outcome, hub: TagHub, slug: str, sha: str, where: str) -> None:
    """``ci_not_green`` unless *sha*'s check rollup reads SUCCESS (pending, missing or unreadable is not green).
    *where* names the commit in the refusal."""
    from auditor import repo_readiness

    try:
        ci = repo_readiness.rollup_result(hub.rollup(slug, sha), sha)
    except Exception as exc:  # noqa: BLE001 — CI that can't be read is not green
        o.refuse("ci_not_green", f"CI on {where} couldn't be read: {type(exc).__name__}: {exc}")
        return
    o.facts["ci"] = ci.detail
    if ci.status != repo_readiness.PASS:
        o.refuse("ci_not_green", f"CI on {where} is not green: {ci.detail}")


def _nightly(o: Outcome, hub: TagHub, slug: str, cfg: Any, output_dir: str | Path | None, now: datetime,
             enforce_hub: Any) -> None:
    from auditor import merge_enforcement

    day = now.astimezone(UTC).date()
    o.tag = f"{NIGHTLY_PREFIX}{day.isoformat()}"
    existing = _tag_names(o, hub, slug, o.tag)
    if existing is not None and any(t["name"] == o.tag for t in existing):
        o.refuse("already_tagged", f"{o.tag} exists already: one nightly a day")
    tip = _read(o, f"{DEV}'s tip", lambda: hub.branch_tip(slug, DEV))
    if tip is not None and not tip:  # None: _read refused already. An empty answer is no commit: unknown never passes
        o.refuse("forge_unreadable", f"GitHub: {DEV}'s tip couldn't be read: no commit")
    if tip:
        o.sha = tip
        _green_ci(o, hub, slug, tip, f"{DEV}'s tip {tip[:12]}")
    try:
        row = merge_enforcement.check_repo(o.repo, slug, enforce_hub or merge_enforcement.GitHubReadHub())
    except Exception as exc:  # noqa: BLE001 — unread is not restricted
        row = {"status": merge_enforcement.UNKNOWN, "detail": f"{type(exc).__name__}: {exc}"}
    o.facts["dev"] = row.get("status")
    if row.get("status") != merge_enforcement.RESTRICTED:
        o.refuse("dev_not_restricted", f"{DEV} is {row.get('status')} on the forge, not restricted: "
                                       f"{row.get('detail') or 'see ai-audit merge-enforcement check'}")
    events = _harms(o, o.repo, output_dir, cfg, hub, slug, now)
    if events is not None:
        since = now - timedelta(days=cfg.tag_rc_age_nights)
        # a time that can't be read counts as recent; a fix-forward waiting for a label is shown however old
        open_ = [e for e in events if e["kind"] == "unlabelled" or (_when(e["at"]) or now) >= since]
        _shown(o, open_, f"in the last {cfg.tag_rc_age_nights} nights, or waiting for a label")
        confirmed = [e for e in open_ if e["kind"] in BLOCKING_HARM]
        if confirmed:
            o.refuse("harm_open", f"{len(confirmed)} confirmed harm event(s) in {o.repo} in the last "
                                  f"{cfg.tag_rc_age_nights} nights: " + "; ".join(_describe(e) for e in confirmed[:3]))


def _releases(o: Outcome, hub: TagHub, slug: str, cfg: Any) -> tuple[str, list[dict[str, Any]]] | None:
    """``(next version, every v-tag parsed)``, or None, refused, without a version that is next."""
    version = str(cfg.tag_next_version.get(o.repo) or "")
    if not version:
        o.refuse("no_next_version", f"tag.next_version in config/autonomy.yaml names no version for {o.repo}: a "
                                    "person sets it")
        return None
    o.facts["version"] = version
    refs = _tag_names(o, hub, slug, "v")
    if refs is None:
        return None
    parsed: list[dict[str, Any]] = []
    for r in refs:
        m = _VTAG.match(r["name"])
        if m:
            parsed.append({**r, "version": _version(".".join(m.group(1, 2, 3))),
                           "rc": int(m.group(4)) if m.group(4) else None})
    released: list[tuple[int, int, int]] = [p["version"] for p in parsed if p["rc"] is None]
    top = max(released, default=None)
    if top is not None and _version(version) < top:
        o.refuse("version_not_next", f"v{version} is below v{'.'.join(map(str, top))}, already tagged: a person sets "
                                     "tag.next_version above it")
        return None
    return version, parsed


def _rc_commits(o: Outcome, hub: TagHub, slug: str, version: str, parsed: list[dict[str, Any]]) -> dict[str, str] | None:
    """``{commit: its newest rc tag}`` over every rc tag of *version*, or None, refused, when one can't be peeled."""
    out: dict[str, str] = {}
    for p in parsed:
        if p["rc"] is not None and p["version"] == _version(version):
            ref: dict[str, str] = p
            got = _read(o, f"what {p['name']} tags", functools.partial(hub.peel, slug, ref))
            if got is None:
                return None
            held = out.get(got["commit"])  # GitHub lists by name (rc.10 before rc.2), so the last read isn't the newest
            if held is None or _rc_number(p["name"]) > _rc_number(held):
                out[got["commit"]] = p["name"]
    return out


def _rc(o: Outcome, hub: TagHub, slug: str, cfg: Any, output_dir: str | Path | None, now: datetime) -> None:
    rel = _releases(o, hub, slug, cfg)
    if rel is None:
        return
    version, parsed = rel
    if any(p["rc"] is None and p["version"] == _version(version) for p in parsed):
        o.refuse("version_not_next", f"v{version} is tagged already: a person sets tag.next_version above it")
        return
    n = max((p["rc"] for p in parsed if p["rc"] is not None and p["version"] == _version(version)), default=0) + 1
    o.tag = f"v{version}-rc.{n}"
    nightlies = _tag_names(o, hub, slug, NIGHTLY_PREFIX)
    if nightlies is None:
        return
    today = now.astimezone(UTC).date()
    aged = []
    for t in nightlies:
        m = _NIGHTLY.match(t["name"])
        if not m:
            continue
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        if (today - d).days >= cfg.tag_rc_age_nights:
            aged.append((d, t))
    if not aged:
        o.refuse("no_aged_nightly", f"no nightly tag is {cfg.tag_rc_age_nights} nights old yet")
        return
    _, nightly = max(aged, key=lambda x: x[0])
    got = _read(o, f"what {nightly['name']} tags", lambda: hub.peel(slug, nightly))
    if got is None:
        return
    o.sha = got["commit"]
    o.facts["nightly"] = nightly["name"]
    rcs = _rc_commits(o, hub, slug, version, parsed)
    if rcs is None:
        return
    if o.sha in rcs:
        o.refuse("already_tagged", f"{nightly['name']} ({o.sha[:12]}) is tagged {rcs[o.sha]} already: the next rc "
                                   "waits for a newer aged nightly")
        return
    tagged_at = _when(got.get("at"))
    events = _harms(o, o.repo, output_dir, cfg, hub, slug, now)
    if events is None:
        return
    if tagged_at is None:
        o.refuse("forge_unreadable", f"when {nightly['name']} was tagged couldn't be read")
        return
    # a merge time that can't be read counts as in the nightly, an event time as after it: unknown never passes
    found = [e for e in events if (_when(e["merged_at"]) or tagged_at) <= tagged_at
             and (_when(e["at"]) or now) > tagged_at]
    _shown(o, found, f"found since {nightly['name']} on PRs it holds")
    hits = [e for e in found if e["kind"] in BLOCKING_HARM]
    if hits:
        o.refuse("harm_in_nightly", f"{len(hits)} confirmed harm event(s) found since {nightly['name']} on PRs it "
                                    "holds: " + "; ".join(_describe(e) for e in hits[:3]))


def _release(o: Outcome, hub: TagHub, slug: str, cfg: Any, output_dir: str | Path | None, now: datetime) -> None:
    from auditor import github_auth

    rel = _releases(o, hub, slug, cfg)
    if rel is None:
        return
    version, parsed = rel
    o.tag = f"v{version}"
    if any(p["rc"] is None and p["version"] == _version(version) for p in parsed):
        o.refuse("already_tagged", f"{o.tag} exists already")
    tip = _read(o, f"{MAIN}'s tip", lambda: hub.branch_tip(slug, MAIN))
    if not tip:
        return
    o.sha = tip
    numbers = _read(o, f"the PRs of {tip[:12]}", lambda: hub.pulls_for_commit(slug, tip))
    if numbers is None:
        return
    pr = None
    for n in numbers:
        got = _read(o, f"PR #{n}", functools.partial(hub.pull, slug, n))
        if got is None:
            return
        if got["merged"] and got["merge_commit_sha"] == tip and got["base"] == MAIN and got["head_ref"] == DEV \
                and got["head_repo"].lower() == slug.lower():  # "" (GitHub names no repo for a deleted fork) is not ours
            pr = got
            break
    if pr is None:
        o.refuse("main_not_release_merge", f"{MAIN}'s tip {tip[:12]} is not the merge commit of a merged PR from "
                                           f"{DEV} into {MAIN}: a person opens and merges that PR first")
        return
    o.facts["pr"] = pr["number"]
    who = pr.get("merged_by") or ""
    identity = github_auth.merge_identity()
    if not who or who == identity or who.endswith("[bot]") or pr.get("merged_by_type") == "Bot":
        o.refuse("merged_by_server", f"PR #{pr['number']} was merged by {who or 'someone GitHub does not name'}, "
                                     "not a person: a release is a person's merge")
    else:
        o.facts["merged_by"] = who
    rcs = _rc_commits(o, hub, slug, version, parsed)
    if rcs is None:
        return
    head = pr["head_sha"]
    if head in rcs:
        o.facts["rc"] = rcs[head]
        _release_harm(o, hub, slug, cfg, output_dir, now, head)
        return
    # dev keeps merging while an rc ages: the head may be past the rc. The newest rc it contains is the one it ships.
    newest = sorted(rcs.items(), key=lambda kv: _rc_number(kv[1]), reverse=True)
    for commit, name in newest:
        has = _read(o, f"whether PR #{pr['number']}'s head contains {name}",
                    functools.partial(hub.contains, slug, head, commit)) if head else False
        if has is None:
            return
        if has:
            o.facts["rc"], o.facts["past_rc"] = name, True
            # it holds commits no nightly read CI on, so the head's own rollup must be green
            _green_ci(o, hub, slug, head, f"the release head {head[:12]}, past its rc,")
            _release_harm(o, hub, slug, cfg, output_dir, now, head)
            return
    o.refuse("head_not_rc", f"PR #{pr['number']}'s head {head[:12] or 'unknown'} is not, and doesn't contain, an rc "
                            f"of v{version}" + (f" (rc tags: {', '.join(sorted(rcs.values()))})" if rcs else
                                                " (it has no rc yet)"))


def _release_harm(o: Outcome, hub: TagHub, slug: str, cfg: Any, output_dir: str | Path | None, now: datetime,
                  head: str) -> None:
    """``harm_in_release``: the rc level's harm rule at the release PR's head. A head past its rc holds PRs no rc
    judged, and a revert merged before the head is in it already, so what blocks is confirmed harm found after the
    head was committed on a PR merged at or before it."""
    made = _read(o, f"when the release head {head[:12]} was committed", lambda: hub.commit_date(slug, head))
    if made is None:
        return
    events = _harms(o, o.repo, output_dir, cfg, hub, slug, now)
    if events is None:
        return
    at = _when(made)
    if at is None:
        o.refuse("forge_unreadable", f"when the release head {head[:12]} was committed couldn't be read")
        return
    # as at rc: a merge time that can't be read counts as in the head, an event time as after it. The head is
    # usually its last PR's merge commit, dated a second or so before that PR's merged_at: the slack keeps that PR in
    # (one merged just after the head is judged too, which can only refuse)
    found = []
    for e in [e for e in events if (_when(e["merged_at"]) or at) <= at + MERGED_AT_SLACK]:
        after = (_when(e["at"]) or now) > at
        if e["kind"] in BLOCKING_HARM and e.get("sha"):
            # a commit's date is when it was made, not when it reached dev (a merge commit keeps its branch's
            # dates, and a clock may run ahead): a revert or fix-forward is in the release only if the head holds
            # it, whatever its date or a date that can't be read
            has = _read(o, f"whether the release head {head[:12]} holds {e['sha'][:12]}",
                        functools.partial(hub.contains, slug, head, e["sha"]))
            if has is None:
                return
            after = not has
        if after:
            found.append(e)
    _shown(o, found, f"found since the release head {head[:12]} on PRs it holds")
    hits = [e for e in found if e["kind"] in BLOCKING_HARM]
    if hits:
        o.refuse("harm_in_release", f"{len(hits)} confirmed harm event(s) found since the release head "
                                    f"{head[:12]} on PRs it holds: " + "; ".join(_describe(e) for e in hits[:3]))


def _rc_number(name: str) -> int:
    """The N of ``vX.Y.Z-rc.N`` (0 when it doesn't parse)."""
    tail = name.rsplit("-rc.", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def _tags_restricted(o: Outcome, slug: str, enforce_hub: Any) -> None:
    """Every level: the forge restricts nightly-* and v* tags (a tag ruleset), as nightly needs dev restricted."""
    from auditor import merge_enforcement

    try:
        row = merge_enforcement.check_tags(o.repo, slug, enforce_hub or merge_enforcement.GitHubReadHub())
    except Exception as exc:  # noqa: BLE001 — unread is not restricted
        row = {"status": merge_enforcement.UNKNOWN, "detail": f"{type(exc).__name__}: {exc}"}
    o.facts["tags"] = row.get("status")
    if row.get("status") != merge_enforcement.RESTRICTED:
        o.refuse("tags_not_restricted", f"nightly-* and v* tags are {row.get('status')} on the forge, not "
                                        f"restricted: {row.get('detail') or 'see ai-audit merge-enforcement check'}")


def _evaluate(o: Outcome, hub: TagHub, slug: str, cfg: Any, output_dir: str | Path | None, now: datetime,
              enforce_hub: Any) -> None:
    o.facts["slug"] = slug
    if o.level == "nightly":
        _nightly(o, hub, slug, cfg, output_dir, now, enforce_hub)
    elif o.level == "rc":
        _rc(o, hub, slug, cfg, output_dir, now)
    else:
        _release(o, hub, slug, cfg, output_dir, now)
    _tags_restricted(o, slug, enforce_hub)


def _message(o: Outcome) -> str:
    """The annotated tag's message: the first line as the hand-made release tags have it (``<repo> vX.Y.Z``)."""
    head = f"{o.repo} {o.tag}" if o.level != "nightly" else f"{o.repo} nightly {o.tag.removeprefix(NIGHTLY_PREFIX)}"
    seen = {k: o.facts[k] for k in ("nightly", "pr", "merged_by", "rc", "ci") if k in o.facts}
    return (f"{head}\n\nTagged by the ai-code-auditor tag route (#608) at level {o.level} on grant {o.grant}, "
            f"commit {o.sha}." + (f" Checked: {json.dumps(seen, sort_keys=True)}." if seen else ""))


# ── the entry points ─────────────────────────────────────────────────────────

def tag(repo: str, level: str, *, caller: str = "", output_dir: str | Path | None = None, hub: TagHub | None = None,
        enforce_hub: Any = None, cfg: Any = None, now: datetime | None = None) -> Outcome:
    """Tag *repo* at *level*, or refuse why. Every condition is read now; *caller* (how the request authenticated)
    is recorded and decides nothing. Records every call."""
    now = now or datetime.now(UTC)
    o = Outcome(repo=repo, level=level, caller=caller)
    try:
        _run(o, output_dir=output_dir, hub=hub, enforce_hub=enforce_hub, cfg=cfg, now=now)
    except Exception as exc:  # fail closed: an unexpected error refuses, with its type
        logger.exception("tag route: %s at %s", repo, level)
        if o.outcome != "error":
            o.outcome = "refused"
        o.refuse("internal_error", f"the tag route hit an internal error ({type(exc).__name__}): nothing tagged")
    _record(o, output_dir, now)
    return o


def _policy(o: Outcome, cfg: Any) -> Any:
    """*cfg*, else the autonomy config the server runs from; None, with *o* refused ``policy_untracked``, when the
    loader refuses ``AI_AUDIT_AUTONOMY_CONFIG`` (``autonomy.config_file``). The merge route's is ``server_merge._policy``."""
    from auditor import autonomy

    if cfg is not None:
        return cfg
    try:
        return autonomy.load_config()
    except autonomy.ConfigRefused as exc:  # the full text names server paths: the log, not a reason a no-auth read returns
        logger.warning("%s: %s", __name__, exc)
        o.refuse("policy_untracked", CONDITIONS["policy_untracked"])
        return None


def _run(o: Outcome, *, output_dir: str | Path | None, hub: TagHub | None, enforce_hub: Any, cfg: Any,
         now: datetime) -> None:
    if (cfg := _policy(o, cfg)) is None:
        return  # no policy to judge by: nothing is minted or read
    if not _gate(o, output_dir, now) or o.codes:
        return  # no grant: nothing is minted or read
    slug = _credential(o)
    if slug is None:
        return
    credential = _source(o, slug)
    if credential is None:
        return
    hub = hub or GitHubTagHub(credential)
    _evaluate(o, hub, slug, cfg, output_dir, now, enforce_hub)
    if o.codes:
        return
    try:
        got = hub.create_tag(slug, o.tag, o.sha, _message(o))
    except urllib.error.HTTPError as exc:
        if exc.code >= 500:  # a gateway or server error: the tag object, or the ref too, may exist all the same
            o.refuse("tag_error", f"the tag call failed (GitHub answered {exc.code}): whether {o.tag} exists is "
                                  "unknown; check the repo's tags before asking again")
            o.outcome = "error"
            return
        o.refuse("tag_refused", f"GitHub refused {o.tag} ({exc.code}): "
                 + ("it exists already" if exc.code == 422 else str(exc.reason)))
        return
    except Exception as exc:  # noqa: BLE001 — unknown whether it was created: recorded as error
        o.refuse("tag_error", f"the tag call failed ({type(exc).__name__}): whether {o.tag} exists is unknown; "
                              "check the repo's tags before asking again")
        o.outcome = "error"
        return
    o.outcome, o.tag_object = "tagged", str(got.get("tag_object") or "")


def decide(repo: str, level: str, *, output_dir: str | Path | None = None, hub: TagHub | None = None,
           enforce_hub: Any = None, cfg: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Whether :func:`tag` would tag *repo* at *level* now, and why or why not, by the same steps, on the forge read
    with the read token: nothing minted, created or logged. What only the act checks is ``not_checked``
    (:data:`NOT_PREVIEWED`, and ``harm_record_stale`` when the trust report is too old to tag on now: the answer
    is then for after the recompute the nightly tags' unit runs first). Never raises."""
    from auditor import github_auth

    now = now or datetime.now(UTC)
    o = Outcome(repo=repo, level=level, preview=True)
    try:
        if (cfg := _policy(o, cfg)) is not None and _gate(o, output_dir, now):
            slug = _credential(o)
            if slug is not None:
                if hub is None and not github_auth.github_token():
                    o.refuse("forge_unreadable", "the server has no read token (GITHUB_TOKEN) to read the forge with")
                else:
                    _evaluate(o, hub or GitHubTagHub(github_auth.github_token()), slug, cfg, output_dir, now,
                              enforce_hub)
    except Exception as exc:  # an answer that can't be worked out says it wouldn't tag
        logger.exception("tag route decide: %s at %s", repo, level)
        o.refuse("internal_error", f"the tag route's answer couldn't be worked out ({type(exc).__name__})")
    return {"would_tag": not o.codes, **{k: v for k, v in o.as_dict().items() if k not in ("tagged", "outcome",
                                                                                           "caller", "tag_object")},
            "not_checked": {**NOT_PREVIEWED, **o.notes}, "text": text(o),
            "how": "would_tag true: POST /audit/autonomy/tag {repo, level} (MCP tag_repo, ai-audit tag run) tags it, "
                   "checking every condition again and the not_checked ones too. Otherwise nothing is tagged: the "
                   "reasons say what a person would change." + (STALE_HOW if "harm_record_stale" in o.notes else "")}


STALE_HOW = (" Now, harm_record_stale is under not_checked: until the trust report is recomputed (the nightly tags' "
             "unit does it first) the tag route refuses it.")


def text(o: Outcome) -> str:
    """The answer in words, for the policy page and the CLI, with the harm that doesn't block (``facts.harm``)."""
    note = " ".join(n for n in (str((o.facts.get("harm") or {}).get("note") or ""),
                                *(f"Not checked: {v}." for v in o.notes.values())) if n)
    tail = f" {note}" if note else ""
    if not o.codes:
        return f"Would tag {o.repo} {o.tag} on {o.sha[:12]} (grant {o.grant}).{tail}"
    what = f" {o.tag}" if o.tag else ""
    return f"Would not tag {o.repo}{what} at {o.level}: " + "; ".join(o.reasons) + (f".{tail}" if tail else "")


def _record(o: Outcome, output_dir: str | Path | None, now: datetime) -> None:
    """The call onto its action-log line (labels only) and into the tag route's own log (reasons in words)."""
    from auditor import action_log

    action_log.note(repo=o.repo, level=o.level, tag=o.tag or None, sha=o.sha[:40] or None, outcome=o.outcome,
                    codes=o.codes, grant=o.grant)
    row = {"at": now.isoformat(timespec="seconds"), "request": action_log.request_id() or None, **o.as_dict()}
    p = log_path(output_dir)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True, default=str) + "\n")
    except OSError:
        logger.exception("tag route: could not append to %s", p)


def log_path(output_dir: str | Path | None = None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / LOG_NAME


def read_log(output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Every line of the tag route's log, oldest first; a line that isn't a JSON object is skipped."""
    from auditor.textio import read_text_lenient

    lines = read_text_lenient(log_path(output_dir), default="").splitlines()
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


# ── the nightly step (#608 task 2) ───────────────────────────────────────────

NIGHTLY_REPORT = "tag_nightly.json"
NIGHTLY_CALLER = "nightly"  # the caller the timer's calls are logged as


def levels_for(grants: list[dict[str, Any]], repo: str) -> list[str]:
    """The levels a repo's live grants cover, lowest first: every level up to the highest granted one."""
    top = max((LEVELS.index(g["level"]) for g in grants if g.get("repo") == repo and g.get("level") in LEVELS),
              default=-1)
    return list(LEVELS[:top + 1])


def nightly(output_dir: str | Path | None = None, *, dry_run: bool = False, repos: list[str] | None = None,
            hub: TagHub | None = None, enforce_hub: Any = None, cfg: Any = None,
            now: datetime | None = None) -> dict[str, Any]:
    """The nightly step (``ai-audit tag nightly``, the ``ai-audit-tag-nightly`` timer): for each repo with a live tag
    grant (only *repos*' when given), ask :func:`tag` for every level the grant covers, nightly then rc then release,
    and record each answer. A refusal is an answer, not a failure: ``failed`` is True only when a call ended in
    ``error`` (whether the tag exists is unknown) or ``internal_error``. *dry_run* asks :func:`decide` instead:
    nothing minted, created or logged. With no grant it asks nothing and reads nothing on GitHub. Writes
    ``tag_nightly.json``."""
    from auditor import tag_grants

    now = now or datetime.now(UTC)
    grants = tag_grants.live(output_dir, now=now)
    names = sorted({str(g["repo"]) for g in grants if not repos or g["repo"] in repos})
    rows: list[dict[str, Any]] = []
    for repo in names:
        for level in levels_for(grants, repo):
            if dry_run:
                d = decide(repo, level, output_dir=output_dir, hub=hub, enforce_hub=enforce_hub, cfg=cfg, now=now)
                rows.append({"repo": repo, "level": level, "outcome": "would_tag" if d["would_tag"] else "would_not",
                             "tag": d.get("tag"), "sha": d.get("sha"), "codes": d["codes"], "reasons": d["reasons"],
                             "text": d["text"]})
                continue
            o = tag(repo, level, caller=NIGHTLY_CALLER, output_dir=output_dir, hub=hub, enforce_hub=enforce_hub,
                    cfg=cfg, now=now)
            rows.append({"repo": repo, "level": level, "outcome": o.outcome, "tag": o.tag or None,
                         "sha": o.sha or None, "codes": list(o.codes), "reasons": list(o.reasons),
                         "text": f"tagged {o.repo} {o.tag} on {o.sha[:12]}" if o.tagged else text(o)})
    failed = any(r["outcome"] == "error" or "internal_error" in r["codes"] for r in rows)
    rep = {"at": now.isoformat(timespec="seconds"), "date": now.astimezone(UTC).date().isoformat(),
           "dry_run": dry_run, "grants": len(grants), "repos": names, "calls": rows, "failed": failed,
           "counts": {k: sum(r["outcome"] == k for r in rows) for k in sorted({r["outcome"] for r in rows})},
           "note": None if names else "no live tag grant: nothing asked, nothing read on GitHub"}
    if not dry_run:
        from auditor.fsutil import atomic_write_text

        p = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / NIGHTLY_REPORT
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(p, json.dumps(rep, indent=1))
        except OSError:
            logger.exception("tag nightly: could not write %s", p)
    return rep
