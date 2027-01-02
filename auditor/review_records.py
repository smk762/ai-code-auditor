"""Who reviewed or corrected a PR (#713): one record per review, information only.

A record says, for one PR and the commit the reviewer read: which agent reviewed it, at what level, whether it pushed
fixes (a *correction*, ``fix_head``) or the head carries the review marker, and which agent opened the PR. The rows
are the ones :mod:`auditor.review_findings` keeps (``pack_loop/review_findings.jsonl``), written three ways into one
shape:

* the pack loop's review session and the fix loop's review write theirs as before, now with the PR's author
  (``pack_loop.recorded_author``);
* an interactive agent that reviewed a PR by hand (house rules §2) calls ``POST /audit/prs/reviewed`` with its own
  token (:func:`record`). The reviewer is that token's agent, never a field of the request. The forge is asked that
  the PR is open against ``dev`` and that the commits named are the PR's, and whether the head carries a trusted
  review marker (``pre_merge_review.review_marker``): ``marked`` and, where a marker stands, the level are the
  forge's, not the caller's. The author is the agent recorded as having opened the PR (:func:`author_of`).

Any model may review any PR; only the *session* that wrote it may not (house rules §2). A token names an agent, not a
session, so a review by the author's own agent is recorded with ``same_agent`` true and a ``note`` that the server can't
tell whether it was the same session: the same fact the loops' rows hold, whose review pass is a separate session of
the author's agent. Where no agent is recorded as the author the record is kept and says so. That *fix_head* holds this
reviewer's fixes is the caller's word: every session pushes as one login, so the forge confirms only that it is a
commit of the PR no older than the one read.

:func:`listing` is the read path (``GET /audit/prs/reviews.json``): the records without the reviewers' words about
any finding, only counts. Nothing decides by a record: the ``pre-merge review`` status, merge trust, decide, the
merge route and grants do not read this module or its file, and a record is not a review marker.
The cap on open PRs (:mod:`auditor.pr_cap`) reads it for one thing that merges and approves nothing: a PR an agent has
reviewed and found fault with no longer holds that agent back from a new pack.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor import opened_prs, pr_lease, review_findings
from auditor.opened_prs import Unavailable

logger = logging.getLogger(__name__)

SOURCE = "route"
LOCK_NAME = "review_records"  # held from the look for an earlier row to the append
LIST_LIMIT = 200
COMMENT_PAGES = 10  # of 100: a PR with more comments than this has its marker read as not known
_SHA = re.compile(r"^[0-9a-f]{40}\Z")
SAME_AGENT = ("{agent} is also the agent recorded as having opened this PR. The server can't tell from a token whether "
              "this was the same session: a review by the session that wrote the PR doesn't count (house rules §2)")


class Refused(ValueError):
    """The record was not written, and why. ``code`` names the refusal in the action log."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Forge:
    """What the forge said about one open PR into ``dev``."""

    url: str
    head: str
    # oldest first, as GitHub lists them; empty when it lists too many to read: then only ``head`` can be named
    commits: tuple[str, ...]
    comments: list[dict[str, Any]] | None  # None: they could not all be read, so the marker is not known


def _same(a: str, b: str) -> bool:
    """Whether two stored agent ids are one agent, compared the way suspensions compare them."""
    from auditor.trailers import parse_agent

    return bool(a and b) and (parse_agent(a) or a) == (parse_agent(b) or b)


