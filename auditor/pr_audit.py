"""The pre-merge audit trial (#617 task 3): do findings handed to a PR's author before it merges leave fewer in ``dev``?

When an agent registers a PR (``POST /audit/prs/opened``), the PR is dealt by hash (``auditor/hash_deal.py``) to
``audited`` or ``control``. Both arms are measured (``auditor/diff_size.py``: own hand-written lines); one of at least
``pr_audit.min_added_lines`` is in the trial. For the audited arm the server reviews the units that hold an added line,
in the background, and keeps the MEDIUM+ findings on added lines. The author's session fetches them
(``GET /audit/prs/audit/handoff``) and answers each: fixed, or dismissed with a reason. It is advice: decide, the merge
route, merge trust and the ``pre-merge review`` status don't read it, so an unanswered finding holds nothing up.

**The measure** is the post-merge audit's own count: introduced MEDIUM+ findings per 1,000 added lines, credited to the
PR that wrote the line (``reports/merge_audits.jsonl``). PRs count in the arm they were dealt, whether or not the
audit finished or the session read it (intention to treat).

**What it can't show.** Only registered PRs are in it. And the post-merge audit is the same model reading the same
code: unchanged code repeats its cached review, while code edited to satisfy a wrong finding is read afresh, so some of
a drop can be noise removed and not defects. :func:`report` therefore also counts what sessions answered.

The model calls are charged to their own lane, ``pr_audit``: spending the post-merge audits' budget would blind the
measure. ``ai-audit pr-audit run <repo> <pr> --dry-run`` prices one PR, free. ``pr_audit.share_pct: 0`` turns it off.
The log is append-only: ``queued``, ``dealt``, ``result`` and ``answer`` lines in ``reports/pr_audits.jsonl``. The queue
itself lives in the API process, so :func:`resume` reads the ``queued`` lines back when the API starts.
"""
from __future__ import annotations

import copy
import logging
import os
import random
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote

from argus_cortex.timestamps import utc_now_iso

from auditor import limits, opened_prs, untrusted
from auditor.hash_deal import point

logger = logging.getLogger(__name__)

LOG_NAME = "pr_audits.jsonl"
LANE = "pr_audit"
SALT = "pr-audit-1"  # a new salt deals every PR again: a new trial
AUDITED, CONTROL = "audited", "control"
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM")
MAX_TRIES = 3  # failed audits of one PR before registering it again stops retrying
ANSWERS = ("fixed", "dismissed")
MIN_REASON = 10
_TEXT = 1500  # characters kept of a finding's description or recommendation

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pr-audit")  # one at a time: a ledger window is one PR's
in_flight: set[tuple[str, int]] = set()  # the PRs queued or being audited in this process
_guard = threading.Lock()


def submit(job: Callable[..., None], *args: Any) -> None:
    """Run *job* on the audit thread, after those already queued."""
    _pool.submit(job, *args)


def enabled() -> bool:
    off = os.getenv("AI_AUDIT_PR_AUDIT", "1").strip().lower() in ("0", "false", "no", "off")
    return not off and limits.number("pr_audit.share_pct") > 0


def path(output_dir: str | Path) -> Path:
    return Path(output_dir) / LOG_NAME


def deal(repo: str, pr: int) -> str:
    """The arm the hash gives a PR now. Once a ``dealt`` line stands, that line's arm is the PR's."""
    return AUDITED if point(SALT, f"{repo}#{pr}") < limits.number("pr_audit.share_pct") else CONTROL


def _arm(st: State, repo: str, pr: int) -> str:
    """The PR's arm: the one it was dealt, else the one its session was told when it was queued, else the hash's now."""
    told = st.dealt or (st.queued[0] if st.queued else {})
    return str(told.get("arm") or deal(repo, pr))


def _write(output_dir: str | Path, row: dict[str, Any]) -> None:
    file = path(output_dir)
    with opened_prs._locked(file):
        opened_prs._append(file, {"at": utc_now_iso(), **row})


