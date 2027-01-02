"""The work page (``/ui/work``): every pack the repos need done, of every kind, to select and hand to an agent.

The findings page only lists the findings of one repo-audit run, so packs of other kinds (diff
reviews, architecture violations, module cycles, extractions, class guards, invariants) and finding
packs a later run didn't re-report had no hand-off and piled up. This page lists them all, for one repo or
every repo, and its History tab the progress over time.

Two parts, split by cost:

* :func:`work_data`, and :func:`queue` and :func:`history` (the parts a page of the web app needs), serve from the
  pack index, like the packs board: one JSON read, no pack files, so they cost the same however many packs a repo
  has accumulated.
* :func:`refresh` runs inside the nightly trust refresh, which has already loaded every pack with its
  ``status_history``. It writes ``work_trend.json`` (closures per week by outcome, from the status
  history, so it goes back to the start) and appends one backlog snapshot per repo per day to
  ``work_history.jsonl`` (append-only). A pack that was never touched carries no reliable date it
  was opened (``provenance.detected_at`` moves with every rescan), so the backlog's history is the
  snapshots, from the first night this ran, not a reconstruction.

Nothing here changes a pack, its status or a gate.

The hand-off is ``GET /audit/work/handoff`` (MCP ``work_handoff``): the page copies one line that fetches
the instructions from it, so a loop can call it without the page. Every agent hand-off takes this shape, a
UI form plus an API route, and the findings page's copy buttons use the same route.
"""
from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor import agent_tokens, pack_feedback, stigmergy, trailers, untrusted
from auditor.fsutil import atomic_write_text
from auditor.person_packs import person_only
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

TREND_NAME = "work_trend.json"
HISTORY_NAME = "work_history.jsonl"
TREND_WEEKS = 26
SNAPSHOT_DAYS = 180

# Context, not work: the world model is what every bundle opens with.
NOT_WORK = frozenset({"world_model"})
KIND_LABEL = {
    "nightly": "Finding", "finding": "Finding", "diff_audit": "Diff review", "architecture": "Architecture",
    "module_cycle": "Module cycle", "private_import": "Private import", "extraction": "Extraction",
    "class_guard": "Class guard", "invariants": "Invariant", "readiness": "Readiness",
    "rule_fix": "Rule fix", "verification": "Verification",
}
# Status → the group the page counts it in. Unknown statuses count as open work.
GROUP = {"open": "todo", "claimed": "in_flight", "in_progress": "in_flight", "unverified": "unverified",
         "resolved": "resolved", "wontfix": "wontfix", "obsolete": "obsolete"}
SNAPSHOT_GROUPS = ("todo", "in_flight", "unverified")
OUTCOMES = ("resolved", "wontfix", "obsolete")
HANDED_OVER = ("open", "unverified")  # the statuses a hand-off takes
CLOSED_GROUPS = ("resolved", "wontfix", "duplicate", "obsolete")
GROUPS = (*SNAPSHOT_GROUPS, *CLOSED_GROUPS)  # every group a pack can be in, as the page's filter names them
_SEV_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
# Worked first, in severity order; below them recency outranks severity (see work_order).
FIRST_SEVERITIES = ("CRITICAL", "HIGH")


def work_order(e: dict[str, Any]) -> tuple[Any, ...]:
    """The order packs are worked in (the pack loop, ``packs_next`` and the hand-off), for an index entry.

    CRITICAL, then HIGH, then the rest. Within each: a diff audit's finding on a line the merge introduced before
    any other (pre-existing code, a nightly scan's), then the most recently seen (``detected_at``, refreshed by every
    re-report), then severity, then score. Since 2026-12-12 an introduced finding ended in a PR in 67% of sessions,
    a pre-existing one in 43%, and the findings already fixed before they were reported were all pre-existing. Recent
    first keeps the work on the code as it is now, and leaves older packs to pack GC while the backlog grows."""
    sev = str(e.get("severity") or "").upper()
    rank = _SEV_RANK.get(sev, 5)
    seen = _ts(e.get("detected_at"))
    return (rank if sev in FIRST_SEVERITIES else len(FIRST_SEVERITIES),
            0 if e.get("diff_origin") == "introduced" else 1,
            -seen.timestamp() if seen else 0.0,  # no date: after every dated pack
            rank, -float(e.get("score") or 0), str(e.get("id") or ""))


def kind_label(kind: str) -> str:
    return KIND_LABEL.get(kind, kind.replace("_", " ").capitalize() if kind else "Other")


def is_work(entry_kind: str) -> bool:
    return entry_kind not in NOT_WORK


