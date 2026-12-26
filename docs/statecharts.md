# Statecharts

How a pack moves from a finding to a fix, and how the server decides whether an agent's PR merges or a repo gets a
tag. Generated from the code by `scripts/render_statecharts.py`: don't edit by hand, run the script. A test fails when
this file differs from what the script renders, or when a step below is no longer in the code in this order.

## Pack lifecycle

Each arrow says who moves the pack and how. A pack is `resolved` only two ways: `validate_patch` with evidence, or
a person's override with a reason of 20 characters or more. Any other status can also be set
directly (the status route, the CLI or MCP), so the arrows are the usual paths, not the only ones.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> open : a scan reports a finding
    open --> claimed : agent claims
    unverified --> claimed : agent claims
    resolved --> claimed : agent claims
    wontfix --> claimed : agent claims
    obsolete --> claimed : agent claims
    claimed --> in_progress : agent starts the fix
    claimed --> open : agent releases the claim
    in_progress --> open : agent releases the claim
    in_progress --> resolved : validate_patch with evidence
    in_progress --> unverified : validate_patch passes without evidence
    unverified --> resolved : person overrides with a reason
    in_progress --> wontfix : agent or person, with a note
    open --> obsolete : pack GC, the code is gone
    wontfix --> open : reported again, or a person reopens it
    note right of in_progress
        claimed and in_progress are held: a claim is refused unless forced
    end note
    note left of resolved
        a person can resolve from any status, with a reason of 20+ characters
    end note
```

| Status | Means | Offered to agents | A claim may take it | Open work |
|---|---|---|---|---|
| `open` | Waiting for an agent. | yes | yes | yes |
| `claimed` | An agent holds it. Another claim is refused; only a forced claim (the holder's own) takes it. | no | no | yes |
| `in_progress` | The holder is fixing it. Another claim is refused; only a forced claim (the holder's own) takes it. | no | no | yes |
| `unverified` | validate_patch passed, but without the evidence the pack needs (a test that fails without the fix). | yes | yes | yes |
| `resolved` | Fixed, proven by validate_patch, or closed by a person's override with a reason. | no | yes | no |
| `wontfix` | Judged not a defect here, with a note saying why. | no | yes | no |
| `obsolete` | The code it was about is gone. | no | yes | no |

## Merge decision

What `GET /audit/autonomy/decide` answers and the merge route (`POST /audit/autonomy/merge`) acts on, in the order
the code checks it. Ranks, lowest first: `report` (findings only), `pr` (opens PRs a person merges) and `merge`
(the server merges the PR on green CI). Every hold only lowers the rank. Nothing an agent sends raises it: only a
person's merge grant lifts `pr` to `merge`, and never past a hold.

```mermaid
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

## Tag decision

What the tag route (`POST /audit/autonomy/tag`) checks before it tags. Levels, lowest first: `nightly`, `rc`,
`release`; a grant at one level covers the levels below it.

```mermaid
flowchart TD
    ask(["A person or the nightly step asks for a tag"]) --> policy{"Policy file readable?"}
    policy -- no --> refuse1["Refused: no policy"]
    policy -- yes --> grant{"A person's live tag grant covers this repo at this level or above?"}
    grant -- no --> refuse2["Refused: no grant, and GitHub is not read"]
    grant -- yes --> level{"Every condition of the level holds on GitHub: nightly, rc or release"}
    level -- no --> refuse3["Refused, with the reason"]
    level -- yes --> tagged(["The server creates the tag"])
```
