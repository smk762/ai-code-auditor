"""What each merged PR cost: the tokens and dollars of the sessions that worked on it, from every record (#1612).

Two records hold sessions, and this joins both to PRs. It writes to neither, and nothing that ranks, gates or caps
reads it.

- **Interactive** sessions: the store :mod:`auditor.session_usage` keeps. Its subagents are already in their session's
  rows, and a message a resumed or forked session copied is counted once there.
- **Loop** sessions: the pack loop's and CI pass's run logs, with the spend ledger's rows joined by session id (a row
  from before ids: by its pack and time). A session either of these names is left out of the interactive side, so one
  recorded by both counts once.

**Two amounts, never added.** ``usd`` is billed: the ledger's figure, or the run log's own for an API-billed session the
ledger lacks. ``est_usd`` is an estimate at API list prices, for interactive and plan-billed sessions: no money was
charged for them, and no cap may count it.

**Which PRs a session worked on.** A loop session: the PR its run log names. An interactive one: the PRs it created (one
it only linked may just have been read), less any GitHub says was made when the session wasn't running
(:data:`SLACK`): that credit came from other text in a command's output.

**A session with several PRs** is split evenly over all of them, merged or not (:func:`split`): nothing recorded says
which part went where. What a PR gets that way is also shown apart (``shared_usd``, ``shared_est_usd``), so a figure that
is mostly a split can be told from one that was measured.

**What no PR gets** is ``unmatched``, by reason (:data:`REASONS`), never spread over the others. The report's parts add
up: merged + open + closed + unknown PRs + unmatched = total.

**Names.** The interactive store holds this host's sessions in any repo, and the route has no login. So only PRs of the
enabled repos in ``config/ecosystem.yaml`` are named (:func:`covered_repos`); every other repo's are one line,
``outside``, with a count and amounts (:func:`hide_outside`). The totals count both. Only the CLI's ``--all-repos`` names
them, and nothing stores that report.

The window picks usage, not PRs: an interactive session by the UTC day of each answer, a loop session by its start, any
other call by its time. The store knows days, not hours, so a window is whole UTC days and any other bound is refused:
two windows that meet never share usage. A PR shows what was spent on it in the window. Not covered, and never shown as zero: other tools
and other hosts (``merged_without_usage`` counts the merged PRs no record has usage for).

When a PR was made and merged comes from ``pr_facts.json``, which :func:`refresh_facts` reads from GitHub in the nightly
step; the report itself asks GitHub nothing. A PR not in it is ``unknown``, not unmerged.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

from auditor import action_record, pr_sizes, session_usage
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME, FACTS_NAME = "pr_usage.json", "pr_facts.json"
WINDOW_DAYS = 30
SLACK = timedelta(hours=1)  # a session's last answer comes before its last command ends
LIST_MARGIN = timedelta(days=14)  # PRs are listed back to this long before the window
MAX_SINGLE = 200  # older PRs read one by one in a refresh
TOKENS = ("input", "output", "cache_write", "cache_read")
INTERACTIVE, LOOP, OTHER = "interactive", "loop", "other"
STATES = ("merged", "open", "closed", "unknown")
OUTSIDE = "repos outside the auditor"
REASONS = {
    "no_pr": "the session made no PR (a loop session: a verdict, a hand-back or a failure)",
    "only_linked": "the session only linked PRs it did not create: a review, a fix or just a look",
    "made_elsewhere": "every PR credited to the session was made when it was not running",
    "not_logged": "charged as a loop session, but in no run log",
    "server_job": "scans, wiki, evals and the server's other calls, which work on no PR",
}
RULE = ("A session that worked on several PRs is split evenly over all of them, merged or not; shared_usd and "
        "shared_est_usd are the part of a PR's figures that came from such a split.")


@dataclass
class Usage:
    """Tokens and the two amounts. Never one sum of the amounts."""
    tokens: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TOKENS, 0))
    usd: float = 0.0
    est_usd: float = 0.0

    def add(self, other: Usage) -> None:
        for k in TOKENS:
            self.tokens[k] += other.tokens[k]
        self.usd += other.usd
        self.est_usd += other.est_usd

    def __bool__(self) -> bool:
        return bool(self.usd or self.est_usd or any(self.tokens.values()))

    def as_dict(self) -> dict[str, Any]:
        return {"tokens": dict(self.tokens), "usd": round(self.usd, 6), "est_usd": round(self.est_usd, 6)}


@dataclass
class Session:
    source: str
    used: Usage = field(default_factory=Usage)
    prs: set[str] = field(default_factory=set)
    reason: str = "no_pr"  # why it has no PR, when it has none


def split(used: Usage, n: int) -> list[Usage]:
    """*used* in *n* even parts that add up to it (tokens are whole, so the first parts take what is left over)."""
    return [Usage({k: v // n + (i < v % n) for k, v in used.tokens.items()}, used.usd / n, used.est_usd / n)
            for i in range(n)]


# ── the two records ──────────────────────────────────────────────────────────

def interactive(path: Path, facts: Mapping[str, Mapping[str, Any]], *, since: datetime, until: datetime,
                own: Iterable[str]) -> tuple[list[Session], dict[str, Any]]:
    """The store's sessions with usage in the window, less those in *own*, and what was found on the way. Raises
    sqlite3.Error or OSError when the store is there and can't be read."""
    about: dict[str, Any] = {"first_day": None, "in_both_records": 0, "credits_refused": 0, "unpriced_models": []}
    first, last = since.date().isoformat(), (until - timedelta(microseconds=1)).date().isoformat()
    own = set(own)
    got: dict[str, Session] = {}
    unpriced: set[str] = set()
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as conn:
        conn.execute("BEGIN")  # one view of the store, should a collection be running
        about["first_day"] = conn.execute("SELECT MIN(day) FROM usage").fetchone()[0]
        for sid, model, est, *tokens in conn.execute(
                f"SELECT session, model, est_usd, {', '.join(TOKENS)} FROM usage WHERE day BETWEEN ? AND ?", (first, last)):
            s = got.setdefault(sid, Session(INTERACTIVE))
            s.used.add(Usage(dict(zip(TOKENS, tokens, strict=True)), est_usd=est or 0.0))
            if est is None:
                unpriced.add(model)
        both = got.keys() & own
        for sid in both:
            del got[sid]
        spans = {sid: (_at(a), _at(b)) for sid, a, b in conn.execute("SELECT session, first_at, last_at FROM session")}
        for sid, repo, number, created in conn.execute("SELECT session, repo, number, created FROM session_pr"):
            if sid not in got:
                continue
            s = got[sid]
            url = f"https://github.com/{repo}/pull/{number}"
            if not created:
                s.reason = "only_linked" if s.reason == "no_pr" else s.reason
            elif _ran_when_made(spans.get(sid), facts.get(url)):
                s.prs.add(url)
            else:
                about["credits_refused"] += 1
                s.reason = "made_elsewhere"
    about["in_both_records"], about["unpriced_models"] = len(both), sorted(unpriced)
    return list(got.values()), about