@dataclass
class State:
    """What the log says of one PR."""

    dealt: dict[str, Any] | None = None
    done: dict[str, Any] | None = None  # the first finished audit stands
    failures: tuple[dict[str, Any], ...] = ()
    answers: dict[str, dict[str, Any]] | None = None  # finding id -> its latest answer
    queued: tuple[dict[str, Any], ...] = ()  # the times it was queued since its last result; once dealt, from the job that dealt it

    @property
    def settled(self) -> bool:
        """Nothing is left to run for this PR."""
        return self.dealt is not None and (self.dealt["arm"] == CONTROL or not self.dealt["eligible"]
                                           or self.done is not None or len(self.failures) >= MAX_TRIES)


def _states(output_dir: str | Path) -> dict[tuple[str, int], State]:
    out: dict[tuple[str, int], State] = {}
    for row in opened_prs._read(path(output_dir)):
        repo, pr = row.get("repo"), row.get("pr")
        if not isinstance(repo, str) or not isinstance(pr, int):
            continue
        st = out.setdefault((repo, pr), State(answers={}))
        kind = row.get("kind")
        if kind == "queued":
            st.queued += (row,)
        elif kind == "result":
            st.queued = ()
        # a dealt line with no arm or eligibility is not a deal: keeping it would raise in settled and
        # stop resume of every other PR (a bad log must not stop the API)
        if (kind == "dealt" and st.dealt is None and isinstance(row.get("arm"), str)
                and isinstance(row.get("eligible"), bool)):
            st.dealt, st.queued = row, st.queued[-1:]
        elif kind == "result" and row.get("state") == "done" and st.done is None:
            st.done = row
        elif kind == "result" and row.get("state") == "failed":
            st.failures += (row,)
        elif kind == "answer" and st.answers is not None:
            rid = row.get("id")
            key = "" if rid is None else str(rid)
            st.answers[key] = row
    return out


def state_of(output_dir: str | Path, repo: str, pr: int) -> State:
    return _states(output_dir).get((repo, pr)) or State(answers={})


# ── the forge ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Facts:
    head: str
    added: int
    parent_head: str = ""  # the head of the open PR this one is stacked on: its lines are that PR's


def facts(repo: str, pr: int) -> Facts:
    """The PR's head and own size, from the forge."""
    from auditor import diff_size
    from auditor.awaiting_evidence import GitHubHub
    from auditor.merge_trust import github_slug

    slug = github_slug(repo)
    if not slug:
        raise RuntimeError(f"{repo} has no GitHub mirror")
    hub = GitHubHub()

    def get(p: str) -> Any:
        try:
            return hub._call("GET", p)
        except HTTPError as exc:  # diff_size falls back to its per-file estimate on a refused compare
            raise LookupError(f"GitHub HTTP {exc.code}") from exc

    head = str(((get(f"/repos/{slug}/pulls/{pr}") or {}).get("head") or {}).get("sha") or "")
    if not opened_prs._SHA.match(head):
        raise RuntimeError("the PR has no head commit")
    heads = diff_size.open_heads(get, slug, base=opened_prs.BASE)
    size = diff_size.measure(get, slug, pr, head, diff_size.pages(get, f"/repos/{slug}/pulls/{pr}/files"), heads)
    return Facts(head=head, added=size.added, parent_head=heads.get(size.parent, "") if size.parent else "")


# ── the audit ────────────────────────────────────────────────────────────────


def _start(git_dir: Path, base_sha: str, head: str, parent_head: str) -> str:
    """The commit or tree the PR's own lines are diffed from, or ``""`` when its branch shares no history.

    A stacked PR starts at its parent's head. When it merged dev after that, the start is the parent with that dev
    merged in, so dev's new lines aren't read as the PR's; the parent's head alone when the two don't merge cleanly."""
    from auditor.validate_base import _git

    dev = _git("merge-base", base_sha, head, git_dir=git_dir).stdout.strip()
    if not parent_head or dev == head:  # dev already holds the head: the PR merged, stacked or not
        return dev
    start = _git("merge-base", parent_head, head, git_dir=git_dir).stdout.strip()
    if not start or not dev or _git("merge-base", "--is-ancestor", dev, start, git_dir=git_dir).returncode == 0:
        return start
    merged = _git("merge-tree", "--write-tree", start, dev, git_dir=git_dir)
    return merged.stdout.split("\n", 1)[0].strip() if merged.returncode == 0 else start


