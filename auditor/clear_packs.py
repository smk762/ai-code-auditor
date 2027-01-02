"""Clear packs from an interactive session: one loop an IDE agent runs over a repo's packs, and the next pack it takes.

Interactive sessions (Claude Code, Cursor) run on a person's subscription, not API dollars, so every pack one clears is
one the paid nightly loop doesn't have to work. Two parts, both read-only:

* :func:`instructions` is the loop's text: get the next pack, claim it, fix, validate, commit, PR, follow CI, merge
  only through the server, then the next, until a stop condition holds. Its per-pack steps are the work hand-off's
  own (:func:`auditor.work.pack_steps`, which ends in :data:`auditor.trailers.PR_STEP`), so the rules are stated once.
  It is served three ways, the same text each time: the MCP prompt ``clear_packs`` (Claude Code's
  ``/mcp__ai-audit__clear_packs <severity> <count> [repo]``), ``GET /audit/work/clear-packs`` (``format=text`` for
  an agent without MCP), and the work page's form, which copies a line fetching it from that route.
* :func:`next_pack` (``GET /audit/work/next``, MCP ``packs_next``) answers the single next pack of a repo, in the order
  the nightly loop selects them (:func:`auditor.pack_loop.select`, before its exclusive-first step, with the repo's
  mirror standing in for a checkout, so "validate_patch can test it" is judged the same way), with its brief and how many are left per severity. It
  claims nothing: the claim route is compare-and-set under the pack lock (``agent_pack.update_pack_status`` with
  ``CLAIMABLE_STATUSES``), so two sessions told the same pack can't both hold it; the loser gets a 409 and asks
  again with the pack in ``skip``. The nightly loop skips every live claim, so a pack an interactive session claimed
  is never worked twice.

What it holds back, and why:

* a pack in a **fixed comparison sample** (``config/comparisons.yaml``'s ``sample:``, e.g. ``low-cheap-4way-1``)
  that its arm hasn't worked yet: each must be worked once by the arm the hash dealt it, and one resolved elsewhere
  is lost to that arm's n for good (``comparison_sample.plan`` counts it under ``never``). Once its arm has had
  its session, the pack is ordinary work again.
* a **stale claim** the nightly loop would release: a work token can't take a held pack over (no ``force``), so
  offering one would only earn a 409.
* a pack **the asking agent itself gave up** in the last :data:`HOLD_DAYS` days: one it left stop feedback on
  (``pack_feedback.STOP_CATEGORIES``) and that is open again. The hold ends because its reason may: a broken tool or a
  thin brief gets fixed, and an agent id is a tool and model, so it covers that model's later sessions too. The
  server knows this from the agent's own token, so a long run needn't carry every pack it passed over in ``skip``, a
  list a URL cuts short (and :data:`MAX_SKIP` caps). Another agent, a person and the nightly loop are still offered
  it: the hold is the asker's alone.

A pack the open-ended hash splits deal (the outside models' shares, the Haiku/Sonnet LOW trial) is handed out: those
comparisons deal every pack of their tier for as long as they run and count only sessions the pack loop ran, so an
interactive session taking packs in severity order, whatever their arm, thins every arm alike and biases none.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args
from urllib.parse import quote

from auditor import pack_feedback, untrusted, work

logger = logging.getLogger(__name__)

# A GitHub repo name pasted into a shell command and into prose an agent follows. Letters, digits,
# `.`, `_` and `-`, at most 100 characters; a leading `.` or `_` is a real name (`.github`).
# Anchored (\A \Z), so match() and search() cannot take a prefix of a traversal such as
# '../../somewhere'. `.` and `..` are path traversal, and a leading `-` is a shell flag.
_REPO_NAME = re.compile(r"\A(?!\.\.?\Z)[A-Za-z0-9._][A-Za-z0-9._-]{0,99}\Z")

Severity = Literal["all", "critical", "high", "medium", "low"]
SEVERITY_CHOICES: tuple[str, ...] = get_args(Severity)
PROMPT_NAME = "clear_packs"
MCP_SERVER_NAME = "ai-audit"  # the name docs/mcp.md's `claude mcp add` gives the server
SLASH = f"/mcp__{MCP_SERVER_NAME}__{PROMPT_NAME}"
MAX_SKIP = 200
HELP_WORDS = frozenset({"help", "?", "-h", "--help"})
USAGE = (f"Usage: {SLASH} [severity] [count] [repo]\n"
         f"  severity  {', '.join(SEVERITY_CHOICES)} (default all)\n"
         "  count     packs to take, or all (default: until none is left)\n"
         "  repo      the repo's name (default: the one your checkout is of)\n"
         f"Example: {SLASH} high 3")


def severities(severity: str) -> list[str] | None:
    """The pack severities *severity* covers (None: all). high, medium and low are the risk tiers the nightly loop
    routes by (``risk.SEVERITIES``: high takes CRITICAL too, low takes INFO); critical is CRITICAL alone."""
    from auditor import risk

    s = (severity or "all").strip().lower()
    if s not in SEVERITY_CHOICES:
        raise ValueError(f"severity must be one of {', '.join(SEVERITY_CHOICES)}")
    if s == "all":
        return None
    return ["CRITICAL"] if s == "critical" else list(risk.SEVERITIES[s.upper()])  # type: ignore[index]


def parse_count(count: Any) -> int | None:
    """*count* as a number of packs, or None for "until none is left" ("", "all")."""
    c = str(count if count is not None else "").strip().lower()
    if c in ("", "all"):
        return None
    try:
        n = int(c)
    except ValueError:
        raise ValueError("count must be a whole number of packs, or all") from None
    if n < 1:
        raise ValueError("count must be at least 1, or all")
    return n


def known_repos(output_dir: str | Path) -> set[str]:
    return {str(e.get("repo")) for e in work._index_entries(Path(output_dir)) if e.get("repo")}


def _contained_checkout(repo: str, mirror: Path) -> Path | None:
    """*mirror* when it is a real directory that resolves inside the directory holding it.

    The name comes from a request and is joined under the mirrors root (``root / repo``). ``.`` and
    ``..`` are not names, a ``..`` segment leaves that root, and a symlink whose target resolves
    outside the checkout's parent is the same escape. None for all of those, for a symlink loop,
    and for a path that is not a directory."""
    if not isinstance(repo, str) or repo in {".", ".."} or _REPO_NAME.fullmatch(repo) is None:
        return None
    path = Path(mirror)
    if any(part in {".", ".."} for part in path.parts):
        return None
    try:
        # strict: a symlink cycle is an error here, not a path left unresolved. OSError on 3.13+;
        # RuntimeError ("Symlink loop") before that, which is still a supported interpreter.
        root = path.parent.resolve(strict=True)
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if resolved == root or not resolved.is_relative_to(root) or not resolved.is_dir():
        return None
    return resolved


# ── the next pack ────────────────────────────────────────────────────────────

def awaiting_sample(output_dir: str | Path) -> dict[str, str]:
    """``{pack id: comparison}`` of the packs a fixed sample still waits to have its arm work."""
    return {pid: name for pid, (name, _) in _sampled(output_dir).items()}


def reserved(output_dir: str | Path, pack_ids: Iterable[str]) -> dict[str, tuple[str, str]]:
    """``{pack id: (comparison, the arm's agent)}`` of *pack_ids* that a fixed sample still waits for. A pack another
    session works is lost to the comparison, so the bundle and the hand-off leave these out and a claim on one is
    refused. A comparisons config that can't be read reserves nothing (and is logged): a typo there must not stop
    every claim; the loop and ``packs_next`` stop on it."""
    from auditor import comparisons

    ids = set(pack_ids)
    try:
        if not any(pid in ids for c in comparisons.load() for pid, _ in c.sample_ids):
            return {}  # most calls: the run logs needn't be read
        return {pid: got for pid, got in _sampled(output_dir).items() if pid in ids}
    except comparisons.ComparisonsError:
        logger.exception("config/comparisons.yaml can't be read: no pack is held for a comparison's sample")
        return {}


def reserved_reasons(output_dir: str | Path, pack_ids: Iterable[str]) -> dict[str, str]:
    return {pid: reserved_why(*got) for pid, got in reserved(output_dir, pack_ids).items()}


def reserved_why(name: str, agent: str) -> str:
    return f"reserved for {agent} in the comparison {name}, until it has had its one try"


def _sampled(output_dir: str | Path) -> dict[str, tuple[str, str]]:
    from auditor import comparison_sample, comparisons

    out: dict[str, tuple[str, str]] = {}
    for c in comparisons.load():
        if not c.sample:
            continue
        done = comparison_sample.attempted(output_dir, c.name)
        today = datetime.now(UTC).date()
        stopped = {a.agent for a in c.arms if a.stopped(today)}  # a stopped arm waits for nothing
        out.update({pid: (c.name, agent) for pid, agent in c.sample_ids if pid not in done and agent not in stopped})
    return out


HOLD_DAYS = 14
GAVE_UP = f"you gave it up in the last {HOLD_DAYS} days: your feedback is on it"


def _recent(at: Any, now: datetime) -> bool:
    """Whether feedback stamped *at* is under :data:`HOLD_DAYS` old. A stamp that can't be read isn't: a hold that
    could never end is worse than one more offer."""
    try:
        when = datetime.fromisoformat(str(at))
    except ValueError:
        return False
    return now - (when if when.tzinfo else when.replace(tzinfo=UTC)) < timedelta(days=HOLD_DAYS)


def gave_up(output_dir: str | Path, pack_id: str, agent: str, *, now: datetime | None = None) -> bool:
    """Whether *agent* (the asking token's) left stop feedback on the pack in the last :data:`HOLD_DAYS` days. A report that isn't a
    verdict (``root_example``) doesn't count: it may come with a fix. Nor does one a person has since ``decided``, or a
    block that has ended: the agent's reason to stop is gone."""
    now = now or datetime.now(UTC)
    stops = pack_feedback.since_decided(pack_feedback.standing(output_dir, pack_id, now=now))
    return bool(agent) and any(f.get("agent") == agent and f.get("category") in pack_feedback.STOP_CATEGORIES
                               and _recent(f.get("at"), now) for f in stops)


def to_decide(output_dir: str | Path, repo: str = "", *, sampled: Collection[str] | None = None,
              entries: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """The packs of *repo* (every repo's when empty) that wait for a person's decision, each with the refusals it
    waits on: the ``decide`` tasks, and the ``needs_decision`` count of ``packs_next``. A claimed one isn't among them:
    somebody holds it, or the nightly step releases the claim once it is dead (:mod:`auditor.release_stuck`). *entries*:
    index entries already read, to ask about only those."""
    out = Path(output_dir)
    sampled = awaiting_sample(out) if sampled is None else sampled
    ids = [str(e["id"]) for e in (work.work_entries(out) if entries is None else entries)
           if e.get("id") and (not repo or e["repo"] == repo) and str(e.get("status") or "open") in work.HANDED_OVER]
    return {pid: stops for pid in ids
            if pid not in sampled and pack_feedback.for_person(stops := pack_feedback.pack_refusals(out, pid))}


def _never_capped(p: Any) -> bool:
    from auditor.pr_cap import TOP

    return p.severity in TOP or p.raised


def next_pack(output_dir: str | Path, repo: str, *, severity: str = "all", skip: list[str] | None = None,
              mirrors: dict[str, Path] | None = None, agent: str = "",
              cap: Callable[[], Any] | None = None) -> dict[str, Any]:
    """The next pack an interactive agent should take in *repo*, or ``none`` with why; never claims it.

    ``pack`` is the most severe eligible pack, ``remaining`` how many eligible packs are left per severity (this one
    included, *skip* left out), ``held_back`` what was left out on purpose and why (a pack *agent* gave up among
    them, :func:`gave_up`), ``not_eligible`` how many of
    the repo's open packs the nightly loop's own rules skip (feedback said blocked, out of tries, a harness file...), and
    ``needs_decision`` how many of the repo's packs, of any severity, agents refused and a person has to decide
    (:func:`to_decide`: the triage list's ``decide`` tasks).
    *cap* answers the cap on open PRs (``pr_cap.check``), asked only when the next pack is below HIGH: over it, a HIGH or
    CRITICAL pack is still handed out, and with none left ``none`` comes with the PRs to ``clear_first``.
    Raises ValueError for a bad severity."""
    from auditor import comparisons, pack_loop
    from auditor.repo_paths import mirror_paths

    out = Path(output_dir)
    sevs = severities(severity)
    skip_ids = {s.strip() for s in (skip or []) if s and s.strip()}
    res: dict[str, Any] = {"repo": repo, "severity": (severity or "all").lower(), "pack": None, "brief": "",
                           "remaining": {"total": 0, "by_severity": {}}, "held_back": {}, "not_eligible": 0,
                           "needs_decision": 0, "clear_first": None}
    if repo not in known_repos(out):
        return {**res, "known": False,
                "none": f"the ai-code-auditor has no packs for a repo named {repo!r}: stop, and check the name"}
    raw = (mirrors if mirrors is not None else mirror_paths()).get(repo)
    # The name is the path segment under the mirrors root. Refuse it unless the resolved checkout
    # stays inside the directory that holds it (a '..' name, a '..' segment, or a symlink out).
    mirror = _contained_checkout(repo, raw) if raw is not None else None
    if mirror is None:
        return {**res, "known": True,
                "none": f"the server has no mirror of {repo}, so validate_patch can't test a fix there: stop"}
    try:
        sampled = awaiting_sample(out)
    except comparisons.ComparisonsError as exc:
        return {**res, "known": True, "none": f"config/comparisons.yaml can't be read ({exc}): stop and tell a person"}
    picks, skipped = pack_loop.select(out, repos=[repo], severities=sevs, checkout_map={repo: mirror},
                                      interactive=True)
    held: Counter[str] = Counter()
    eligible = []
    for p in picks:
        if p.id in skip_ids:
            held["skipped by you"] += 1
        elif p.stale_claim:
            held["a stale claim: the nightly loop releases it first"] += 1
        elif p.id in sampled:
            held[f"in the fixed comparison sample {sampled[p.id]}: its arm works it once"] += 1
        elif gave_up(out, p.id, agent):
            held[GAVE_UP] += 1
        else:
            eligible.append(p)
    by_sev = Counter(p.severity or "UNKNOWN" for p in eligible)
    res.update({"known": True, "held_back": dict(held), "not_eligible": len(skipped),
                "needs_decision": len(to_decide(out, repo, sampled=sampled)),
                "remaining": {"total": len(eligible), "by_severity": dict(by_sev)}})
    if not eligible:
        return {**res, "none": f"no eligible {res['severity']} pack is left in {repo}"}
    p = eligible[0]
    if cap and not _never_capped(p) and (gate := cap()).over:
        if not (top := [e for e in eligible if _never_capped(e)]):
            return {**res, "clear_first": gate.public(),
                    "none": f"{gate.repo} has {gate.count} open PRs agents can finish (limit {gate.limit}): clear one first"}
        p = top[0]
    res["pack"] = {"id": p.id, "severity": p.severity, "title": untrusted.block(p.title) if p.title else "",
                   "status": p.status, "path": untrusted.block(work._rel(repo, p.file_path)) if p.file_path else "",
                   "finding_class": p.finding_class}
    return res


def unlanded(output_dir: str | Path, repo: str, agent: str, base_url: str) -> dict[str, Any] | None:
    """*agent*'s fixes in *repo* that left the landing queue, which come before a new pack (``ids``, ``prompt``), or None."""
    from auditor import landing_submissions

    try:
        return landing_submissions.unlanded_first(repo, agent, base_url, output_dir=output_dir)
    except (OSError, ValueError):  # a damaged store must not keep every agent from its next pack
        logger.warning("clear-packs: couldn't read the landing submissions", exc_info=True)
        return None


# ── the loop's text ──────────────────────────────────────────────────────────

def instructions(base_url: str, *, repo: str = "", severity: str = "all", count: Any = "") -> dict[str, Any]:
    """The clear-packs loop for an interactive agent: ``prompt`` is the text (the MCP prompt and ``format=text``
    serve exactly this), ``instruction`` the one line the work page copies, ``slash`` the MCP slash command.
    Raises ValueError for a bad severity, count or repo, its message ending in :data:`USAGE` (the whole message when
    an argument asks for help), so a slash command typed wrong answers how to type it."""
    if any(str(a or "").strip().lower() in HELP_WORDS for a in (severity, count, repo)):
        raise ValueError(USAGE)
    try:
        n = parse_count(count)
        if repo and (repo in {".", ".."} or _REPO_NAME.fullmatch(repo) is None):
            raise ValueError(f"not a repo name: {repo!r}")
        severities(severity)
    except ValueError as exc:
        raise ValueError(f"{exc}\n\n{USAGE}") from None
    sev = (severity or "all").strip().lower()
    base = base_url.rstrip("/")
    name = repo or "<repo>"
    from auditor.pack_loop import MAX_CONSECUTIVE_MISSES as misses  # the unattended loop's patience

    steps = work.pack_steps(base, name)
    next_q = f"repo={quote(name, safe='<>')}&severity={sev}&skip=<ids you passed over, comma-separated>"
    covered = severities(sev)
    which = (f"its {sev} packs ({', '.join(covered)}), most severe first" if covered
             else "every pack, most severe first")
    how_many = f"{n} pack{'s' if n != 1 else ''}" if n else "until none is left"
    lines = [
        f"Clear audit packs from the ai-code-auditor in {name}, one at a time: {which}, {how_many}. Each pack has a "
        "brief with the code, what to change and what proves it done.",
        "",
        (f"Repo: {repo}." if repo else
         "Repo: the one your checkout is of: the last part of `git remote get-url origin` without .git, else the "
         "directory's name. If packs_next answers that the ai-code-auditor has no such repo, stop and say so."),
        "",
        work.api_note(base) + " packs_next is the MCP tool for the next pack; without MCP, curl the route given.",
        "",
        "Work one pack at a time: carry it to a result (below) before you take the next, and claim nothing beside it "
        "but packs in its own file that step 4 lets you fix with it. Each pack gets its own worktree cut from "
        "origin/dev, never a shared checkout (house rules §1): "
        f"`git fetch origin && git worktree add ../{name}-<id> -b fix/<id> origin/dev`.",
        "",
        "For each pack:",
        f"1. Get the next one: MCP packs_next(repo, severity=\"{sev}\", skip=[...]) or curl -s {work.AUTH_HEADER} "
        f"\"{base}/audit/work/next?{next_q}\" (your token only says who asks, so the packs you gave up are left "
        "out). It answers the most severe open pack the nightly loop would pick, "
        "with its brief, and how many are left per severity (`remaining`). It claims nothing. It never hands out a "
        "pack a fixed comparison sample is waiting to work. An answer with `none` means stop, unless it has "
        "`clear_first`: then the repo has too many open PRs. Clear one as its text says, and ask again. "
        "If it has `unlanded`, fixes of yours never reached dev: do what its `prompt` says first, also with `none`.",
        *[f"{i}. {step}" for i, step in enumerate(steps, start=2)],
        f"{len(steps) + 2}. Then the next pack, from step 1. A pack you gave feedback on and released is not "
        f"offered to you again for {HOLD_DAYS} days: the server knows it from your token (`held_back` counts them), so it "
        "needn't go into skip. A pack goes into skip when its claim in step 2 got a 409, when you left it without feedback or with only a "
        "root_example report, or when it is offered to you again all the same. "
        f"skip takes at most {MAX_SKIP} ids (`skip_dropped` says how many it ignored).",
        "",
        "Stop when any of these holds, and say which:",
        (f"- You have taken {n} pack{'s' if n != 1 else ''} (each claim counts, whatever its result)." if n else
         "- No count was given: go on until packs_next answers none."),
        "- packs_next answers `none` without `clear_first`, or with one whose PRs you can't move.",
        f"- {misses} packs in a row ended without a decision. A decision is: resolved, a PR open, or feedback given "
        "and the pack released or set wontfix. A crash, a timeout or giving up without feedback is not.",
        "- A claim or validate_patch answer's `attribution` carries a `warning`: your connection has no agent token, "
        "so nothing you validate counts toward merge trust. Stop and say so; don't work on under the shared token.",
        "- A 401 to your own model's line, or validate_patch answers `\"circuit\": \"open\"` (the repo's tests keep timing out on this dev "
        "commit): open what you have as the draft that step 5 says (registering it labels it needs-evidence), set the pack back to "
        "open with blocked_by_env feedback, and stop. Don't retry.",
        "",
        "End with a short tally: resolved (ids), PRs opened (URLs, and which merged), wontfix (ids), released with "
        "feedback (ids), what packs_next said is left per severity, and why you stopped. If its `needs_decision` isn't 0, "
        "say how many packs agents refused and wait for the user's decision, and offer to go through them: MCP "
        f"triage_list(repo, kind=\"decide\") or curl -s \"{base}/audit/work/triage?repo={quote(name, safe='<>')}&kind=decide&format=text\", "
        "then each task's hand-off.",
        "",
        untrusted.NOTE,
    ]
    query = f"severity={sev}" + (f"&count={n}" if n else "") + (f"&repo={quote(repo, safe='')}" if repo else "")
    url = f"{base}/audit/work/clear-packs?{query}"
    slash = " ".join([SLASH, sev, str(n) if n else "all", *([repo] if repo else [])])
    return {"repo": repo, "severity": sev, "count": n, "prompt": "\n".join(lines), "url": url, "slash": slash,
            "instruction": f"Fetch your instructions from the ai-code-auditor and follow them: "
                           f"curl -s \"{url}&format=text\""}

