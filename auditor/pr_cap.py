"""The cap on open PRs agents can finish themselves: at or over it, clear some of those before a new pack.

Old PRs conflict and their work gets done again, so a repo may have ``agent_prs.max_open_per_repo`` (config/limits.yaml)
open PRs that an agent could move forward now (:mod:`auditor.pr_sort`'s ``agent`` group). :func:`check` decides one
claim; ``packs_next``, the bundle, the work hand-off, the claim route and both night loops ask it, and all answer with
the same list (:func:`clear_first`): the oldest first, what each needs and how to pick it up through the unblock flow.
PRs that wait for a person never count, however many there are.

**Never held back** (:data:`EXEMPT`): a HIGH or CRITICAL pack (or one raised to HIGH), a pack a person named
(``take_past_cap``, in the action log as ``take_reserved`` is), a fix for a red ``dev`` (``fixes_dev``, believed only
while GitHub says ``dev`` is red), a pack somebody holds already, and anything a person does. Only taking a pack asks
at all: releasing, resolving and validating don't.

**Nobody is stuck.** A new pack is refused only to an agent that can itself take one of the PRs counted. The count
holds only PRs somebody may work, but most are their author's alone, so an agent none of them is open to would
otherwise wait for others. Its claim goes through, and the answer says so. A review of a PR the same agent opened is
listed but doesn't refuse it: a session may not review its own work, and the server can't tell two sessions of one
agent apart. Nor does one whose newest commit it has reviewed, or whose merge the route refused it within the hour: what
is left there is its author's, CI's or the route's. A PR an agent gives up on (``needs-human``) or takes (a lease) leaves
the count, and so does one whose missing test is in, until the nightly sweep has tried it.
Green PRs leave it while ``dev`` is red, when the merge route refuses them all. A night loop waits only while it can run
a session on one of the PRs, or the merge bot would ask for one (:func:`for_loop`).

**The flag is a record, not a barrier.** The server can't tell who picked a pack. ``take_past_cap``, and the hand-off's
``named=1`` that tells an agent to send it, let any agent past; what they give is a line in the action log
(``pr_cap: named``) a person can check. The cap steers agents that follow their instructions.

**Unknown is open.** When GitHub can't be read, or anything here fails, the claim goes through and the count is
unknown. The count comes from a snapshot a minute or so old, so two agents may pass the limit by one.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import agent_pack, agent_tokens, limits, pr_sort, review_records, server_merge, unblock

logger = logging.getLogger(__name__)

LIMIT = "agent_prs.max_open_per_repo"
TOP = frozenset({"CRITICAL", "HIGH"})
LISTED = 10  # PRs an answer names; the rest are counted
# Why a claim wasn't held back, as the action log and the answers give it.
EXEMPT = ("severity", "named", "held_already", "person", "fixes_dev")
ASKED_FOR = timedelta(hours=1)  # how long a merge the route refused holds nobody back
REVIEWED = "has your review: waits for its author's answer, or for CI to read your marker"
ASKED = "the merge route refused it within the hour: its answer says why"
NEEDS = {
    "red": "red CI: fix it",
    "conflict": "conflicts with dev: merge origin/dev into it",
    "test_missing": "misses the test that proves it: add it and validate",
    "review": "waits for its pre-merge review: review it",
    pr_sort.MERGE: "green: ask the merge route for it (merge_pr, or POST /audit/autonomy/merge)",
}


@dataclass(frozen=True)
class Gate:
    """One answer: ``capped`` refuses a new pack. ``count`` is None when it isn't known."""
    repo: str
    capped: bool = False
    code: str = "under"  # under | over | unknown | none_workable | one of EXEMPT
    count: int | None = None
    limit: int = 0
    prs: list[dict[str, Any]] = field(default_factory=list)  # everything counted, oldest first
    why: str = ""

    @property
    def over(self) -> bool:
        """Whether an answer leads with the PRs to clear: at the limit, and not known to be closed to the asker. Wider
        than ``capped``, which needs to know the agent: a hand-off is often fetched with no token."""
        return self.count is not None and self.count >= self.limit and self.code in ("over", "person")

    def public(self) -> dict[str, Any]:
        """As the routes answer it. A PR's title is left out: it is the repo's text, and agents read this."""
        return {"repo": self.repo, "capped": self.capped, "code": self.code, "count": self.count, "limit": self.limit,
                "why": self.why, "prs": self.prs[:LISTED], "more": max(0, len(self.prs) - LISTED)}


