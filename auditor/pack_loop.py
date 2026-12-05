"""The pack loop: after the nightly scan, work the most severe packs an agent can resolve, one headless Claude Code
session per pack, and record what each one cost and achieved.

Selection (:func:`select`) is free: it reads the pack index, feedback and attempt history, and drops what an agent
can't resolve before any money is spent:

* not work (the world model), or not open / unverified, unless it is a **stale claim**: claimed or in progress with
  no status change for ``stale_days`` and no PR. A stale claim is released (back to ``open``, compare-and-set on its
  current status, with a note) just before its session starts.
* feedback that says another agent can't or shouldn't fix it (:data:`BLOCKING_FEEDBACK`),
* :data:`MAX_FAILED_ATTEMPTS` or more failed ``validate_patch`` runs,
* no working checkout ``~/<repo>`` (never a mirror), or a checkout with nothing ``validate_patch`` can isolate
  (no Python or TS/JS project: a CLAUDE.md known gap),
* a file whose change needs a person and a ``harness-change`` record (:data:`HARNESS_PATHS`).

What is left is ordered by severity, then score: the order the work hand-off uses (:mod:`auditor.work`).

Each pick runs in a fresh worktree of the repo's checkout, cut from ``origin/dev``, with the instructions the
session fetches from ``GET /audit/work/handoff`` (the same route the work page copies), under
``--max-budget-usd``. The loop stops at ``limit`` packs, the night's ``budget_usd`` (it never starts a session
whose cap would overrun it), the ``deadline``, or :data:`MAX_CONSECUTIVE_MISSES` sessions in a row that ended
without a decision (an error, the session's cap, no RESULT line): that is the environment failing, where a pack
the agent judged wrong or blocked is a result. A session that leaves its pack claimed without a PR has the claim
released, and a worktree it left with no commits is removed. A run killed mid-session (a host restart) leaves both:
the next run cleans them up first (:func:`recover`).

Every pick appends one line to ``pack_loop/<date>.jsonl`` in the output dir: the pack, the session's cost, turns
and duration, the pack's status after, and the PR. Nothing here resolves a pack: only ``validate_patch`` does.
"""
from __future__ import annotations

import fcntl
import fnmatch
import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import pack_feedback, work
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

AGENT = "claude-code:claude-opus-5.5"
MODEL = "claude-opus-5-5"
STALE_DAYS = 7
MAX_FAILED_ATTEMPTS = 2
MAX_CONSECUTIVE_MISSES = 3
BLOCKING_FEEDBACK = frozenset({"blocked_on_repo", "blocked_by_env", "too_big", "false_positive"})
CLAIMED = ("claimed", "in_progress")
# Changes that need a person and `ai-audit harness-change add` (CLAUDE.md), whatever repo they are in.
HARNESS_PATHS = ("*config/prompts.yaml", "*config/guard_seeds.yaml", "*config/autonomy.yaml", "*auditor/llm_client.py",
                 "*auditor/evidence.py", "*auditor/eval_seeded.py", "*auditor/guard_seeded.py", "*auditor/prompt_gate.py")
# Kinds whose change is a guard across repos: CLAUDE.md wants a person and a harness-change record.
PERSON_KINDS = frozenset({"class_guard"})
PROJECT_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "package.json")
REPORT_DIR = "pack_loop"
BRANCH_PREFIX = "fix/pack-loop-"

PREAMBLE = """You are running unattended in the nightly pack loop of the ai-code-auditor. Nobody will answer a question:
decide, act, and finish.

- Your working directory is a fresh git worktree of {repo}, on branch {branch}, cut from origin/dev. Work only here;
  don't create another worktree or switch branch.
- Work exactly one pack, {pack_id}, by the instructions below. Say who you are as "{agent}".
- If you can't resolve it (wrong, blocked, too big), record pack feedback with the reason, set the pack back to
  "open" with a note, and stop. Don't commit a partial fix.
- If validate_patch resolves it: commit (TZ=UTC, with the pr-summary trailers), push, and open the PR into dev as the
  house rules say (curl -s {base}/audit/house-rules). Watch CI once with `gh pr checks --watch` (at most 20 minutes);
  fix a real failure up to 3 times, else label needs-human with the reason.
- End with one line: RESULT: resolved|unverified|gave_up|blocked, then the PR URL if there is one.

"""


