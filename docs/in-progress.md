# Work in progress

Parts that run but are not finished. The [README](../README.md) covers what is.

## Module-cycle packs

A nightly scan finds Python modules inside one repo that import each other in a circle, including imports inside
functions. This is work in progress ([#154](https://github.com/smk762/ai-code-auditor/issues/154)).

| Part | State |
|---|---|
| Scan for cycles and private imports (`ai-audit structure`) | Working, Python only, no model calls |
| Evidence check: the cycle is gone, none was added or moved, and the tests ran | Working; piloted on one cycle in this repo |
| Approve or dismiss a cycle in the web UI; an approval must say what to move and creates one pack | Working, just added; too few packs to measure |
| Agent-proposed notes: an agent can suggest what to move, and a fresh, high-confidence suggestion fills in the approval note | Working, just added; a person still approves, and nothing generates proposals on a schedule |
| Suggested cuts | A hint only: in a hand-check all 13 cycles were real, but the suggested cut was in the right place for only 7 (public repos, 2026-11-24, [results](https://github.com/smk762/ai-code-auditor/issues/154)) |
| Packs for private imports | Not built: they can be judged, but nothing creates them |
| A CI rule that stops new cycles in other repos | Not built; this repo has its own test |

A pack resolves only when none of its members is in any cycle, so a partial fix to a large cycle stays unverified.

![Module cycles waiting for a decision](img/module-cycles.png)

*Synthetic repo.*

## Verification targets

Some code is worth more than unit tests: state machines, retries, leases and idempotency keys, sync cursors, token
expiry, encode/decode pairs and money arithmetic. There a property test, a model-based test or a bounded model checker
finds what hand-picked examples miss ([#917](https://github.com/smk762/ai-code-auditor/issues/917)).
`ai-audit verification-targets` reads each repo's mirror at `dev` and names up to three such places, with no model
call. For each one it gives the signals that point at it, the tool for the file's language and the property to
state in one line:

| Language | Tool | For event sequences |
|---|---|---|
| Python | hypothesis | `hypothesis.stateful` |
| TypeScript, JavaScript | fast-check | model-based runs (`fc.commands`) |
| Rust | proptest, with Kani for bounded proofs | proptest-state-machine |
| Go | rapid (or gopter) | `t.Repeat` state machines |
| C, C++ | CBMC (libFuzzer for decoders, rapidcheck for C++) | bounded event sequences |

A state machine or protocol also gets a TLA+ (or P) suggestion, and a statechart when the code names its states.
Dafny and Lean are only mentioned, for a core algorithm. Tests, fixtures, vendored and generated files, UI and CRUD
code are skipped. The report is advice for people: no pack, gate or agent reads it
(`GET /audit/verification-targets.json`). The signals are patterns, not proof, and a repo with no target is not a
clean repo. Turning a target into a pack is the next step, not built yet.
