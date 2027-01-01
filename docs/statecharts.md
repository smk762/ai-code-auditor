# Statecharts

Which model does which job, how a pack moves from a finding to a fix, and how the server decides whether an agent's
PR merges or a repo gets a tag. Generated from the code and config by `scripts/render_statecharts.py`: don't edit by
hand, run the script. A test fails when this file differs from what the script renders, or when a step below is no
longer in the code in this order.

## Agent mix

Who finds, fixes, reviews and merges. Each share is the part of a tier's packs a model is dealt, from
`config/routing.yaml` and `config/models.yaml`, once every start and stop date in them has passed. The pack loop reads
`config/routing.yaml` only with `AI_AUDIT_USE_TASK_ROUTING` on; without it, `config/comparisons.yaml` deals the packs and
these shares don't apply. Spend caps and a provider that is down are not in it.
The chart shows a public repo; the table shows the others.

```mermaid
flowchart LR
    scan["Scanners<br/>no model"] --> pack["Pack"]
    find["Finders: nightly review, weekly hunt<br/>claude-opus-5-5 30%<br/>claude-opus-5-6 15%<br/>grok-4.7 15%<br/>gemini-4-neon 15%<br/>gemini-helium 15%<br/>claude-sonnet-5-5 5%<br/>claude-sonnet-5-6 5%"] --> pack
    pack --> router{"Router<br/>risk, then a hash of the pack id"}
    router -- "CRITICAL, security, sensitive" --> TOP["claude-opus-5-6 100%"]
    TOP --> validate
    router -- HIGH --> HIGH["claude-opus-5-6 72%<br/>claude-opus-5-5 10%<br/>grok-4.7 9%<br/>gemini-4-carbon 4.5%<br/>claude-fable-5-2 4.5%"]
    HIGH --> validate
    router -- MEDIUM --> MEDIUM["claude-sonnet-5-5 23.5%<br/>gemini-4-hydrogen 21.2%<br/>gemini-helium 21.2%<br/>claude-opus-5-6 17%<br/>claude-sonnet-5-6 8.5%<br/>grok-4.7 8.5%"]
    MEDIUM --> validate
    router -- LOW --> LOW["gpt-5.6-luna 63.8%<br/>particle-1 15%<br/>claude-haiku-5-5 12.8%<br/>gemini-3.5-flash-lite 8.5%"]
    LOW --> validate
    validate{"validate_patch<br/>no model"} -- proven --> pr["Pull request"]
    pr -- "red CI or a conflict" --> crew["Fix session<br/>the PR author's model"]
    crew --> pr
    pr -- "review required" --> review["Pre-merge review<br/>the author's model, in a fresh session"]
    review --> pr
    pr -- green --> merge{"Merge decision<br/>no model"}
    merge -- held --> person(["A person"])
    merge -- merged --> audit["Merge audit<br/>the configured scan model"]
    audit -- "new findings" --> pack
    crew -- "out of attempts" --> tierup{"Can the pack move up a tier?"}
    tierup -- "yes: PR closed, pack goes back as HIGH" --> router
    tierup -- no --> senior["Senior counsel, read only<br/>claude-opus-5-6"]
    senior -- "one last try" --> crew
    senior -- stuck --> person
```

| Tier | Public repo | Private repo, outside models allowed | Outside models not allowed |
|---|---|---|---|
| HIGH | claude-opus-5-6 72%, claude-opus-5-5 10%, grok-4.7 9%, gemini-4-carbon 4.5%, claude-fable-5-2 4.5% | claude-opus-5-6 72%, claude-opus-5-5 10%, grok-4.7 9%, gemini-4-carbon 4.5%, claude-fable-5-2 4.5% | claude-opus-5-6 84.7%, claude-opus-5-5 10%, claude-fable-5-2 5.3% |
| MEDIUM | claude-sonnet-5-5 23.5%, gemini-4-hydrogen 21.2%, gemini-helium 21.2%, claude-opus-5-6 17%, claude-sonnet-5-6 8.5%, grok-4.7 8.5% | claude-sonnet-5-5 23.5%, gemini-4-hydrogen 21.2%, gemini-helium 21.2%, claude-opus-5-6 17%, claude-sonnet-5-6 8.5%, grok-4.7 8.5% | claude-opus-5-6 42.5%, claude-sonnet-5-5 36.2%, claude-sonnet-5-6 21.2% |
| LOW | gpt-5.6-luna 63.8%, particle-1 15%, claude-haiku-5-5 12.8%, gemini-3.5-flash-lite 8.5% | claude-haiku-5-5 60%, gemini-3.5-flash-lite 40% | claude-haiku-5-5 100% |

A PR gets at most 3 CI fixes, 3 conflict fixes and 2 reviews before it moves up or goes to a person.

Fixed-sample trials take their own packs first, outside these shares: `low-cheap-4way-1` (LOW: claude-haiku-5-5, claude-sonnet-5-5, grok-4.7); `low-flash-1` (LOW: claude-haiku-5-5, gemini-3.5-flash-lite); `low-openrouter-1` (LOW: claude-haiku-5-5, particle-1, gpt-5.6-luna, deepseek-v4.1-flash).

A pack a lower model failed goes to gemini-4-carbon or claude-fable-5-2 only when no other model of HIGH may have it.

By hand, these models may also work packs or review: Claude Opus 5.6 in Claude Code, Claude Sonnet 5.6 in Claude Code, Claude Opus 5.5 in Claude Code, Claude Sonnet 5.5 in Claude Code, Claude Haiku 5.5 in Claude Code, Claude Fable 5.2 in Claude Code, Grok 4.7 in Cursor, Gemini 4 Neon in Antigravity, Gemini 4 Carbon in Antigravity, Gemini 4 Hydrogen in Antigravity, Gemini Helium in Antigravity.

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
    held -- no --> queue{"Does the landing queue take this repo's PRs by rank?"}
    queue -- no --> merged(["The server merges it"])
    queue -- yes --> queued["Queued: tested with other PRs on current dev, then every condition is asked again"]
    queued -- "they hold" --> merged
    queued -- "one doesn't, or its test fails" --> wait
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