def audit(output_dir: str | Path, repo: str, pr: int, *, parent_head: str = "", dry_run: bool = False) -> dict[str, Any]:
    """Audit the PR's added lines at its head. ``{head, units, findings}``, or with *dry_run* ``{head, units, cached,
    usd}`` and no model call. RuntimeError when it can't be read as an audit: never a clean result."""
    from auditor.config import load_ecosystem_config
    from auditor.diff_auditor import blind_reason, get_diff_between_refs, run_diff_audit
    from auditor.merge_hook import model_unhealthy
    from auditor.repo_resolver import resolve_repo_path
    from auditor.validate_base import BaseRef, export_tree, fetch_pull, resolve_base

    repo_cfg = next((r for r in load_ecosystem_config().repos if r.name == repo), None)
    if repo_cfg is None:
        raise RuntimeError(f"{repo} is not in the ecosystem config")
    mirror = resolve_repo_path(repo_cfg)
    base = resolve_base(mirror, branch=opened_prs.BASE, output_dir=output_dir)
    head = fetch_pull(base, mirror, pr, output_dir)
    assert base.git_dir is not None  # fetch_pull refuses a base without one
    start = _start(base.git_dir, base.sha, head, parent_head)
    if not start:
        raise RuntimeError(f"the PR's branch shares no history with {parent_head[:12] or base.ref}")
    if start == head:  # an empty diff would read as a clean audit
        raise RuntimeError(f"the PR's head is already in {base.ref}: it merged before the audit ran")
    diff_text = get_diff_between_refs(base.git_dir, start, head, relative=base.prefix.rstrip("/"))
    if not diff_text.strip():
        return {"head": head, "units": 0, **({"cached": 0, "usd": 0.0} if dry_run else {"findings": []})}
    if not dry_run and (sick := model_unhealthy(output_dir)):
        raise RuntimeError(f"LLM health check failed: {sick}")
    with tempfile.TemporaryDirectory(prefix="pr-audit-") as tmp:
        tree = Path(tmp) / repo
        export_tree(BaseRef(git_dir=base.git_dir, ref=head[:12], sha=head, prefix=base.prefix, source=base.source),
                    mirror, tree)
        cfg = copy.copy(repo_cfg)
        cfg.path, cfg.provider, cfg.subpath = str(tree), "local", ""
        result = run_diff_audit(cfg, diff_text, path_root=mirror, lane=LANE, only_added=True, dry_run=dry_run)
        if dry_run:
            return {"head": head, **_price(repo, tree, mirror, result.units_analyzed)}
    # A change with no unit to review (docs, config a scanner reads) is not blind: the size rule already chose the PR.
    if result.units_analyzed and (blind := blind_reason(result, mirror)):
        raise RuntimeError(blind)
    # "<tool>: <why>": the why is the tool's own words, so only the name is kept
    failed = sorted({f.split(":", 1)[0].strip() for f in result.static_failures})
    return {"head": head, "units": len(result.units_analyzed), "findings": _kept(result, diff_text, mirror),
            "scanners_failed": failed}


def _kept(result: Any, diff_text: str, mirror: Path) -> list[dict[str, Any]]:
    """The MEDIUM+ findings on added lines, worst first, with credentials replaced."""
    from auditor.diff_auditor import INTRODUCED, added_lines, added_path, finding_origin
    from auditor.diff_parser import parse_diff
    from auditor.secret_screen import redact

    added = added_lines(parse_diff(diff_text))
    mine = [f for f in result.findings if f.severity in SEVERITIES
            and finding_origin(f.file_path, f.line, added, mirror) == INTRODUCED]
    mine.sort(key=lambda f: (SEVERITIES.index(f.severity), f.file_path, f.line))
    return [{"id": f"f{i}", "severity": f.severity, "file": added_path(f.file_path, added, mirror) or "",
             "line": f.line, "source": str(f.source or ""), "title": redact(f.title or "")[:300],
             "description": redact(f.description or "")[:_TEXT],
             "recommendation": redact(f.recommendation or "")[:_TEXT]} for i, f in enumerate(mine, 1)]