def _at(value: Any) -> datetime:
    at = action_record._ts(value)
    if at is None:
        raise ValueError(f"not a time: {value!r}")
    return at


def _ran_when_made(span: tuple[datetime, datetime] | None, fact: Mapping[str, Any] | None) -> bool:
    """Whether the session was running when the PR was made; True where GitHub's time isn't known."""
    made = action_record._ts((fact or {}).get("created_at"))
    return made is None or span is None or span[0] - SLACK <= made <= span[1] + SLACK


@dataclass
class _Run:
    """One loop session's run log line, and the ledger's rows for it."""
    row: Mapping[str, Any]
    url: str
    start: datetime
    end: datetime
    pack: str
    sid: str
    charged: Usage | None = None


def _charge(led: Mapping[str, Any]) -> Usage:
    return Usage({"input": int(led.get("input_tokens") or 0), "output": int(led.get("output_tokens") or 0),
                  "cache_write": int(led.get("cache_write") or 0), "cache_read": int(led.get("cache_read") or 0)},
                 usd=float(led.get("cost_usd") or 0.0))


def loop(loop_runs: Iterable[Mapping[str, Any]], ci_runs: Iterable[Mapping[str, Any]],
         ledger: Iterable[Mapping[str, Any]], *, since: datetime, until: datetime) -> list[Session]:
    """The pack loop's and CI pass's sessions, then the ledger's rows no session has. *ledger* reaches a day past the
    window on both sides: a session is counted whole, by its start."""
    runs: list[_Run] = []
    by_sid: dict[str, _Run] = {}
    for row, url in [*((r, r.get("pr_url")) for r in loop_runs if not r.get("preflight")),
                     *((r, r.get("url")) for r in ci_runs)]:
        start = action_record._ts(row.get("started_at"))
        if start is None:
            continue
        end = action_record._ts(row.get("ended_at")) or start + timedelta(seconds=float(row.get("duration_s") or 0))
        sid = str(row.get("session_id") or "")
        run = _Run(row, str(url or ""), start, end, str((row.get("pick") or {}).get("id") or row.get("pack_id") or ""), sid)
        if sid and sid in by_sid:  # one session logged twice: its cost is once in the ledger
            by_sid[sid].url = by_sid[sid].url or run.url
            continue
        runs.append(run)
        if sid:
            by_sid[sid] = run
    out: list[Session] = []
    loose: dict[str, Session] = {}
    for led in ledger:
        at, lane, key = action_record._ts(led.get("ts")), str(led.get("lane") or ""), led.get("request_key")
        if at is None:
            continue
        reason, sid = "server_job", ""
        if lane in action_record.SESSION_LANES:
            reason, sid = "not_logged", action_record._ledger_key_sid(key)
            pack = action_record._note_pack(str(led.get("note") or ""))[1]
            # by pack and time where either side lacks the id, never onto a session logged under another one
            hit = by_sid.get(sid) or next(
                (r for r in runs if pack and r.pack == pack and not (sid and r.sid)
                 and r.start <= at <= r.end + action_record.SESSION_SLACK), None)
            if hit is not None:
                hit.charged = hit.charged or Usage()
                hit.charged.add(_charge(led))
                continue
        if since <= at < until:
            source = LOOP if reason == "not_logged" else OTHER
            # a server job's calls are one entry a lane, not a session each
            loose.setdefault(sid or f"{reason}:{lane}", Session(source, reason=reason)).used.add(_charge(led))
    for run in runs:
        if not since <= run.start < until:
            continue
        used = run.charged
        if used is None:
            t = run.row.get("tokens") if isinstance(run.row.get("tokens"), dict) else {}
            used = Usage({k: int((t or {}).get(name) or 0) for k, name in zip(
                TOKENS, ("in", "out", "cache_write", "cache_read"), strict=True)})
            cost = float(run.row.get("cost_usd") or 0.0)
            if str(run.row.get("billing") or "api") == "api":
                used.usd = cost
            else:
                used.est_usd = cost
        if used:  # one turned away before it used anything did nothing to its PR
            out.append(Session(LOOP, used, {run.url} if pr_sizes.parse_url(run.url) else set()))
    return [*out, *loose.values()]


