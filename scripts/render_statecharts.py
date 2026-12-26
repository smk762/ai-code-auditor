#!/usr/bin/env python3
"""Render docs/statecharts.md: the pack lifecycle as a statechart and the merge and tag decisions as flowcharts,
in Mermaid (GitHub renders it), from the code so the picture can't drift.

    python scripts/render_statecharts.py           # rewrite the doc
    python scripts/render_statecharts.py --check   # exit 1 when it differs (tests/test_statecharts.py)

The lifecycle's states, which of them a claim may take, which are offered and which count as open work come from
``auditor/agent_pack.py``'s constants; the edges are written here in plain words (who moves a pack, and how), and
rendering fails when a status has no words or an edge names one that doesn't exist. Each decision step carries the
line of code it stands for: rendering fails when that line is gone or the steps no longer run in that order.
"""
from __future__ import annotations

import sys
from pathlib import Path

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
        if to == "CLAIMABLE":
            raise SystemExit("CLAIMABLE may only be an edge source: update scripts/render_statecharts.py")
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

How a pack moves from a finding to a fix, and how the server decides whether an agent's PR merges or a repo gets a
tag. Generated from the code by `scripts/render_statecharts.py`: don't edit by hand, run the script. A test fails when
this file differs from what the script renders, or when a step below is no longer in the code in this order.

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
