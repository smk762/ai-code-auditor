"""The pre-merge review check: a feature PR into dev that is sensitive or big carries a review of its head.

A PR into ``dev`` that isn't a bot's *needs* a review when it touches a sensitive path
(``autonomy.sensitive_reason``), the merge policy (``autonomy.policy_reason``) or ``.github/workflows/``, or, for a
feature PR (no ``Pack:`` trailer naming a pack id, and no pr-summary table quoting one), adds
``pre_merge_review.min_added_lines`` lines or more of its own
(``config/limits.yaml``): hand-written lines only, and in a stack only what it adds to the open PR into ``dev`` it
was cut from, when that PR's head is reviewed (:mod:`auditor.diff_size`). A regenerated lockfile or API contract, or a parent PR's commits, don't make it big. The body is the author's free text, so a pack id in it waives only the size floor. It *has*
one when a comment by an owner, member, collaborator or one of the auditor's Apps (the merge identity, or a login
in the ``PRE_MERGE_REVIEW_BOTS`` repo variable, #1049) carries :data:`MARKER` as its own first
line, naming the PR's current head commit:
the reviewer posts it for a head it examined and did not write: a subagent the authoring session hands the PR to, or
the pack loop's review pass for its own PRs. One that pushed fixes leaves the new head to a second reviewer (house
rules §2).

A marker naming an earlier commit counts too when only ``dev`` was merged in since and the PR's own change is the same
(:func:`carry`, by the rule in :mod:`auditor.review_carry`): a merge of ``dev`` used to void every review. Why a review is
needed is still worked out on the current head, and CI must still be green on it. Each push runs the check again, so a new
merge of ``dev`` gets its status without a comment. The status is the one place this is decided: the review bot, the
unblock list, the merge route and the landing queue read it and never a marker.

Why these PRs: in the 2026-12-10 pilot (#622), PRs of 400+ added lines carried 82% of the MEDIUM+ findings their
lines later drew, and the review caught bugs the post-merge diff audit didn't (2 of 7 overlap; 22 of 28 HIGH/MEDIUM
review findings real, but only 6 really MEDIUM+), so its fix step re-checks severity first.

CI (``.github/workflows/pre-merge-review.yml``) sets the ``pre-merge review`` commit status on the head from
:func:`check`. It reminds and records; it can't prove a review ran: anyone who may comment as a collaborator can
post the marker (INVARIANTS.md). A marker quoted, fenced or buried in the comment is not that author's review
and does not count.

Every site that tells a session to review gives one command (:func:`review_command`), with its cap on findings
(:data:`REVIEW_CAP`). A review whose list is as long as that cap (or whose report
says it left some out) says how many it left out, or ``unknown``, in
the marker comment's summary (:data:`CAP_RE`), and the status repeats it (:func:`cap_dropped`), so a capped review
isn't read as a clean one (#1451). The count is the reviewer's word, like the marker: it changes the status's text,
never its state.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from auditor import diff_size, review_carry

STATUS_CONTEXT = "pre-merge review"
BASE = "dev"
LEVELS = ("high", "xhigh", "max")
MARKER = "<!-- pre-merge-review head={sha} level={level} -->"
# The comment's own first line, not a match anywhere in it. An unanchored search treated a quoted or buried
# copy — text an outsider wrote, pasted into a trusted reply — as that comment's review.
MARKER_RE = re.compile(
    r"\A[ \t]*<!-- pre-merge-review head=([0-9a-f]{40}) level=(high|xhigh|max) -->[ \t]*(?:\r?\n|\Z)"
)
# The most findings a review reports, and that it reports minor ones too (a person's choice, 2026-12-22). The same at
# every site that tells a session to review: ``pack_loop.REVIEW``, ``unblock.steps`` and house rules §2.
REVIEW_CAP = 20


def review_command(pr: str) -> str:
    """The review skill's command line for *pr* (its URL, or a placeholder for one).

    ``--include-nits`` comes last: a Claude Code too old to know it reads it as part of the target, and before the URL it
    hides that the target is a PR. Run through the Skill tool, the cap holds for this run only; the skill keeps it for
    later runs only when a person types the command."""
    return f"/code-review high --fix --max-findings {REVIEW_CAP} {pr} --include-nits"


# Said in these words at the same three sites.
CAP_RULE = (f"If the review lists {REVIEW_CAP} findings (its cap) or says it left some out, end the comment's last line "
            "with `; dropped by the review's cap: <n>.`, where <n> is the number it gives, else the word unknown. Put no "
            "backticks in the comment: the shell would run them.")
NIT_RULE = ("A nit counts as LOW: undo any edit `--fix` made for one. Nits never hold back the marker and need no issue "
            "each: one follow-up issue per PR is enough.")
# What the marker comment's summary says the review's cap on findings left out: the rest of the line after the phrase.
# A reviewer is a model: a capital letter, a typographic apostrophe or markdown around the number is still its count
# (:func:`_cap_value`), and a value that can't be read is ``unknown``, never a clean review.
CAP_RE = re.compile(r"dropped by the review['\u2019]s cap:([^\n]*)", re.IGNORECASE)
_CAP_COUNT_RE = re.compile(r"([0-9]+)[*_`~]*(?=$|[\s.;,:()])")
_CAP_NONE_RE = re.compile(r"(?:0+|none)[*_`~]*(?:$|[.;,)]| findings?\b)", re.IGNORECASE)
# A count longer than this is no count: the status says ``unknown``, so no number can fill the description.
CAP_MAX_DIGITS = 6
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# The App logins (``<app-slug>[bot]``, comma-separated) whose markers count, beside the merge identity (#1049). CI
# sets it from the repo variable of the same name, since it has no merge credential to read the identity from.
MARKER_BOTS_ENV = "PRE_MERGE_REVIEW_BOTS"
WORKFLOW_GLOB = ".github/workflows/*"
# A pack id (the same shape as ``trailers._PACK_RE``) as a ``Pack:`` trailer line, or as the pr-summary table
# quotes one (``| `pack-…` ``, ``trailers.summary_markdown``). A bare "Audit packs" heading is the PR template
# and names no pack: CI has no pack store, so the id's shape is what can be checked, and a heading is not an id.
_PACK_ID = r"pack-[a-z0-9][a-z0-9-]*"
_TICK = "`"
# ``Pack: <id>`` on its own line, or a pr-summary table cell that opens with a code-span pack id.
_PACK_PR_RE = re.compile(
    r"^(?:Pack:[ \t]+" + _PACK_ID + r"[ \t]*\r?$|\| " + _TICK + _PACK_ID + _TICK + ")",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Result:
    state: str  # "success" or "failure", as a commit status
    description: str  # <= 140 chars, shown on the PR
    note: str = ""  # for the job's log: why an earlier review doesn't count

    @property
    def ok(self) -> bool:
        return self.state == "success"


def is_pack_pr(body: str | None) -> bool:
    """A PR an audit pack produced: its body names a pack id, so the size floor is waived.

    The body is the author's free text. Only a ``Pack: <pack-id>`` trailer line, or the pr-summary table's
    code-span pack id, counts. A heading such as ``## Audit packs`` names no pack and waives nothing. It never
    waives the sensitive, merge-policy or workflow gates."""
    # Both forms are a line of their own: a PR that merely mentions audit packs isn't one (#442e4c6b45), and
    # neither is one whose body has only the template's "Audit packs" heading.
    return bool(_PACK_PR_RE.search(body or ""))


def pack_pr_ids(body: str | None) -> list[str]:
    """The pack ids that make *body* a pack PR's (:func:`is_pack_pr`), in order, each once."""
    return list(dict.fromkeys(re.findall(_PACK_ID, "\n".join(m.group() for m in _PACK_PR_RE.finditer(body or "")))))


