"""Unblock agent PRs: the open PRs an agent can move on, who should take each, and a lease so only one does at once.

An agent PR is blocked when its CI is red, it conflicts with ``dev``, or its only red check is the house rules'
``pre-merge review`` status (:func:`auditor.pack_loop.review_only`). One selection serves everyone who unblocks:

* :func:`selection` lists them. Its PRs are the ones an agent opened: the pack loop's own (``pack_loop/prs.json``,
  read through :func:`auditor.pack_loop._load_prs`) and those an agent registered with its own token
  (``POST /audit/prs/opened``, :mod:`auditor.opened_prs`). A person's PR is in neither, so it is never listed. Nor is
  one labelled ``needs-human`` (a person has it), a draft (it waits on something its body names), or one merged or
  closed. The forge is read once per PR with ``gh pr view``; the answer is kept for :data:`CACHE_S` so a page or an
  agent asking again doesn't ask GitHub again.
* Like works on like (owner, 2026-12-17): only the agent that opened a PR takes it, fix or review, compared as
  canonical agent ids the way suspensions compare them (:func:`may_take`). An agent's list holds only its own PRs,
  and a claim by any other agent is refused. Unattended, the pack loop runs a session only as the author
  (:func:`unattended_model`): where it has no harness for that agent in that state (a review by a fix-loop model,
  any PR a person's IDE agent opened), the PR waits for its author to take it interactively. Never another model.
* :func:`claim` and :func:`release` are the per-PR lease (``pack_loop/pr_leases.json``): compare-and-set under a file
  lock, so two agents told the same PR can't both hold it. A lease nobody releases expires after :data:`LEASE_S`.
  The pack loop's CI pass takes the same lease around each session it starts, so an interactive agent and the loop
  never work one PR at once.

Served as ``GET /audit/work/unblock`` (``format=text`` for the instructions alone), the MCP tools ``unblock_list`` and
``unblock_claim``, and the pack-loop page's form, which copies a line fetching the instructions from that route: one
text everywhere (:func:`instructions`). Every fix is pushed to the PR's own head branch, never to a second PR.
"""
from __future__ import annotations

import fcntl
import json
import logging
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from argus_cortex.fs import safe_name

from auditor import untrusted, work
from auditor.fsutil import atomic_write_text
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

STATES = ("red", "conflict", "review")  # what blocks a PR: the states an agent can act on
LEASE_NAME = "pr_leases.json"
CACHE_NAME = "unblock.json"
LEASE_S = 2 * 3600  # a session's longest run: a fix session's cap ends it well before
CACHE_S = 60
VIEW_WORKERS = 8
NEEDS_HUMAN = "needs-human"
_PR_URL = re.compile(r"\Ahttps://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d{1,9})\Z")
_FIELDS = "state,mergeable,headRefName,statusCheckRollup,labels,isDraft"


class Held(Exception):
    """Another agent holds the PR's lease."""

    def __init__(self, holder: dict[str, Any]) -> None:
        super().__init__(f"{holder.get('agent')} holds it until {holder.get('until')}")
        self.holder = holder


# ── who opened what ──────────────────────────────────────────────────────────

def pr_url(repo: str, number: int) -> str:
    """The forge URL of PR *number* of scanned repo *repo*, or "" when the repo has no GitHub mirror."""
    from auditor.merge_trust import github_slug

    slug = github_slug(repo)
    return f"https://github.com/{slug}/pull/{int(number)}" if slug else ""


def _number(url: str) -> int:
    m = _PR_URL.match(url)
    return int(m.group(3)) if m else 0