def _can_take(agent: str, row: Mapping[str, Any]) -> bool:
    if row["need"] == pr_sort.MERGE:  # the route merges for the credited agent alone
        return unblock.may_push_commits(agent, str(row["author"]))
    return unblock.may_take(agent, {"author": row["author"], "state": row["need"]})


def _own_review(agent: str, row: Mapping[str, Any]) -> bool:
    return row["need"] == "review" and unblock.may_push_commits(agent, str(row["author"]))


def _done(out: Path, repo: str, agent: str, work: Sequence[Mapping[str, Any]]) -> dict[int, str]:
    """The PRs of *work* on whose newest commit *agent* has done its part, each with what they wait for now. Only ever
    lets a claim through."""
    return {**_reviewed(out, repo, agent, work), **dict.fromkeys(_refused(out, repo, agent, work), ASKED)} if agent else {}


def _reviewed(out: Path, repo: str, agent: str, work: Sequence[Mapping[str, Any]]) -> dict[int, str]:
    """Those *agent* reviewed, or pushed its review's fixes to. Most records name no findings (the command agents are
    given doesn't) and say nothing more is owed: a review that left a finding posts no marker, and one with a marker waits
    for CI to read it. Only a review that says it found nothing, on a commit with no marker, still owes that."""
    at = {r["number"]: r["head"] for r in work if r["need"] == "review"}
    if not at:
        return {}
    return {r["pr"]: REVIEWED for r in review_records.listing(out, repo=repo, limit=1000)["records"]
            if (head := at.get(r["pr"])) and unblock.may_push_commits(agent, r["reviewer"])
            and (head == r["fix_head"] or head == r["head"] and not _owes_marker(r))}


def _owes_marker(record: Mapping[str, Any]) -> bool:
    return record["findings"] == 0 and record["marked"] is False


def _refused(out: Path, repo: str, agent: str, work: Sequence[Mapping[str, Any]], *, now: datetime | None = None) -> set[int]:
    """Those whose merge *agent* asked for in the last :data:`ASKED_FOR` and the route refused, or couldn't settle: it
    checks more when asked than it says ahead (``server_merge.NOT_PREVIEWED``), and asking again at once changes nothing."""
    at = {r["number"]: r["head"] for r in work if r["need"] == pr_sort.MERGE}
    since = (now or datetime.now(UTC)) - ASKED_FOR
    return {r["pr"] for r in (server_merge.read_log(out) if at else ())
            if r.get("repo") == repo and r.get("head") and at.get(r.get("pr")) == r["head"]
            and r.get("outcome") in ("refused", "error") and _after(r.get("at"), since)
            and unblock.may_push_commits(agent, str(r.get("agent") or ""))}


def _after(at: Any, since: datetime) -> bool:
    try:
        return datetime.fromisoformat(str(at)) >= since
    except (TypeError, ValueError):
        return False


def _listed(agent: str, row: Mapping[str, Any], done: Mapping[int, str] | None = None) -> dict[str, Any]:
    need, mine = NEEDS[row["need"]], (done or {}).get(row["number"])
    if mine:
        need = mine
    elif _own_review(agent, row):
        need += " in a subagent with a fresh context if this session wrote it"
    elif row["need"] == "review":
        need += ", and post its marker comment if it left nothing to fix"
    return {"number": row["number"], "url": row["url"], "days": row["days"], "need": row["need"], "what": need,
            "author": row["author"], "yours": bool(agent) and not mine and _can_take(agent, row)}


