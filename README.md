# AI Code Auditor

[![dragonhound.dev](https://img.shields.io/badge/dragonhound.dev-ai--code--auditor-1d5f74)](https://dragonhound.dev/packages/auditor/)
[![Docs](https://img.shields.io/badge/docs-docs.dragonhound.dev-2a4a7a)](https://docs.dragonhound.dev/packages/auditor/)
[![Live demo](https://img.shields.io/badge/live_demo-auditor.dragonhound.dev-8f6210)](https://auditor.dragonhound.dev/)

Scans a set of git repositories for bugs, security problems and structural drift, and writes each one as a work pack for a
coding agent. When an agent submits a code fix for a bug or security pack, validation resolves the pack only if the patch
includes a test that fails before it and passes after it, or a written waiver.

**Demo:** [auditor.dragonhound.dev](https://auditor.dragonhound.dev/) replays one real nightly run on a public repo: every
finding, the work pack it became, the fix, and the evidence that resolved it, including the findings that were wrong.
The [write-up](https://dragonhound.dev/updates/2026-11-28-auditor-one-night/) walks through the same night. The demo is
rebuilt from [`demo/`](https://github.com/smk762/ai-code-auditor/tree/dev/demo) by `python demo/build.py`.

![Packs board: nine open packs, one unverified, one resolved](docs/img/packs.png)

The board after scanning three invented repos with no model, with the module cycle approved by hand. The pages below are
real output from that scan ([script](scripts/build_example_reports.py)):

| Report | What it shows |
|---|---|
| [Patch validation](reports/examples/patch_validation.example.md) | Three patches: one resolved its pack with a failing-then-passing test, one stayed unverified for lack of a test, one was rejected for breaking a test |
| [Agent brief](reports/examples/agent_brief.example.md) | What an agent gets for one finding: the rule's fix, the file, the code and what counts as done |
| [Nightly findings](reports/examples/nightly_repo_report.example.md) | 8 findings: 2 high, 2 medium, 4 low, with file and line |
| [Security findings](reports/examples/security_report.example.md) | The 7 of those that are security findings, 2 of them only `assert` in tests |
| [Architecture violations](reports/examples/architecture_violations.example.md) | A UI importing its worker's package, and an HTTP call the rules don't allow |
| [Extraction candidates](reports/examples/extraction_candidates.example.md) | One function duplicated in two repos |

**Status:** runs nightly on one person's repos. The checked-in configuration is for that deployment, there is no packaged
release.

**Current results** (one deployment, 2026-11-23, `ai-audit eval trust`): 12 of 13 gates pass and one has no data (agent PRs
reverted, 0 of the 20 needed). 2.6% of 2,789 resolved issues came back; 2.5% of 2,394 resolutions in 14 days ran no tests
and 9.4% were waived. The exit criteria are not met. [Every gate, and what they don't prove](#how-it-checks-itself).

## What it catches vs. static checkers

ai-code-auditor runs Bandit and Semgrep alongside a model review each night, then turns findings into work packs that
require a failing-before / passing-after test to resolve. It complements single-purpose static checkers rather than
replacing them.

| Tool | What it catches | How false positives are handled | Fix verification |
|---|---|---|---|
| ai-code-auditor | Logic bugs, security issues, structural drift across repos (duplicate helpers, boundary leaks), and weak tests. | Known false positives are closed as wontfix with a reason so they stay quiet on future nights. On 10 Dec 2026, a hand-check of 40 "proven" bugs found at least 18 were not ones anyone could hit, which drives stricter pruning and eval separation. | Runs validate_patch on base vs. patched trees; bug/security packs need a test that fails before and passes after (or a recorded waiver). |
| Bandit | Python security antipatterns (AST-based rules such as shell=True, hardcoded secrets, unsafe deserialization). | Per-line `# nosec` comments or rule configuration. | Reports warnings only; does not apply patches or run tests. |
| Ruff | Python lint, style, formatting, and common bug patterns (fast AST/token rules). | Per-line `# noqa` comments and pyproject.toml rules. | Can auto-fix mechanical lint rules; does not verify behaviour with tests. |
| Skylos | Dead code (unused functions, imports, classes, variables) and static code-quality checks. | Allowlists, ignores, and confidence thresholds. | Reports findings; does not write work packs or validate fixes against test suites. |

Figures come from the recorded [23 November scan](https://dragonhound.dev/updates/2026-11-28-auditor-one-night/)
(22 real, 5 wrong out of 27) and the [10 December hand-check](https://dragonhound.dev/updates/2026-12-16-agents-in-the-weeds/)
(at least 18 of 40 not hittable).

## From finding to resolved pack

```mermaid
flowchart LR
    S["Scan<br/>static tools + model review"] --> F[Finding]
    F --> P["Pack<br/>brief, location, criteria"]
    P --> A["Agent claims it<br/>and writes a patch"]
    A --> V{"validate_patch<br/>evidence check"}
    V -->|proven| R[Resolved]
    V -->|"passes, not proven"| U["Unverified<br/>still open work"]
    V -->|"checks fail"| X["Rejected<br/>pack not resolved"]
    U --> A
    X --> A
```

1. **Scan.** Each night the configured repos are split into code units. Bandit and semgrep (when installed) and a model
   review them. Units that haven't changed come from a cache.
2. **Pack.** A finding becomes a pack: a short brief with its location, acceptance criteria and what "done" means.
   Findings are matched across runs by repo, file, type and title, so a re-found issue reopens the same pack.
3. **Patch.** An agent fetches a bundle for its repo, claims one pack and writes a fix. [AGENTS.md](AGENTS.md) has the flow,
   and the API serves it as MCP tools too ([docs/mcp.md](docs/mcp.md)). A person can also pick packs of any kind on the
   Work page (`/ui/work`) and copy one line for an agent. That line fetches its instructions from
   `GET /audit/work/handoff`, the same route an agent or a loop can call itself.
   The night conductor can also open draft PRs.
4. **Evidence.** `POST /audit/validate_patch` applies the patch to a clean copy of the base branch and runs the project's
   tests there. Failures the base already has don't count against it.
5. **Close.** A bug or security pack needs a test that fails before the patch and passes after it. Other code changes need
   tests to have run. A pass without that is `unverified`. A written waiver can stand in for a test; it is recorded and
   counted.

Agents in Claude Code also get a write-time check. After each edit to a Python file, a hook runs the proven
deterministic rules (the suite's guard rules and each proven class guard's rule) on it and shows the agent any hits on
the lines it changed. That costs no model tokens. It is advice only and never counts as evidence: the evidence still
comes from step 4.

Packs whose issue is no longer reported are closed as `obsolete`, which means "not seen any more", not "fixed". A scan
that couldn't review a file never counts as the issue being gone.

### In progress: module-cycle packs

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

![Module cycles waiting for a decision](docs/img/module-cycles.png)

*Synthetic repo.*

### In progress: verification targets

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

## Quick start

This scans one small repo with no model, no API key and no services: results go to SQLite and files. It needs git and
Python 3.12 or newer. The package installs from the cloned source (`pip install -e .`); its dependencies and
`bandit` come from PyPI. The scan tries Redis once, on localhost, and does not call a model or a
search service when the exports below are set. Two things already on the machine still call out unless those exports
turn them off. Semgrep on your `PATH` runs with `--config=p/default`, which fetches that ruleset from the semgrep
registry, and a host semgrep also reports metrics to semgrep.dev and checks there for a new version:
`SEMGREP_SEND_METRICS=off` and `SEMGREP_ENABLE_VERSION_CHECK=0` disable the metrics and the version check, and a local
rules file in `AI_AUDIT_SEMGREP_CONFIG` stops the rule fetch (`--config=auto` is not used: it needs metrics). And
`ai-audit repo-run` still lists pull requests when `GITHUB_TOKEN`, `GH_TOKEN` or `AI_AUDIT_GITHUB_TOKEN` is set,
including one a `.env` or the suite file loads after the shell unsets it.

```bash
git clone https://github.com/smk762/ai-code-auditor.git
cd ai-code-auditor
python3 -m venv .venv && source .venv/bin/activate
pip install -e . bandit

# A workspace with its own config, and a repo with one planted problem
mkdir -p ../auditor-demo/config ../auditor-demo/sample && cd ../auditor-demo
cat > sample/app.py <<'PY'
import subprocess


def ping(host):
    return subprocess.call("ping -c1 " + host, shell=True)
PY
git -C sample init -q -b dev
git -C sample add .
git -C sample -c user.name=demo -c user.email=demo@example.invalid commit -qm init
cat > config/ecosystem.yaml <<YAML
repos:
  - name: sample
    path: $PWD/sample
    provider: local
YAML

export AI_AUDIT_LLM_CACHE_ONLY=1     # never call a model
export AI_AUDIT_PACK_RAG_INGEST=0    # don't send packs to a search service
export AI_AUDIT_TEST_ENV_CHECK=0     # skip checks for patch validation, which needs the API
export AI_AUDIT_LOG_LEVEL=ERROR
export SEMGREP_SEND_METRICS=off      # no metrics to semgrep.dev
export SEMGREP_ENABLE_VERSION_CHECK=0  # no version check against semgrep.dev
# Local rules: `--config=p/default` would fetch the ruleset from the semgrep registry.
cat > config/semgrep-local.yaml <<'YAML'
rules:
  - id: quickstart-noop
    languages: [python]
    severity: INFO
    message: unused
    pattern: __ai_audit_quickstart_matches_nothing__
YAML
export AI_AUDIT_SEMGREP_CONFIG="$PWD/config/semgrep-local.yaml"
unset GITHUB_TOKEN GH_TOKEN AI_AUDIT_GITHUB_TOKEN  # repo-run lists pull requests if one is set
ai-audit repo-run
ai-audit packs
ai-audit packs --repo sample --bundle
```

`ai-audit packs` lists two packs, one for `shell=True` (HIGH) and one for the `subprocess` import (LOW). `--bundle` prints
the briefs an agent would get. Reports are in `reports/`. Two notices are
expected, about `JWT_SECRET` and `AI_AUDIT_PUBLIC_BASE_URL`: both are only for running the API. `ai-audit eval trust` will
show every gate short of data, which is right for a first run.

Use a fresh shell, or check that no `.env` sits in the clone: it is read automatically. To scan your own repo, change
`path` to its absolute path.

To add model review, use a local model with [Ollama](https://ollama.com):

```bash
unset AI_AUDIT_LLM_CACHE_ONLY
AI_AUDIT_LLM_PROVIDER=ollama AI_AUDIT_LLM_MODEL=<an installed model> ai-audit repo-run
```

or a cloud one, which sends the scanned code to that provider and costs money. Copy `config/generator.yaml` from the clone
into the workspace's `config/` first, then set `AI_AUDIT_LLM_PROVIDER`, `AI_AUDIT_LLM_MODEL` and the provider's API key.

Patch validation, nightly timers, Docker and several repos are in [docs/deployment.md](docs/deployment.md).
On a Postgres with pgvector, finding packs also get embeddings for "similar past findings" search (filtered by repo,
status and time in one query, with a local embedding model): [docs/finding-embeddings.md](docs/finding-embeddings.md).

To audit a repo that isn't part of your main repo set, give it an audit profile: its own repo list, mirrors, findings
DB, reports and monthly spend cap, kept outside git and run with `ai-audit --profile <name> repo-run`. A profile
publishes nothing, opens no PRs until its own config allows them, and shares nothing with the main set. See
[Audit profiles](docs/deployment.md#audit-profiles).

## What data leaves the machine

| Provider | Scan review | Night conductor |
|---|---|---|
| Ollama (local) | yes | with LiteLLM (`.[conductor]`) |
| Anthropic | yes, and half-price batches | yes (default) |
| OpenAI, xAI | yes | yes, as the main model only (never a fallback) |
| Any OpenAI-compatible endpoint | yes | no |

The wiki builder and the finding classifier use Anthropic only. `AI_AUDIT_LLM_PROVIDER` picks the scan provider; the
conductor's models and fallbacks are in `config/generator.yaml`.

| Feature | What is sent, and where |
|---|---|
| Scan review | Each uncached code unit's source, its path, and a short description of the repo and its neighbours, to the scan provider |
| Night conductor, PR review | Findings, code and diffs, to the conductor provider. With LiteLLM installed, a failed call is retried on the configured `fallbacks`, which may only be Anthropic or local models: any other entry is skipped with a warning. The shipped list is one local Ollama model. Empty `fallbacks` to keep code on the conductor provider |
| Wiki builder | Source files and notes about them, to Anthropic |
| Finding classifier | Finding text, to Anthropic, only once a classifier prompt has been measured and frozen |
| "Ask" questions | The question and retrieved context (the wiki's pages and notes), to the scan provider |
| Draft PRs, PR intel, merge polling | Branches, PR text and API queries, to GitHub |
| Semgrep, if installed | Runs with `--config=p/default` (or `AI_AUDIT_SEMGREP_CONFIG`), which fetches a registry ruleset (`p/…`, `r/…`) from semgrep.dev. A host install also reports metrics and checks for a new version unless `SEMGREP_SEND_METRICS=off` and `SEMGREP_ENABLE_VERSION_CHECK=0` (the image wrapper sets both). `--config=auto` is not used: it needs metrics. A local rules file as `AI_AUDIT_SEMGREP_CONFIG` skips the registry fetch |
| Patch validation | Runs the patch's Python and npm tests and checks with no network route out and with file access confined to system directories, the tools it runs and the tree under test (a network namespace plus Landlock); where the host can't isolate, those tests don't run unless `AI_AUDIT_VALIDATE_NETWORK=allow` / `AI_AUDIT_VALIDATE_FS=allow` opts out. Installing the patch's declared dependencies happens before that, with network access: `pip install` (which can run a package's build code) runs confined by Landlock to its venv and caches, unable to read the tree, HOME or the auditor's checkout (where the host can't confine it, nothing is installed and the tests don't run; only `AI_AUDIT_VALIDATE_FS=allow` runs it unconfined, and each result says so), but its build code can still reach the network, and `npm ci --ignore-scripts` from allow-listed registries. `go test` and `cargo test` don't run unless `AI_AUDIT_VALIDATE_NETWORK=allow` or `config/validate_network.yaml` names the project, because they fetch modules and run build code (build.rs, cgo) as they test: that switch lifts only the network namespace, and Landlock still confines their file access as for every other test run (only `AI_AUDIT_VALIDATE_FS=allow` lifts that). API keys and service URLs are removed from every step's environment |
| RAG ingest, webhooks | Packs, wiki text and status reports, to the URLs you configure. Pack ingest is on unless `AI_AUDIT_PACK_RAG_INGEST=0` |

With Ollama on localhost, scan review sends no code off the machine.

## Cost control

- **Ledger.** Each Anthropic call, each conductor call, and each scan review by an outside provider (OpenAI, xAI, or an
  OpenAI-compatible server off the local network) is recorded with its token counts and priced from a table in
  `auditor/spend_ledger.py`. A model missing from the table is charged at the dearest known rate. `ai-audit budget` shows it.
- **Lanes and caps.** Spend is split into lanes, each with a monthly cap, under an overall Anthropic cap and a cap per
  outside provider (xAI, Gemini, OpenAI). Every cap, limit and threshold is in one file, `config/limits.yaml`, with a
  comment per entry; the code defaults are in `auditor/limits.py` (the total $190, `audit` 15, `audit_batch` 100,
  `conductor` 80, `wiki` 30, `classes` 5, each provider 10; the lane caps add up to more than the total, which
  wins). `null` means no cap. No environment variable sets a limit.
- **Credit left.** No provider has a balance API we trust, so you record a reading of an account's prepaid balance
  (`ai-audit credit set xai 42.50`, or the form on the usage page). Credit left is that reading minus the spend
  recorded after it; a provider with no reading shows "unknown". `ai-audit budget` and the usage page show it per
  provider with the budget left and a warning when the 7-day burn would use it up before the month resets.
- **Caching.** A unit is reviewed again only when its code, the prompt, the model or the effort changes, or its entry
  expires. Batches run at half price, and Anthropic prompt caching covers the shared context.
- **Pricing first.** `ai-audit repo-run --batch --estimate` and `ai-audit wiki build --dry-run` price a run without calling
  a model.

When a cap is reached: a synchronous scan falls back to simple pattern rules and records those files as unreviewed; a batch
submits only what fits; a conductor task fails and says why; a wiki build stops. Nothing closes as a result.

Caps cover Anthropic everywhere, every cloud model in the conductor, and scan reviews by OpenAI, xAI or a compatible
endpoint off the local network (`auditor/llm_client.py`): each is checked against its lane and its provider's cap before
it is sent, and recorded after. Local models are free and not recorded; a provider in `AI_AUDIT_FREE_TIER_PROVIDERS` is
recorded at $0 and not capped. A cap is checked before each call, so calls
already running can take a lane slightly over it. Set a limit in the provider's console too.

## How it checks itself

Every gate has a threshold and a minimum sample. Below the minimum it reports `insufficient`, never a pass. The exit
criteria are every gate passing in two consecutive weeks and headline metrics not getting worse over four weekly snapshots.

One deployment, evaluated 2026-11-23 18:32 UTC. Source: `ai-audit eval trust` (`reports/trust_eval.json`, which is not
published). 12 gates passed and one lacked data.

| Gate | Value | Needs | Sample (minimum) | Result |
|---|---|---|---|---|
| Resolved with no tests run, last 14 days | 2.5% | ≤ 5% | 2,394 (20) | pass |
| Resolved on a waiver, last 14 days | 9.4% | ≤ 20% | 2,394 (20) | pass |
| Seeded bugs the evidence check proved | 100% | 100% | 6 (5) | pass |
| Cosmetic non-fixes wrongly accepted | 0% | 0% | 6 (5) | pass |
| Resolved issues that came back | 2.6% | ≤ 5% | 2,789 (50) | pass |
| Agent PRs reverted within 14 days | no data | ≤ 2% | 0 (20) | insufficient |
| Findings the next scan of unchanged code repeats | 89.4% | ≥ 85% | 7,981 (500) | pass |
| Obsolete packs that were reported again | 5.8% | ≤ 10% | 691 (20) | pass |
| Finding classifier precision, held-out labels | 95.3% | ≥ 95% | 86 (30) | pass |
| Finding classifier coverage, held-out labels | 86.0% | ≥ 80% | 100 (50) | pass |
| Lint rules correct on their fixtures | 100% | 100% | 11 (5) | pass |
| Architecture rules that fire on a seeded violation | 100% | 100% | 2 (1) | pass |
| Seeded instances a class guard catches | 100% | 100% | 15 (8) | pass |

The exit criteria were **not** met: neither of the last two weeks was fully green, and there were 2 of 4 weekly snapshots.

Why some resolutions ran no tests: all 60 were waivers, for 42 bugs, 17 security findings and one contract finding. In 58
the validator's environment lacked the project's dependencies (mostly machine-learning packages), and in two the defect was
in a test. (Read from the 60 packs' waivers, 2026-11-24.)

What each kind of check does not prove:

- **Trust metrics** show what happened after a resolution. An issue nobody reports again can still be there.
- **Minimum samples** stop a pass on too little data. They are not confidence intervals; 6 of 6 is weak evidence.
- **Held-out labels** are kept out of the classifier's prompt. Models being graded helped relabel them, so the scores
  measure agreement, not ground truth.
- **Seeded defects** are one-operator bugs that an existing test already catches. They test that the evidence check works,
  not that it handles subtle or untested bugs.
- **Evidence** shows that a test changed from failing to passing. It doesn't show that the test covers the whole issue.

How far the conductor may go rests on the same metrics. Every repo and finding class starts at draft PRs. It can be promoted
to ready-for-review PRs after 20 clean, evidenced PRs and 30 days, and a breach demotes it. Nothing merges automatically,
and changes to auth, secrets, migrations or data deletion stay draft PRs.

## Commands

Generated from `cli.py`; a test fails when they differ. `ai-audit <command> --help` lists the options.

<!-- cli:start (generated by scripts/update_readme_cli.py) -->
| Command | What it does |
|---|---|
| `ai-audit repo-run` | Run nightly repo audit pipeline |
| `ai-audit profile` | Audit profiles: show the active one, or check a timer's start time |
| `ai-audit profile show` | Validate the active profile (--profile) and print its repos, state dir, cap and autonomy |
| `ai-audit profile schedule` | Check a daily start time (HH:MM, the timer host's local time) against the rest window, the other overnight timers and GPU lease windows; exit 1 on a conflict |
| `ai-audit budget` | Show this budget month's API spend by lane and model, spend, tokens and calls per provider and model this month and last, and budget and credit left per provider |
| `ai-audit credit` | Provider account credit: record a reading of the prepaid balance, or show credit left (the reading minus spend recorded since) |
| `ai-audit credit set` | Record a reading of a provider account's prepaid balance, taken now |
| `ai-audit credit show` | Budget left, credit left (or unknown) and run-out per provider |
| `ai-audit provider-usage` | What Google says was billed and used, and Antigravity's quotas (auditor/google_collectors.py): read them now, or show them |
| `ai-audit provider-usage sync` | Read each configured source that is due; exits 1 when one fails |
| `ai-audit provider-usage show` | The bill, balance left, live usage and quotas last read |
| `ai-audit ecosystem-run` | Run ecosystem audit pipeline |
| `ai-audit rest-run` | Night conductor rest session (scanners → Opus workers → packs → status report) |
| `ai-audit hunt-weekly` | Weekly Opus bughunt pass (conductor/weekly_hunt.py): the bughunt tool loop on the repos that changed most, in the hunter_weekly lane; findings become packs, counted new or already known |
| `ai-audit ask` | Ask ecosystem copilot a question |
| `ai-audit search` | Semantic search over the audit RAG collection (wiki sections, packs) via rag-chat |
| `ai-audit qa-benchmark` | Run benchmark dataset for precision/recall |
| `ai-audit approve-extraction` | Approve an extraction candidate: writes its pack (same as the Approve button) |
| `ai-audit repair` | Run agentic repair loop via rag-chat repair API |
| `ai-audit diff-audit` | Audit only files touched by a diff |
| `ai-audit packs` | List/search agent packs (world model + specialist coding packs) |
| `ai-audit merge-refresh` | Lightweight merge-to-dev refresh: fetch the merge (never into the mirror) → diff packs → RAG (debounced via API, or --now) |
| `ai-audit merge-poll` | Poll GitHub API for dev tip changes across mirrors; enqueue merge-refresh for moved SHAs |
| `ai-audit pr-intel` | Blocked-PR intel across mirrors: blockers, resolution path, spoken brief (read-only) |
| `ai-audit bombadil` | Ingest nightly Bombadil violations as findings and agent packs (#50) |
| `ai-audit shared-helpers` | Per repo: is it on cortex's shared helpers, and does the rule that refuses local copies reach it (#771) |
| `ai-audit pack-savings` | Estimated token savings from agent packs vs crawling, per repo (tracked over time) |
| `ai-audit autonomy` | Trust ranks (#546): each (agent, risk tier) rank, its run and why; --refresh recomputes them |
| `ai-audit harm-label` | Harm review (#546): list fix-forward candidates, or label one harmful/incomplete/false_match (a person) |
| `ai-audit revalidate` | Re-check merged fixes resolved on a waiver or left unverified; records stronger evidence, never demotes |
| `ai-audit awaiting-evidence` | Re-validate open PRs labelled needs-evidence for a reason a re-run can clear (test-env-error, test-timeout, evidence-stale); marks a proven one ready, hands a failing one to a person |
| `ai-audit pr-labels` | Label open agent PRs from the facts (#1456): needs-human, needs-evidence and why (house rules §8); the nightly run does every one |
| `ai-audit validate-circuit` | The timeout circuit: repos validate_patch refuses on a base commit whose tests kept timing out; --clear closes a repo's (a person's call) |
| `ai-audit prompt-gate` | Prompt promotion gate (#224): decide a model_eval --compare run again, waiving MEDIUM+ losses a reviewer accepts |
| `ai-audit embeddings` | Finding-pack embeddings in the audit DB (pgvector, #335): set up, backfill, and find similar past findings |
| `ai-audit embeddings init` | Create the vector extension and finding_embeddings table (idempotent; Postgres with pgvector only, a hypertable where TimescaleDB is loaded) |
| `ai-audit embeddings status` | Rows by embedder and status, and whether the table is a hypertable |
| `ai-audit embeddings backfill` | Embed finding packs that have no row (local Ollama under a GPU lease), refresh the status of the rest; resumable |
| `ai-audit embeddings similar` | Earlier findings near a pack (or a text), filtered by repo, status and time in one query. Candidates only: they change no status |
| `ai-audit embeddings pairs` | #334: sample resolved packs and queue each one's nearest later pack the current matcher misses, for hand labels at /ui/recurrence-labels |
| `ai-audit embeddings labels` | #334 report from the hand labels: the missed-recurrence share with its interval, precision by distance, the kill-line verdict |
| `ai-audit embeddings judge` | #336: a model judges each hand-labelled pair (same defect or not) and is scored against the labels. Paid: run --dry-run first |
| `ai-audit embeddings recheck` | #336: a blind recheck round of the pairs where the judges and the hand label disagree, mixed with agreed controls, labelled at /ui/recurrence-labels?round=recheck into its own file |
| `ai-audit embeddings matched` | Does trust.regressed's "came back" mean the same defect? A blind round of pairs it counts mixed with same-file pairs it doesn't link, labelled at /ui/recurrence-labels?round=matched into its own file |
| `ai-audit embeddings class-review` | #360: what active packs' neighbourhoods say about the class taxonomy: suggestions, new-class, split and boundary candidates (class-free vectors; evidence only; /ui/class-review) |
| `ai-audit embeddings area` | #336: active packs in a file where a close finding was resolved before (same file + distance, no model), and the rule's gate on the hand labels. Evidence only |
| `ai-audit harness-change` | Harness change log (#223): what changed, the metric that judges it, and what it did |
| `ai-audit harness-change add` | Record a change to a prompt, guard, seed, evidence rule or autonomy setting |
| `ai-audit harness-change spend` | Add a cost paid for a change outside the spend ledger (a new line; the change's own line is never rewritten) |
| `ai-audit harness-change observe` | Record the metric's value now (a gate metric is read from the gate) |
| `ai-audit harness-change list` | Every change with its latest verdict |
| `ai-audit agent-token` | Per-agent API tokens (#270, #512): add, revoke, rotate, list (the file keeps hashes only; same as /ui/agents/tokens) |
| `ai-audit agent-token add` | Make a token for one agent; it is printed once and never stored |
| `ai-audit agent-token revoke` | Refuse tokens from the next request on (every filter given must match) |
| `ai-audit agent-token rotate` | Issue a replacement (same agent, scope, label, expiry length) and revoke the old one after tokens.rotate_grace_hours |
| `ai-audit agent-token list` | Every token: agent, scope, label, dates and a hash prefix |
| `ai-audit merge-grant` | Merge grants (#546 task 5): a person's standing permission for the server's merge route, with a required expiry; same as /audit/autonomy/grants |
| `ai-audit merge-grant add` | Let the merge route merge for an agent in named repos while its rank is pr (never past the sensitive list, policy paths, a suspension, an unvalidated diff, red CI or a repo whose CI isn't a merge signal) |
| `ai-audit merge-grant revoke` | End a live grant now |
| `ai-audit merge-grant list` | The live grants |
| `ai-audit tag-grant` | Tag grants (#608): a person's standing permission for the server's tag route in one repo at one level, with a required expiry; same as /audit/autonomy/tag-grants |
| `ai-audit tag-grant add` | Let the tag route tag a repo at a level and those below it (nightly < rc < release), while every other condition of the level holds |
| `ai-audit tag-grant revoke` | End a live tag grant now |
| `ai-audit tag-grant list` | The live tag grants |
| `ai-audit tag` | The tag route (#608): decide says whether the server would tag a repo at a level now and why; run tags it (nightly, rc or release), refusing with every reason; nightly (the timer's step) asks it for every level each live tag grant covers |
| `ai-audit merge-enforcement` | Is the merge route the only thing merging into dev? Read-only: branch protection per repo (check), merges the route's log doesn't account for (reconcile), the merge credential works (credential) |
| `ai-audit agents` | Per-agent reports (#501) |
| `ai-audit agents usage` | Per agent token (and the shared token): API calls, claims, validate_patch runs, packs resolved/unverified/wontfix, PRs and pack-loop spend, this budget month and the last 7 days |
| `ai-audit actions` | The action record (#546): each agent action with model, tier, outcome, tokens and backed cost, joined from the action log, pack-loop logs and spend ledger |
| `ai-audit cost-efficiency` | Cost per successful outcome by action type, model and tier, waste by cause, cheaper-model cells (#546); cost never moves a rank |
| `ai-audit compare` | Hash-split comparisons of agents within a tier (config/comparisons.yaml, #546): where a pack falls, the paired report, a priced sample; informs a person, moves no rank |
| `ai-audit compare assign` | Which comparison and arm a pack falls in, and why |
| `ai-audit compare report` | Per comparison and arm: assigned, attempted, resolved (credited), wontfix, errors, skipped and why, later outcomes, cost; per pair, the gap and what n can detect |
| `ai-audit compare sample` | A fixed sample of a comparison's open packs per arm, priced from the run logs; spends nothing (run it with the pack-loop line it prints) |
| `ai-audit compare draw` | Draw a comparison's fixed sample from the packs the loop would pick, balanced over repos, each arm from the same packs (auditor/comparison_sample.py) |
| `ai-audit compare run` | Work what is left of a comparison's fixed sample, each pack once, within tonight's budgets; stops and says why (sample done, budgets, a failing provider) |
| `ai-audit test-env` | Can validate_patch run each project's tests? Collects tests in the validator's own envs, per repo (no tests run); reports missing test deps |
| `ai-audit structure` | Module cycles and private imports inside each repo's dev (report-only, no LLM) |
| `ai-audit stranded` | Agent work outside a PR, and open PRs that are red, conflicting or labelled needs-human, across the suite checkouts (house rules) |
| `ai-audit feedback-patterns` | What agents' pack feedback says again and again: scanner rules they keep calling wrong, and what stops them |
| `ai-audit pack-loop` | Work the most severe resolvable packs, one headless Claude Code session each, under a dollar cap (auditor/pack_loop.py); --dry-run lists the picks, free |
| `ai-audit pr-scanner` | One pass of the cleanup crew's PR bots (auditor/pr_scanner.py): a conflict, CI-fix or review session, as its author, for each blocked agent PR, under spend.pr_scanner_day_usd; a pass with nothing to do spends nothing |
| `ai-audit merge-bot` | One pass of merge_bot (auditor/merge_bot.py): ask the server to merge each green pack-loop PR it says its agent may merge (no LLM) |
| `ai-audit issues-audit` | One run of issues_audit_bot (auditor/issues_audit.py): say which open issues of this repo merged work already fixed or made stale, under spend.issues_audit_run_usd; --dry-run prices it, free |
| `ai-audit agent-box` | The agent box pack-loop sessions run in (auditor/agent_box.py): setup builds the images, network and egress proxy; check also proves what a box can reach and mints the agent App's token for a repo (no LLM) |
| `ai-audit watchdog` | Early warning (#364): model checks, quiet spend lanes, stuck merge retries, unreadable repos, a scanner canary, provider spend that stops, jumps or nears its cap, and unpriced models or price changes (#501), services and timers that are down, here and in the API container; alerts once (no LLM) |
| `ai-audit timers` | The host's ai-audit timers and jobs: state, recent runs from the journal and a line of results each, to reports/timers.json for /ui/timers (no LLM; the watchdog runs it hourly) |
| `ai-audit standing-agent` | Recurring agent jobs (config/standing_agents.yaml): list where each stands, print one run's prompt, or record a run, quiet ones too (no LLM) |
| `ai-audit readiness` | Agent readiness level per repo from its mirror's dev (#164): Runs, Checked, Documented, Guarded, beside its waived and unverified rates; --packs opens readiness packs (no LLM) |
| `ai-audit replay` | History replay (#63): re-emit the stored repo-audit runs' findings into a scratch dir with the real lifecycle applied, and compare pack identity, recurrence links and which fixes stuck with what happened (no LLM, no network; never writes the packs or the DB) |
| `ai-audit prose-rules` | Rules in each repo's AGENTS.md/CLAUDE.md and the check that enforces each, from its mirror's dev (#59): enforced, unenforced, judgment, no check (report-only; model pass opt-in) |
| `ai-audit verification-targets` | Where each repo would gain from a property test or a formal check (#917): state machines, retries, leases, round trips, money, from its mirror's dev; the tool and the property per language (report-only, no LLM) |
| `ai-audit guard-check` | Write-time guard rules on one file (the Claude Code PostToolUse hook; advice, never evidence) |
| `ai-audit eval` | Reliability evals (#63) |
| `ai-audit eval trust` | Gates for the trust upgrade: what passes, fails, lacks data, or isn't built |
| `ai-audit eval classes` | Score finding classifiers on the private gold set (#53) |
| `ai-audit pr-summary` | Commit trailers and the PR-body table for packs a change fixes (#73) |
| `ai-audit pr-body` | Render a v1 structured PR body with at-a-glance status card (#1458) |
| `ai-audit issue-body` | Render a v1 structured GitHub issue body (#1458) |
| `ai-audit trust` | Trust metrics: false-resolve, reopen, recurrence, scan persistence, agent PR reverts (#52) |
| `ai-audit wiki` | Generated per-repo wiki (DeepWiki-style): build or show status |
| `ai-audit wiki build` | Build wiki pages (notes → drafts → check-and-fix) via the Batch API |
| `ai-audit wiki export` | Gated public bundle for dragonhound.dev (public argus repos only; no API spend) |
| `ai-audit wiki topology` | Gated public topology (JSON) for dragonhound.dev/topology/ (public repos only; no API spend) |
| `ai-audit wiki publish` | Commit the exported bundle to the private docs repo (bot identity) |
| `ai-audit wiki refresh` | Rebuild pages with a critical change (at most every wiki.min_interval_days per repo), then export + publish; exits without spending while wiki.refresh_paused |
| `ai-audit wiki ingest` | Send wiki sections to the audit RAG collection (rag-ingest) |
| `ai-audit wiki status` | Show built repos, their source SHAs and the wiki lane budget |
<!-- cli:end -->

## Limitations

- It is built around one deployment. Repo lists, service roles and scan context describe the author's repos until you
  replace them, and some features need companion services that aren't in this repo.
- Model review misses bugs and reports false ones, and repeated scans don't agree exactly.
- Patch validation covers Python and TypeScript/JavaScript. Where a project's tests can't run, Python falls back to lint and
  TypeScript is skipped; neither resolves a bug pack.
- Validation executes the patch. Its tests run isolated, and its dependency installs run with network access, confined
  by Landlock to their own venv and caches (not installed at all where the host can't confine them), so a package's
  build code can reach the network but not the repo or HOME. Go and Rust tests don't run at all unless isolation is switched off. Run it only on code
  you would run yourself, or isolate the host.
- The structure scan is Python only, and the wiki builder reads only Python, JavaScript and TypeScript.
- Read-only API pages have no authentication. Don't expose the port.
- The metrics above come from one set of repos, with one person judging. Nobody has reproduced them.

## Docs

| Guide | What it covers |
|---|---|
| [docs/deployment.md](docs/deployment.md) | Patch validation, nightly timers, Docker, several repos, audit profiles |
| [docs/mcp.md](docs/mcp.md) | The MCP server: the agent pack loop as tools, and how to connect a client |
| [docs/repair-quickstart.md](docs/repair-quickstart.md) | Generating, applying and pushing a repair patch |
| [docs/spec.md](docs/spec.md) | The product spec: what each part does today |
| [docs/statecharts.md](docs/statecharts.md) | The pack lifecycle and the merge and tag decisions as diagrams, generated from the code |

## Development

```bash
pip install -e ".[dev]"
python -m pytest tests/ -q
python scripts/update_readme_cli.py    # after changing cli.py
```

[CLAUDE.md](CLAUDE.md) lists the invariants and the test behind each. PRs go to `dev`.

## License

[MIT](LICENSE). Copyright (c) 2026 Dragonhound Labs.