# ── the join ─────────────────────────────────────────────────────────────────

@dataclass
class _Pr:
    used: Usage = field(default_factory=Usage)
    shared: Usage = field(default_factory=Usage)
    sources: dict[str, Usage] = field(default_factory=lambda: defaultdict(Usage))
    sessions: int = 0
    shared_sessions: int = 0


def join(sessions: Iterable[Session], facts: Mapping[str, Mapping[str, Any]], *, since: datetime, until: datetime
         ) -> dict[str, Any]:
    """Every session's usage on its PRs, or in ``unmatched``."""
    prs: dict[str, _Pr] = defaultdict(_Pr)
    total, matched, left = Usage(), Usage(), Usage()
    by_reason: dict[tuple[str, str], Usage] = defaultdict(Usage)
    n: Counter[Any] = Counter()
    for s in sessions:
        total.add(s.used)
        n["all"] += s.source != OTHER
        if not s.prs:
            left.add(s.used)
            by_reason[s.reason, s.source].add(s.used)
            n[s.reason, s.source] += 1
            continue
        matched.add(s.used)
        n["matched"] += 1
        n["shared"] += len(s.prs) > 1
        for url, part in zip(sorted(s.prs), split(s.used, len(s.prs)), strict=True):
            pr = prs[url]
            pr.used.add(part)
            pr.sources[s.source].add(part)
            pr.sessions += 1
            if len(s.prs) > 1:
                pr.shared.add(part)
                pr.shared_sessions += 1

    states: dict[str, tuple[Usage, Usage]] = {k: (Usage(), Usage()) for k in STATES}
    rows = []
    for url, pr in prs.items():
        fact = facts.get(url) or {}
        state = str(fact.get("state") or "unknown")
        states[state][0].add(pr.used)
        states[state][1].add(pr.shared)
        n[state] += 1
        rows.append({"url": url, "state": state, "base": fact.get("base"), "created_at": fact.get("created_at"),
                     "merged_at": fact.get("merged_at"), **pr.used.as_dict(), "shared_usd": round(pr.shared.usd, 6),
                     "shared_est_usd": round(pr.shared.est_usd, 6), "sessions": pr.sessions,
                     "shared_sessions": pr.shared_sessions,
                     "sources": {k: pr.sources[k].as_dict() for k in sorted(pr.sources)}})
    rows.sort(key=lambda r: (-(r["usd"] + r["est_usd"]), r["url"]))  # an order only: the sum is shown nowhere
    merged = states["merged"][0]
    count = n["merged"]
    # Rows above tolerate a missing merged_at. A merged fact with no time, or one that will not parse, is not in the
    # window: indexing it and parsing it here used to fail the whole report.
    in_window = []
    for u, f in facts.items():
        if f.get("state") != "merged":
            continue
        at = action_record._ts(f.get("merged_at"))
        if at is not None and since <= at < until:
            in_window.append(u)
    return {
        "total": {"sessions": n["all"], **total.as_dict()},
        "matched": {"sessions": n["matched"], "shared_sessions": n["shared"], **matched.as_dict()},
        "by_state": [{"state": k, "prs": n[k], **used.as_dict(), "shared_usd": round(shared.usd, 6),
                      "shared_est_usd": round(shared.est_usd, 6)} for k, (used, shared) in states.items()],
        "per_merged_pr": {"prs": count, "usd": round(merged.usd / count, 6), "est_usd": round(merged.est_usd / count, 6),
                          "tokens": {k: round(v / count) for k, v in merged.tokens.items()}} if count else None,
        "unmatched": {"sessions": n["all"] - n["matched"], **left.as_dict(), "reasons": [
            {"reason": r, "source": src, "why": REASONS[r], "sessions": None if src == OTHER else n[r, src],
             **used.as_dict()}
            for (r, src), used in sorted(by_reason.items(), key=lambda x: -(x[1].usd + x[1].est_usd))]},
        "merged_in_window": len(in_window), "merged_without_usage": sum(u not in prs for u in in_window),
        "prs": rows,
    }