_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")


def code_spans(body: str | None) -> list[str]:
    """The text of every one-line code span in *body* (``trailers.code_span`` quotes a finding's title as one)."""
    return [m.group(2).strip() for m in _CODE_SPAN_RE.finditer(body or "")]


def min_added_lines() -> int:
    from auditor import limits

    return limits.count("pre_merge_review.min_added_lines")


def why_needed(*, base: str, body: str | None, author_is_bot: bool, additions: int, paths: Sequence[str],
               title: str, min_lines: int | None = None, stacked_on: int | None = None) -> str:
    """Why this PR needs a pre-merge review, or "" when it doesn't. *additions* is its own hand-written added
    lines (:func:`auditor.diff_size.measure`); *stacked_on* the open PR they were counted from."""
    import fnmatch

    from auditor import autonomy

    if base != BASE or author_is_bot:
        return ""
    if sens := autonomy.sensitive_reason(autonomy.load_config(), [], paths, title):
        return f"sensitive: {sens}"
    # A pack PR's title is facts (class, file, pack id: trailers.pr_title, #311), so its finding's title is in its body,
    # quoted as code: a deletion word there still needs the review. CI has no pack store to read the title from.
    if is_pack_pr(body) and (sens := autonomy.sensitive_reason(autonomy.load_config(), [], [],
                                                                "\n".join(code_spans(body)))):
        return f"sensitive: finding {sens}"
    if pol := autonomy.policy_reason(paths):
        return f"merge policy: {pol}"
    if wf := next((p for p in paths if fnmatch.fnmatch(p, WORKFLOW_GLOB)), None):
        return f"CI workflow: {wf}"
    floor = min_added_lines() if min_lines is None else min_lines
    if additions >= floor and not is_pack_pr(body):
        on = f" over #{stacked_on}" if stacked_on else ""
        return f"{additions} added lines{on} (>= {floor})"
    return ""