def _fetch(slug: str, number: int) -> Forge:
    """One PR, its commits and its comments from GitHub. LookupError on 404, ValueError when it isn't open against
    ``dev``, Unavailable otherwise."""
    import urllib.error

    from auditor.awaiting_evidence import GitHubHub
    from auditor.github_auth import github_token

    token = github_token()
    if not token:
        raise Unavailable("the API has no GitHub token (GITHUB_TOKEN / GH_TOKEN)")
    hub = GitHubHub(token)
    try:
        meta = hub._call("GET", f"/repos/{slug}/pulls/{int(number)}")
        if not isinstance(meta, dict):
            raise Unavailable("GitHub returned no pull request")
        head = opened_prs.judge(meta, []).head
        try:
            shas = tuple(str(c.get("sha") or "") for c in hub._pr_commits(slug, number) if isinstance(c, dict))
        except RuntimeError as exc:  # PR_COMMITS_CAP: GitHub lists no more, so only the head can be named
            logger.info("review record %s#%s: commits not read: %s", slug, number, exc)
            shas = ()
        read: list[dict[str, Any]] = []
        whole = False  # every page was read: past COMMENT_PAGES the marker is not known, never "not there"
        for page in range(1, COMMENT_PAGES + 1):
            got = hub._call("GET", f"/repos/{slug}/issues/{int(number)}/comments?per_page=100&page={page}")
            if not isinstance(got, list):
                break  # not a list of comments (an empty answer reads as {}): not known either
            read += [c for c in got if isinstance(c, dict)]
            if len(got) < 100:
                whole = True
                break
        comments = read if whole else None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise LookupError(f"no pull request {slug}#{number}") from exc
        raise Unavailable(f"GitHub HTTP {exc.code}") from exc
    except (LookupError, Unavailable, ValueError):
        raise
    except Exception as exc:
        raise Unavailable(f"GitHub: {type(exc).__name__}") from exc
    return Forge(url=f"https://github.com/{slug}/pull/{int(number)}", head=head, commits=shas, comments=comments)


def lookup(repo: str, number: int, *, fetch: Callable[[str, int], Forge] | None = None) -> Forge:
    """Read PR *number* of *repo* from the forge. LookupError when the repo or the PR is unknown, ValueError when the
    PR isn't open against ``dev``, Unavailable when the forge can't be read."""
    from auditor.merge_trust import github_slug

    repo = opened_prs.check_repo(repo)
    slug = github_slug(repo)
    if not slug:
        raise LookupError(f"{repo} has no GitHub mirror")
    try:
        return (fetch or _fetch)(slug, number)
    except (LookupError, Unavailable, ValueError):
        raise
    except Exception as exc:
        raise Unavailable(f"GitHub: {type(exc).__name__}") from exc


def authors(output_dir: str | Path) -> dict[tuple[str, int], str]:
    """The agent recorded as having opened each PR, by repo and number: the one whose token registered it
    (:mod:`auditor.opened_prs`), else the pack loop's own record of a PR one of its sessions opened. A person's PR
    is in neither. It reads every log of the pack loop, so a caller with many PRs asks once."""
    from auditor import pack_loop

    out: dict[tuple[str, int], str] = {}
    for row in opened_prs.records(output_dir):
        out.setdefault((row["repo"], row["pr"]), str(row["agent"]))
    try:
        prs = pack_loop._load_prs(Path(output_dir))
    except (OSError, pack_loop.PrsUnreadable):
        return out
    for url, p in prs.items():
        if isinstance(p, dict) and (author := pack_loop.recorded_author(p)):
            out.setdefault((str(p.get("repo") or ""), review_findings.pr_number(url)), author)
    return out


def author_of(output_dir: str | Path, repo: str, pr: int) -> str:
    """The agent recorded as having opened *repo*'s PR *pr* (:func:`authors`), or ""."""
    return authors(output_dir).get((repo, pr), "")


def _marker(head: str, comments: list[dict[str, Any]] | None) -> str | None:
    """The level of the trusted review marker on *head*, "" when it has none, None when that is not known: the
    comments weren't all read, or only an App this process can't vouch for marked it. CI reads the trusted Apps from
    a repo variable (``pre_merge_review.MARKER_BOTS_ENV``) this process may not have, so there its marker may count."""
    from auditor.pre_merge_review import ignored_markers, review_marker

    if comments is None:
        return None
    level = review_marker(head, comments)
    if not level and any(login.endswith("[bot]") for login in ignored_markers(head, comments)):
        return None
    return level