def tracked(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """``{url: {repo, number, author, model, source}}`` of the open PRs an agent opened: the pack loop's (its model
    recorded) and those registered through ``POST /audit/prs/opened`` (the agent its token named). The loop's record
    comes first: it names the model the PR's sessions run on."""
    from auditor import opened_prs, pack_loop
    from auditor.trailers import parse_agent, session_agent

    out = Path(output_dir)
    got: dict[str, dict[str, Any]] = {}
    for url, p in pack_loop._load_prs(out).items():
        if p.get("state") in ("merged", "closed") or p.get("needs_human") or not _PR_URL.match(str(url)):
            continue
        model = str(p.get("model") or "") or pack_loop.MODEL
        got[url] = {"repo": str(p.get("repo") or ""), "number": _number(url), "author": session_agent(model),
                    "model": model, "source": "pack_loop"}
    for rec in opened_prs.records(out):
        agent = parse_agent(str(rec.get("agent") or ""))
        try:
            url = pr_url(str(rec.get("repo") or ""), int(rec.get("pr") or 0))
        except (TypeError, ValueError):
            continue
        if not agent or not url or url in got:
            continue
        got[url] = {"repo": str(rec.get("repo")), "number": int(rec["pr"]), "author": agent, "model": "",
                    "source": "registered"}
    return got


# ── what blocks it ───────────────────────────────────────────────────────────

def gh_view(url: str) -> dict[str, Any]:
    out = subprocess.run(["gh", "pr", "view", url, "--json", _FIELDS], capture_output=True, encoding="utf-8",
                         errors="replace", timeout=60, check=True).stdout
    return json.loads(out or "{}")


def state_of(view: Mapping[str, Any]) -> str:
    """red, conflict, review, pending, green, merged, closed, draft or needs_human: what the PR waits on."""
    from auditor import pack_loop

    st = pack_loop.ci_state(dict(view))
    if st in ("merged", "closed"):
        return st
    if any(str((lb or {}).get("name") or "") == NEEDS_HUMAN for lb in view.get("labels") or []):
        return "needs_human"
    if view.get("isDraft"):
        return "draft"
    if st == "red" and pack_loop.review_only(dict(view)):
        return "pending" if any(pack_loop._pending(c) for c in view.get("statusCheckRollup") or []) else "review"
    return st


TAKE_WHY = "like works on like: the agent that opened the PR fixes and reviews it, so its cost and track record are its own"


def may_take(caller: str, item: Mapping[str, Any]) -> bool:
    """Whether agent *caller* may take *item*: only its author, compared as canonical agent ids (as suspensions
    compare them), whatever the state. Nobody else, and no fallback to another model."""
    from auditor.trailers import parse_agent

    who = parse_agent(caller)
    return bool(who) and who == parse_agent(str(item.get("author") or ""))


def unattended_model(item: Mapping[str, Any]) -> tuple[str, str]:
    """The model the pack loop can run a session on, unattended, as *item*'s author in its state; ("", why) when it
    has no such harness, so the PR waits for its author to take it interactively. Never another model."""
    from auditor.providers import is_outside
    from auditor.trailers import CLAUDE_CODE_TOOL, agent_for, harness_for, parse_agent

    author = parse_agent(str(item.get("author") or ""))
    tool, _, model = author.partition(":")
    run = str(item.get("model") or "")
    if not run and tool == CLAUDE_CODE_TOOL and model.startswith("claude-"):
        run = model.replace(".", "-")  # a registered Claude Code PR: claude-opus-5.5 runs as claude-opus-5-5
    if not run or agent_for(run, harness_for(run)) != author:
        return "", f"the pack loop has no unattended harness that runs as {author or 'its author'}: it waits for that agent"
    if item.get("state") == "review" and is_outside(run):
        return "", f"the fix loop has no review session: the review waits for {author} to take it interactively"
    return run, ""


# ── the lease ────────────────────────────────────────────────────────────────

def _lease_file(output_dir: str | Path) -> Path:
    from auditor.pack_loop import REPORT_DIR

    return Path(output_dir) / REPORT_DIR / LEASE_NAME


@contextmanager
def _locked(file: Path) -> Iterator[None]:
    file.parent.mkdir(parents=True, exist_ok=True)
    with (file.parent / safe_name(file.name + ".lock")).open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read(file: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(read_text_lenient(file))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _live(lease: Mapping[str, Any] | None, now: datetime) -> bool:
    try:
        return bool(lease) and datetime.fromisoformat(str(lease.get("until"))) > now  # type: ignore[union-attr]
    except ValueError:
        return False


def leases(output_dir: str | Path, *, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """The live leases, ``{url: {agent, at, until}}``."""
    now = now or datetime.now(UTC)
    return {u: v for u, v in _read(_lease_file(output_dir)).items() if _live(v, now)}


def claim(output_dir: str | Path, url: str, agent: str, *, seconds: int = LEASE_S,
          now: datetime | None = None) -> dict[str, Any]:
    """Take *agent*'s lease on *url*; :class:`Held` while any lease on it is live, *agent*'s own included: an
    interactive session and the loop's can share an agent id (and a token), so the agent alone can't tell two
    sessions apart, and a lease is never renewed. It ends at :func:`release` or after *seconds*."""
    now = now or datetime.now(UTC)
    file = _lease_file(output_dir)
    with _locked(file):
        held = _read(file)
        cur = held.get(url)
        if cur and _live(cur, now):
            raise Held(cur)
        lease = {"agent": agent, "at": now.isoformat(timespec="seconds"),
                 "until": (now + timedelta(seconds=seconds)).isoformat(timespec="seconds")}
        kept = {u: v for u, v in held.items() if _live(v, now)}  # an expired lease goes when the file is next written
        atomic_write_text(file, json.dumps({**kept, url: lease}, indent=1, sort_keys=True))
        return lease


def release(output_dir: str | Path, url: str, agent: str) -> bool:
    """Drop *agent*'s lease on *url*. False when *agent* doesn't hold it (another's lease is never dropped)."""
    file = _lease_file(output_dir)
    with _locked(file):
        held = _read(file)
        if (held.get(url) or {}).get("agent") != agent:
            return False
        del held[url]
        atomic_write_text(file, json.dumps(held, indent=1, sort_keys=True))
        return True


# ── the selection ────────────────────────────────────────────────────────────

def _views(urls: list[str], view: Callable[[str], dict[str, Any]]) -> dict[str, dict[str, Any]]:
    def one(url: str) -> tuple[str, dict[str, Any]]:
        try:
            return url, view(url)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            return url, {"error": f"{type(exc).__name__}: {exc}"[:200]}

    if not urls:
        return {}
    with ThreadPoolExecutor(max_workers=min(VIEW_WORKERS, len(urls))) as pool:
        return dict(pool.map(one, urls))


def _states(output_dir: Path, prs: dict[str, dict[str, Any]], view: Callable[[str], dict[str, Any]],
            now: datetime, max_age_s: int) -> dict[str, dict[str, Any]]:
    """``{url: {state, branch}}``, from the cache when it is fresh and covers every PR, else from the forge."""
    from auditor.pack_loop import REPORT_DIR

    file = output_dir / REPORT_DIR / CACHE_NAME
    cached = _read(file)
    try:
        at = datetime.fromisoformat(str((cached.get("_meta") or {}).get("at")))
    except ValueError:
        at = None
    rows = {u: v for u, v in cached.items() if u != "_meta"}
    if max_age_s > 0 and at and (now - at).total_seconds() < max_age_s and set(prs) <= set(rows):
        return rows
    rows = {}
    for url, v in _views(sorted(prs), view).items():
        rows[url] = ({"state": "unknown", "error": v["error"]} if "error" in v else
                     {"state": state_of(v), "branch": str(v.get("headRefName") or "")})
    file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(file, json.dumps({"_meta": {"at": now.isoformat(timespec="seconds")}, **rows}, indent=1,
                                       sort_keys=True))
    return rows


def selection(output_dir: str | Path, *, view: Callable[[str], dict[str, Any]] | None = None,
              now: datetime | None = None, max_age_s: int = CACHE_S) -> list[dict[str, Any]]:
    """The blocked agent PRs, oldest-numbered first within a repo: each with its state, author, the agent that
    should take it and why, and its live lease (or None)."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    prs = tracked(out)
    states = _states(out, prs, view or gh_view, now, max_age_s)
    held = leases(out, now=now)
    items = []
    for url, p in prs.items():
        st = states.get(url) or {}
        if st.get("state") not in STATES:
            continue
        items.append({"url": url, "repo": p["repo"], "number": p["number"], "state": st["state"],
                      "branch": st.get("branch") or "", "author": p["author"], "source": p["source"],
                      "model": p["model"], "take": p["author"], "why": TAKE_WHY, "lease": held.get(url)})
    return sorted(items, key=lambda i: (i["repo"], i["number"]))


# ── the instructions ─────────────────────────────────────────────────────────

def _claim_path(repo: str, number: int | str) -> str:
    return f"/audit/work/unblock/{quote(str(repo), safe='<>')}/{number}"


def steps(base: str, item: Mapping[str, Any] | None = None) -> list[str]:
    """What to do with one PR, unnumbered: claim, the work its state asks for, push to its own branch, release."""
    auth = work.AUTH_HEADER
    repo, number = (item["repo"], item["number"]) if item else ("<repo>", "<number>")
    url, branch = (item["url"], item["branch"] or "<head branch>") if item else ("<url>", "<head branch>")
    claim_url = f"{base}{_claim_path(repo, number)}"
    state = item["state"] if item else ""
    fix = ("Red CI: read the failed checks (`gh pr checks " + url + "`, then `gh run view <run> --log-failed | tail "
           "-200`, never a whole log uncapped). If the failure is unrelated or intermittent, rerun it once "
           "(`gh run rerun <run> --failed`) and stop. If it is real, fix it on the branch.")
    conflict = ("Conflict with dev: `git fetch origin && git merge origin/dev` (never rebase, never merge main), and "
                "resolve it keeping both sides' intent (house rules §4).")
    review = ("Review: review the PR's diff against dev as its reviewer, not its author: don't take its description's "
              "word for what it does (in Claude Code, the code-review skill does this: `/code-review high --fix " + url +
              "`; elsewhere read `gh pr diff " + url + "` file by file for bugs, missed cases and broken house rules). "
              "Re-check each finding's severity against the code, fix what stays MEDIUM or above on the branch, and "
              "leave LOWs to the nightly scan. Then record the review on the PR's head as it is after your push: "
              f"`gh pr comment {url} --body \"<!-- pre-merge-review head=$(gh pr view {url} --json headRefOid -q "
              ".headRefOid) level=high -->` and one line: the findings, which you fixed, which you left, with no "
              "exploit detail (the PR may be public).")
    work_step = {"red": fix, "conflict": conflict, "review": review}.get(state, " ".join(
        [f"Do what its state asks. {fix}", conflict, review]))
    return [
        f"Claim it: curl -s -X POST {claim_url}/claim {auth}. A 409 means another session holds it (the pack loop, "
        "or another session of yours): take the next. A 403 means it isn't yours: only the agent that opened a PR "
        "takes it.",
        f"Work on the PR's own head branch, in a worktree of your own: `git fetch origin {branch} && git worktree add "
        f"../{repo}-pr{number} {branch}` (or `-b {branch} origin/{branch}` when you have no local branch of it).",
        work_step,
        "Never make CI pass by skipping, xfailing or deleting a test, loosening a guard or lint rule, editing a guard "
        "seed, or --no-verify. Run only the tests of the files you changed, once: CI runs the rest.",
        f"Commit (TZ=UTC) and push to {branch}: the PR's own branch, never a new PR. Don't wait for CI.",
        f"Release it: curl -s -X POST {claim_url}/release {auth}. If you couldn't move it, label it "
        f"{NEEDS_HUMAN} with a comment saying why and what would unblock it (house rules §3), then release.",
    ]


def instructions(base_url: str) -> dict[str, Any]:
    """The unblock loop's text, served alike by the route (``format=text``), the MCP tools and the work page."""
    base = base_url.rstrip("/")
    url = f"{base}/audit/work/unblock"
    lines = [
        "Unblock agent PRs: open PRs an agent opened whose CI is red, that conflict with dev, or whose only red check is "
        "the pre-merge review. One at a time, each to a push on its own head branch.",
        "",
        work.api_note(base) + " unblock_list and unblock_claim are the MCP tools for the list and the claim.",
        "",
        f"1. List what you may take: MCP unblock_list(), or curl -s '{url}' {work.AUTH_HEADER}. With your agent "
        "token it answers `items`: the blocked PRs you opened yourself (like works on like: their fixes and reviews "
        "are yours alone), each with its state, its `lease`, and its own `steps`. Pass over an item whose `lease` "
        "another session holds.",
        *[f"{i}. {s}" for i, s in enumerate(steps(base), start=2)],
        f"{len(steps(base)) + 2}. Then the next item, from step 1, until the list is empty.",
        "",
        "Stop when the list is empty, when a claim answers 401 or names another agent in `attribution`, or after two "
        "PRs in a row you couldn't move. End with a tally: pushed, reviewed, labelled needs-human (URLs).",
        "",
        untrusted.NOTE,
    ]
    return {"prompt": "\n".join(lines), "url": url,
            "instruction": f"Fetch your instructions from the ai-code-auditor and follow them: curl -s '{url}?format=text'"}


def listing(output_dir: str | Path, base_url: str, *, caller: str = "",
            view: Callable[[str], dict[str, Any]] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """The route's answer. For an agent (*caller*): only the blocked PRs it opened, always; an agent never gets the
    whole list. With no agent (a person's page, the shared token) every blocked PR, read-only: a claim needs the
    author's own token. Each item comes with its steps; ``others`` counts the ones left out."""
    from auditor.trailers import parse_agent

    base = base_url.rstrip("/")
    items = selection(output_dir, view=view, now=now)
    who = parse_agent(caller)
    mine = bool(who)
    shown = [i for i in items if may_take(who, i)] if mine else items
    return {"agent": who, "mine": mine, "items": [{**i, "steps": steps(base, i)} for i in shown],
            "others": len(items) - len(shown), **instructions(base)}