@dataclass
class Pick:
    id: str
    repo: str
    severity: str
    score: float
    status: str
    checkout: str
    stale_claim: bool = False
    title: str = ""


@dataclass
class Outcome:
    pick: Pick
    started_at: str
    ended_at: str = ""
    released_stale: bool = False
    cost_usd: float = 0.0
    turns: int = 0
    duration_s: float = 0.0
    is_error: bool = False
    status_after: str = ""
    pr_url: str = ""
    result_line: str = ""
    subtype: str = ""
    error: str = ""
    worktree: str = ""
    branch: str = ""

    @property
    def hit(self) -> bool:
        """A result worth the spend: the pack resolved, or a PR is open for it."""
        return self.status_after == "resolved" or bool(self.pr_url)

    @property
    def decided(self) -> bool:
        """The session reached a verdict (resolved, a PR, wrong, blocked), as opposed to failing to finish."""
        return self.hit or (not self.is_error and not self.error and self.result_line.startswith("RESULT:"))


@dataclass
class Report:
    started_at: str
    picks: list[Pick] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)
    stopped: str = ""
    recovered: list[str] = field(default_factory=list)

    @property
    def spent(self) -> float:
        return round(sum(o.cost_usd for o in self.outcomes), 4)


# ── selection: free, from the index, feedback and attempts ───────────────────

def _failed_attempts(output_dir: Path, pack_id: str) -> int:
    from auditor.agent_pack import load_pack

    pack = load_pack(output_dir, pack_id) or {}
    attempts = (pack.get("verification") or {}).get("attempts") or []
    return sum(1 for a in attempts if isinstance(a, dict) and a.get("outcome") != "resolved")


def _validatable(checkout: Path, repo: str, file_path: str) -> bool:
    """A Python or TS/JS project holds the pack's file: a marker in its directory or one above it, up to the
    checkout (monorepos keep theirs in subprojects). Without a file, the checkout or one directory down."""
    rel = work._rel(repo, file_path) if file_path else ""
    if rel and not rel.startswith("/"):
        d = (checkout / rel).parent
        while True:
            if any((d / m).exists() for m in PROJECT_MARKERS):
                return True
            if d == checkout or checkout not in d.parents:
                return False
            d = d.parent
    return any((c / m).exists() for c in (checkout, *(x for x in checkout.iterdir() if x.is_dir()))
               for m in PROJECT_MARKERS)


def _harness_path(entry: dict[str, Any]) -> bool:
    path = str(entry.get("file_path") or "")
    return bool(path) and any(fnmatch.fnmatch(path, g) for g in HARNESS_PATHS)


def checkouts() -> dict[str, Path]:
    from auditor import stranded

    return {name: path for name, path in stranded.suite_checkouts()}


