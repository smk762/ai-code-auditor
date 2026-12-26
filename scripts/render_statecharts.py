#!/usr/bin/env python3
"""Render docs/statecharts.md: the agent mix, the pack lifecycle and the merge and tag decisions as diagrams, in
Mermaid (GitHub renders it), from the code so the picture can't drift.

    python scripts/render_statecharts.py           # rewrite the doc
    python scripts/render_statecharts.py --check   # exit 1 when it differs (tests/test_statecharts.py)

The lifecycle's states, which of them a claim may take, which are offered and which count as open work come from
``auditor/agent_pack.py``'s constants; the edges are written here in plain words (who moves a pack, and how), and
rendering fails when a status has no words or an edge names one that doesn't exist. Each decision step carries the
line of code it stands for: rendering fails when that line is gone or the steps no longer run in that order.

The agent mix's models and shares come from the checked-in ``config/comparisons.yaml`` and ``config/models.yaml``,
through the pack loop's own ``comparisons.tier_mix``. They are read as they stand once every start and stop date in
the file has passed, so the doc changes only when a file does, never because a day went by.
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from auditor.comparisons import Arm, Comparison
    from auditor.model_registry import Mix

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DOC = ROOT / "docs" / "statecharts.md"

# What each status means, for the legend.
MEANING = {
    "open": "Waiting for an agent.",
    "claimed": "An agent holds it. Another claim is refused; only a forced claim (the holder's own) takes it.",
    "in_progress": "The holder is fixing it. Another claim is refused; only a forced claim (the holder's own) takes it.",
    "unverified": "validate_patch passed, but without the evidence the pack needs (a test that fails without the fix).",
    "resolved": "Fixed, proven by validate_patch, or closed by a person's override with a reason.",
    "wontfix": "Judged not a defect here, with a note saying why.",
    "obsolete": "The code it was about is gone.",
}

# (from, to, who does it and how). "CLAIMABLE" expands to every status a claim may take.
EDGES: tuple[tuple[str, str, str], ...] = (
    ("[*]", "open", "a scan reports a finding"),
    ("CLAIMABLE", "claimed", "agent claims"),
    ("claimed", "in_progress", "agent starts the fix"),
    ("claimed", "open", "agent releases the claim"),
    ("in_progress", "open", "agent releases the claim"),
    ("in_progress", "resolved", "validate_patch with evidence"),
    ("in_progress", "unverified", "validate_patch passes without evidence"),
    ("unverified", "resolved", "person overrides with a reason"),
    ("in_progress", "wontfix", "agent or person, with a note"),
    ("open", "obsolete", "pack GC, the code is gone"),
    ("wontfix", "open", "reported again, or a person reopens it"),
)


def _src(path: str, name: str) -> str:
    """The code of top-level function *name* in *path*, parsed (nothing imported or called) and printed back without
    comments or docstrings, so an anchor left only in prose, or in code after the function, doesn't count."""
    import ast

    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name), None)
    if fn is None:
        raise SystemExit(f"{path}: no function {name}: update scripts/render_statecharts.py")
    for node in ast.walk(fn):  # a bare string statement is prose: drop it, including else/finally
        for attr in ("body", "orelse", "finalbody"):
            if not isinstance(stmts := getattr(node, attr, None), list):
                continue
            kept = [s for s in stmts if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                                             and isinstance(s.value.value, str))]
            if len(kept) != len(stmts):  # an emptied else/finally still needs a statement
                setattr(node, attr, kept or [ast.Pass()])
    return ast.unparse(fn)


def in_order(path: str, name: str, anchors: list[str]) -> None:
    """Fail unless every anchor is in *name*'s source, in this order: the flowchart's steps are the code's."""
    body, at = _src(path, name), 0
    for a in anchors:
        i = body.find(a, at)
        if i < 0:
            where = "is gone" if a not in body else "runs earlier than the step before it"
            raise SystemExit(f"{path}:{name}: {a!r} {where}: update scripts/render_statecharts.py")
        at = i + len(a)


def _short(model: str) -> str:
    return model.rsplit("/", 1)[-1]


def _pct(share: float) -> str:
    return f"{share:.0f}%" if share >= 1 else "under 1%"


def _shares(mix: Mix, sep: str) -> str:
    """*mix*'s models with their shares, largest first (a tie keeps the config's order)."""
    return sep.join(f"{_short(a.model)} {_pct(a.share_pct)}" for a in sorted(mix.arms, key=lambda a: -a.share_pct))


