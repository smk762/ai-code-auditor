"""The server writing every PR's status card (the ``pr-schema:v1`` table of ``auditor/github_schema.py``).

Only the fix loop, whose body the server renders, opened PRs with the card: agent sessions, other tools and
Dependabot write their own bodies, and each wrote a different one. So the card is no longer asked of the author. The
server works it out from GitHub's state and its own records and puts it at the top of the body, on a PR however it
was opened. The text below the card is the author's and is sent back as it was.

Who decides each row:

* **Status**: GitHub's draft flag.
* **Sensitive**, **Waiting on**: the labels the PR carries and the ones its facts earn (``pr_labeller.wanted``). They
  are the least the rows say. What the author adds is kept after them: any area they call sensitive, a hold they
  claim (``needs-human``, a ``touches-*`` name) until a person lifts it, and words that name no label (a PR number,
  ``human-review``). A missed sensitive change costs more than a false alarm, and code takes no hold off
  (``pr_labels``). Any other label's name in the author's row is dropped: the labels say whether it is on.
* **Evidence**: for a PR with packs, what validate_patch proved on its exact diff. Otherwise the author's row.
* **Origin**: the agent whose token registered the PR (``opened_prs``), else the one validate_patch credits, else a
  bot's login, else what its commits' trailers claim, said as a claim.
* **Kind**: ``pack-fix`` for a PR with packs, else the author's row when it is one of the kinds, else its title's or
  branch's prefix.
* **Dependencies**, **ADR**: the author's rows, which nothing here can know.

The ``Draft:`` line is the author's alone. Code reads it to decide whether a draft may be marked ready
(``pr_labels.may_ready``), so this module keeps the line as written, never writes one of its own, and refuses a body
that would read differently (:func:`new_body`). The reason a draft waits is the one thing no record holds.

On for the repos ``AI_AUDIT_PR_CARD_REPOS`` names (``*``: every suite repo; ``off``: none). It runs when an agent
registers a PR, each night for every open PR into ``dev``, and from ``ai-audit pr-card``. Suite-only
(``profile.refuse``): in a profile no PR body is edited.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from auditor import github_schema, pr_labels

logger = logging.getLogger(__name__)

ENV = "AI_AUDIT_PR_CARD_REPOS"
DEFAULT_REPOS = "ai-code-auditor"
MAX_BODY = 65536  # GitHub refuses a longer PR body
NOTE = ("<!-- pr-card: ai-code-auditor writes the table below from GitHub's state and its own records, and "
        "overwrites edits to it. The Draft: line, the callout and the text under the table are yours. -->")

_KIND_PREFIX = {"feat": "feature", "feature": "feature", "fix": "bugfix", "bugfix": "bugfix", "hotfix": "bugfix",
                "docs": "docs", "doc": "docs", "chore": "chore", "ci": "chore", "build": "chore", "deps": "chore",
                "refactor": "chore", "test": "chore", "tests": "chore", "style": "chore", "perf": "chore"}
_TITLE_PREFIX = re.compile(r"^\s*([a-z]+)\s*(?:\([^)]*\))?\s*!?:", re.IGNORECASE)
_BRANCH_PREFIX = re.compile(r"^([a-z]+)[/-]", re.IGNORECASE)
CALLOUT_TAG = "<!-- pr-card:callout -->"  # under a callout this module wrote: the next sync writes it again
_MARKER_LINE = re.compile(r"<!--\s*pr-schema:v\d+\s*-->")
_DRAFT_LINE = re.compile(r"^[ \t]*\**Draft:\**[ \t]*(.*)$", re.IGNORECASE)
_COMMENT_LINE = re.compile(r"^[ \t]*<!--.*-->[ \t]*$")
_ROW = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
# what a draft or a ready PR may wait on, in the order the row lists them
_WAITS = (pr_labels.HUMAN_ONLY, pr_labels.BLOCKED_BY_DEV, pr_labels.WAITING_FOR_PR, pr_labels.LEGACY_EVIDENCE)


@dataclass(frozen=True)
class Facts:
    """What the server established about one PR. Nothing here comes from the PR's own text."""
    draft: bool = False
    title: str = ""
    author: str = ""
    head_ref: str = ""
    labels: tuple[str, ...] = ()          # the labels it carries once its facts' labels are on
    evidence_known: bool = False          # it has packs, and their evidence was read whole
    has_packs: bool = False
    registered_agent: str = ""            # opened_prs: the token that registered it
    credited_agent: str = ""              # merge_trust: the token that validated its diff
    claimed_agents: tuple[str, ...] = ()  # its commits' trailers