def _ts(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _week(d: datetime) -> str:
    """The Monday that starts *d*'s ISO week."""
    return (d - timedelta(days=d.weekday())).date().isoformat()


def _index_entries(out: Path) -> list[dict[str, Any]]:
    """The pack index's entries. Read here, not through the UI modules: the trust refresh imports this module,
    and the UI modules import the trust metrics (test_own_structure)."""
    try:
        data = json.loads((out / "agent_packs" / "INDEX.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return list(data.get("packs") or []) if isinstance(data, dict) else []


def _one_line(text: Any) -> str:
    """*text* on one line, so a title or path can't add rows to the list it sits in."""
    return " ".join(str(text or "").split())


def _rel(repo: str, path: str) -> str:
    """Repo-relative path: stored paths are absolute on the audit host (the same rule as the findings page)."""
    marker = f"/{repo}/"
    return path.split(marker, 1)[1] if marker in path else path


# ── nightly: closures per week and backlog snapshots ─────────────────────────

def closures(packs: list[Any], now: datetime, weeks: int = TREND_WEEKS) -> dict[str, list[dict[str, Any]]]:
    """Repo → one row per week (oldest first, the last *weeks* weeks): how many packs moved into each
    closed outcome. A pack that moves into the same outcome twice in a row counts once; one reopened and
    closed again counts each time it closed."""
    start = _week(now - timedelta(weeks=weeks - 1))
    span = [_week(now - timedelta(weeks=i)) for i in range(weeks - 1, -1, -1)]
    by_repo: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    for p in packs:
        if not p.repo or not is_work(p.kind):
            continue
        prev = None
        for h in p.history:
            st = h.get("status")
            if st is None:
                continue
            if st in OUTCOMES and st != prev:
                at = _ts(h.get("at"))
                if at and _week(at) >= start:
                    by_repo[p.repo][_week(at)][st] += 1
            prev = st
    return {repo: [{"week": w, **{o: wk[w][o] for o in OUTCOMES}} for w in span]
            for repo, wk in sorted(by_repo.items())}


def snapshot(packs: list[Any]) -> dict[str, dict[str, int]]:
    """Repo → how many packs sit in each open group right now."""
    out: dict[str, Counter] = defaultdict(Counter)
    for p in packs:
        if p.repo and is_work(p.kind):
            g = GROUP.get(p.status, "todo")
            if g in SNAPSHOT_GROUPS:
                out[p.repo][g] += 1
    return {repo: {g: c[g] for g in SNAPSHOT_GROUPS} for repo, c in sorted(out.items())}


def _read_history(path: Path) -> list[dict[str, Any]]:
    rows = []
    try:
        lines = read_text_lenient(path).splitlines()  # a bad byte spoils only its own row
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("date") and row.get("repo"):
            rows.append(row)
    return rows


def refresh(output_dir: str | Path, packs: list[Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Append today's backlog snapshot (once per repo per day) and rewrite ``work_trend.json``."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    today = now.date().isoformat()
    hist_path = out / HISTORY_NAME
    rows = _read_history(hist_path)
    have = {(r["date"], r["repo"]) for r in rows}
    snap = snapshot(packs)
    # Repos that had open work before and have none now get a zero row, so their line reaches the floor.
    known = {r["repo"] for r in rows}
    new = [{"date": today, "repo": repo, **snap.get(repo, dict.fromkeys(SNAPSHOT_GROUPS, 0))}
           for repo in sorted(set(snap) | known) if (today, repo) not in have]
    if new:
        with hist_path.open("a", encoding="utf-8") as fh:  # append-only: a line is never rewritten
            for r in new:
                fh.write(json.dumps(r) + "\n")
        rows += new
    since = (now - timedelta(days=SNAPSHOT_DAYS)).date().isoformat()
    snaps: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in sorted(rows, key=lambda r: r["date"]):
        if r["date"] >= since:
            snaps[r["repo"]].append({"date": r["date"], **{g: int(r.get(g) or 0) for g in SNAPSHOT_GROUPS}})
    weekly = closures(packs, now)
    trend = {"generated_at": now.isoformat(), "weeks": TREND_WEEKS,
             "repos": {repo: {"closed": weekly.get(repo, []), "backlog": snaps.get(repo, [])}
                       for repo in sorted(set(weekly) | set(snaps))}}
    atomic_write_text(out / TREND_NAME, json.dumps(trend, indent=1))
    return trend


def refresh_quietly(output_dir: str | Path, packs: list[Any], **kw: Any) -> None:
    """:func:`refresh`, for the trust refresh: the work page's trend failing never fails the trust report."""
    try:
        refresh(output_dir, packs, **kw)
    except Exception:  # the trend is a page's chart; the trust report it rides with must still be written
        logger.exception("work trend refresh failed")


# ── the page's data ──────────────────────────────────────────────────────────

def _load_trend(out: Path) -> dict[str, Any]:
    try:
        data = json.loads((out / TREND_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


MAX_HANDOFF = 25      # packs per repo in one hand-off: agents stall on long lists
MAX_IDS = 500         # ids read from one request
# What closes a pack of each kind, said once per kind present in a hand-off. The brief says it again in full.
KIND_NOTES = {
    "extraction": "Extraction packs take several PRs: a passing validate_patch moves one to in_progress, and the "
                  "nightly sync resolves it once no copy is left on dev.",
    "module_cycle": "Module-cycle packs resolve only when the structure scan finds no cycle on the patched tree and the "
                    "tests ran; follow the approved note on what to move.",
    "private_import": "Private-import packs resolve only when the structure scan no longer finds the import on the "
                      "patched tree and the tests ran.",
    "architecture": "Architecture packs are policy violations from the ecosystem run: fix the call or import the "
                    "brief names; the next ecosystem run closes the pack once it no longer reports it.",
    "class_guard": "Class-guard packs ask for one guard (a check) for a whole finding class; its child packs close as "
                   "the proven guard's rule stops firing on them. A guard is per repo: the class pack resolves only once every "
                   "repo with open findings in the class has a proven guard or an exemption.",
    "invariants": "Invariant packs ask you to verify or record an ownership or contract fact; the brief says how.",
    "readiness": "Readiness packs ask for a repo-level guard (CI, config or agent docs): a passing validate_patch "
                 "moves one to in_progress, and the nightly readiness check resolves it once it passes on dev.",
    "rule_fix": "Rule-fix packs ask for a scanner rule (or its exclusion) to be fixed after pack-loop sessions judged its "
                "findings false positives; the brief lists them. A rule change needs a harness-change record.",
    "verification": "Verification packs (#917) ask for an executable property-based or stateful model test on the cited "
                    "module; validate_patch resolves them when the new property test runs and passes (or repros a latent "
                    "bug you also fix).",
    "diff_audit": "Diff-review packs come from a review of one change; check the finding still applies on dev first.",
}


AUTH_HEADER = '-H "X-API-Token: $AI_AUDIT_AGENT_TOKEN"'
# Every write but the pack loop's: its sessions get their own model's token, so naming the model could only go wrong.
WRITE_HEADERS = f'{AUTH_HEADER} -H "{agent_tokens.AGENT_HEADER}: <your listed agent id>"'

NAMED = (f" {agent_tokens.AGENT_HEADER} says which model you are: the API refuses the write when the token is another "
         "agent's, so send it with every write.")


def api_note(base: str, *, loop: bool = False) -> str:
    """Where the audit API is, whose token its writes take, and that the MCP tools do the same: the one statement every
    hand-off (the work hand-off, ``clear_packs``) opens with. *loop*: for a pack-loop session, which holds its own
    model's token already."""
    return (f"Audit API: {base}. Status changes, feedback and validate_patch need "
            f"{AUTH_HEADER if loop else WRITE_HEADERS}: your own agent token, AI_AUDIT_AGENT_TOKEN (the pack loop sets it "
            "for its sessions; anywhere else load it as below, since one already set may be another model's)."
            + ("" if loop else NAMED) +
            " Never send AI_AUDIT_API_TOKEN: that shared token is for people and the CLI. "
            + agent_tokens.SUITE_TOKEN_STEP + " If this API is connected as the ai-audit MCP server, its "
            "tools (pack_brief, pack_set_status, validate_patch, pack_feedback, pr_summary) do the same as the curl "
            "commands below.")


# Without it agents sent one patch once per pack, and every call ran the validator again.
SEVERAL_PACKS = (
    "When one patch fixes several packs, send it once for all of them, not once per pack: \"pack_ids\": [\"<id>\", "
    "\"<id>\"] in place of \"pack_id\", 25 packs at most. In such a call a pack that cites no file needs its tests named in "
    "\"pack_tests\", and an \"evidence_waiver\" applies to every pack, so send a pack that needs a waiver in its own call. "
    "Read each pack's result in the answer's \"packs\": the top-level \"pack\" and \"evidence\" describe only the first. ")


# A choice only a person can make: asked when there is someone to ask, else left for the triage list's `decide` tasks.
LOOP_CHOICE = ("If what to do is a person's choice (a breaking change, a version bump, a design question), the category is "
               "needs_human and the message has the question, the options and what each costs.")
USER_CHOICE = ("If what to do is the user's choice (a breaking change, a version bump, a design question), ask them: the "
               "question, two to four options with what each gains, costs and breaks, and the one you recommend. "
               "Then act on their answer. If agents had refused the pack (it was named as needing a decision), only the user "
               "can record it, on the decision page: no agent's token may. If they can't answer now, or choose to "
               "wait for something, send \"needs_human\" with the same question and options (or what it waits for), and set "
               "the pack back to \"open\". A pack a person closed is only theirs to reopen: send \"reconsider\" with what "
               "they didn't have.")


def decision_page(base: str, pack_id: str = "") -> str:
    """Where a person answers what a refused pack waits on (``/ui/decisions``), at *pack_id* when given. Under the API's
    own base, which sends ``/ui`` addresses on to the web app."""
    return f"{base.rstrip('/')}/ui/decisions" + (f"?item={quote(pack_id, safe='')}" if pack_id else "")


# Without it a hand-off of 25 packs became one commit and one PR, so a revert or a harm label (#546) covered fixes
# that had nothing to do with each other. The agent judges what belongs together: no rule by file or class.
GROUPING = (
    "Grouping, for the validate, commit and PR steps above (they run per group, not per pack):",
    "- One commit per root cause. Packs that one change fixes share a commit; unrelated fixes never do, even in one "
    "file or one class. Commit each group with the trailers pr-summary gives for its own packs, so one fix can be "
    "reverted and blamed on its own.",
    "- A PR may carry several such commits. A gated change gets a PR of its own, from its own branch off origin/dev: a "
    "pack that needs a person first, or a change to auth, secrets, migrations, data deletion or another sensitive "
    "area. Split other unrelated fixes into their own PRs too where a reviewer would read them more easily apart.",
    "- Validate once per PR, its whole diff against dev with all its packs in \"pack_ids\", and again if the diff "
    "changes: a PR is matched to its proof by its diff. The PR's title and \"Audit packs\" section come from "
    "pr-summary with all its packs.",
)

LOOP_COASSIGN_GROUPING = (
    "Co-assigned bundle rules (these packs share a blast radius on this single worktree branch):",
    ("- Validate all packs you fixed together in one validate_patch call with \"pack_ids\": [\"<id>\", ...], naming each "
     "pack's repro test in \"pack_tests\"."),
    ("- Unproven-pack quarantine: include in pr-summary (?packs=...) and commit Pack: trailers ONLY the pack ids that "
     "validate_patch resolved with evidence on your final diff. If any co-assigned pack is wrong, blocked, or could not "
     "be proven, revert any partial edit specific to it, record feedback if appropriate, set that pack back to \"open\" "
     "(or \"wontfix\" if wrong), re-validate the remaining diff if changed, and open the PR carrying ONLY the resolved "
     "packs so an unproven passenger never taints the PR's merge trust."),
)


def pack_steps(base: str, repo: str, *, loop: bool = False, multi: bool = False, named: bool = False) -> list[str]:
    """The steps from claiming one pack to its PR, unnumbered: the one copy every hand-off numbers into its list (the
    work hand-off after reading the brief, ``clear_packs`` after asking for the next pack). *loop* (the pack loop, one
    pack a session) ends at the open PR and leaves out :data:`SEVERAL_PACKS`. *named*: a person picked these packs, so
    their claim passes the cap on open PRs (``auditor/pr_cap.py``), as the loop's does."""
    auth = AUTH_HEADER if loop else WRITE_HEADERS
    return [
        f"Claim it: curl -s -X POST {base}/audit/packs/<id>/status -H 'Content-Type: application/json' {auth} "
        + ("-d '{\"status\":\"claimed\",\"take_reserved\":true,\"take_past_cap\":true}'. A 409 means another agent holds it: "
           "skip that pack. Both flags are for the pack you were given: claim any other pack without them, and leave one "
           "that gets a 409."
           if loop else "-d '{\"status\":\"claimed\"" + (',"take_past_cap":true' if named else "") + "}'. A 409 means another "
                        "agent holds it, or it is reserved for a comparison: skip that pack."
                        + (" take_past_cap is for the packs a person named, these: claim any other without it." if named else
                           " One that lists open PRs to clear means the repo has too many: clear one of those first, then "
                           "claim again.")),
        "Check it against the current code. If it is wrong or blocked, say why with "
        f"POST {base}/audit/packs/<id>/feedback with JSON {{\"category\": \"<{'|'.join(pack_feedback.STOP_CATEGORIES)}>\", "
        "\"message\": \"<what you saw and tried, 10+ characters>\", \"agent\": \"<tool>:<model>\"} (blocked_on_repo when the "
        "fix waits on a PR or issue: add \"blocked_on\": \"<URL>\" of it, or \"owner_repo\" when there is none), then set status \"wontfix\" (wrong) or back to \"open\" "
        "(blocked) with a note, and move on. If the finding is real but its fix lives in another repo scanned here, hand it "
        f"over: POST {base}/audit/packs/<id>/move with {{\"owner_repo\": \"<repo>\", \"path\": \"<path:line there, if known>\", "
        "\"reason\": \"<why there, 20+ characters>\"}. That closes this pack, so set no status. " + trailers.MOVE_LIMIT + " If it is already fixed on dev, prove it: validate_patch with the fixing "
        "commit's diff as the patch and \"base_ref\" set to that commit's parent. Never set \"resolved\" yourself: "
        "the API refuses it, because a pack resolves only with evidence. " + (LOOP_CHOICE if loop else USER_CHOICE),
        "Fix it, with a test where one fits. Packs in the same file may be one fix; claim them all. If the flagged code "
        "copies a pattern from elsewhere in the repo, fixed or not, send the same feedback call with \"category\": "
        "\"root_example\" and \"copied_from\": \"<path>:<line>\" of the original, so the root gets fixed, not each copy.",
        f"Validate: POST {base}/audit/validate_patch "
        "{\"repo\": \"" + repo + "\", \"patch\": \"<unified diff>\", \"pack_id\": \"<id>\"}. Name your test with \"pack_tests\": {\"<id>\": [\"tests/test_x.py::test_y\"]} when its "
        "file isn't named for the cited module. " + ("" if (loop and not multi) else SEVERAL_PACKS) + "A pass with evidence "
        "resolves the pack; on a fail, fix and re-run. A 429 means the validator is busy: sleep for "
        "its Retry-After header's seconds, then resend, never sooner. If it times out or can't run the tests, don't retry: open the PR as a draft; registering it labels it "
        "needs-evidence (house rules §2) and a nightly pass re-validates it.",
        f"Commit with the trailers from curl -s \"{base}/audit/pr-summary?packs=<id>&evidence=<kind>\" "
        "(the evidence kind validate_patch reported), its \"title\" as the commit's subject, never the finding's "
        "title.",
        trailers.LOOP_PR_STEP if loop else trailers.PR_STEP,
    ]


Reserved = Callable[[list[str]], dict[str, str]]  # of some pack ids, those kept for one agent and why


def handoff(output_dir: str | Path, repo: str, ids: list[str], *, base_url: str, loop: bool = False,
            reserved: Reserved | None = None, named: bool = False) -> dict[str, Any]:
    """The agent instructions for working the packs *ids* in *repo*: the text the work page copies, and what
    an agent or an autonomous loop reads from ``GET /audit/work/handoff`` without the page.

    Only work packs of *repo* that are open or unverified are handed over, the :data:`MAX_HANDOFF` most severe
    of them; anything else is listed in ``skipped`` with why. Reads the pack index, not the pack files.

    *loop* is the unattended pack loop's variant (:mod:`auditor.pack_loop`): its last step stops at the open PR
    (:data:`trailers.LOOP_PR_STEP`), because the loop's CI pass, not the session, follows CI. Everything else
    is the same text, but for the claim, which may take a pack reserved for a comparison. *named*: a person picked these
    packs, so their claim says so (:func:`pack_steps`).

    *reserved* (``clear_packs.reserved_reasons``) answers which ids are kept for one agent, and why; those are skipped,
    except for the loop. The caller passes it: this module may not reach what it reads."""
    return _handoff(_index_entries(Path(output_dir)), repo, ids, base_url=base_url, output_dir=output_dir, loop=loop,
                    reserved=reserved, named=named)


def _wanted(ids: list[str]) -> tuple[list[str], list[dict[str, str]]]:
    """The distinct ids, the first :data:`MAX_IDS` of them, and a skipped entry for each one past that."""
    distinct = list(dict.fromkeys(i.strip() for i in ids if i and i.strip()))
    return distinct[:MAX_IDS], [{"id": i, "why": f"over the {MAX_IDS}-id limit of one request"}
                                for i in distinct[MAX_IDS:]]


def _handoff(entries: list[dict[str, Any]], repo: str, ids: list[str], *, base_url: str,
             output_dir: str | Path | None = None, loop: bool = False,
             reserved: Reserved | None = None, named: bool = False) -> dict[str, Any]:
    wanted, skipped = _wanted(ids)
    by_id = {e.get("id"): e for e in entries}
    # the loop deals a sample's packs itself (pack_loop.route), so its own hand-off keeps them
    held_for = reserved(wanted) if reserved and not loop else {}
    packs = []
    refused: dict[str, str] = {}  # pack id → the category agents refused it with
    for pid in wanted:
        e = by_id.get(pid)
        if e is None:
            skipped.append({"id": pid, "why": "no such pack"})
        elif e.get("repo") != repo:
            skipped.append({"id": pid, "why": f"belongs to {e.get('repo')}, not {repo}"})
        elif not is_work(str(e.get("kind") or "")):
            skipped.append({"id": pid, "why": "context for agents, not work"})
        elif str(e.get("status") or "open") not in HANDED_OVER:
            skipped.append({"id": pid, "why": f"status is {e.get('status')}: only open or unverified packs are handed over"})
        elif output_dir is not None and (blocked := pack_feedback.blocked_on_repo(output_dir, pid)):
            # an agent already said the fix lives elsewhere (#346): don't make the next one re-check it
            # the report itself is an agent's text: it stays in the brief, where it is fenced
            where = blocked.get("blocked_on") or "no PR or issue named"
            skipped.append({"id": pid, "why": f"blocked on another repo ({str(blocked.get('at') or '')[:10]}): {where}"})
        elif pid in held_for:
            skipped.append({"id": pid, "why": held_for[pid]})
        elif output_dir is not None and (refusal := pack_feedback.refused(output_dir, pid)):
            if loop:  # nobody to ask
                skipped.append({"id": pid, "why": f"agents refused it ({refusal.get('category')}): it waits for a "
                                                  "person's decision"})
                continue
            # only a block still holds it, under another report: no decision lifts that, and somebody named the pack
            if asks := [f for f in pack_feedback.pack_refusals(output_dir, pid) if f.get("category") != "blocked_on_repo"]:
                refused[pid] = str(asks[-1].get("category"))
            packs.append(e)
        else:
            packs.append(e)
    packs.sort(key=work_order)
    # The cap after the sort, so the first in work order go first however the ids were ordered.
    skipped += [{"id": e.get("id"), "why": f"over the {MAX_HANDOFF}-pack cap: hand it over in the next batch"}
                for e in packs[MAX_HANDOFF:]]
    packs = packs[:MAX_HANDOFF]
    base = base_url.rstrip("/")
    kinds = list(dict.fromkeys(str(e.get("kind") or "") for e in packs))
    n = len(packs)
    lines = [
        f"Work {'this pack' if n == 1 else f'these {n} packs'} from the ai-code-auditor in {repo}. "
        f"{'It has' if n == 1 else 'Each has'} a brief with the code, what to change and what proves it done.",
        "",
        api_note(base, loop=loop),
        f"Work on a branch cut from origin/dev of {repo}{'' if (n == 1 or loop) else ', one per PR'}.",
        "",
        "For each pack:",
        f"1. Read the brief: curl -s {base}/audit/packs/<id>/brief",
        *[f"{i}. {step}" for i, step in enumerate(pack_steps(base, repo, loop=loop, multi=n > 1, named=named), start=2)],
    ]
    if n > 1 and not loop:
        lines += ["", *GROUPING]
    elif n > 1 and loop:
        lines += ["", *LOOP_COASSIGN_GROUPING]
    notes = [KIND_NOTES[k] for k in kinds if k in KIND_NOTES]
    if notes:
        lines += ["", "By kind:", *[f"- {t}" for t in notes]]
    held: dict[str, list[str]] = {}
    for e in packs:
        if why := person_only(e):
            held.setdefault(why, []).append(str(e.get("id")))
    if held:
        lines += ["", "Needs a person first. Before you claim any of these packs, tell the user what you would change and "
                  "get their agreement; with nobody to ask, leave them. Record each such change with `ai-audit "
                  "harness-change add` (why, the metric that judges it, better or hold):",
                  *[f"- {', '.join(ids_)}: {why}" for why, ids_ in held.items()]]
    if undecided := [f"{e['id']} ({refused[str(e['id'])]})" for e in packs if str(e["id"]) in refused]:
        lines += ["", f"Needs a decision first: {', '.join(undecided)}. Agents already refused these, so another try "
                  "without an answer ends the same way. For each, before you claim it: read the reports at the end of its "
                  "brief and check them against origin/dev. Then ask the user: say in a sentence or two what is wrong and "
                  "why agents stopped, give two to four options, each with what it gains, costs and breaks (fix it "
                  "despite the objection, a smaller fix, wait for a named event, wontfix: whichever are real here), and "
                  "say which you recommend. Never choose for them, and don't record the answer: only the user can, and the "
                  "API refuses it from any agent's token. Once they have chosen, give them the page for that pack, which "
                  "answer to press there (fix it, not a defect, or leave it) and a one or two line note to paste that says "
                  f"which way and why: {decision_page(base)}?item=<id>. Their own shell does the same: `ai-audit decide "
                  "answer <id> fix --version <as ai-audit decide list shows it> --note \"<which way>\"`. Then read the brief again: when it ends with a `decided` report "
                  "from a person, claim the pack and work it by the steps above. An answer not to fix it closes the pack, "
                  "with nothing left to do. If the user chooses to wait for an event, send \"needs_human\" that names it; if "
                  "they put it off, record nothing. Either way it stays on the page. With nobody to ask, leave these packs."]
    rows = []
    for e in packs:
        # repo-relative: the agent works in its own checkout, and a host path names this machine's layout
        path = _one_line(_rel(repo, str(e.get("file_path") or ""))) if e.get("file_path") else ""
        loc = f" · {path}{':' + str(e['line']) if e.get('line') else ''}" if path else ""
        rows.append(f"- {e.get('id')} · {kind_label(str(e.get('kind') or ''))} · "
                    f"{str(e.get('severity') or '').upper() or 'n/a'}{loc} — {_one_line(e.get('title'))}")
    # paths and titles are the scanned repo's text, so the list is one untrusted block (#272)
    lines += ["", untrusted.NOTE, "", "Packs, most severe first:", untrusted.block("\n".join(rows))]
    if output_dir is not None and packs:
        lines += stigmergy.handoff_lines(output_dir, repo, packs)
    if not packs:
        lines = [f"Nothing to hand over in {repo}: none of the selected packs is open or unverified."]
    # quoted: the URL goes inside a double-quoted curl the agent runs
    query = f"repo={quote(repo, safe='')}&ids={quote(','.join(str(e.get('id')) for e in packs), safe=',')}{'&named=1' if named else ''}"
    return {"repo": repo, "ids": [e.get("id") for e in packs], "skipped": skipped, "prompt": "\n".join(lines),
            "url": f"{base}/audit/work/handoff?{query}",
            # what the page copies: one line pointing at this route, so the text an agent works from comes
            # from the API, the same path a loop without the page would use
            "instruction": (f"Fetch your instructions from the ai-code-auditor and follow them: "
                            f"curl -s \"{base}/audit/work/handoff?{query}&format=text\"") if packs else ""}


def handoff_many(output_dir: str | Path, ids: list[str], *, base_url: str,
                 reserved: Reserved | None = None, named: bool = False) -> dict[str, Any]:
    """:func:`handoff` for ids from any number of repos (the findings page's batch can span several): one hand-off
    per repo, and one instruction that fetches each in turn. ``parts`` holds the per-repo hand-offs."""
    entries = _index_entries(Path(output_dir))
    by_id = {e.get("id"): e for e in entries}
    wanted, unknown = _wanted(ids)
    groups: dict[str, list[str]] = {}
    for pid in wanted:
        repo = (by_id.get(pid) or {}).get("repo")
        if repo:
            groups.setdefault(repo, []).append(pid)
        else:
            unknown.append({"id": pid, "why": "no such pack"})
    parts = [_handoff(entries, repo, group, base_url=base_url, output_dir=output_dir, reserved=reserved, named=named)
             for repo, group in sorted(groups.items())]
    live = [p for p in parts if p["ids"]]
    if len(live) == 1:
        instruction = live[0]["instruction"]
    elif live:
        instruction = "\n".join(["Fetch your instructions from the ai-code-auditor and follow them, one repo at a time "
                                 "(a branch per PR, cut from that repo's origin/dev):",
                                 *[f"- {p['repo']}: curl -s \"{p['url']}&format=text\"" for p in live]])
    else:
        instruction = ""
    prompt = "\n\n---\n\n".join(p["prompt"] for p in live) or \
        "Nothing to hand over: none of the selected packs is open or unverified."
    return {"repo": "", "repos": [p["repo"] for p in live], "ids": [i for p in live for i in p["ids"]],
            "skipped": unknown + [s for p in parts for s in p["skipped"]], "prompt": prompt,
            "url": live[0]["url"] if len(live) == 1 else "", "instruction": instruction, "parts": parts}


def repo_path(e: dict[str, Any]) -> str:
    """An index entry's file, repo-relative; "" when it has none."""
    return _rel(str(e["repo"]), str(e.get("file_path") or "")) if e.get("file_path") else ""


def work_entries(out: Path) -> list[dict[str, Any]]:
    return [e for e in _index_entries(out) if e.get("repo") and is_work(str(e.get("kind") or ""))]


def _repos(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each repo with packs and its open-work counts, for the picker."""
    per_repo: dict[str, Counter] = defaultdict(Counter)
    for e in entries:
        per_repo[e["repo"]][GROUP.get(str(e.get("status") or "open"), "todo")] += 1
    return [{"repo": r, "todo": c["todo"], "in_flight": c["in_flight"], "unverified": c["unverified"]}
            for r, c in sorted(per_repo.items())]


def _item(e: dict[str, Any]) -> dict[str, Any]:
    """One index entry as a row of the work page, without ``blocked``: that is read from the pack's feedback."""
    kind, status = str(e.get("kind") or ""), str(e.get("status") or "open")
    # A wontfix the dedupe made (``duplicate_of``) is bookkeeping, not a decision: its own group.
    group = "duplicate" if status == "wontfix" and e.get("duplicate_of") else GROUP.get(status, "todo")
    return {
        "id": e.get("id"), "title": e.get("title") or e.get("id"), "kind": kind, "kind_label": kind_label(kind),
        "severity": str(e.get("severity") or "").upper(), "score": e.get("score"), "status": status,
        "group": group, "status_updated_at": e.get("status_updated_at"),
        "path": repo_path(e),
        "line": e.get("line") or 0, "draft_pr_url": e.get("draft_pr_url") or "",
        "finding_class": e.get("finding_class") or "", "class_parent": e.get("class_parent") or "",
        "class_exception": bool(e.get("class_exception")), "repo": e["repo"], "detected_at": e.get("detected_at"),
    }


def _items(entries: list[dict[str, Any]], repo: str) -> list[dict[str, Any]]:
    """*repo*'s packs as rows (every repo's when *repo* is empty), most severe first."""
    items = [_item(e) for e in entries if not repo or e["repo"] == repo]
    items.sort(key=lambda i: (_SEV_RANK.get(i["severity"], 5), -float(i["score"] or 0), i["id"] or ""))
    return items


def work_data(output_dir: str | Path, repo: str = "") -> dict[str, Any]:
    """Every work pack in *repo* (all statuses: the page filters), its counts, and its trend.

    Without *repo*, only the repo list with each repo's open-work counts, for the picker."""
    out = Path(output_dir)
    entries = work_entries(out)
    trend = _load_trend(out)
    res: dict[str, Any] = {"repos": _repos(entries), "repo": repo, "trend_at": trend.get("generated_at")}
    if not repo:
        return res
    items = _items(entries, repo)
    by_kind: dict[str, Counter] = defaultdict(Counter)
    for i in items:
        by_kind[i["kind_label"]][i["group"]] += 1
    t = (trend.get("repos") or {}).get(repo) or {}
    res.update({
        "items": items,
        "counts": dict(Counter(i["group"] for i in items)),
        "by_kind": {k: dict(v) for k, v in sorted(by_kind.items())},
        "closed": t.get("closed") or [],
        "backlog": t.get("backlog") or [],
    })
    return res


def _kind_matches(item: dict[str, Any], kind: str) -> bool:
    """A kind filter names a kind's label (``Diff review``) or the kind itself (``diff_audit``, as the packs list's
    links did)."""
    return not kind or kind in (item["kind_label"], item["kind"])


def _class_matches(item: dict[str, Any], cls: str) -> bool:
    """A class's packs and its class pack."""
    return not cls or item["finding_class"] == cls or item["id"] == f"pack-class-{cls.replace('_', '-')}"


def queue(output_dir: str | Path, repo: str = "", *, show: str = "", kind: str = "", severity: str = "", q: str = "",
          cls: str = "", layer: str = "", sort: str = "severity", limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """One page of the packs that match the filters, in *repo* or, when it is empty, in every repo; :func:`work_data`
    answers all of a repo's at once, which for a big repo is megabytes.

    *show* and *severity* are comma-separated (groups of :data:`GROUPS`; severities), and a name that is neither
    matches nothing; *q* matches title, id, path or repo; *cls* a finding class's packs and its class pack. *layer*
    ``world_model`` lists the reference packs every bundle opens with instead of the work (``specialist``, the
    default). *sort*: ``severity`` (most severe, then highest score), ``updated`` (last moved) or ``found`` (newest).

    ``counts`` (per group) covers the repo, or every repo, whatever the other filters; ``kinds`` and ``classes`` the
    groups shown, so a filter's own choices don't vanish as it is used. ``next_up`` is the matching packs a hand-off
    would take: the most severe that are open or unverified and not refused (``pack_feedback.refused``), at most
    :data:`MAX_HANDOFF`, of the ``open`` there are, ``blocked`` of them blocked (each such row's ``blocked`` says why); ``next_up_repos`` names each one's repo, which its id may not (a
    page ticking them off-page can't read it from its rows). A hand-off without a repo takes them per repo."""
    out = Path(output_dir)
    entries = work_entries(out)
    if layer == "world_model":
        listed = [e for e in _index_entries(out) if e.get("repo") and not is_work(str(e.get("kind") or ""))]
    elif layer in ("", "specialist"):
        listed = entries
    else:
        listed = []
    items = _items(listed, repo)
    groups = {g.strip() for g in show.split(",") if g.strip()} or set(GROUPS)
    sevs = {s.strip().upper() for s in severity.split(",") if s.strip()}
    text = q.strip().lower()
    in_groups = [i for i in items if i["group"] in groups]
    rows = [i for i in in_groups if _kind_matches(i, kind) and _class_matches(i, cls) and (not sevs or i["severity"] in sevs)
            and (not text or any(text in str(i[k] or "").lower() for k in ("id", "title", "path", "repo")))]
    ready = [i for i in rows if i["status"] in HANDED_OVER and is_work(i["kind"])]
    # refused (and blocked) ones are dropped before the cap, or they would fill the same places every time
    blocked = pack_feedback.blocked_packs(output_dir, [i["id"] for i in ready])
    up = list(islice((i for i in ready if i["id"] not in blocked and not pack_feedback.refused(output_dir, i["id"])), MAX_HANDOFF))
    if sort in ("updated", "found"):
        never = datetime.min.replace(tzinfo=UTC)
        key = "status_updated_at" if sort == "updated" else "detected_at"
        rows.sort(key=lambda i: _ts(i[key]) or never, reverse=True)  # stable: ties keep their severity order
    page = [{**i, "blocked": pack_feedback.blocked_view(blocked.get(i["id"]))} for i in rows[offset:offset + limit]]
    return {"repos": _repos(entries), "repo": repo, "rows": page, "total": len(rows),
            "limit": limit, "offset": offset, "counts": dict(Counter(i["group"] for i in items)),
            "kinds": dict(sorted(Counter(i["kind_label"] for i in in_groups).items())),
            "classes": sorted({i["finding_class"] for i in in_groups} - {""}),
            "open": len(ready), "blocked": len(blocked), "next_up": [i["id"] for i in up],
            "next_up_repos": {i["id"]: i["repo"] for i in up}, "handoff_max": MAX_HANDOFF}


def history(output_dir: str | Path, repo: str = "") -> dict[str, Any]:
    """*repo*'s trend alone: packs closed per week by outcome, and the open backlog counted each night."""
    out = Path(output_dir)
    trend = _load_trend(out)
    t = (trend.get("repos") or {}).get(repo) or {}
    return {"repos": _repos(work_entries(out)), "repo": repo, "trend_at": trend.get("generated_at"),
            "closed": t.get("closed") or [], "backlog": t.get("backlog") or []}


def pack_row(output_dir: str | Path, pack_id: str) -> dict[str, Any] | None:
    """One pack's row and its repo, whatever page of the list it is on; None when no work pack has that id."""
    for e in work_entries(Path(output_dir)):
        if e.get("id") == pack_id:
            return {**_item(e), "blocked": blocked_now(output_dir, pack_id, str(e.get("status") or "open"))}
    return None


def blocked_now(output_dir: str | Path, pack_id: str, status: str) -> dict[str, Any] | None:
    """Why a hand-off would leave this pack out as blocked on another repo, for a page; None when it wouldn't."""
    if status not in HANDED_OVER:
        return None
    return pack_feedback.blocked_view(pack_feedback.blocked_on_repo(output_dir, pack_id))