def settled(comps: list[Comparison]) -> date:
    """The day from which no date in *comps* changes the deal any more: its latest start or stop."""
    days = [d for c in comps for d in (c.start, *(a.stop for a in c.arms)) if d]
    return max(days, default=date.min)


def tier_shares(tier: str, comps: list[Comparison], held: Callable[[Arm], bool] = lambda arm: False) -> Mix:
    """Who works *tier*'s packs, by the pack loop's own rule, once every date in *comps* has passed. An arm *held* back
    passes its packs on, exactly as a stopped one does."""
    from auditor import comparisons, model_registry

    shown = [replace(c, arms=tuple(replace(a, stop=date.min) if held(a) else a for a in c.arms)) for c in comps]
    return comparisons.tier_mix(tier, model_registry.REGISTRY.pack_loop_tiers[tier], today=settled(comps),
                                comparisons=shown)


def agent_mix(comps: list[Comparison] | None = None) -> str:
    from auditor import (
        comparisons,
        model_registry,
        model_scope,
        pack_loop,
        pre_escalation,
        providers,
    )

    in_order("auditor/pack_loop.py", "route", ["if use_task_routing()", "in OPUS_SEVERITIES", "security_reason(",
                                               "get_pack_escalation(", "comparisons.walk(", "TIER_MODEL[tier]"])
    in_order("auditor/pre_escalation.py", "evaluate_pre_escalation", ["can_tier_up(", "execute_tier_up(",
                                                                      "consult_senior("])
    in_order("auditor/unblock.py", "may_take", ["may_push_commits(", "== 'review'", "LISTED_MODELS"])
    registry = model_registry.REGISTRY
    if comps is None:
        comps = comparisons.load(ROOT / comparisons.CONFIG_PATH)
    finders = {job: registry.jobs[job].mix for job in ("batch_review", "weekly_hunt")}
    found = {_shares(mix, "<br/>") if mix else _short(registry.jobs[job].model) for job, mix in finders.items()}
    if len(found) != 1:
        raise SystemExit("the nightly review and the weekly hunt no longer share a mix: update "
                         "scripts/render_statecharts.py")
    top = _short(registry.pack_loop_tiers["HIGH"])
    senior = _short(pre_escalation.pinned_senior_model(ROOT / "config" / "routing.yaml")[0])

    def public_only(arm: Arm) -> bool:
        return providers.provider_of(arm.model) in model_scope.PUBLIC_ONLY

    def outside(arm: Arm) -> bool:
        return providers.provider_of(arm.model) != model_scope.ANTHROPIC

    tiers = [t for t in ("HIGH", "MEDIUM", "LOW") if t in registry.pack_loop_tiers]
    lines = [
        "flowchart LR",
        '    scan["Scanners<br/>no model"] --> pack["Pack"]',
        f'    find["Finders: nightly review, weekly hunt<br/>{found.pop()}"] --> pack',
        '    pack --> router{"Router<br/>risk, then a hash of the pack id"}',
        f'    router -- "CRITICAL, security, sensitive" --> TOP["{top} 100%"]',
        "    TOP --> validate",
    ]
    for t in tiers:
        lines += [f'    router -- {t} --> {t}["{_shares(tier_shares(t, comps), "<br/>")}"]', f"    {t} --> validate"]
    lines += [
        '    validate{"validate_patch<br/>no model"} -- proven --> pr["Pull request"]',
        '    pr -- "red CI or a conflict" --> crew["Fix session<br/>the PR author\'s model"]',
        "    crew --> pr",
        '    pr -- "review required" --> review["Pre-merge review<br/>the author\'s model, in a fresh session"]',
        "    review --> pr",
        '    pr -- green --> merge{"Merge decision<br/>no model"}',
        '    merge -- held --> person(["A person"])',
        '    merge -- merged --> audit["Merge audit<br/>the configured scan model"]',
        '    audit -- "new findings" --> pack',
        '    crew -- "out of attempts" --> tierup{"Can the pack move up a tier?"}',
        '    tierup -- "yes: PR closed, pack goes back as HIGH" --> router',
        f'    tierup -- no --> senior["Senior counsel, read only<br/>{senior}"]',
        '    senior -- "one last try" --> crew',
        "    senior -- stuck --> person",
    ]
    rows = ["| Tier | Public repo | Private repo, outside models allowed | Outside models not allowed |",
            "|---|---|---|---|"]
    rows += [f"| {t} | {_shares(tier_shares(t, comps), ', ')} | {_shares(tier_shares(t, comps, public_only), ', ')} | "
             f"{_shares(tier_shares(t, comps, outside), ', ')} |" for t in tiers]
    day = settled(comps)
    trials = [f"`{c.name}` ({c.tier}: {', '.join(_short(a.model) for a in c.arms if not a.stopped(day))})"
              for c in comps if c.sample]
    notes = [(f"A PR gets at most {pack_loop.MAX_CI_FIXES} CI fixes, {pack_loop.MAX_CONFLICTS} conflict fixes and "
              f"{pack_loop.MAX_REVIEWS} reviews before it moves up or goes to a person.")]
    if trials:
        notes.append(f"Fixed-sample trials take their own packs first, outside these shares: {'; '.join(trials)}.")
    notes.append("By hand, these models may also work packs or review: "
                 f"{', '.join(name for name, _, _ in registry.listed_models)}.")
    return "```mermaid\n" + "\n".join(lines) + "\n```\n\n" + "\n".join(rows) + "\n\n" + "\n\n".join(notes) + "\n"