def select(output_dir: str | Path, *, now: datetime | None = None, stale_days: int = STALE_DAYS,
           severities: list[str] | None = None, repos: list[str] | None = None, ids: list[str] | None = None,
           checkout_map: dict[str, Path] | None = None,
           failed_attempts: Callable[[Path, str], int] = _failed_attempts) -> tuple[list[Pick], list[dict[str, str]]]:
    """The packs the loop may work, most severe first, and each pack it skipped with why."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    stale_before = now - timedelta(days=stale_days)
    sevs = {s.upper() for s in severities} if severities else None
    cos = checkout_map if checkout_map is not None else checkouts()
    picks: list[Pick] = []
    skipped: list[dict[str, str]] = []

    def skip(e: dict[str, Any], why: str) -> None:
        skipped.append({"id": str(e.get("id")), "repo": str(e.get("repo")), "why": why})

    for e in work._index_entries(out):
        pid, repo = str(e.get("id") or ""), str(e.get("repo") or "")
        status = str(e.get("status") or "open")
        sev = str(e.get("severity") or "").upper()
        if not pid or not work.is_work(str(e.get("kind") or "")):
            continue
        if ids and pid not in ids:
            continue
        if repos and repo not in repos:
            continue
        if sevs and sev not in sevs:
            continue
        stale = False
        if status in CLAIMED:
            at = work._ts(e.get("status_updated_at"))
            if e.get("draft_pr_url"):
                continue  # work in flight: its PR is the place to finish it
            if at is None or at > stale_before:
                continue  # a live claim: another agent holds it
            stale = True
        elif status not in ("open", "unverified"):
            continue
        checkout = cos.get(repo)
        if checkout is None:
            skip(e, f"no working checkout ~/{repo}")
            continue
        if str(e.get("kind") or "") in PERSON_KINDS:
            skip(e, "a class guard: a new guard across repos needs a harness-change record and a person")
            continue
        if not _validatable(Path(checkout), repo, str(e.get("file_path") or "")):
            skip(e, "no Python or TS/JS project: validate_patch can't isolate its tests")
            continue
        if _harness_path(e):
            skip(e, "a harness file (prompt, guard, seed, evidence, autonomy): needs a person and a harness-change")
            continue
        blocking = [f for f in pack_feedback.for_pack(out, pid) if f.get("category") in BLOCKING_FEEDBACK]
        if blocking:
            skip(e, f"feedback says {blocking[-1].get('category')}: {str(blocking[-1].get('message') or '')[:120]}")
            continue
        if (n := failed_attempts(out, pid)) >= MAX_FAILED_ATTEMPTS:
            skip(e, f"{n} failed validate_patch runs already")
            continue
        picks.append(Pick(id=pid, repo=repo, severity=sev, score=float(e.get("score") or 0), status=status,
                          checkout=str(checkout), stale_claim=stale, title=work._one_line(e.get("title"))[:160]))
    picks.sort(key=lambda p: (work._SEV_RANK.get(p.severity, 5), -p.score, p.id))
    if ids:  # a chosen sample runs in the order given, so a run cut short still covers what it was chosen for
        order = {pid: i for i, pid in enumerate(ids)}
        picks.sort(key=lambda p: order.get(p.id, len(order)))
    return picks, skipped


# ── one session ──────────────────────────────────────────────────────────────

class Api:
    """The audit API calls the loop makes: the hand-off, stale-claim release, a pack's status."""

    def __init__(self, base: str, token: str, timeout: float = 30):
        self.base, self.token, self.timeout = base.rstrip("/"), token, timeout

    def _req(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-API-Token": self.token})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode() or "{}")

    def handoff(self, repo: str, pack_id: str) -> dict[str, Any]:
        q = urllib.parse.urlencode({"repo": repo, "ids": pack_id})
        return self._req("GET", f"/audit/work/handoff?{q}")

    def release(self, pack_id: str, current: str, note: str) -> None:
        """Back to ``open``, only if it is still *current* (compare-and-set)."""
        self._req("POST", f"/audit/packs/{urllib.parse.quote(pack_id)}/status",
                  {"status": "open", "expect_status": [current], "note": note})

    def release_stale(self, pick: Pick, stale_days: int) -> None:
        self.release(pick.id, pick.status,
                     f"pack-loop: released a stale {pick.status} claim (no change for {stale_days}+ days, no PR)")


def _git(cwd: str | Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          timeout=300).stdout


def make_worktree(checkout: str | Path, pack_id: str) -> tuple[Path, str]:
    """A fresh worktree beside *checkout*, on a new branch from ``origin/dev`` (house rules §1)."""
    checkout = Path(checkout)
    slug = pack_id.removeprefix("pack-")[:60]
    branch = f"{BRANCH_PREFIX}{slug}"
    path = checkout.parent / f"{checkout.name}-pl-{slug}"
    _git(checkout, "fetch", "-q", "origin")
    _git(checkout, "worktree", "add", "-q", str(path), "-b", branch, "origin/dev")
    return path, branch


def run_session(binary: str, prompt: str, cwd: Path, *, budget_usd: float, model: str = MODEL,
                timeout_s: int = 5400) -> dict[str, Any]:
    """One headless Claude Code session; its JSON result (``total_cost_usd``, ``num_turns``, ``result`` …)."""
    cmd = [binary, "-p", prompt, "--output-format", "json", "--model", model, "--permission-mode", "auto",
           "--max-budget-usd", f"{budget_usd:.2f}"]
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return {"is_error": True, "result": f"session timed out after {timeout_s}s", "total_cost_usd": None}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"is_error": True, "result": (proc.stderr or proc.stdout)[-500:], "total_cost_usd": None}