def _gate(out: Path, repo: str, *, fixes_dev: bool = False) -> tuple[Gate, list[dict[str, Any]], bool]:
    """The repo's count with no agent in mind: (the gate, its agent work, whether ``fixes_dev`` lets this one by)."""
    limit = limits.count(LIMIT)
    if (most := pr_sort.tracked_count(out, repo)) < limit:  # can't be over: GitHub needn't be asked
        return Gate(repo, count=None, limit=limit, why=f"agents have at most {most} PRs open in {repo}"), [], False
    snap = pr_sort.snapshot(out, repo)
    work = [dict(r) for r in pr_sort.group(pr_sort.rows(out, repo, snap), "agent")]
    gate = Gate(repo, capped=len(work) >= limit, code="over" if len(work) >= limit else "under", count=len(work), limit=limit)
    return gate, work, fixes_dev and bool(snap["dev_red"])


def _allow(gate: Gate, code: str, why: str, prs: Sequence[dict[str, Any]] = ()) -> Gate:
    return Gate(gate.repo, False, code, gate.count, gate.limit, list(prs), why)


def _unknown(repo: str, exc: Exception) -> Gate:
    why = str(exc) if isinstance(exc, pr_sort.Unreadable) else type(exc).__name__
    return Gate(repo, code="unknown", why=f"how many PRs agents could finish in {repo} isn't known ({why}), so no pack is held back")


def check(output_dir: str | Path, repo: str, agent: str, *, severity: str = "", named: bool = False,
          fixes_dev: bool = False, held: bool = False) -> Gate:
    """Whether *agent* may take a new pack of *severity* in *repo*. *held*: somebody has the pack already. An *agent*
    of "" is a person, or a page reading for one: never refused, but told the count. Never raises."""
    if agent_tokens.is_job(agent):  # a job's token only releases: for what is offered it is nobody
        agent = ""
    if held or named or severity.upper() in TOP:
        code = "held_already" if held else "named" if named else "severity"
        return Gate(repo, code=code)
    try:
        gate, work, past = _gate(Path(output_dir), repo, fixes_dev=fixes_dev)
        done = _done(Path(output_dir), repo, agent, work) if gate.capped else {}
        listed = [_listed(agent, r, done) for r in work]
        if not gate.capped:
            return _allow(gate, "under", gate.why, listed)
        if not agent:
            return _allow(gate, "person", "", listed)
        if past:
            return _allow(gate, "fixes_dev", "dev is red and this pack is its fix", listed)
        if not any(p["yours"] and not _own_review(agent, r) for p, r in zip(listed, work, strict=True)):
            return _allow(gate, "none_workable", f"{repo} has {gate.count} open PRs agents can finish (limit {gate.limit}), "
                          f"but none that {agent} may take on its own, so this pack isn't held back", listed)
        return Gate(repo, True, "over", gate.count, gate.limit, listed,
                    f"{repo} has {gate.count} open PRs agents can finish (limit {gate.limit})")
    except pr_sort.Unreadable as exc:
        return _unknown(repo, exc)
    except Exception as exc:  # unknown is open: a cap that can't be worked out holds nobody back
        logger.exception("pr_cap: the count for %s failed", repo)
        return _unknown(repo, exc)


def for_loop(output_dir: str | Path, repo: str, *, per_pack_usd: float, budget_left: Callable[..., float]) -> Gate:
    """:func:`check` for an unattended run, which works each PR as its author: it skips *repo*'s new packs only when
    something of this host's can clear one of the PRs counted. Each is asked as its worker asks it: the CI pass
    (``pack_loop.session_for``), which has *budget_left* and *per_pack_usd* a session, and the merge bot
    (``merge_bot.asks_for``). Both follow the PRs in the loop's own record (its own and those adopted), not every one
    registered. Never raises."""
    out = Path(output_dir)
    try:
        gate, work, _ = _gate(out, repo)
        listed = [_listed("", r) for r in work]
        if not gate.capped:
            return _allow(gate, "under", gate.why, listed)
        if not _loop_can_clear(out, repo, work, per_pack_usd=per_pack_usd, budget_left=budget_left):
            return _allow(gate, "none_workable", f"{repo} has {gate.count} open PRs agents can finish (limit {gate.limit}), "
                          "but none the loop can run a session on, or ask the merge of, now", listed)
        return Gate(repo, True, "over", gate.count, gate.limit, listed,
                    f"{repo} has {gate.count} open PRs agents can finish (limit {gate.limit}): they come first")
    except pr_sort.Unreadable as exc:
        return _unknown(repo, exc)
    except Exception as exc:  # the same: an unreadable count stops no run
        logger.exception("pr_cap: the count for %s failed", repo)
        return _unknown(repo, exc)


