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

**Results on one date, not live status:** a snapshot from one deployment evaluated 2026-12-20 19:00 UTC with
`ai-audit eval trust`, which writes `reports/trust_eval.json` (not published, so the numbers can't be rebuilt from this
repo; run the command against your own deployment for current ones). On that date all 13 gates passed: 3.6% of 7,917
resolved packs came back; 0 of 777 mature agent PRs were reverted; 0.3% of 3,774 resolutions in 14 days ran no tests
and 5.1% were waived. The exit criteria were not met: the week to 2026-12-20 was the first fully green one, and the
came-back rate rose over the last four weeks. [Every gate, and what they don't prove](#how-it-checks-itself).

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
comes from step 4. A second hook runs when a session stops. An editor may ask before running either one: see
[Why is my editor asking to run a hook?](#why-is-my-editor-asking-to-run-a-hook)

Packs whose issue is no longer reported are closed as `obsolete`, which means "not seen any more", not "fixed". A scan
that couldn't review a file never counts as the issue being gone.

Work that runs but isn't finished (module-cycle packs, verification targets) is in
[docs/in-progress.md](docs/in-progress.md).

### Why is my editor asking to run a hook?

`scripts/install_agent_pack_awareness.sh` adds two hooks to a checkout's `.claude/settings.local.json`. Claude Code
reads that file, and so do some other tools. Grok Build, for one, asks "Run hook command from this workspace?" before it
runs a hook. Expect one prompt for each command:

| Command | When it runs | What it does | What it writes |
|---|---|---|---|
| `<venv>/bin/python -I -m auditor.guard_hook` | After an edit, in the background | Checks the edited Python file against the proven rules and reports hits on the changed lines | A history line, a small lock file per edited file and a cached copy of the rules, in this repo's output folder (`reports/` by default) |
| `<venv>/bin/python -I -m auditor.stranded --hook` | When a session stops | Reads the session's transcript and the repo's git state, and looks up the branch's PR with `gh`. If the session left work outside a PR, it asks the agent to deal with it before stopping | A small count of how often it held the session, so it can't hold one forever |

`<venv>` is the environment you ran the installer from, normally this repo's `.venv`. Neither hook calls a model or
edits your code, and if a check can't run, the edit or the stop goes ahead.

- **Run** it if the command matches one of these and the path is your own environment. You are trusting the code
  installed there, including later updates to it: the prompt comes back only when the command itself changes.
- **Skip** it if anything differs, and look at `.claude/settings.local.json` to see where the command came from.
  Skipping one of ours is safe too: you lose the early warning, while `validate_patch` and CI still apply.
- **Remove** them by deleting their entries from `.claude/settings.local.json`. To keep them out on the next install,
  pass `--no-guard-hook`, which leaves out both.

The file is local and git-ignored, so cloning a repo never brings these hooks with it. They are written for Claude Code:
another tool may run them without passing on what they need, and then they do nothing.

## Who works the packs

Agents from several vendors work packs, each with its own token, so the server knows which agent ran
`validate_patch` on which diff and credits only that one.

- **The pack loop** (`ai-audit pack-loop`) runs after the nightly scan and again by day. It picks the most severe packs
  an agent can resolve and gives each to one session, under a dollar cap. CRITICAL and every security pack go to Opus.
  The rest of each risk tier is dealt by a hash of the pack id across the arms in `config/comparisons.yaml`, so models
  are compared on like work and a pack keeps its arm on every retry (`ai-audit compare assign` shows why). What no
  comparison deals goes to the tier's default: Opus for HIGH, Sonnet for MEDIUM, Haiku for LOW. With task routing on
  (`AI_AUDIT_USE_TASK_ROUTING=1`) the shares come from `config/routing.yaml` instead, and only fixed samples stay
  comparisons.
- **Claude models** run in headless Claude Code. A session billed to the API runs in the **agent box**
  (`config/agent_box.yaml`): a throwaway container with its own clone, its own token and a GitHub App token for one
  repo, and no way out but an egress proxy that allows named hosts.
- **Outside models** (Grok, Gemini) run in the **fix loop**: a chat with a few file tools and no shell, network, git
  or secrets. The loop itself claims, validates, commits and opens the PR. A repo must opt in before its code goes
  to an outside model.
- **Interactive agents** (Claude Code, Cursor, Antigravity) take the same packs through the MCP server
  ([docs/mcp.md](docs/mcp.md)) or a line copied from the Work page.
- **The cleanup crew** looks at blocked agent PRs every hour: one bot resolves conflicts with `dev`, one fixes
  red CI, one answers the pre-merge review (a PR being worked is a draft labelled `<task>-in-progress`), and `merge_bot` asks the server to merge the green ones it may.

Every agent follows the same house rules (`GET /audit/house-rules`): open the PR into `dev` without asking, fix red CI
or label it `needs-human` with the reason, and merge only through the server's merge route, never `gh`.

## Trust ranks: how an agent earns a merge

What an agent may do is earned per agent and per risk tier, from the server's own records, never from what the agent
says about itself (`auditor/autonomy.py`, `config/autonomy.yaml`). There are three ranks:

| Rank | What it may do |
|---|---|
| `report` | Findings only, no PRs. Reached only by a suspension or a person's override |
| `pr` | Opens PRs that a person merges. Every agent starts here |
| `merge` | The server's merge route merges its PR once CI is green |

`merge` needs a clean run of consecutive mature PRs (merged 7 or more days ago, every pack in them proven by
`validate_patch` on the exact diff): 30 in LOW, 60 in MEDIUM, 150 in HIGH. One harm (a revert, or a fix-forward a
person labels harmful) restarts the run and drops the agent a rank. The rate at which its fixed packs come back must
also be below the tier's tolerance. Cost never moves a rank. Auth, secrets, migrations, data deletion, security
packs and the trust policy itself always need a person. A config `ceiling` caps every rank and ships at `pr`, so
nothing merges on rank alone until a person raises it by their own commit; until then a person can give a standing,
expiring **merge grant** for named repos (`ai-audit merge-grant`).

The web app shows where each agent stands. **Flow** is who claimed what in the last week, by risk tier:

![Trust flow: a week of claimed packs, by risk tier and model](docs/img/trust-flow.png)

**Earned** is each agent's run towards `merge` in each tier. Solid is the clean run, striped is merged and still
maturing, grey no longer counts, red did harm; the white line is the run the tier asks for:

![Earned: merged PRs per agent and tier against the run each tier asks for](docs/img/trust-earned.png)

*One deployment, 2026-12-21.* Each model and harness pair is ranked on its own: Grok in Cursor and Grok in the fix
loop are separate agents. The other tabs are **Ranks**, **Gates** (the checks below), **Harness changes** (every
change to a prompt, guard or threshold, with the metric that judges it) and **Comparisons** (the hash-split trials).

## The web app

A Next.js app (`web/`, `docker compose up -d --build audit-web`, port 8766) in front of the API. Its pages include the
packs board, the Work page that hands packs to agents, PRs, findings and runs, the trust pages above, spend and
provider usage, timers and service health, the per-repo wiki and topology, and the labelling pages where a person
grades findings for the evals. Read-only pages have no login: don't expose the port.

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

## How it checks itself

Every gate has a threshold and a minimum sample. Below the minimum it reports `insufficient`, never a pass. The exit
criteria are every gate passing in two consecutive weeks and headline metrics not getting worse over four weekly snapshots.

**Snapshot, not live status.** One deployment, evaluated 2026-12-20 19:00 UTC. Generated by `ai-audit eval trust`,
which writes `reports/trust_eval.json`; that file is not published here (`reports/*` is gitignored), so these numbers
cannot be rebuilt from this repository. Run the same command on your own deployment for current values. On the
evaluation date below, all 13 gates passed.

Snapshot of 2026-12-20 19:00 UTC (regenerate with `ai-audit eval trust`):

| Gate | Value | Needs | Sample (minimum) | Result |
|---|---|---|---|---|
| Resolved with no tests run, last 14 days | 0.3% | ≤ 5% | 3,774 (20) | pass |
| Resolved on a waiver, last 14 days | 5.1% | ≤ 20% | 3,774 (20) | pass |
| Resolved by a person's override instead of `validate_patch`, last 14 days | 0% | ≤ 5% | 3,805 (20) | pass |
| Seeded bugs the evidence check proved | 100% | 100% | 6 (5) | pass |
| Non-fixes wrongly accepted (a cosmetic edit, or a test of a probe the patch adds) | 0% | 0% | 18 (5) | pass |
| Resolved packs whose defect came back | 3.6% | ≤ 5% | 7,917 (50) | pass |
| Agent PRs reverted, merged 7+ days ago | 0% | ≤ 2% | 777 (20) | pass |
| Findings the next scan of unchanged code repeats | 90.3% | ≥ 85% | 21,533 (500) | pass |
| Obsolete packs that were reported again | 7.4% | ≤ 10% | 2,653 (20) | pass |
| Finding classifier precision, held-out labels | 97.1% | ≥ 95% | 68 (30) | pass |
| Lint rules correct on their fixtures | 100% | 100% | 28 (5) | pass |
| Architecture rules that fire on a seeded violation | 100% | 100% | 2 (1) | pass |
| Seeded instances a class guard catches | 100% | 100% | 21 (12) | pass |

Seven more are reported but don't gate yet, and four of them fail: the classifier assigns a class to 68% of
held-out findings (needs 80%), guards catch 87% of rewritten instances (needs 100%), the newest candidate scan prompt
lost to the current one, and the history replay reproduces 89.7% of pack ids (needs 95%).

The exit criteria were **not** met: 2026-W51 was the first fully green week, and the came-back rate rose from 2.4% to
5.8% across the four weekly snapshots. (The snapshot is the matcher's raw rate; the gate above multiplies it by the
share of its matches a person confirmed as the same defect.)

What each kind of check does not prove:

- **Trust metrics** show what happened after a resolution. An issue nobody reports again can still be there.
- **Minimum samples** stop a pass on too little data. They are not confidence intervals; 6 of 6 is weak evidence.
- **Held-out labels** are kept out of the classifier's prompt. Models being graded helped relabel them, so the scores
  measure agreement, not ground truth.
- **Seeded defects** are one-operator bugs that an existing test already catches. They test that the evidence check works,
  not that it handles subtle or untested bugs.
- **Evidence** shows that a test changed from failing to passing. It doesn't show that the test covers the whole issue.

These gates judge the whole system. What one agent may do is judged separately, per agent and tier, by the
[trust ranks](#trust-ranks-how-an-agent-earns-a-merge).

## Cost

Paid calls are priced from a table, recorded in a ledger and checked against monthly caps per lane and per provider
([your own caps](docs/cost-control.md)) before they are sent. Every paid command has a `--dry-run` or `--estimate` that prices it
first. `ai-audit budget` shows the month. Details: [docs/cost-control.md](docs/cost-control.md).

## Commands

`ai-audit --help` lists them, and [docs/commands.md](docs/commands.md) has every command with a line on what it does.
The most used:

| Command | What it does |
|---|---|
| `ai-audit repo-run` | The nightly scan |
| `ai-audit packs` | List packs, or `--bundle` the briefs for one repo |
| `ai-audit pack-loop` | Work packs with headless sessions under a cap (`--dry-run` lists the picks) |
| `ai-audit autonomy` | Trust ranks per agent and tier, and why |
| `ai-audit eval trust` | The gates in "How it checks itself" |
| `ai-audit budget` | Spend this month by lane, model and provider |

## Limitations

- It is built around one deployment. Repo lists, service roles and scan context describe the author's repos until you
  replace them, and some features need companion services that aren't in this repo.
- Model review misses bugs and reports false ones, and repeated scans don't agree exactly.
- Patch validation covers Python and TypeScript/JavaScript. Where a project's tests can't run, Python falls back to lint and
  TypeScript is skipped; neither resolves a bug pack.
- Validation executes the patch. Its tests run isolated, and its dependency installs run with network access, confined
  by Landlock to their own venv and caches (not installed at all where the host can't confine them), so a package's
  build code can reach the network but not the repo or HOME. `go test` and `cargo test` don't run unless
  `AI_AUDIT_VALIDATE_NETWORK=allow` or `config/validate_network.yaml` names the project. That switch lifts only the network
  namespace: Landlock still confines their file access to system directories, the tools they run and the tree under test.
  Only `AI_AUDIT_VALIDATE_FS=allow` lifts the Landlock confinement too. Run it only on code you would run yourself, or
  isolate the host.
- The structure scan is Python only, and the wiki builder reads only Python, JavaScript and TypeScript.
- Read-only API pages have no authentication. Don't expose the port.
- The metrics above come from one set of repos, with one person judging. Nobody has reproduced them.

## Docs

| Guide | What it covers |
|---|---|
| [docs/deployment.md](docs/deployment.md) | Patch validation, nightly timers, Docker, several repos, audit profiles |
| [docs/commands.md](docs/commands.md) | Every `ai-audit` command, generated from `cli.py` |
| [docs/cost-control.md](docs/cost-control.md) | The spend ledger, caps per lane and provider, credit readings, caching |
| [docs/in-progress.md](docs/in-progress.md) | Module-cycle packs and verification targets: what works and what isn't built |
| [docs/finding-embeddings.md](docs/finding-embeddings.md) | Similar past findings with pgvector and a local embedding model |
| [docs/mcp.md](docs/mcp.md) | The MCP server: the agent pack loop as tools, and how to connect a client |
| [docs/repair-quickstart.md](docs/repair-quickstart.md) | Generating, applying and pushing a repair patch |
| [docs/spec.md](docs/spec.md) | The product spec: what each part does today |
| [docs/statecharts.md](docs/statecharts.md) | Which model does which job, the pack lifecycle and the merge and tag decisions as diagrams, generated from the code and config |

## Development

```bash
pip install -e ".[dev]"
python -m pytest tests/ -q
python scripts/update_readme_cli.py    # after changing cli.py: rewrites docs/commands.md
```

[CLAUDE.md](CLAUDE.md) lists the invariants and the test behind each. PRs go to `dev`.

## License

[MIT](LICENSE). Copyright (c) 2026 Dragonhound Labs.