@dataclass
class _Old:
    """The card a body already carries, and the body without it."""
    rest: str = ""
    draft_line: str = ""
    callout: list[str] = field(default_factory=list)


def enabled_repos() -> set[str]:
    """The repos whose PRs get a card. ``*`` is every suite repo; an unreadable mirror list is none (#921)."""
    raw = os.getenv(ENV, DEFAULT_REPOS).strip()
    if raw.lower() in ("", "0", "off", "no", "false", "none"):
        return set()
    if raw == "*":
        from auditor.repo_paths import MirrorsUnreadable, suite_repos

        try:
            return set(suite_repos())
        except MirrorsUnreadable as exc:
            logger.warning("pr card: %s", exc)
            return set()
    return {r.strip() for r in raw.split(",") if r.strip()}


# ── the body ─────────────────────────────────────────────────────────────────

def _split(body: str) -> _Old:
    """Take the card off *body*: the marker, the ``Draft:`` line, callouts and one-line comments around it, and the
    table after it. A body with no marker gives up only a ``Draft:`` line that is its first line. A marker inside a
    code fence is the author's text."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    marker, fence = -1, ""
    for i, line in enumerate(lines):
        if m := _FENCE.match(line):
            if not fence:
                fence = m.group(1)[0]
            elif m.group(1)[0] == fence:
                fence = ""
            continue
        if not fence and _MARKER_LINE.search(line):
            marker = i
            break
    old = _Old()

    def loose(line: str) -> bool:
        return (not line.strip() or bool(_DRAFT_LINE.match(line)) or bool(_COMMENT_LINE.match(line))
                or line.lstrip().startswith(">"))

    if marker < 0:
        first = next((i for i, line in enumerate(lines) if line.strip()), -1)
        if first >= 0 and _DRAFT_LINE.match(lines[first]):
            old.draft_line = lines[first]
            del lines[first]
        old.rest = "\n".join(lines).strip("\n")
        return old
    start = marker
    while start > 0 and loose(lines[start - 1]):
        start -= 1
    end = marker + 1
    while end < len(lines) and loose(lines[end]):
        end += 1
    if end < len(lines) and _ROW.match(lines[end]):
        while end < len(lines) and _ROW.match(lines[end]):
            end += 1
    else:
        end = marker + 1  # no table follows: only the marker is the card's
    ours = any(line.strip() == CALLOUT_TAG for line in lines[start:end])
    for line in lines[start:end]:
        if _DRAFT_LINE.match(line) and not old.draft_line:
            old.draft_line = line
        elif line.lstrip().startswith(">") and not ours:
            old.callout.append(line)
    above, below = "\n".join(lines[:start]).strip("\n"), "\n".join(lines[end:]).strip("\n")
    old.rest = "\n\n".join(x for x in (above, below) if x)
    return old


def _kind(mine: str, facts: Facts) -> str:
    if facts.has_packs:
        return "class-guard" if mine == "class-guard" else "pack-fix"
    if mine in github_schema.PR_KINDS:
        return mine
    if facts.author.lower().startswith("dependabot"):
        return "chore"
    for pattern, text in ((_TITLE_PREFIX, facts.title), (_BRANCH_PREFIX, facts.head_ref)):
        m = pattern.match(text or "")
        if m and m.group(1).lower() in _KIND_PREFIX:
            return _KIND_PREFIX[m.group(1).lower()]
    return "feature"


def _origin(mine: str, facts: Facts) -> str:
    if facts.registered_agent:
        return f"{facts.registered_agent} (registered)"
    if facts.credited_agent:
        return f"{facts.credited_agent} (validated its diff)"
    if facts.author.lower().endswith("[bot]"):
        return facts.author
    if facts.claimed_agents:
        return f"{', '.join(facts.claimed_agents[:3])} (from its commits' trailers)"
    return mine or "`unknown`"


def _waiting(have: set[str], mine: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    if pr_labels.NEEDS_HUMAN in have and pr_labels.HOLD_LIFTED not in have:
        out += sorted(have & pr_labels.HUMAN_REASONS) or [pr_labels.NEEDS_HUMAN]
    if pr_labels.NEEDS_EVIDENCE in have:
        out += sorted(have & pr_labels.EVIDENCE_REASONS) or [pr_labels.NEEDS_EVIDENCE]
    out += [n for n in _WAITS if n in have]
    known = {n.lower() for n in pr_labels.LABELS}
    claims = {pr_labels.NEEDS_HUMAN, *pr_labels.TOUCHES} if pr_labels.HOLD_LIFTED not in have else set()
    held = any(n in pr_labels.HUMAN_REASONS for n in out)
    for w in mine:
        low = w.lower()
        if low in out or (low in known and low not in claims) or (low == pr_labels.NEEDS_HUMAN and held):
            continue  # another label's name is the labels' to say
        out.append(low if low in known else w)
    return tuple(out)


def _sensitive(have: set[str], mine: Sequence[str]) -> tuple[str, ...]:
    out = sorted(have & pr_labels.TOUCHES)
    out += [w for w in mine if w.lower() not in out and w.lower() != "sensitive"]
    return tuple(out or (["sensitive"] if mine else []))


def document(body: str, facts: Facts) -> github_schema.PrDocument:
    """The card for a PR with *facts* whose body is *body* (module docstring: who decides each row)."""
    parsed = github_schema.parse_pr_body(body)
    mine = {k: v.strip() for k, v in parsed.fields.items()}
    have = {str(n).lower() for n in facts.labels}
    if facts.evidence_known:
        missing = sorted(have & pr_labels.EVIDENCE_REASONS)
        evidence = (f"missing: {', '.join(missing) or 'not proven on this diff'}" if pr_labels.NEEDS_EVIDENCE in have
                    else "validate_patch proved its packs on this diff")
    else:
        evidence = mine.get("Evidence") or "`none stated`"
    reasons = pr_labels.draft_reasons(body) or frozenset()
    return github_schema.PrDocument(
        summary="",
        kind=_kind(mine.get("Kind", "").strip("`").strip().lower(), facts),
        draft=facts.draft,
        draft_reasons=tuple(r for r in pr_labels.DRAFT_REASONS if r in reasons) if facts.draft else (),
        waiting_on=_waiting(have, parsed.waiting_on),
        sensitive=_sensitive(have, parsed.sensitive),
        evidence=evidence,
        dependencies=parsed.dependencies,
        adr=mine.get("ADR") or "`n/a`",
        origin=_origin(mine.get("Origin", ""), facts),
    )


def new_body(body: str | None, facts: Facts) -> str:
    """*body* with the card for *facts* at its top and the author's text under it, unchanged.

    Raises ValueError when the result would give ``pr_labels.draft_reasons`` another answer than *body* does on a
    draft: that line decides whether code may mark the draft ready, and only its author writes it."""
    text = str(body or "")
    old = _split(text)
    rendered = github_schema.render_pr_header(document(text, facts), infer_reasons=False)
    table = rendered[rendered.index("| Field | Value |"):]
    parts: list[str] = []
    if facts.draft and old.draft_line:
        parts.append(old.draft_line.rstrip())
    parts += [github_schema.PR_SCHEMA_MARKER, NOTE]
    theirs = "\n".join(old.callout)
    drafts_callout = bool(re.search(r"\bdraft\b", theirs, re.IGNORECASE))
    if facts.draft:
        made = "\n".join(line for line in rendered.split("\n") if line.startswith(">"))
        parts.append(theirs if drafts_callout else f"{made}\n{CALLOUT_TAG}")
    parts.append(table)
    if theirs and not drafts_callout:
        parts.append(theirs)  # a callout about something else stays, under the table
    out = "\n\n".join([*parts, *([old.rest] if old.rest else [])]) + "\n"
    if facts.draft and pr_labels.draft_reasons(out) != pr_labels.draft_reasons(text):
        raise ValueError("the card would change what the body's Draft: line says; left as it is")
    return out


# ── one PR ───────────────────────────────────────────────────────────────────

def _registered(output_dir: str | Path, repo: str, number: int) -> str:
    from auditor import opened_prs

    try:
        rows = opened_prs.records(output_dir)
    except (OSError, ValueError) as exc:
        logger.warning("pr card: opened-PR records unreadable: %s", exc)
        return ""
    return next((str(r["agent"]) for r in rows if r.get("repo") == repo and r.get("pr") == int(number)), "")


def sync_pr(repo: str, number: int, output_dir: str | Path, *, hub: Any = None,
            current: Iterable[str] | None = None, fetch: Callable[[str, int], dict[str, Any]] | None = None,
            dry_run: bool = False) -> dict[str, Any]:
    """Put PR *number*'s card on. ``{changed, problem}``, with ``body`` on a dry run; raises on a forge error.
    A PR whose facts can't be read is left alone: no card beats a wrong one."""
    from auditor import merge_trust, pr_labeller, profile

    profile.refuse("PR status cards (they edit PR bodies on GitHub)")
    if repo not in enabled_repos():
        return {"changed": False, "problem": f"{repo} is not in {ENV}"}
    slug = merge_trust.github_slug(repo)
    if not slug:
        return {"changed": False, "problem": f"{repo} has no GitHub mirror"}
    once = pr_labeller._once(fetch or merge_trust.fetch_pr)
    v = pr_labeller.wanted(repo, number, output_dir, fetch=once)
    if not v.readable:
        return {"changed": False, "problem": v.problem or "the PR couldn't be read"}
    pr = once(repo, number)
    if str(pr.get("state") or "open") != "open":
        return {"changed": False, "problem": "the PR is not open"}
    d = merge_trust.derive(repo, number, output_dir, fetch=once)
    if current is None:
        current = pr.get("labels")
    if current is None:
        if hub is None:
            hub = _hub()
        got = hub._call("GET", f"/repos/{slug}/issues/{int(number)}/labels?per_page=100") or []
        current = [str(x.get("name") or "") for x in got if isinstance(x, dict)]
    current = [str(c) for c in current]
    add, remove = pr_labels.plan(current, v)
    labels = ({c.lower() for c in current} | {a.lower() for a in add}) - {r.lower() for r in remove}
    body = str(pr.get("body") or "")
    facts = Facts(
        draft=bool(pr.get("draft")), title=str(pr.get("title") or ""), author=str(pr.get("author") or ""),
        head_ref=str(pr.get("head_ref") or ""), labels=tuple(sorted(labels)), evidence_known=v.evidence_known,
        has_packs=bool(v.evidence_known or d.packs or d.claimed_packs),
        registered_agent=_registered(output_dir, repo, number), credited_agent=d.agent,
        claimed_agents=tuple(d.claimed_agents),
    )
    try:
        new = new_body(body, facts)
    except ValueError as exc:
        return {"changed": False, "problem": str(exc)}
    if len(new) > MAX_BODY:
        return {"changed": False, "problem": f"the body with its card is over GitHub's {MAX_BODY} characters"}
    if new.strip() == body.replace("\r\n", "\n").replace("\r", "\n").strip():
        return {"changed": False, "problem": ""}
    if dry_run:
        return {"changed": True, "problem": "", "body": new}
    if hub is None:
        hub = _hub()
    hub._call("PATCH", f"/repos/{slug}/pulls/{int(number)}", {"body": new})
    return {"changed": True, "problem": ""}