def lifecycle() -> str:
    from auditor.agent_pack import (
        ACTIVE_PACK_STATUSES,
        BUNDLE_STATUSES,
        CLAIMABLE_STATUSES,
        MIN_OVERRIDE_CHARS,
        PACK_STATUSES,
    )

    if set(MEANING) != set(PACK_STATUSES):
        raise SystemExit(f"MEANING must name exactly {PACK_STATUSES}: update scripts/render_statecharts.py")
    lines = ["stateDiagram-v2", "    direction LR"]
    for frm, to, how in EDGES:
        for s in (frm, to):
            if s not in ("[*]", "CLAIMABLE") and s not in PACK_STATUSES:
                raise SystemExit(f"edge names {s!r}, not a pack status: update scripts/render_statecharts.py")
        sources = [s for s in PACK_STATUSES if s in CLAIMABLE_STATUSES] if frm == "CLAIMABLE" else [frm]
        lines += [f"    {s} --> {to} : {how}" for s in sources]
    held = [s for s in PACK_STATUSES if s not in CLAIMABLE_STATUSES]
    if not held:
        raise SystemExit("no status is held: update scripts/render_statecharts.py")
    lines += [f"    note right of {held[-1]}", f"        {' and '.join(held)} are held: a claim is refused unless forced",
              "    end note"]
    if "resolved" not in PACK_STATUSES:
        raise SystemExit("note names 'resolved', not a pack status: update scripts/render_statecharts.py")
    lines += ["    note left of resolved",
              f"        a person can resolve from any status, with a reason of {MIN_OVERRIDE_CHARS}+ characters",
              "    end note"]
    rows = ["| Status | Means | Offered to agents | A claim may take it | Open work |", "|---|---|---|---|---|"]
    yes = {True: "yes", False: "no"}
    rows += [f"| `{s}` | {MEANING[s]} | {yes[s in BUNDLE_STATUSES]} | {yes[s in CLAIMABLE_STATUSES]} | "
             f"{yes[s in ACTIVE_PACK_STATUSES]} |" for s in PACK_STATUSES]
    return "```mermaid\n" + "\n".join(lines) + "\n```\n\n" + "\n".join(rows) + "\n"