def _price(repo: str, tree: Path, mirror: Path, units: Sequence[Any]) -> dict[str, Any]:
    """What reviewing *units* would cost, one call each at full price, without those already in the review cache."""
    from auditor.batch_review import CHARS_PER_TOKEN, EST_OUTPUT_TOKENS
    from auditor.ecosystem_briefing import build_repo_briefing
    from auditor.llm_client import LLMClient
    from auditor.spend_ledger import cost_usd

    llm = LLMClient(repo_briefing=build_repo_briefing(repo, tree), lane=LANE)
    usd, cached = 0.0, 0
    for u in units:
        if llm.cache and llm.cache.get(llm.cache_key(u), *llm.legacy_cache_keys(u)) is not None:
            cached += 1
            continue
        chars = sum(len(b["text"]) for b in llm.build_prompt_blocks(u, str(mirror)))
        usd += cost_usd(llm.model, int(chars / CHARS_PER_TOKEN), EST_OUTPUT_TOKENS.get(llm.model, 1000))
    return {"units": len(units), "cached": cached, "usd": round(usd, 4)}


def run_one(output_dir: str | Path, repo: str, pr: int, *, agent: str, pack_backed: bool,
            read: Callable[[str, int], Facts] | None = None,
            review: Callable[..., dict[str, Any]] | None = None) -> str:
    """Deal one registered PR and, in the audited arm, audit it. The state it ends in; an error is a ``failed`` line."""
    from auditor.spend_ledger import spent_matching

    st = state_of(output_dir, repo, pr)
    found = None
    if st.dealt is None:  # nothing to record yet: a lookup that fails here raises, and registering again retries
        found = (read or facts)(repo, pr)
        floor = limits.count("pr_audit.min_added_lines")
        st.dealt = {"kind": "dealt", "repo": repo, "pr": pr, "agent": agent, "pack_backed": pack_backed,
                    "arm": _arm(st, repo, pr), "head": found.head, "added": found.added, "min_added": floor,
                    "eligible": found.added >= floor}
        _write(output_dir, st.dealt)
    if not st.dealt["eligible"]:
        return "small"
    if st.dealt["arm"] != AUDITED:
        return CONTROL
    if st.done is not None:
        return "done"
    if len(st.failures) >= MAX_TRIES:
        return "failed"
    since = time.time()
    row: dict[str, Any] = {"kind": "result", "repo": repo, "pr": pr}
    try:
        found = found or (read or facts)(repo, pr)
        res = (review or audit)(output_dir, repo, pr, parent_head=found.parent_head)
        if isinstance(res, dict) and "state" in res:
            raise ValueError("review or audit result cannot contain 'state'")
        row |= {**(res or {}), "state": "done"}
    except Exception as exc:  # recorded as the PR's state; the trial never fails a registration
        logger.warning("pre-merge audit of %s#%s failed", repo, pr, exc_info=True)
        row |= {"state": "failed", "reason": f"{type(exc).__name__}: {exc}"[:400]}
    row["usd"] = spent_matching(lanes=[LANE], since=since)  # None: the ledger couldn't be read, never $0
    _write(output_dir, row)
    return str(row["state"])


def start(output_dir: str | Path, repo: str, pr: int, *, agent: str, pack_backed: bool, base_url: str) -> dict[str, Any]:
    """Queue a just-registered PR and say, for the registration's answer, what its session should do next."""
    if not enabled():
        return {"state": "off"}
    st = state_of(output_dir, repo, pr)
    arm = _arm(st, repo, pr)
    if not st.settled:
        _queue(output_dir, (repo, pr), arm, agent, pack_backed)
    if arm == CONTROL or (st.dealt is not None and not st.dealt["eligible"]):
        return {"state": "none"}
    if st.done is None and len(st.failures) >= MAX_TRIES:
        return {"state": "failed"}
    url = _url(base_url, repo, pr)
    return {"state": "done" if st.done else "queued", "url": url,
            "next": "The server is auditing the lines this PR adds. In about five minutes, and before you finish, "
                    f"fetch the result and follow it: curl -s \"{url}&format=text\""}


def _queue(output_dir: str | Path, key: tuple[str, int], arm: str, agent: str, pack_backed: bool) -> bool:
    """Log and queue the PR, unless it is queued already."""
    with _guard:
        if key in in_flight:
            return False
        in_flight.add(key)
    try:
        _write(output_dir, {"kind": "queued", "repo": key[0], "pr": key[1], "arm": arm, "agent": agent,
                            "pack_backed": pack_backed})
        submit(_job, output_dir, key, agent, pack_backed)
    except BaseException:
        with _guard:
            in_flight.discard(key)
        raise
    return True