def remove_if_empty(checkout: str | Path, worktree: Path, branch: str) -> bool:
    """Remove *worktree* and *branch* when the session left nothing: a clean tree with no commits past origin/dev."""
    try:
        if _git(worktree, "status", "--porcelain").strip() or _git(worktree, "rev-list", "--count", "origin/dev..HEAD").strip() != "0":
            return False
        _git(checkout, "worktree", "remove", str(worktree))
        _git(checkout, "branch", "-D", branch)
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def recover(output_dir: Path, api: Api, checkout_map: dict[str, Path]) -> list[str]:
    """Clean up after a run that died mid-session. Called under the run lock, so no session of ours is live: each
    loop worktree with nothing in it and no PR is removed, and its pack, if still claimed, is released."""
    from auditor import stranded
    from auditor.agent_pack import load_pack

    done = []
    for repo, checkout in checkout_map.items():
        try:
            trees = stranded.worktrees(Path(checkout))
        except (subprocess.SubprocessError, OSError):
            continue
        for wt in trees:
            branch = str(getattr(wt, "branch", "") or "").removeprefix("refs/heads/")
            if not branch.startswith(BRANCH_PREFIX) or pr_for(Path(wt.path), branch):
                continue
            pack_id = "pack-" + branch.removeprefix(BRANCH_PREFIX)
            if not remove_if_empty(checkout, Path(wt.path), branch):
                continue  # work in it: the stranded sweep reports it, a person decides
            status = str((load_pack(output_dir, pack_id) or {}).get("status") or "")
            if status in CLAIMED:
                try:
                    api.release(pack_id, status, "pack-loop: the run holding this claim died mid-session; released")
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    logger.warning("pack-loop: couldn't release %s: %s", pack_id, exc)
            done.append(f"{repo}: {branch}")
    return done


def pr_for(worktree: Path, branch: str) -> str:
    try:
        out = subprocess.run(["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "url", "--limit", "1"],
                             cwd=worktree, capture_output=True, text=True, timeout=60, check=False).stdout
        rows = json.loads(out or "[]")
        return str(rows[0]["url"]) if rows else ""
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError):
        return ""


def _result_line(text: str) -> str:
    for line in reversed(str(text or "").splitlines()):
        if line.strip().startswith("RESULT:"):
            return line.strip()[:300]
    return ""


def work_one(pick: Pick, *, api: Api, output_dir: Path, binary: str, budget_usd: float, stale_days: int,
             model: str = MODEL) -> Outcome:
    from auditor.agent_pack import load_pack

    o = Outcome(pick=pick, started_at=datetime.now(UTC).isoformat(timespec="seconds"))
    t0 = time.monotonic()
    try:
        if pick.stale_claim:
            api.release_stale(pick, stale_days)
            o.released_stale = True
        hand = api.handoff(pick.repo, pick.id)
        if pick.id not in (hand.get("ids") or []):
            o.error = "hand-off skipped it: " + "; ".join(s.get("why", "") for s in hand.get("skipped") or [])[:300]
            return o
        wt, branch = make_worktree(pick.checkout, pick.id)
        o.worktree, o.branch = str(wt), branch
        prompt = PREAMBLE.format(repo=pick.repo, branch=branch, pack_id=pick.id, agent=AGENT, base=api.base) + \
            str(hand.get("prompt") or "")
        res = run_session(binary, prompt, wt, budget_usd=budget_usd, model=model)
        o.cost_usd = float(res.get("total_cost_usd") or 0)
        o.turns = int(res.get("num_turns") or 0)
        o.is_error = bool(res.get("is_error"))
        o.subtype = str(res.get("subtype") or "")
        o.result_line = _result_line(res.get("result") or "")
        if o.is_error:
            o.error = str(res.get("result") or "")[:500]
        o.pr_url = pr_for(wt, branch)
        now_status = str((load_pack(output_dir, pick.id) or {}).get("status") or "")
        if now_status in CLAIMED and not o.pr_url:
            # the session stopped (its cap, an error) holding the claim: free it for the next agent
            api.release(pick.id, now_status, f"pack-loop: session ended without a PR ({o.subtype or 'no result'}); claim released")
    except (urllib.error.URLError, subprocess.SubprocessError, OSError, ValueError) as exc:
        o.error = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        if o.worktree and not o.pr_url:
            remove_if_empty(pick.checkout, Path(o.worktree), o.branch)
        o.status_after = str((load_pack(output_dir, pick.id) or {}).get("status") or "")
        o.duration_s = round(time.monotonic() - t0, 1)
        o.ended_at = datetime.now(UTC).isoformat(timespec="seconds")
    return o