def covered_repos() -> set[str]:
    """``owner/name``, lower case, of each enabled repo in the ecosystem config. The owner is the mirror config's: a
    fork or another owner's repo of the same name isn't covered. Empty, so nothing is named, when either can't be read."""
    from auditor.config import CONFIG_ERRORS, load_ecosystem_config
    from auditor.merge_poll import list_poll_targets

    try:
        enabled = {r.name for r in load_ecosystem_config().repos}
        return {slug.lower() for name, slug in list_poll_targets() if name in enabled}
    except CONFIG_ERRORS as exc:
        logger.warning("pr usage: no repo is named, the repo config can't be read: %s", type(exc).__name__)
        return set()


def hide_outside(rep: dict[str, Any], covered: set[str]) -> dict[str, Any]:
    """*rep* with the PRs and problems of every repo not in *covered* folded into ``outside`` and one nameless problem.
    Doing it again changes nothing, unless a repo has left *covered* since."""
    named, used, shared = [], Usage(), Usage()
    old = rep.get("outside") or {"prs": 0, **Usage().as_dict(), "shared_usd": 0.0, "shared_est_usd": 0.0}
    count = old["prs"]
    for p in [old, *rep["prs"]]:
        if p is not old:
            slug = pr_sizes.parse_url(p["url"])
            if slug and slug[0].lower() in covered:
                named.append(p)
                continue
            count += 1
        used.add(Usage(p["tokens"], p["usd"], p["est_usd"]))
        shared.add(Usage(usd=p["shared_usd"], est_usd=p["shared_est_usd"]))
    problems = rep["records"]["facts_problems"]
    kept = [p for p in problems if (p["repo"] or "").lower() in covered]
    if hidden := sum(p["count"] for p in problems if p not in kept):
        kept.append({"repo": None, "problem": "not read", "count": hidden})
    return {**rep, "records": {**rep["records"], "facts_problems": kept}, "prs": named,
            "outside": {"label": OUTSIDE, "prs": count, **used.as_dict(), "shared_usd": round(shared.usd, 6),
                        "shared_est_usd": round(shared.est_usd, 6)}}