# The bots whose PRs need no review: dependency bumps, which CI tests and a person merges. Never every bot: the agent
# box's App (auditor/agent_box.py) authors its sessions' PRs, and those need the review like any agent's.
EXEMPT_BOTS = frozenset({"dependabot[bot]"})


def exempt_author(user: Any) -> bool:
    """Whether the PR's author (GitHub's ``user`` object) is a bot in :data:`EXEMPT_BOTS`."""
    if not isinstance(user, Mapping) or str(user.get("type") or "") != "Bot":
        return False
    return str(user.get("login") or "").lower() in EXEMPT_BOTS


def _author_may_mark(comment: Mapping[str, Any]) -> bool:
    """This comment's own author may record a review: a trusted association, or one of the auditor's own apps.

    GitHub sets ``user.type`` to ``Bot`` (and the login ends with ``[bot]``) on every app account, so the type
    is not enough: only the merge credential's login (``github_auth.merge_identity``, ``<app-slug>[bot]``) and a
    ``Bot`` whose login is in :data:`MARKER_BOTS_ENV` count (#1049: CI has no merge credential, so there the list
    is what names the merge and agent-box Apps). A contributor cannot, so their comment never counts, including
    when a trusted reply merely quotes it."""
    if str(comment.get("author_association") or "").upper() in TRUSTED_ASSOCIATIONS:
        return True
    user = comment.get("user")
    if not isinstance(user, Mapping):
        return False
    login = str(user.get("login") or "").strip().lower()
    if not login:
        return False
    if str(user.get("type") or "") == "Bot" and login in marker_bots():
        return True
    from auditor.github_auth import merge_identity

    return login == merge_identity().strip().lower()


def marker_bots() -> frozenset[str]:
    """The App logins in :data:`MARKER_BOTS_ENV`, lower-cased; empty when unset. Commas or whitespace separate them:
    a repo variable may hold one per line."""
    return frozenset(x.lower() for x in re.split(r"[,\s]+", os.getenv(MARKER_BOTS_ENV, "")) if x)


def ignored_markers(head: str, comments: Iterable[Mapping[str, Any]]) -> list[str]:
    """The logins whose marker names *head* as its first line but who may not mark: so a red status can say why
    an App's review didn't count (an unset or incomplete :data:`MARKER_BOTS_ENV`)."""
    out = []
    for c in comments:
        m = MARKER_RE.search(str(c.get("body") or ""))
        if m and m.group(1) == head and not _author_may_mark(c):
            user = c.get("user")
            out.append(str(user.get("login") or "?") if isinstance(user, Mapping) else "?")
    return out


def _marking_comment(head: str, comments: Iterable[Mapping[str, Any]]) -> tuple[str, str]:
    """The level and the body of the newest trusted review marker naming *head*, or two empty strings."""
    level, body = "", ""
    for c in comments:
        if not _author_may_mark(c):
            continue
        text = str(c.get("body") or "")
        m = MARKER_RE.search(text)
        if m and m.group(1) == head:
            level, body = m.group(2), text
    return level, body


def review_marker(head: str, comments: Iterable[Mapping[str, Any]]) -> str:
    """The level of the newest trusted review marker naming *head*, or "".

    The marker is checked against the comment that carries it, before that head counts as reviewed: the
    comment's own author must be trusted (or one of the auditor's Apps), and the marker must be that comment's own
    first line, not text quoted or buried in it."""
    return _marking_comment(head, comments)[0]