def resume(output_dir: str | Path) -> list[tuple[str, int]]:
    """Queue again the PRs a stopped API left queued or half audited, and return them. Without it an undealt control PR
    is lost for good: its session is never told to register again, so the two arms' counts would drift apart.

    A dealt PR whose audit was cut ``MAX_TRIES`` times is left alone: its audit may be what stops the API."""
    if not enabled():
        return []
    left = [(key, st) for key, st in _states(output_dir).items()
            if st.queued and not st.settled and (st.dealt is None or len(st.queued) < MAX_TRIES)]
    return [key for key, st in left
            if _queue(output_dir, key, _arm(st, *key), str(st.queued[-1].get("agent") or ""), bool(st.queued[-1].get("pack_backed")))]


def _job(output_dir: str | Path, key: tuple[str, int], agent: str, pack_backed: bool) -> None:
    try:
        run_one(output_dir, *key, agent=agent, pack_backed=pack_backed)
    except Exception:  # nothing dealt (the forge was down): registering the PR again tries again
        logger.warning("pre-merge audit: %s#%s not dealt", *key, exc_info=True)
    finally:
        with _guard:
            in_flight.discard(key)


# ── the hand-off and its answers ─────────────────────────────────────────────


def _url(base_url: str, repo: str, pr: int) -> str:
    return f"{base_url.rstrip('/')}/audit/prs/audit/handoff?repo={quote(repo, safe='')}&pr={pr}"


def _status(st: State, repo: str, pr: int) -> str:
    if st.dealt is not None and not st.dealt["eligible"]:
        return "small"
    if st.dealt is not None and st.dealt["arm"] != AUDITED:
        return CONTROL
    if st.done is not None:
        return "done"
    with _guard:
        if (repo, pr) in in_flight:
            return "running"
    return "failed" if st.failures else "unknown"


def handoff(output_dir: str | Path, base_url: str, repo: str, pr: int) -> dict[str, Any]:
    """One PR's audit as its author's session reads it: the state, the findings, and how to answer them."""
    repo = opened_prs.check_repo(repo)
    if not isinstance(pr, int) or not 1 <= pr <= 100_000_000:
        raise ValueError("pr must be a pull request number")
    st = state_of(output_dir, repo, pr)
    status = _status(st, repo, pr)
    answers = st.answers or {}
    findings = [{**f, "answer": str(answers.get(f["id"], {}).get("answer") or ""),
                 "reason": str(answers.get(f["id"], {}).get("reason") or "")}
                for f in (st.done or {}).get("findings") or []]
    url = _url(base_url, repo, pr)
    return {"repo": repo, "pr": pr, "state": status, "head": str((st.done or {}).get("head") or ""),
            "findings": findings, "url": url, "prompt": _prompt(base_url, repo, pr, status, st, findings),
            "instruction": "Fetch your instructions from the ai-code-auditor and follow them: "
                           f"curl -s \"{url}&format=text\""}