def view(row: dict[str, Any], author: str = "") -> dict[str, Any]:
    """A review row as a record: who, which commits, what came of it, and counts. Never a finding's words.

    ``outcome`` is ``corrected`` when the review pushed fixes, ``marked`` when its head is known to carry the review
    marker, else ``reviewed``. The pack loop can't name the commit a Claude review session pushed, so there a finding
    the session says it ``fixed`` is what shows the fixes; a route's row needs the commit, which the forge confirmed.
    *author* stands in where the row was written without one."""
    found = row.get("findings")
    author = str(row.get("author") or "") or author
    reviewer = str(row.get("reviewer") or "")
    fix_head = str(row.get("fix_head") or "")
    marked = row.get("marked") if isinstance(row.get("marked"), bool) else None
    fixed = sum(1 for f in found if isinstance(f, dict) and f.get("status") == "fixed") if isinstance(
        found, list) else None
    corrected = bool(fix_head or (fixed and row.get("source") != SOURCE))
    return {
        "at": str(row.get("at") or ""), "repo": str(row.get("repo") or ""), "pr": row["pr"],
        "head": str(row.get("head") or ""), "fix_head": fix_head, "reviewer": reviewer, "author": author,
        "same_agent": _same(reviewer, author), "level": str(row.get("level") or ""),
        "source": str(row.get("source") or ""),
        "outcome": "corrected" if corrected else "marked" if marked else "reviewed", "marked": marked,
        "findings": len(found) + int(row.get("cut") or 0) if isinstance(found, list) else None,
        "fixed": fixed,
    }


def listing(output_dir: str | Path, *, repo: str = "", pr: int = 0, limit: int = LIST_LIMIT) -> dict[str, Any]:
    """The newest records, of one repo or one PR when asked. An older row with no author takes the recorded one."""
    rows = [r for r in review_findings.reviews(output_dir)
            if (not repo or r.get("repo") == repo) and (not pr or r.get("pr") == pr)]
    rows.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
    shown = rows[:limit]
    known = authors(output_dir) if any(not r.get("author") for r in shown) else {}
    return {"records": [view(r, known.get((str(r.get("repo") or ""), r["pr"]), "")) for r in shown],
            "total": len(rows)}