def merge_decision() -> str:
    in_order("auditor/autonomy.py", "decide_pr", ["got.paths is None", "decide(repo, got.classes", "if got.problem:",
                                                    "if got.draft:"])
    in_order("auditor/autonomy.py", "decide", ["suspension.covering", "_unit_rank(cfg", "low = min(present",
                                                 "sensitive_reason(", "policy_reason("])
    in_order("auditor/autonomy.py", "_unit_rank", ["_override(cfg", "cfg.ceiling"])
    in_order("auditor/server_merge.py", "_decide", ["autonomy.decide_pr(", "_grants_for(", "_with_grants(",
                                                      "WORKFLOWS_DIR", "if not d.may_merge"])
    in_order("auditor/server_merge.py", "_run", ["_policy(", "_credential(", "_decide(", "_github(", "_pinned(",
                                                   "_signal(", "hub.merge("])
    return """```mermaid
flowchart TD
    ask(["Agent asks to merge its own PR"]) --> policy{"Policy file readable?"}
    policy -- no --> refuse1["Refused: no policy, nothing is judged"]
    policy -- yes --> read{"Can the PR be read from GitHub?"}
    read -- no --> cap0["pr at most: a person merges it"]
    read -- yes --> suspended{"Agent suspended here?"}
    suspended -- yes --> report["report: opens nothing"]
    suspended -- no --> tiers["Rank in each tier its packs touch: a config pin, else the earned rank up to the ceiling"]
    tiers --> lowest["Take the lowest of those ranks"]
    lowest --> sensitive{"Sensitive? auth, secrets, migrations, payments, a security class, deletion or security words"}
    sensitive -- yes --> cap1["pr: a person signs it off"]
    sensitive -- no --> pol{"Changes the merge policy, or the code that judges agents' work?"}
    pol -- yes --> cap2["pr: a person merges it"]
    pol -- no --> proof{"validate_patch by this agent's own token matched the diff, and not a draft?"}
    proof -- no --> cap3["pr at most"]
    proof -- yes --> rank{"Rank is merge?"}
    rank -- report --> wait
    rank -- pr --> grant{"A person's live merge grant covers this agent, repo and every tier?"}
    grant -- no --> wait["Waits for a person"]
    grant -- yes --> again["Decide again with the grant as a pin: sensitive and policy holds still apply"]
    again --> wf
    rank -- merge --> wf{"Changes .github/workflows?"}
    wf -- yes --> person["A person merges it"]
    wf -- no --> forge{"On GitHub now: open, based on dev, mergeable, CI green on the exact head, repo CI counts"}
    forge -- no --> wait
    forge -- yes --> held{"A person holds it? needs-human, changes requested, an open review thread"}
    held -- "yes, or can't tell" --> wait
    held -- no --> merged(["The server merges it"])
```
"""


def tag_decision() -> str:
    in_order("auditor/server_tag.py", "_run", ["_policy(", "_gate(", "_credential(", "_evaluate(", "create_tag("])
    in_order("auditor/server_tag.py", "_gate", ["profile.refuse(", "LEVELS", "tag_grants.covering("])
    return """```mermaid
flowchart TD
    ask(["A person or the nightly step asks for a tag"]) --> policy{"Policy file readable?"}
    policy -- no --> refuse1["Refused: no policy"]
    policy -- yes --> grant{"A person's live tag grant covers this repo at this level or above?"}
    grant -- no --> refuse2["Refused: no grant, and GitHub is not read"]
    grant -- yes --> level{"Every condition of the level holds on GitHub: nightly, rc or release"}
    level -- no --> refuse3["Refused, with the reason"]
    level -- yes --> tagged(["The server creates the tag"])
```
"""


def render() -> str:
    from auditor.agent_pack import MIN_OVERRIDE_CHARS

    return f"""# Statecharts

Which model does which job, how a pack moves from a finding to a fix, and how the server decides whether an agent's
PR merges or a repo gets a tag. Generated from the code and config by `scripts/render_statecharts.py`: don't edit by
hand, run the script. A test fails when this file differs from what the script renders, or when a step below is no
longer in the code in this order.

## Agent mix

Who finds, fixes, reviews and merges. Each share is the part of a tier's packs a model is dealt, from
`config/comparisons.yaml` and `config/models.yaml`, once every start and stop date in them has passed. Spend caps, a
provider that is down and `AI_AUDIT_ROUTING_MODE` (which can switch the router to `config/routing.yaml`) are not in it.
The chart shows a public repo; the table shows the others.

{agent_mix()}
## Pack lifecycle

Each arrow says who moves the pack and how. A pack is `resolved` only two ways: `validate_patch` with evidence, or
a person's override with a reason of {MIN_OVERRIDE_CHARS} characters or more. Any other status can also be set
directly (the status route, the CLI or MCP), so the arrows are the usual paths, not the only ones.

{lifecycle()}
## Merge decision

What `GET /audit/autonomy/decide` answers and the merge route (`POST /audit/autonomy/merge`) acts on, in the order
the code checks it. Ranks, lowest first: `report` (findings only), `pr` (opens PRs a person merges) and `merge`
(the server merges the PR on green CI). Every hold only lowers the rank. Nothing an agent sends raises it: only a
person's merge grant lifts `pr` to `merge`, and never past a hold.

{merge_decision()}
## Tag decision

What the tag route (`POST /audit/autonomy/tag`) checks before it tags. Levels, lowest first: `nightly`, `rc`,
`release`; a grant at one level covers the levels below it.

{tag_decision()}"""


def main() -> int:
    new = render()
    if "--check" in sys.argv[1:]:
        if not DOC.exists() or DOC.read_text(encoding="utf-8") != new:
            print("docs/statecharts.md is out of date: run python scripts/render_statecharts.py", file=sys.stderr)
            return 1
        return 0
    DOC.write_text(new, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