def _whole_days(at: datetime) -> datetime:
    at = at.astimezone(UTC)
    if at.time() != time():
        raise ValueError(f"{at.isoformat()}: the window is whole UTC days, so give a date: interactive usage is kept by day")
    return at


def report(output_dir: str | Path | None = None, *, since: datetime | None = None, until: datetime | None = None,
           store: str | Path | None = None, ledger_path: str | Path | None = None, all_repos: bool = False
           ) -> dict[str, Any]:
    """The join over ``[since, until)``, whole UTC days (default: the last :data:`WINDOW_DAYS` and today). Raises
    ValueError for any other bound. *all_repos* names every repo: for a person at the CLI, never for a stored or served
    report. Read-only. A record that can't be read is named in ``records``, never taken for no usage."""
    from auditor import agent_usage

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    day = timedelta(days=1)
    today = datetime.combine(datetime.now(UTC).date(), time(), UTC)
    since = _whole_days(since or (until or today) - timedelta(days=WINDOW_DAYS))
    until = _whole_days(until or today + day)
    if since >= until:
        raise ValueError("--since is not before --until")
    known = load_facts(out)
    facts = known["prs"]
    loop_runs, ci_runs = agent_usage.load_loop_runs(out), action_record.load_ci_runs(out)
    ledger = action_record.load_ledger(since - day, until + day, ledger_path)
    db = session_usage.store_path(store)
    state = "read"
    people: list[Session] = []
    about: dict[str, Any] = {}
    try:
        if db.is_file():
            own = session_usage.own_sessions(out, ledger_path)
            people, about = interactive(db, facts, since=since, until=until, own=own)
        else:
            state = "missing"
    except (sqlite3.Error, OSError, ValueError, session_usage.CollectError) as exc:
        logger.warning("pr usage: interactive sessions left out: %s", exc)
        state = "unreadable"
    joined = join([*people, *loop(loop_runs, ci_runs, ledger or [], since=since, until=until)], facts, since=since,
                  until=until)
    rep = {"since": since.isoformat(timespec="seconds"), "until": until.isoformat(timespec="seconds"), "rule": RULE,
            "records": {"interactive": state, "ledger": "unreadable" if ledger is None else "read",
                        "interactive_from": about.get("first_day"), "in_both_records": about.get("in_both_records", 0),
                        "credits_refused": about.get("credits_refused", 0),
                        "unpriced_models": about.get("unpriced_models", []),
                        "facts_at": known["at"], "facts_problems": known["problems"]},
           **joined}
    return hide_outside(rep, {p[0].lower() for r in joined["prs"] if (p := pr_sizes.parse_url(r["url"]))}
                        | {p["repo"].lower() for p in known["problems"]} if all_repos else covered_repos())


# ── when PRs were made and merged ────────────────────────────────────────────