def record(output_dir: str | Path, *, agent: str, repo: str, pr: int, head: str, fix_head: str = "",
           level: str = "high", findings: Any = None,
           look: Callable[[str, int], Forge] | None = None) -> dict[str, Any]:
    """Record that *agent* reviewed *head* of *repo*'s PR *pr*, and return ``{"recorded", "record", "note"}``.

    *agent* is the token's agent; this function has no other source for it. *fix_head* is the commit holding the
    review's fixes when it pushed any. Raises :class:`Refused` for commits that aren't the PR's, and what
    :func:`lookup` raises. The same review recorded twice keeps the first row."""
    from auditor.pre_merge_review import LEVELS

    repo = opened_prs.check_repo(repo)
    if not agent or "/" in agent or len(agent) > 80:
        raise Refused("no_agent", "the reviewer must be the token's agent")
    if not isinstance(pr, int) or not 1 <= pr <= 100_000_000:
        raise Refused("bad_record", "pr must be a pull request number")
    if not _SHA.match(head or "") or (fix_head and not _SHA.match(fix_head)):
        raise Refused("bad_record", "head and fix_head must be full commit shas")
    if fix_head == head:
        raise Refused("bad_record", "fix_head is the commit holding the review's fixes, never the commit it read")
    if level not in LEVELS:
        raise Refused("bad_record", f"level must be one of {', '.join(LEVELS)}")
    if findings is not None and review_findings.shaped(findings) is None:
        raise Refused("bad_findings", "findings must be a list of {file, lines, severity, status, what}, with a "
                                      "severity of " + ", ".join(review_findings.SEVERITIES) + " and a status of "
                                      + ", ".join(review_findings.STATUSES))
    forge = (look or lookup)(repo, pr)
    for name, sha in (("head", head), ("fix_head", fix_head)):
        if sha and sha != forge.head and sha not in forge.commits:
            raise Refused("not_a_pr_commit", f"{name} {sha[:12]} is not a commit of {repo}#{pr} as the forge lists it")
    if fix_head:
        order = [*(c for c in forge.commits if c != forge.head), forge.head]
        if order.index(fix_head) < order.index(head):
            raise Refused("bad_record", "fix_head is an older commit of the PR than head: the review's fixes come "
                                        "after the commit it read")
    author = author_of(output_dir, repo, pr)
    marker = _marker(head, forge.comments)
    try:
        # the look for an earlier row and the append are one step: a retry sent while the first call still runs would
        # otherwise be a second row. A lock of its own: review_findings.record takes the file's.
        with pr_lease.locked(review_findings.path(output_dir).with_name(LOCK_NAME)):
            for old in review_findings.history(output_dir, repo, pr):
                if (old.get("source") == SOURCE and old.get("head") == head
                        and str(old.get("fix_head") or "") == fix_head
                        and _same(str(old.get("reviewer") or ""), agent)):
                    return {"recorded": False, "record": view(old, author),
                            "note": "already recorded; the first record stands"}
            row = review_findings.record(
                output_dir, repo=repo, pr_url=forge.url, head=head, reviewer=agent, source=SOURCE, findings=findings,
                fix_head=fix_head, marked=None if marker is None else bool(marker), level=marker or level,
                author=author)
    except OSError as exc:
        raise Unavailable("the record could not be written") from exc
    if row is None:
        raise Unavailable("the record could not be written")
    notes = []
    if not author:
        notes.append("no agent is recorded as having opened this PR, so whether its author's agent reviewed "
                     "it could not be checked")
    elif _same(agent, author):
        notes.append(SAME_AGENT.format(agent=agent))
    if findings is not None and row["findings"] is None:
        notes.append("the findings were not kept: the credential screen can't run")
    return {"recorded": True, "record": view(row), "note": "; ".join(notes)}


def handoff(base_url: str, repo: str, pr: int) -> dict[str, Any]:
    """The instruction a page copies: one line that fetches this text, and the text itself."""
    from auditor.work import WRITE_HEADERS

    repo = opened_prs.check_repo(repo)
    if not isinstance(pr, int) or not 1 <= pr <= 100_000_000:
        raise ValueError("pr must be a pull request number")
    base = base_url.rstrip("/")
    url = f"{base}/audit/prs/reviewed/handoff?repo={quote(repo, safe='')}&pr={pr}"
    prompt = "\n".join([
        (
            f"After you reviewed {repo}#{pr} (house rules §2), record the review with your own agent token. Where "
            "the review ends with the marker comment, post that first: the first record of a review stands, so one "
            "sent before the marker stays unmarked. The "
            "server takes the reviewer from the token, checks on the forge that the PR is open against "
            f"{opened_prs.BASE} and that the commits are its own, and reads from the forge whether the head carries "
            "the review marker. `head` is the commit you read; `fix_head` is the commit holding your fixes, left "
            "out when you pushed none; `level` is the level the review ran at; `findings` is optional: a list of "
            "{file, lines, severity, status, what}, with status fixed, open or not_real. Any model may review any PR, "
            "but not the session that wrote it: don't record a review of a PR you wrote in this session. A fresh "
            "session of the author's agent may, and its record says `same_agent`: the server can't tell from a "
            "token whether it was the same session. Recording does not post the marker, does not merge "
            "the PR and does not change merge trust."
        ),
        "",
        (
            f"curl -s -X POST {base}/audit/prs/reviewed -H 'Content-Type: application/json' "
            f"{WRITE_HEADERS} "
            f"-d '{{\"repo\":\"{repo}\",\"pr\":{pr},\"head\":\"<the commit you read>\",\"level\":\"high\"}}'"
        ),
    ])
    return {"repo": repo, "pr": pr, "prompt": prompt, "url": url,
            "instruction": "Fetch your instructions from the ai-code-auditor and follow them: "
                           f"curl -s \"{url}&format=text\""}