# ── the loop ─────────────────────────────────────────────────────────────────

def _append(output_dir: Path, o: Outcome) -> None:
    d = output_dir / REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    with (d / f"{o.started_at[:10]}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({**asdict(o), "hit": o.hit}) + "\n")


def run(output_dir: str | Path, *, api: Api, binary: str, limit: int, budget_usd: float, per_pack_usd: float,
        deadline: datetime | None = None, stale_days: int = STALE_DAYS, severities: list[str] | None = None,
        repos: list[str] | None = None, ids: list[str] | None = None, dry_run: bool = False, model: str = MODEL,
        max_misses: int = MAX_CONSECUTIVE_MISSES, recover_map: dict[str, Path] | None = None, worker: Callable[..., Outcome] = work_one) -> Report:
    out = Path(output_dir)
    rep = Report(started_at=datetime.now(UTC).isoformat(timespec="seconds"))
    if not work._index_entries(out):
        # a wrong output dir reads as an empty queue: say so, rather than "no packs left"
        raise FileNotFoundError(f"no pack index at {out / 'agent_packs' / 'INDEX.json'}: is the output dir right?")
    rep.picks, rep.skipped = select(out, stale_days=stale_days, severities=severities, repos=repos, ids=ids)
    if dry_run:
        rep.stopped = "dry run"
        return rep
    lock_path = out / REPORT_DIR / ".lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            rep.stopped = "another pack loop is running"
            return rep
        rep.recovered = recover(out, api, recover_map if recover_map is not None else checkouts())
        misses = 0
        for pick in rep.picks:
            if len(rep.outcomes) >= limit:
                rep.stopped = f"limit of {limit} packs"
                break
            if rep.spent + per_pack_usd > budget_usd:
                rep.stopped = f"budget: ${rep.spent:.2f} spent, the next session's ${per_pack_usd:.2f} cap would pass ${budget_usd:.2f}"
                break
            if deadline and datetime.now(UTC) >= deadline:
                rep.stopped = "deadline"
                break
            logger.info("pack-loop: %s %s %s", pick.severity, pick.repo, pick.id)
            o = worker(pick, api=api, output_dir=out, binary=binary, budget_usd=per_pack_usd,
                       stale_days=stale_days, model=model)
            rep.outcomes.append(o)
            _append(out, o)
            misses = 0 if o.decided else misses + 1
            if misses >= max_misses:
                rep.stopped = f"{misses} sessions in a row ended without a decision"
                break
        else:
            rep.stopped = rep.stopped or "no packs left to try"
    atomic_write_text(out / REPORT_DIR / "LATEST.json",
                      json.dumps({**asdict(rep), "spent": rep.spent}, indent=1, default=str))
    return rep


def render(rep: Report, *, show: int = 15) -> str:
    lines = [f"Pack loop · {len(rep.picks)} packs eligible, {len(rep.skipped)} skipped · stopped: {rep.stopped}"]
    if rep.outcomes:
        lines.append(f"Worked {len(rep.outcomes)}, hits {sum(o.hit for o in rep.outcomes)}, spent ${rep.spent:.2f}")
        for o in rep.outcomes:
            lines.append(f"  {o.pick.severity:8} {o.pick.id}: ${o.cost_usd:.2f} · {o.turns} turns · "
                         f"{o.duration_s / 60:.0f} min · {o.status_after or '?'} {o.pr_url} {o.error[:80]}")
    else:
        for p in rep.picks[:show]:
            lines.append(f"  {p.severity:8} {p.repo:18} {p.id}{' (stale claim)' if p.stale_claim else ''} — {p.title[:70]}")
        if len(rep.picks) > show:
            lines.append(f"  … {len(rep.picks) - show} more")
    return "\n".join(lines)


def preflight(binary: str) -> str:
    """The binary's version line, or an error that names it: a missing or broken binary fails the run at once,
    not one pick at a time. (An editor-bundled binary moves with every extension update.)"""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, check=True).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"pack-loop: Claude Code binary {binary!r} doesn't run ({exc}); "
                           "set AI_AUDIT_PACK_LOOP_CLAUDE or --claude") from exc
    return out.strip()


def default_binary() -> str:
    return os.getenv("AI_AUDIT_PACK_LOOP_CLAUDE", "claude")