def _prompt(base_url: str, repo: str, pr: int, status: str, st: State, findings: Sequence[Mapping[str, Any]]) -> str:
    from auditor.work import WRITE_HEADERS

    name = f"{repo}#{pr}"
    if status in ("small", CONTROL):
        return f"PR {name} has no pre-merge audit. There is nothing to do."
    if status == "running":
        return f"The pre-merge audit of PR {name} is still running. Fetch this again in a few minutes."
    if status == "failed":
        # the reason can quote a path of the repo
        last = st.failures[-1] if st.failures else {}
        return (f"The pre-merge audit of PR {name} failed. It holds nothing up. Registering the PR again retries it, "
                f"up to {MAX_TRIES} times in all.\n\n{untrusted.NOTE}\n\n"
                + untrusted.block(str(last.get("reason") or "no reason kept")))
    if status == "unknown":
        return (f"No pre-merge audit of PR {name} is recorded or running. If you opened the PR, register it "
                "(POST /audit/prs/opened); if you already did, registering it again starts the audit.")
    left = [f for f in findings if not f["answer"]]
    if not left:
        what = "found nothing at MEDIUM or above on the lines it adds" if not findings else "has all its answers"
        gap = ", ".join((st.done or {}).get("scanners_failed") or [])
        return (f"The pre-merge audit of PR {name} {what}. There is nothing to do."
                + (f" It isn't complete: these scanners failed: {gap}." if gap else ""))
    head = str((st.done or {}).get("head") or "")
    out = [
        f"The pre-merge audit of PR {name} at {head[:12]} has {len(left)} finding(s) to answer, on lines the PR adds. "
        "About one in four is wrong, so check each against the code before changing anything. For each one:",
        "- real: fix it on the PR's own branch, with a test where one can show it, and answer `fixed`;",
        "- wrong, or not worth fixing: change nothing and answer `dismissed` with the reason.",
        "This is advice: it doesn't hold up the merge and doesn't change merge trust. Don't copy a finding into the PR, "
        "a commit or an issue: they can be public, and the code isn't fixed yet.",
        "", untrusted.NOTE, "",
    ]
    for f in left:
        body = "\n".join(filter(None, [f"{f['file']}:{f['line']}", f["title"], f["description"],
                                       f["recommendation"] and f"Suggested: {f['recommendation']}"]))
        out += [f"{f['id']} ({f['severity']})", untrusted.block(body), ""]
    out += ["Answer them all in one call, with your own agent token:", "",
            f"curl -s -X POST {base_url.rstrip('/')}/audit/prs/audit/answers -H 'Content-Type: application/json' "
            f"{WRITE_HEADERS} "
            f"-d '{{\"repo\":\"{repo}\",\"pr\":{pr},\"answers\":[{{\"id\":\"{left[0]['id']}\",\"answer\":\"dismissed\","
            "\"reason\":\"<why>\"}]}'"]
    return "\n".join(out)