def _loop_can_clear(out: Path, repo: str, work: Sequence[Mapping[str, Any]], *, per_pack_usd: float,
                    budget_left: Callable[..., float]) -> bool:
    from auditor import merge_bot, pack_loop, pr_scanner, suspension

    followed, classes = pack_loop._load_prs(out), pack_loop.finding_classes(out)
    bot_off = merge_bot.halted(out, pr_scanner.bot(merge_bot.NAME), datetime.now(UTC))

    def can_clear(row: Mapping[str, Any]) -> bool:
        if (p := followed.get(row["url"])) is None:
            return False
        if row["need"] != pr_sort.MERGE:
            return not pack_loop.session_for(out, p, row["need"], classes=classes, per_pack_usd=per_pack_usd,
                                             budget_left=budget_left).why
        author = pack_loop.pr_author(p)  # the row names the agent the route credits
        return (not bot_off and row["number"] not in _refused(out, repo, author, [row])
                and merge_bot.asks_for(author, row["url"], followed)
                and merge_bot.credited(author, {"agent": row["author"]})
                and not suspension.covering(repo, "", author, output_dir=out))

    return any(can_clear(r) for r in work)


# ── what an agent is told ────────────────────────────────────────────────────

def raised(output_dir: str | Path) -> frozenset[str]:
    """The packs a lower model failed, which count as HIGH (:mod:`auditor.pre_escalation`)."""
    from auditor import pre_escalation

    try:
        return frozenset(pre_escalation.load_store(output_dir)["packs"])
    except Exception:  # a store that can't be read raises no pack
        logger.exception("pr_cap: which packs were raised to HIGH isn't known")
        return frozenset()


def holds_back(output_dir: str | Path) -> Callable[[Mapping[str, Any]], bool]:
    """Whether the cap, once it holds, keeps an index entry from being claimed: one below HIGH that nobody holds."""
    top = raised(output_dir)

    def held_back(entry: Mapping[str, Any]) -> bool:
        return (str(entry.get("severity") or "").upper() not in TOP and str(entry.get("id")) not in top
                and str(entry.get("status") or "open") in agent_pack.CLAIMABLE_STATUSES)

    return held_back


def for_claim(output_dir: str | Path, pack_id: str, pack: Mapping[str, Any], agent: str, *, held: bool, named: bool,
              fixes_dev: bool) -> Gate:
    """:func:`check` for *agent* taking *pack* (its file's contents)."""
    severity = "HIGH" if pack_id in raised(output_dir) else str((pack.get("priority") or {}).get("severity") or "")
    return check(output_dir, str((pack.get("repo") or {}).get("name") or ""), agent, severity=severity, held=held,
                 named=named, fixes_dev=fixes_dev)


def for_bundle(output_dir: str | Path, repo: str, agent: str) -> tuple[Gate, Callable[[Mapping[str, Any]], bool] | None]:
    """:func:`check` for a bundle (the route's and ``ai-audit packs --bundle``), and what it leaves out, if anything."""
    gate = check(output_dir, repo, agent)
    return gate, holds_back(output_dir) if gate.over else None