def earlier_markers(comments: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Every commit a trusted marker names, with when the newest comment naming it was posted (GitHub's time, never the
    edit's: a marker edited in later is as old as its comment)."""
    out: dict[str, str] = {}
    for c in comments:
        if (m := MARKER_RE.search(str(c.get("body") or ""))) and _author_may_mark(c):
            out[m.group(1)] = max(out.get(m.group(1), ""), str(c.get("created_at") or ""))
    return out


# GitHub's events for a PR pointed at another base, by a person or because its base was merged and deleted
_BASE_EVENTS = ("base_ref", "automatic_base_change")


def carry(repo: str, number: int, head: str, comments: Iterable[Mapping[str, Any]]) -> review_carry.Carry:
    """The earlier commit of PR *number* whose trusted marker still covers *head* (:mod:`auditor.review_carry`).

    A marker from before the PR's base changed doesn't: that review read another diff. Whatever can't be read means no
    review carries over, so the PR needs one of its head."""
    markers = earlier_markers(comments)
    if not markers:
        return review_carry.Carry()
    try:
        moved = [datetime.fromisoformat(e["created_at"]) for e in _pages(f"repos/{repo}/issues/{number}/events?per_page=100")
                 if str(e["event"]).startswith(_BASE_EVENTS)]
        reviewed = {sha for sha, at in markers.items() if all(datetime.fromisoformat(at) > m for m in moved)}
        if not reviewed:
            return review_carry.Carry(why="the PR's base changed after it")
        with review_carry.fetched(f"https://github.com/{repo}.git", BASE, head) as git:
            return review_carry.carried(git, head, reviewed)
    except (review_carry.Unreadable, subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as exc:
        return review_carry.Carry(why=f"it couldn't be checked ({type(exc).__name__}: {exc})"[:300])


def cap_dropped(head: str, comments: Iterable[Mapping[str, Any]]) -> str:
    """How many findings the review of *head* left out at its cap, as the comment that marks it says: a count,
    ``unknown`` (also for a value that can't be read, unless a later line gives one that can), or "" when it names none
    (or 0). Lines the comment quotes (``>``) are someone else's words."""
    # markdown's line endings only: ``splitlines`` also breaks at a form feed or U+2028, which would take the rest of
    # a quoted line out of its quote
    lines = re.split(r"\r\n|\r|\n", _marking_comment(head, comments)[1])
    own = "\n".join(ln for ln in lines if not ln.lstrip().startswith(">"))
    said = [_cap_value(m.group(1)) for m in CAP_RE.finditer(own)]
    return next((n for n in said if n != "unknown"), "unknown") if said else ""


def _cap_value(text: str) -> str:
    """What follows the cap phrase, as a count: "" for none, ``unknown`` for anything that isn't clearly a number."""
    value = text.strip(" \t*_`~")
    if _CAP_NONE_RE.match(value):
        return ""
    m = _CAP_COUNT_RE.match(value)
    # as text, never ``int()``: it refuses a number of thousands of digits, and the check would end without a status
    n = m.group(1).lstrip("0") if m else ""
    return n if 0 < len(n) <= CAP_MAX_DIGITS else "unknown"


def check(pr: Mapping[str, Any], paths: Sequence[str], comments: Iterable[Mapping[str, Any]], *,
          min_lines: int | None = None, size: diff_size.Size | None = None,
          carry: Callable[[], review_carry.Carry] | None = None) -> Result:
    """The commit status for *pr* (GitHub's REST pull object), its changed *paths* and its issue *comments*.
    *size* is the PR's own size (:func:`auditor.diff_size.measure`); without one, GitHub's whole ``additions``.
    *carry* looks for an earlier review that still counts; it is asked only when one is needed and *head* has none."""
    head = str((pr.get("head") or {}).get("sha") or "")
    why = why_needed(base=str((pr.get("base") or {}).get("ref") or ""), body=pr.get("body"),
                     author_is_bot=exempt_author(pr.get("user")),
                     additions=size.added if size else int(pr.get("additions") or 0), paths=paths,
                     title=str(pr.get("title") or ""), min_lines=min_lines,
                     stacked_on=size.parent if size else None)
    if not why:
        return Result("success", "not needed: not a sensitive or big feature PR into dev")
    comments = list(comments)
    at, since, note = head, "", ""
    if carry and not review_marker(head, comments):
        found = carry()
        at, note = found.commit or head, found.why
        since = f", only {BASE} merged in up to {head[:12]}" if found.commit else ""
    if level := review_marker(at, comments):
        # before the reason, which may be long: the 140-character cut must never take the cap's count
        cut = f", its cap dropped {n} finding(s)" if (n := cap_dropped(at, comments)) else ""
        return Result("success", f"reviewed at {level} on {at[:12]}{since}{cut} ({why})"[:140])
    return Result("failure", f"needs /code-review high --fix on {head[:12]}, then the marker comment ({why})"[:140], note)


def _gh(*args: str) -> Any:
    out = subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True,
                         timeout=120).stdout
    return json.loads(out) if out.strip() else None


def _pages(path: str) -> list[dict[str, Any]]:
    got: list[dict[str, Any]] = []
    for page in _gh("--paginate", "--slurp", path) or []:
        got.extend(page)
    return got


def own_size(repo: str, number: int, pr: Mapping[str, Any], files: Sequence[Mapping[str, Any]]) -> diff_size.Size:
    """The PR's own hand-written lines over the open PR into dev it is stacked on, when that parent's current head
    is reviewed (a trusted marker on it, or one that still counts for it, :func:`carry`): an unreviewed parent's
    lines would merge with this PR, so they count. Where the stack can't be read, or the parent isn't reviewed, the
    hand-written lines of its whole diff: the bigger count, so neither waives a review."""
    head = str((pr.get("head") or {}).get("sha") or "")
    raw = sum(int(f.get("additions") or 0) for f in files)
    whole = diff_size.counted(files)
    whole_size = diff_size.Size(added=whole, raw_added=raw, spurious_added=raw - whole)
    try:
        heads = diff_size.open_heads(_gh, repo, base=BASE)
        size = diff_size.measure(_gh, repo, number, head, files, heads)
        if size.parent is None:
            return size
        if size.method != "compare":
            # the per-file estimate (a compare GitHub wouldn't give or list in full) undercounts a child that
            # rewrote its parent's lines: the stack wasn't read, so it never waives a review
            print(f"stacked on #{size.parent}, but its compare wasn't read: counting the whole diff")
            return whole_size
        phead = heads[size.parent]
        comments = _pages(f"repos/{repo}/issues/{size.parent}/comments?per_page=100")
        if not review_marker(phead, comments) and not carry(repo, size.parent, phead, comments).commit:
            print(f"stacked on #{size.parent}, whose head isn't reviewed: counting the whole diff")
            return whole_size
        return size
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        print(f"stack not read ({type(exc).__name__}): counting the whole diff")
        return whole_size


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Set the 'pre-merge review' commit status on a PR's head.")
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--dry-run", action="store_true", help="print the status, don't set it")
    a = ap.parse_args(argv)
    pr = _gh(f"repos/{a.repo}/pulls/{a.pr}")
    if pr.get("state") != "open":
        print(f"#{a.pr} is {pr.get('state')}: nothing to check")
        return 0
    files = _pages(f"repos/{a.repo}/pulls/{a.pr}/files?per_page=100")
    paths = [f["filename"] for f in files]
    try:
        comments = _pages(f"repos/{a.repo}/issues/{a.pr}/comments?per_page=100")
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        # A comments read failure must not make the check silently pass: without the comments there is no
        # trustworthy marker. Continue with an empty set so the failure status is still recorded for the head.
        print(f"comments not read ({type(exc).__name__}): treating the PR as unreviewed")
        comments = []
    res = check(pr, paths, comments, size=own_size(a.repo, a.pr, pr, files),
                carry=lambda: carry(a.repo, a.pr, str(pr["head"]["sha"]), comments))
    print(f"{res.state}: {res.description}")
    if res.note:
        print(f"an earlier commit's review doesn't count for this head: {res.note}")
    if not res.ok and (ignored := ignored_markers(str(pr["head"]["sha"]), comments)):
        print(f"ignored a marker on this head from {', '.join(sorted(set(ignored)))}: not a trusted author "
              f"(an App must be listed in the {MARKER_BOTS_ENV} repo variable)")
    if not a.dry_run:
        _gh(f"repos/{a.repo}/statuses/{pr['head']['sha']}", "-f", f"state={res.state}",
            "-f", f"context={STATUS_CONTEXT}", "-f", f"description={res.description}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