def load_facts(output_dir: str | Path) -> dict[str, Any]:
    """``{"at", "problems", "prs": {url: {created_at, merged_at, state, base}}}``; empty when there is none."""
    try:
        data = json.loads((Path(output_dir) / FACTS_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("prs"), dict):
        return {"at": None, "problems": [], "prs": {}}
    return {"at": data.get("at"), "problems": data.get("problems") or [], "prs": data["prs"]}


def _problem(repo: str, exc: Exception) -> dict[str, Any]:
    """What went wrong with *repo*: GitHub's status or the error's type, never its text, which holds the path."""
    status = re.search(r": (\d{3}|unreachable)$", str(exc))
    return {"repo": repo, "problem": status[1] if status else type(exc).__name__, "count": 1}


def _fact(pr: Mapping[str, Any]) -> dict[str, Any]:
    merged = pr.get("merged_at")
    return {"created_at": str(pr["created_at"]), "merged_at": merged,
            "state": "merged" if merged else "closed" if pr.get("state") == "closed" else "open",
            "base": str((pr.get("base") or {}).get("ref") or "")}


def _named(out: Path, store: str | Path | None) -> set[str]:
    """Every PR a record names, whatever its age: its repo is one to list."""
    from auditor import agent_usage

    urls = set(pr_sizes.session_urls(agent_usage.load_loop_runs(out), action_record.load_ci_runs(out),
                                     since=datetime.min.replace(tzinfo=UTC)))
    db = session_usage.store_path(store)
    if db.is_file():
        with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as conn:
            urls |= {f"https://github.com/{r}/pull/{n}" for r, n in conn.execute(
                "SELECT repo, number FROM session_pr WHERE created = 1")}
    return urls


def refresh_facts(output_dir: str | Path, *, hub: Any = None, now: datetime | None = None,
                  store: str | Path | None = None) -> dict[str, Any]:
    """Read from GitHub when the PRs of every repo a record names were made and merged, and write :data:`FACTS_NAME`.
    A repo that can't be read keeps what was known of it and is named in ``problems``."""
    if hub is None:
        from auditor.merge_enforcement import GitHubReadHub

        hub = GitHubReadHub()
    get = pr_sizes._hub_get(hub)
    out, now = Path(output_dir), now or datetime.now(UTC)
    prs: dict[str, Any] = dict(load_facts(out)["prs"])
    cut = (now - timedelta(days=WINDOW_DAYS) - LIST_MARGIN).isoformat()[:19]
    named = _named(out, store)
    problems: list[dict[str, Any]] = []
    repo = ""
    listed: set[str] = set()
    try:
        for repo in sorted({p[0] for u in named if (p := pr_sizes.parse_url(u))}):
            try:
                for page in range(1, pr_sizes.CANDIDATE_PAGES + 1):
                    got = get(f"/repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&page={page}")
                    fresh = {f"https://github.com/{repo}/pull/{int(p['number'])}": _fact(p) for p in got}
                    prs.update(fresh)
                    listed |= fresh.keys()
                    if len(got) < 100 or min(f["created_at"][:19] for f in fresh.values()) < cut:
                        break
            except pr_sizes.Refused:
                raise
            except (LookupError, TypeError, ValueError) as exc:
                problems.append(_problem(repo, exc))
        broken = {p["repo"] for p in problems}
        # a broken repo's URLs are dropped before the budget is cut, or they would use up its slots
        older = [u for u in sorted(named - listed, key=lambda u: (pr_sizes.parse_url(u) or ("", 0))[1], reverse=True)
                 if (prs.get(u) or {}).get("state") not in ("merged", "closed")
                 and (pr_sizes.parse_url(u) or ("", 0))[0] not in broken]
        for url in older[:MAX_SINGLE]:
            repo, number = pr_sizes.parse_url(url) or ("", 0)
            if repo in broken:
                continue
            try:
                prs[url] = _fact(get(f"/repos/{repo}/pulls/{number}"))
            except pr_sizes.Refused:
                raise
            except (LookupError, TypeError, ValueError) as exc:
                problems.append(_problem(repo, exc))
    except pr_sizes.Refused as exc:  # every later read would fail the same way
        problems.append({**_problem(repo, exc), "problem": f"{_problem(repo, exc)['problem']}, stopped there"})
    atomic_write_text(out / FACTS_NAME, json.dumps(
        {"at": now.isoformat(timespec="seconds"), "problems": problems, "prs": prs}, sort_keys=True) + "\n",
        mode=0o600)
    return {"prs": len(prs), "read": len(listed), "problems": len(problems)}


# ── the stored report: what the API serves ───────────────────────────────────

def refresh(output_dir: str | Path, *, hub: Any = None) -> dict[str, Any]:
    """Refresh the facts, then write the default window's report for the API, with ``generated_at``."""
    out = Path(output_dir)
    facts = refresh_facts(out, hub=hub)
    rep = {"generated_at": datetime.now(UTC).isoformat(timespec="seconds"), **report(out)}
    atomic_write_text(out / REPORT_NAME, json.dumps(rep) + "\n", mode=0o600)
    return {"merged_prs": rep["by_state"][0]["prs"], "unmatched_sessions": rep["unmatched"]["sessions"], "facts": facts}


def refresh_quietly(output_dir: str | Path) -> dict[str, Any]:
    """Pipeline step: never fail the caller over a report. Not for an audit profile: the interactive store holds this
    host's sessions, whichever repo they worked in."""
    from auditor import profile

    if profile.active():
        return {"skipped": "an audit profile"}
    try:
        return refresh(output_dir)
    except Exception as exc:  # pipeline step: never fail the caller over a report
        logger.warning("pr usage refresh failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    """The stored report, or None when there is none (or it can't be read)."""
    try:
        data = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── text ─────────────────────────────────────────────────────────────────────

def _share(part: Mapping[str, Any], whole: Mapping[str, Any], key: str) -> str:
    return f"{part[key] / whole[key]:.0%}" if whole[key] else "-"


def lines(rep: Mapping[str, Any], top: int = 20) -> list[str]:
    """Plain text for ``ai-audit pr-usage``."""
    total, unmatched, rec = rep["total"], rep["unmatched"], rep["records"]

    def row(label: str, u: Mapping[str, Any]) -> str:
        n = "" if u.get("sessions") is None else f"{u['sessions']} sessions"
        return (f"  {label:34s} {n:>14s}  billed ${u['usd']:>9,.2f} ({_share(u, total, 'usd'):>4s})  list-price estimate "
                f"${u['est_usd']:>9,.2f} ({_share(u, total, 'est_usd'):>4s})  {sum(u['tokens'].values()):>15,} tokens")

    out = [f"Usage {rep['since'][:16]} to {rep['until'][:16]} UTC. Billed dollars and the list-price estimate are never "
           "added: the estimate is no bill.", row("all", total)]
    out += [row(f"{s['prs']} {s['state']} PRs", s) for s in rep["by_state"] if s["prs"]]
    out.append(row("no PR (unmatched)", unmatched))
    out += [row(f"  {r['source']}: {r['reason']}", r) for r in unmatched["reasons"]]
    if (away := rep["outside"])["prs"]:
        out.append(row(f"of these, {away['prs']} PRs of {OUTSIDE}", away) + "; --all-repos names them")
    if per := rep["per_merged_pr"]:
        out.append(f"Per merged PR with usage ({per['prs']}): ${per['usd']:,.2f} billed, ${per['est_usd']:,.2f} estimated, "
                   f"{sum(per['tokens'].values()):,} tokens")
    out.append(f"Merged in the window: {rep['merged_in_window']} known, {rep['merged_without_usage']} with no usage on "
               "record (another tool or host)")
    out.append(f"{rep['matched']['shared_sessions']} of {rep['matched']['sessions']} matched sessions worked on several "
               f"PRs. {rep['rule']}")
    for name in ("interactive", "ledger"):
        if rec[name] != "read":
            out.append(f"NOT COUNTED: the {name} record is {rec[name]}")
    if not rec["facts_at"]:
        out.append("No PR is known as merged: run with --refresh to read GitHub")
    out += [f"NOT READ {p['repo'] or OUTSIDE}: {p['problem']} ({p['count']})" for p in rec["facts_problems"]]
    out += [f"NO PRICE {m}: its tokens count, its estimate is missing" for m in rec["unpriced_models"]]
    out += [f"  {p['url']}  ${p['usd']:,.2f} billed, ${p['est_usd']:,.2f} estimated"
            f"{' (partly split)' if p['shared_sessions'] else ''}, {p['sessions']} sessions"
            for p in [p for p in rep["prs"] if p["state"] == "merged"][:top]]
    return out