def answer(output_dir: str | Path, repo: str, pr: int, *, agent: str, answers: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    """Record *agent*'s answers. All or none: ValueError names the first bad one. A later answer replaces an earlier."""
    from auditor.secret_screen import redact

    repo = opened_prs.check_repo(repo)
    st = state_of(output_dir, repo, pr)
    if st.done is None:
        raise LookupError(f"no finished pre-merge audit of {repo}#{pr}")
    known = {f["id"] for f in st.done.get("findings") or []}
    rows = []
    for a in answers:
        fid, what, reason = str(a.get("id") or ""), str(a.get("answer") or ""), str(a.get("reason") or "").strip()
        if fid not in known:
            raise ValueError(f"{fid or '(no id)'} is not a finding of this audit")
        if what not in ANSWERS:
            raise ValueError(f"{fid}: answer must be one of {', '.join(ANSWERS)}")
        if what == "dismissed" and len(reason) < MIN_REASON:
            raise ValueError(f"{fid}: a dismissal needs its reason ({MIN_REASON} characters or more)")
        rows.append({"kind": "answer", "repo": repo, "pr": pr, "agent": agent, "id": fid, "answer": what,
                     "reason": redact(reason)[:_TEXT]})
    for row in rows:
        _write(output_dir, row)
    answered = set(st.answers or {}) | {r["id"] for r in rows}
    return {"repo": repo, "pr": pr, "recorded": len(rows), "left": len(known - answered)}


# ── the report ───────────────────────────────────────────────────────────────


def _rate(prs: Sequence[tuple[int, int]]) -> float | None:
    lines = sum(a for a, _ in prs)
    return round(1000 * sum(n for _, n in prs) / lines, 3) if lines else None


def _interval(audited: Sequence[tuple[int, int]], control: Sequence[tuple[int, int]], *,
              draws: int = 2000) -> tuple[float, float] | None:
    """The 95% interval of the audited rate over the control's, less 1, resampling whole PRs: a few PRs hold most
    findings, so counting findings as independent would make it far too narrow. None when any draw has no ratio (a
    control without a finding): percentiles of the other draws alone would leave out the ones where the control did
    best."""
    if len(audited) < 2 or len(control) < 2:
        return None
    rng = random.Random(0)
    got = []
    for _ in range(draws):
        a = _rate(rng.choices(audited, k=len(audited)))
        c = _rate(rng.choices(control, k=len(control)))
        if a is None or not c:
            return None
        got.append(a / c - 1)
    got.sort()
    return round(got[int(len(got) * 0.025)], 3), round(got[int(len(got) * 0.975)], 3)


def report(output_dir: str | Path) -> dict[str, Any]:
    """Both arms so far: PRs dealt, how many the post-merge audit has read, and their introduced MEDIUM+ findings per
    1,000 added lines, with the change and its 95% interval."""
    from auditor.trust_metrics import load_merge_audits

    after: dict[tuple[str, int], int] = {}
    for row in load_merge_audits(output_dir):
        by_pr = row.get("introduced_by_pr") or {}
        for n in row.get("prs") or []:
            sev = by_pr.get(str(n)) or {}
            after[(str(row.get("repo")), int(n))] = sum(int(sev.get(s) or 0) for s in SEVERITIES)
    states = {k: s for k, s in _states(output_dir).items() if s.dealt and s.dealt.get("eligible")}
    rows: dict[str, list[tuple[int, int]]] = {AUDITED: [], CONTROL: []}
    dealt: Counter[str] = Counter()
    for key, st in states.items():
        assert st.dealt is not None
        arm = str(st.dealt["arm"])
        dealt[arm] += 1
        if key in after and arm in rows:
            rows[arm].append((int(st.dealt["added"]), after[key]))
    done = [s for s in states.values() if s.done]
    ids = [(s, f["id"]) for s in done for f in (s.done or {}).get("findings") or []]
    said = Counter(str((s.answers or {}).get(i, {}).get("answer") or "unanswered") for s, i in ids)
    a, c = _rate(rows[AUDITED]), _rate(rows[CONTROL])
    iv = _interval(rows[AUDITED], rows[CONTROL])
    usd = [r.get("usd") for s in states.values() for r in (*s.failures, *([s.done] if s.done else []))]
    return {
        "enabled": enabled(), "share_pct": limits.number("pr_audit.share_pct"),
        "min_added_lines": limits.count("pr_audit.min_added_lines"),
        "since": min((str(s.dealt["at"]) for s in states.values() if s.dealt), default=None),
        "arms": [{"arm": arm, "dealt": dealt[arm], "merged": len(rows[arm]), "lines": sum(x for x, _ in rows[arm]),
                  "findings": sum(n for _, n in rows[arm]), "per_1000_lines": _rate(rows[arm])}
                 for arm in (AUDITED, CONTROL)],
        "change": round(a / c - 1, 3) if a is not None and c else None,
        "change_low": iv[0] if iv else None, "change_high": iv[1] if iv else None,
        "audits": {"done": len(done), "failed": sum(1 for s in states.values() if s.failures and not s.done),
                   "findings": len(ids), "fixed": said["fixed"], "dismissed": said["dismissed"],
                   "unanswered": said["unanswered"], "usd": round(sum(u for u in usd if u), 4)},
    }


def render(r: Mapping[str, Any]) -> str:
    """The report as the CLI prints it."""
    out = [f"Pre-merge audit trial: PRs adding {r['min_added_lines']}+ lines, {r['share_pct']:g}% audited"
           + ("" if r["enabled"] else " (off)") + (f", since {r['since'][:10]}" if r["since"] else ", nothing dealt yet")]
    for a in r["arms"]:
        rate = "no rate yet" if a["per_1000_lines"] is None else f"{a['per_1000_lines']:.2f} per 1,000 lines"
        out.append(f"  {a['arm']:<8} {a['dealt']} dealt, {a['merged']} read after merging, "
                   f"{a['findings']} MEDIUM+ introduced: {rate}")
    if r["change_low"] is None:
        out.append("  Too few merged PRs in both arms to compare.")
    else:
        sure = r["change_high"] < 0 or r["change_low"] > 0
        out.append(f"  Change {r['change']:+.0%} (95% interval {r['change_low']:+.0%} to {r['change_high']:+.0%})"
                   + ("" if sure else ": could still be chance"))
    x = r["audits"]
    out.append(f"  Audits: {x['done']} done, {x['failed']} failed, ${x['usd']:.2f}. Findings: {x['findings']} "
               f"({x['fixed']} fixed, {x['dismissed']} dismissed, {x['unanswered']} unanswered)")
    return "\n".join(out)