def lead_bundle(gate: Gate, bundle: dict[str, Any], base_url: str) -> dict[str, Any]:
    """*bundle* with ``clear_first``, and its briefs opening with the PRs to clear, when the repo is over."""
    if not gate.over:
        return {**bundle, "clear_first": None}
    text = clear_first(gate, base_url)
    return {**bundle, "clear_first": {**gate.public(), "prompt": text}, "briefs_markdown": f"{text}\n\n{bundle['briefs_markdown']}"}


def lead_hand_off(output_dir: str | Path, answer: dict[str, Any], severities: Mapping[str, str], agent: str,
                  base_url: str) -> dict[str, Any]:
    """A work hand-off's *answer* (``work.handoff`` or ``handoff_many``) with the PRs to clear put before its steps, for
    each repo over its limit with a pack below HIGH in it (*severities*: pack id → severity)."""
    top = raised(output_dir)

    def led(part: dict[str, Any]) -> dict[str, Any]:
        if all(i in top or severities.get(i, "").upper() in TOP for i in part["ids"]):
            return part
        gate = check(output_dir, part["repo"], agent)
        return {**part, "prompt": f"{clear_first(gate, base_url)}\n\n---\n\n{part['prompt']}"} if gate.over else part

    if "parts" not in answer:
        return led(answer)
    parts = [led(p) for p in answer["parts"]]
    live = [p["prompt"] for p in parts if p["ids"]]
    return {**answer, "parts": parts, "prompt": "\n\n---\n\n".join(live) or answer["prompt"]}


def clear_first(gate: Gate, base_url: str) -> str:
    """The text every refusal and hand-off gives: the PRs to clear, oldest first, and how to take one. Numbers, ages
    and needs only, never a PR's own words."""
    base = base_url.rstrip("/")
    mine, others = [p for p in gate.prs if p["yours"]], [p for p in gate.prs if not p["yours"]]
    lines = [f"Clear open PRs first: {gate.repo} has {gate.count} open PRs agents can finish (limit {gate.limit}), and old "
             "ones conflict and get redone. No new pack there until it is under the limit. Oldest first:"]
    lines += [f"- #{p['number']} ({p['days']} days old, opened by {p['author']}): {p['what']}" for p in (mine or others)[:LISTED]]
    if left := len(gate.prs) - len((mine or others)[:LISTED]):
        lines.append(f"- and {left} more" + (", some of them only for other agents." if mine and others else "."))
    lines += [
        f"Take one with MCP unblock_list, then unblock_claim; without MCP, GET {base}/audit/work/unblock with your token, "
        f"then POST {base}/audit/work/unblock/{gate.repo}/<number>/claim. Its `steps` say what to do. A green one is on no "
        "such list: ask the merge route for it. One that only waits, for dev to be green, for CI or for another PR, needs "
        "no label from you: leave it and go on. One whose own fault you can't fix gets needs-human with the reason, as "
        "the steps say, and no longer counts. The count can be 90 seconds old: claim again after that. If none of them is "
        "yours to take, claim the pack: the server sees that and lets it through.",
        "Not held back: a HIGH or CRITICAL pack. Nor a pack a person named to you (claim it with \"take_past_cap\": true) "
        "or the fix for a red dev (\"fixes_dev\": true); both are recorded.",
    ]
    return "\n".join(lines)


def answer(output_dir: str | Path, repo: str, agent: str, base_url: str) -> dict[str, Any]:
    """``GET /audit/work/clear-first``: the gate for a pack below HIGH, and ``prompt``, the text to follow."""
    gate = check(output_dir, repo, agent)
    if gate.over:
        text = clear_first(gate, base_url)
    else:
        text = gate.why or f"{repo} has {gate.count} open PRs agents can finish (limit {gate.limit}): take new packs."
    url = f"{base_url.rstrip('/')}/audit/work/clear-first?repo={repo}"
    return {**gate.public(), "over": gate.over, "prompt": text,
            "instruction": "Fetch your instructions from the ai-code-auditor and follow them: "
                           f"curl -s -H \"X-API-Token: $AI_AUDIT_AGENT_TOKEN\" \"{url}&format=text\""}