def _hub() -> Any:
    from auditor.awaiting_evidence import GitHubHub

    return GitHubHub()


# ── every open PR, nightly ───────────────────────────────────────────────────

def sweep(output_dir: str | Path, *, hub: Any = None, owner: str = "smk762", dry_run: bool = False) -> dict[str, Any]:
    """Put the card on every open PR into ``dev`` in the enabled repos, whoever opened it. One PR's failure is
    recorded and the rest go on."""
    from auditor import profile

    profile.refuse("PR status cards (they edit PR bodies on GitHub)")
    repos = enabled_repos()
    if not repos:
        return {"skipped": f"{ENV} names no repo", "prs": []}
    if hub is None:
        hub = _hub()
    rows: list[dict[str, Any]] = []
    for p in hub.open_prs(owner, "", query="base:dev", repos=repos, tolerate_errors=True):
        url = str(p.get("url") or "")
        if p.get("error"):
            rows.append({"url": url, "error": str(p["error"])[:300]})
            continue
        if p.get("repo") not in repos:
            continue
        try:
            r = sync_pr(p["repo"], int(p["number"]), output_dir, hub=hub, current=p.get("labels") or [],
                        dry_run=dry_run)
            rows.append({"url": url, "changed": r["changed"], "problem": r["problem"]})
        except Exception as exc:  # one PR's forge error leaves the rest carded
            logger.warning("pr card: %s failed: %s", url, exc, exc_info=True)
            rows.append({"url": url, "error": f"{type(exc).__name__}: {exc}"[:300]})
    return {"dry_run": dry_run, "prs": rows, "changed": sum(1 for r in rows if r.get("changed")),
            "problems": sum(1 for r in rows if r.get("problem")), "errors": sum(1 for r in rows if r.get("error"))}


def sweep_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Pipeline step, after the labels are on. Never raises."""
    try:
        r = sweep(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
        return {k: r[k] for k in ("skipped", "changed", "problems", "errors") if k in r} | {"prs": len(r["prs"])}
    except Exception as exc:  # pipeline step: the error is in the result
        logger.warning("pr card sweep failed: %s", exc, exc_info=True)
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
