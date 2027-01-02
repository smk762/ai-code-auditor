# Deployment

How to run the auditor every night against several repos. To try it on one repo, use the
[README quick start](../README.md#quick-start) instead.

The checked-in `config/` describes the author's deployment. Before running your own, replace:

- `config/ecosystem.yaml`: the repos to scan
- `config/repo_mirrors.yaml`: where their git mirrors live and which branch to follow
- `config/architecture_rules.yaml`: allowed calls and service roles between your repos
- `ecosystem/ecosystem.md`: the role table and flow. Scan prompts include it, so leaving the author's text in place sends
  it to your model provider.
- the bind mounts in `docker-compose.yml`

## Environment

```bash
cp .env.example .env      # uncomment the lines you need, and replace their <PLACEHOLDER>s
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"   # extras: semantic (FAISS), conductor (LiteLLM), rules (the pinned semgrep)
alembic upgrade head
```

| Service | Needed for | Without it |
|---|---|---|
| Postgres (`DATABASE_URL`) | run history and findings | SQLite when unset |
| Redis (`REDIS_URL`) | one pipeline run at a time | continues with a warning, unless `REDIS_LOCK_REQUIRED=true` |
| A model provider (`AI_AUDIT_LLM_*`) | model review of code units | fallback pattern rules and static tools; files are recorded as unreviewed |
| `GITHUB_TOKEN` | private mirrors, PR intel, merge polling, agent PR metrics | those steps are skipped or use a cache |
| A RAG service (`AI_AUDIT_RAG_INGEST_URL`, `RAG_CHAT_URL`) | `search`, `repair`, sending packs and wiki text | set `AI_AUDIT_PACK_RAG_INGEST=0` |

`.env.example` sets `REDIS_LOCK_REQUIRED=true` but leaves `REDIS_URL` commented out: set `REDIS_URL` there or in the suite
file, or set `REDIS_LOCK_REQUIRED=false`. Otherwise every pipeline run stops at the lock.

For SQLite in Docker, set `DATABASE_URL=sqlite:///./index/audit.db`: the default, `./audit.db`, is in the image's own
folder, which the container's user can't write. `index/` is mounted there, so the containers and the host (run from the
checkout) open the same file. Move an existing `audit.db` into `index/` first, or its rows stay behind.

## Repositories

Each entry under `repos` in `config/ecosystem.yaml` needs a `name` and a `path`. `subpath` limits the scan to one folder.

`allow_outside_models: true` lets a model that is neither Anthropic nor local (OpenAI, xAI, Gemini) see that
repo's code and findings. It is off by default. With it off, an outside scan provider, conductor model, remote
embedder, outside judge or fix-loop session (Grok, Gemini in the pack loop) refuses the repo. A call that covers no single repo is allowed only when every
enabled repo has opted in. Ollama, and an OpenAI-compatible server on a loopback or private address, count as local.

```yaml
repos:
  # A clone on disk: the checked-out commit is scanned and `branch` is not applied.
  - name: my-service
    path: /repos/my-service
    provider: local
    subpath: ""

  # A remote: cloned into local_cache_path. access_token_env names the variable holding a token.
  - name: my-other-service
    path: https://github.com/org/my-other-service.git
    branch: main
    provider: remote
    access_token_env: GITHUB_TOKEN
    local_cache_path: .cache/repos
```

Patch validation, the structure scan and the seeded evals read the mirrors in `config/repo_mirrors.yaml`, from
`origin/<branch>`. `ai-audit rest-run` syncs mirrors first, and the pack loop fetches a repo's mirror (its `origin/*`
refs and tags only, never its work tree) before its first session of a run. A repo whose fetch fails has its packs
skipped that run (its PRs' CI fixes still run); the night page, the loop's report and a `notice` to the status
webhooks (once a night while the same repos and causes last) name the repo, the cause (a left lock file,
credentials, the network, no such repo) and what to do, and git's own output stays in the server log, its URL
credentials taken out. `bash scripts/sync_repo_mirrors.sh` does it by hand.
A sync fetches every branch and tag (a tag moved upstream moves too); a failed fetch is a failed sync. A mirror
with a unique local commit is never reset.

`config/secret_scan_only.yaml` lists repos the night scans for committed secrets with gitleaks and nothing else: no
model reads them, and they get no packs. List a private repo in the same form in
`~/.config/ai-code-auditor/secret_scan_only.yaml` on the host instead. Their clones are under the output directory, in
`secret-scan/clones`. A hit is a decision on the night page, and a repo that couldn't be scanned is a scanner error.

## Docker

```bash
mkdir -p ~/.config/ai-code-auditor/limits     # first: compose mounts it, and docker would make it owned by root
docker compose up -d --build audit-api        # HTTP API on port 8765
docker compose up -d --build audit-web        # web app on port 8766, the API behind it on the same address
docker compose run --rm --no-deps --build auditor   # one ecosystem pass, then exit
```

- Paths in `config/ecosystem.yaml` must exist inside the container. Bind-mount the mirrors at the same absolute paths,
  read-only.
- `DATABASE_URL` and `REDIS_URL` must be reachable from the container, so not `127.0.0.1` unless it uses host networking.
- The base service reserves an NVIDIA GPU. Remove the `deploy` block on a host without one.
- Set `AI_AUDIT_API_TOKEN` (`openssl rand -hex 32`). Without it (or agent tokens, or `AI_AUDIT_AUTH_MODE`) every write
  route answers 401; `AI_AUDIT_AUTH_OPEN=1` lets a local dev API take writes unauthenticated, never a served one.
  Read-only pages need no authentication, and they show findings and spend for every repo and profile. So keep the
  port on loopback: `docker-compose.yml` binds `127.0.0.1` unless `AUDIT_API_BIND_IP` says otherwise. Set it to
  another address only behind a trusted proxy or on a trusted network.
- That shared token is for people and the CLI. Coding agents each get their own work-scoped token
  (`ai-audit agent-token add --agent <listed agent id> --scope work --suite-line`, kept as `AI_AUDIT_AGENT_TOKEN`;
  only the models in `agent_tokens.LISTED_MODELS` work packs); the pack loop
  mints its sessions' tokens itself, 0600 under `~/.config/ai-code-auditor/agent-sessions/` (#270).
- Agent tokens can also be issued, labelled by machine, rotated and revoked at `/ui/agents/tokens` (a person only:
  no agent token, admin scope included; #512). The API writes the token store, so compose mounts `~/.config/ai-code-auditor/agents` read-write; the host
  CLI and the API share its lock. Rebuild the API after pulling that change (`docker compose up -d --build
  audit-api`), or the routes answer with a read-only file system error.

### The web app

`audit-web` ([web/](../web)) serves the pages and passes every API path on to `audit-api`, so a browser needs one
address. Point people's address at it (port 8766, `AUDIT_WEB_PORT`, loopback unless `AUDIT_WEB_BIND_IP` says
otherwise; the same caution as the API's port applies, since it reaches every route). Agents, the CLI and webhooks can
keep the API's own address.

The API serves no pages. Set `AI_AUDIT_WEB_URL` to the web app's address, and a link that was handed out with the
API's address (`http://<host>:8765/ui/packs/<id>`) leads to the same page there; without it the API answers 404 and
names this setting. Addresses that changed, such as `/audit/usage`, are redirected by the app.

Each container is rebuilt without the other, and the app serves its pages while the API is down. Rebuild the API first
when both changed: a page may need a route the running API lacks.

## Nightly timers

```bash
bash scripts/install_overnight_timers.sh      # systemd user timers
```

Units are in [contrib/systemd/user](../contrib/systemd/user), all in the host's local time:

| Timer | When | Runs |
|---|---|---|
| `ai-audit-rest` | daily 00:30 | `rest-run`: mirror sync, then the night conductor's missions until the window closes |
| `ai-audit-batch-review` | daily 00:45, after the 00:30 rest session (a few minutes); the two units have no systemd ordering, so nothing makes the batch review wait if a rest session runs long | `repo-run --batch`: the nightly repo audit of changed code (Batch APIs, on the model or mix of `jobs.batch_review` in `config/models.yaml`; an outside model only sees opted-in repos and needs `XAI_API_KEY` or `GEMINI_API_KEY` in the unit's environment), then GC, the ingest of the repos' nightly Bombadil runs (`auditor/bombadil_nightly.py`: at most 15 minutes, no model) and the pack stages, then starts the pack loop and runs revalidate, merge reconciliation, trust and gates beside it |
| `ai-audit-pack-loop` | once the batch review's packs are ready (it runs its tail beside the loop), else when the batch review ends, succeeded or failed; only the night's first start runs (`auditor/night_start.py`) | first `ai-audit compare run` on a comparison's fixed sample for `pack_loop.compare_window_minutes` (a lane per provider, or per arm of OpenRouter's, `pack_loop.night_sessions` at once in all), then `ai-audit pack-loop` (`auditor/pack_loop.py`): one session per resolvable pack, most severe first, `pack_loop.night_sessions` at once and at most `pack_loop.night_sessions_per_provider` of them one provider's, under the night budget and session cap in the host's own limits file ([cost control](cost-control.md): `spend.pack_loop_night_usd` per model provider, `spend.pack_loop_session_usd`) and each provider's per-severity pack count in `config/limits.yaml` (`pack_loop.night_packs_per_severity`), or 08:00. Claude's own MEDIUM and LOW packs have a budget of their own on top (`spend.pack_loop_below_high_night_usd`). Skipped while Anthropic's night budget is null. Grok and Gemini take the share of MEDIUM and LOW packs their hash-split comparisons in `config/comparisons.yaml` give them, in the fix loop (`auditor/fix_loop.py`: file tools, no shell), each under its own provider's night budget; a model that is really down for the night (credit spent, key refused, its provider failing; not our own budgets) hands its packs to the tier's others, once those have done their own, and each may then work `pack_loop.hand_over_packs_per_severity` of them past its cap; they need `XAI_API_KEY` and `GEMINI_API_KEY` in the unit's environment, and the CI and review sessions of PRs that OpenRouter's models opened need `OPENROUTER_API_KEY` there. With a provider's key missing or its month cap spent, its PRs wait and lose no fix attempt. Each pack's result goes to `reports/pack_loop/<date>.jsonl`; the work page shows the last run (`GET /audit/pack-loop.json`) |
| `ai-audit-pack-loop-day` | daily 15:00, opt-in (`install_overnight_timers.sh --day-pack-loop`; the default install leaves it out) | `ai-audit pack-loop --budget-usd 5 --per-pack-usd 3 --limit 10 --claude-only --until 16:00`: the same loop by day, on Claude alone, under its own $5. `--claude-only` gives Grok and Gemini no budget, so the packs their comparisons deal wait for the night; it never claims a night (`auditor/night_start.py`), and `pack_loop.run_lock` keeps it off a running night loop. Its spend is in the same `pack_loop` lane as the night's, so the month's lane cap covers both. Change the budget or time with `systemctl --user edit`. Until a host enables it, `/ui/timers` shows it paused, not off |
| `ai-audit-docker-ecosystem` | daily 02:00 | the ecosystem run, in Docker |
| `ai-audit-merge-poll` | hourly | the merge refresh of packs and RAG |
| `ai-audit-wiki-refresh` | Sunday 04:30 | stale wiki pages, then the gated publish |
| `ai-audit-hunt-weekly` | Sunday 19:00 | `ai-audit hunt-weekly`: the bughunt tool loop over the 6 repos that changed most, on the model or mix of `jobs.weekly_hunt` in `config/models.yaml`, in the `hunter_weekly` lane ($15/month cap). Each run's cost and new vs already-known findings go to `reports/conductor/weekly_hunt.jsonl` |
| `ai-audit-stranded` | daily 17:00 | `ai-audit stranded`: agent work left outside a PR (uncommitted, unpushed, pushed with no PR) in every suite checkout and its worktrees, and open PRs that are red, conflicting or labelled `needs-human`, to `reports/stranded.json`. Reports only; `--prune` removes merged, clean worktrees |
| `ai-audit-watchdog` | hourly | `ai-audit watchdog` (#364): a free model check per lane, spend lanes gone quiet, merges the poll stopped retrying, repos the poll can't read, a scanner canary, provider spend that stopped, jumped or heads for its cap (or recorded credit running out), and models with no price or a price change coming (#501; thresholds under `watchdog` in `config/limits.yaml`), then the model check and canary again inside `audit-api`. Writes `reports/watchdog.json` (`GET /audit/watchdog.json`) and `reports/watchdog_detail.json` (which agent box property fails: the route serves it only to a person's credential), sends each failure to the status webhooks once a day, each recovery once and each notice (an unpriced model, a price change) once. No paid model |
| `ai-audit-replay` | Sunday 22:00 | `ai-audit replay`, the history replay. The informational `replay.identity` gate reads its report and is `insufficient` once that is 8 days old |
| `ai-audit-provider-usage` | every 5 minutes | `ai-audit provider-usage sync` (#1019, #1837): asks `argus-tally` to sync Google's bill, live API usage and Antigravity's quotas when due. Does nothing until `ARGUS_TALLY_URL` is set ([below](#googles-bill-live-usage-and-antigravity-quotas)) |
| `ai-audit-pr-state` | every 5 minutes | `ai-audit pr-state` (#2552): refreshes the labels and status card of each open PR whose state changed since the last pass (`auditor/pr_state.py`). No model, no cost |
| `ai-audit-session-usage` | daily 18:00 | `ai-audit session-usage collect` (#1611): tokens and a list-price estimate for each interactive Claude Code session, per model, UTC day and main or subagent, with its repo and the PRs it created, from the transcripts under `~/.claude/projects` to `index/interactive_usage.db`. It must run before Claude Code deletes a transcript (30 days by default): the watchdog fails after 3 days without a full collection. Never counted toward a cap |

Set `AI_AUDIT_REST_TZ` to the host's timezone; the window
is in `config/rest_windows.yaml`. `ai-audit rest-run --force` runs outside it, and `--dry-run` stubs the workers.

### Why this schedule

Each cadence is set by what the job's cost follows and what its findings turn into. Reviewed 2026-12-08 against the
pack index, the action log (3 to 8 December) and three nights of the pack loop; the numbers below are from that
review, so check them again before changing a timer.

| Job | Cadence | Why |
|---|---|---|
| Merge refresh | hourly | A finding reaches an agent while the change is still fresh. Its packs are worked: 1,414 resolved with evidence, 205 of them HIGH. The nightly scan re-reported none of them, so this lane is not a preview of the nightly one |
| Batch review | nightly | Reviews are cached by the code's content (`auditor/llm_cache.py`), so cost follows churn, not how often the timer fires: a second run the same night would cost nothing and find nothing. 74% of its packs end resolved, 13% wontfix. Files still churning wait up to 3 days (`auditor/batch_review.py`) |
| Pack loop | after the batch review | It works the packs that scan just ranked. Claude's sessions end early, on their night budget or three misses in a row; Grok's and Gemini's run on until 08:00, so their clearance rate is set by the hours left and `pack_loop.night_sessions` (3: validation on the host slows past that), not by rate limits |
| Ecosystem run | nightly | No paid model; it needs the night's mirror sync |
| Readiness, trust metrics | nightly, inside the batch review | No paid model; they read the mirrors the rest run just synced |
| Wiki refresh, weekly hunt, replay | weekly | Each rereads whole repos, so a week of merges is the smallest change worth its cost. Wiki pages also wait `wiki.min_interval_days` |
| Watchdog, merge poll | hourly | Both are free, and each hour a stage runs and produces nothing is an hour of merges unreviewed |

Changes considered and not made:

- **Hold merge-refresh findings until the nightly scan confirms them.** The lane looked noisy: 41% of its packs were
  `wontfix` against 23% resolved. About two thirds of those closures were one bulk triage on 2026-12-06 of findings in
  files that only imported the change, a fault fixed in #433, not findings a person judged wrong. Holding the lane
  would have kept the 1,414 evidenced fixes above from agents until a scan that never re-reports them.
- **Run the pack loop longer or more often.** Of 63 sessions, 25 resolved a pack, 20 found the finding wrong and 14
  handed the pack back; half the loop's spend resolved nothing. More sessions would buy the same ratio. Checking a
  finding against `dev` before a session starts comes first.
- **Scan less often to save money.** The batch review already costs nothing for unchanged code. Its spend follows the
  suite's churn (every repo had 50 or more commits in 30 days), which a slower timer delays without reducing.

What would change this: a lane whose cost per evidenced resolution is far from the others', or a job whose findings
are mostly closed unworked. `reports/api_actions.jsonl` says which job sent each `validate_patch` (its `origin`) and
where each run's time went (`detail`), which is what a change to the validator's schedule or caching should be
judged on.

## Google's bill, live usage and Antigravity quotas

The spend ledger counts only the auditor's own calls. Provider billing, Cloud Monitoring, Antigravity quota collection
and plan windows are owned by `argus-tally` and read through `auditor/tally_client.py` (#1837).
The **Usage > Google** page (`/ui/usage/google`), **Usage > Budget** plan windows, `ai-audit provider-usage show` and
`ai-audit provider-usage windows` read from `argus-tally`, and `ai-audit provider-usage sync` asks it to collect due
sources. When `ARGUS_TALLY_URL` is unset or `off`, those views show `null` (never `$0` or `0%`).

1. Run `argus-tally` with its collector credentials configured in `argus-tally` (BigQuery export, Cloud Monitoring
   projects and `agy`).
2. Point this auditor at it in `.env`:

   - `ARGUS_TALLY_URL=http://<tally host>:8410`: an address that both the host (the timer, the CLI) and the `audit-api`
     container (the pages) reach. Not `127.0.0.1`: in the container that is the container itself, so both pages would
     show an error. `argus-tally` must then listen beyond loopback, and list a host name (not an IP) in
     `ARGUS_TALLY_TRUSTED_HOSTS`.
   - `ARGUS_TALLY_API_TOKEN=<token>` (for `POST /v1/sync` and `POST /v1/windows/readings`). It is not sent over plain
     `http://` to another host unless `ARGUS_PLAIN_HTTP_KEY_HOSTS` lists that host.
   - `ARGUS_PLAIN_HTTP_KEY_HOSTS=<tally host>:8410`, when the URL above is `http://` to another machine (add it to the
     list if the variable is already set). Not needed for an `https://` URL.

What the figures mean:

- The bill is converted to USD at each line's own exchange rate. Credits are negative, so net is cost plus credits.
- The balance left is your last reading (`ai-audit credit set gemini <usd>`, in USD) minus the net bill for the hours
  after it. Google's bill can lag by a day or more; the page says how far it reaches.
  A new export starts at the earliest on the first day of the month before, so a reading older than that gives no
  balance: take a new one.
- Promotional credit is already taken off the net bill. Its own remaining balance isn't tracked.

## A separate user for interactive agents

An agent started in an editor or a terminal can read whatever the account it runs in can. In yours that includes
`.env`, the token store and a GitHub login that may bypass the merge rules. Give agents an account of their own:

1. **User.** `sudo adduser --disabled-password --comment "Coding agents" agent`, with your SSH public key in its
   `authorized_keys`. Add it to no other group: `docker` and `sudo` both amount to root.
2. **GitHub.** A machine account with write access, never admin, logged in there with `gh auth login`.
3. **Tokens.** Its own `~/.config/argus/suite.env` (mode 600) with only the `AUDIT_WORK_*` lines and
   `AI_AUDIT_PUBLIC_BASE_URL`. Leave out the shared token and the provider keys, and don't copy your
   `~/.claude/settings.json`.
4. **Editor.** Open its remote window as that user, with SSH agent forwarding and Git credential sharing turned off.
5. **Its own checkouts.** Never run git as yourself in them: a repo's config can name commands for git to run.

Then prove it, as that user, from the terminal the agents will use:

```bash
ai-audit agent-user check --owner <your user> --repo <owner>/<name>
```

It exits 1 while anything is open, and says what to change. `auditor/agent_user.py` lists what it doesn't cover.

## Audit profiles

A profile audits a repo set apart from the one in `config/`: a client's repo, a side project, anything whose findings
shouldn't mix with the main set's metrics, packs or public docs. It is a directory outside git, by default
`~/.config/ai-code-auditor/profiles/<name>/`:

| File | What it holds |
|---|---|
| `profile.yaml` | `budget_usd` (required: the profile's monthly cap), and optionally `state_dir`, `database_url_env`, `api_base_url`, `rag`, `status_webhooks` |
| `ecosystem.yaml`, `repo_mirrors.yaml` | Its repo set and mirrors, in the same schema as `config/`. Each repo is scanned from `~/mirrors/<name>` |
| `architecture_rules.yaml`, `autonomy.yaml`, `ecosystem.md` | Optional. Absent means no rules, no PRs and no roles, never the main set's |
| any other `config/*.yaml` | Optional override of the shared file, such as `generator.yaml` |

Start from the example and validate it:

```bash
mkdir -p ~/.config/ai-code-auditor/profiles
cp -r contrib/profiles/example ~/.config/ai-code-auditor/profiles/<name>   # then edit the copy
ai-audit --profile <name> profile show
ai-audit --profile <name> repo-run --sync-mirrors --batch --estimate     # prices the run, no API calls
```

`--profile <name>` (before the command) or `AI_AUDIT_PROFILE_DIR=<dir>` selects it in any process, the API included.
Selecting it moves every state path (reports, packs, caches, decisions and a SQLite findings DB) under the
profile's `state_dir`, and overrides the `.env` values that point at the main set's state or services. Without a
profile nothing changes.

In a profile:

- Nothing is published: wiki builds and exports, the public topology, the demo tape and the docs bundle are refused,
  as are the ecosystem run, the agent-awareness install and GitHub labels.
- Status webhooks go only to the profile's own `status_webhooks`, and RAG only to its own `rag` collection. Without
  them nothing is sent. Search is refused.
- The suite-rules catalogue isn't run, and the scan prompt carries only the profile's own `ecosystem.md` roles.
- Autonomy is `report` (packs, no PRs) until the profile's `autonomy.yaml` raises `default` and `ceiling`.
  Activation points `AI_AUDIT_AUTONOMY_CONFIG` at that file; outside a profile the variable is honoured only when it
  names the checkout's `config/autonomy.yaml`, and any other path refuses every merge, tag and trust recompute.
- Spend is tagged with the profile in the shared ledger. Its lanes are its own, it stops at `budget_usd`, and it
  still counts toward the host's `spend.total_usd` ([cost control](cost-control.md)). `ai-audit --profile <name> budget` shows it, and the default
  `ai-audit budget` lists every profile's total.

A nightly timer per profile runs `repo-run --sync-mirrors --batch` from the template units
`ai-audit-profile@.service` and `.timer`:

```bash
ai-audit profile schedule --at 06:30         # checks the start time (the host's local time)
bash scripts/install_overnight_timers.sh --profile <name> --at 06:30 [--no-enable]
```

The installer refuses a profile that doesn't validate, and a start time whose run (assumed an hour long) would overlap
the rest window, another overnight timer or a GPU lease window listed in `config/gpu_lease.yaml`. A private repo clones
and fetches with the timer host's git credentials.

## Server-side merge

`POST /audit/autonomy/merge {repo, pr}` (#546 task 5, `auditor/server_merge.py`) merges an agent's PR with the
server's own GitHub identity when decide (or a person's merge grant) allows it, CI is green on the head it judged,
the repo's CI is a merge signal and no person holds the PR (the `needs-human` label, a review requesting changes, an
unresolved review thread). The trust policy page (`/ui/trust/policy`) lists every condition. In a repo the
landing queue takes by rank (`config/landing_queue.yaml`: `by_rank`) the route hands the PR to the queue instead, which
asks the same conditions again and merges it with the same identity. Two things make it
the only automated way into `dev`, and both are the owner's to set up: nothing in this repo changes a GitHub setting.
They do not make it the only way in: the owner's bypass and the cases listed under "What is not the route" below
are outside it.

**1. A merge identity of its own.** Not the owner's account and not the read token (`GITHUB_TOKEN`), so the forge can
tell the route's merges from a person's, and the identity can be cut off alone. It is one of two kinds, never both:
with both set, or an App missing its ID or key file, the route refuses every merge and the trust policy page says
why. Unset, the route merges nothing; it never falls back to `GITHUB_TOKEN`.

- **A GitHub App** (the intended setup). The route mints its own installation token for each merge
  (`auditor/merge_app.py`): a JWT signed with the App's key, then a token scoped to the one repository being merged
  and to the permissions below, reused until five minutes before its hour is up. A mint that fails (bad key, App
  not installed on the repo, a permission not granted, this host's clock off, GitHub down) refuses the merge with
  its own reason (`merge_credential_failed`).
  1. Create the App (Settings → Developer settings → GitHub Apps → New): no webhook, "Only on this account".
     Repository permissions: **Contents: Read and write** (the merge itself), **Pull requests: Read** (the PR
     and its labels, reviews and threads), **Checks: Read**, **Commit statuses: Read**; Metadata: Read comes with it.
     Nothing else: a PR that changes `.github/workflows/` then can't be merged by the App (that needs Workflows:
     write), and a person merges it.
  2. Generate a private key, and keep it as a file under your home, mode 0600, e.g.
     `~/.config/ai-code-auditor/merge-app.pem`. Never under `/etc`, `/opt` or `/usr`: a confined validate_patch run
     can read those, and the route refuses a key there (`key_exposed`). Any process running as your Unix user can still
     read a `0600` file under your home, so the merge guarantee depends on running interactive agent sessions as a
     separate Unix user ([A separate user for interactive agents](#a-separate-user-for-interactive-agents)) and
     unattended sessions in the agent box (`config/agent_box.yaml`), never as the account holding this key. The fix
     loop (`auditor/fix_loop.py`: Grok, Gemini) is the exception: it runs on the host as that account, and what keeps
     the key from its model is that it gets file tools confined to its worktree and no shell.
  3. Install the App on the suite repos only ("Only select repositories").
  4. In this checkout's `.env` (not the suite file, which compose doesn't interpolate), with `AI_AUDIT_MERGE_TOKEN`
     unset:
     ```
     AI_AUDIT_MERGE_APP_ID=<the App ID or client ID>
     AI_AUDIT_MERGE_APP_KEY_FILE=/home/<you>/.config/ai-code-auditor/merge-app.pem
     # optional; looked up per repo when unset
     # AI_AUDIT_MERGE_APP_INSTALLATION_ID=
     ```
     `docker-compose.yml` mounts that file read-only into the containers at the same path, so the one setting works
     in the API, the nightly reconciliation and the host CLI.
  5. Rebuild the API (`docker compose up -d --build audit-api`), then check it in one command:
     `ai-audit merge-enforcement credential` mints one token per suite repo, prints the identity it merges as
     (`<app-slug>[bot]`) and `OK`, or each repo's reason, and never the token.
- **Machine account with a fine-grained token**: a separate GitHub user, added as a collaborator on each suite repo,
  with a fine-grained personal access token limited to those repos and the permissions above, as
  `AI_AUDIT_MERGE_TOKEN`. Rotate it before it expires, as with the agent tokens. It sits in this checkout's `.env`, which
  any process running as your Unix user can read, so the same separation of agent sessions as for the App's key
  (step 2 above) applies.

**2. A rule on `dev` that only that identity and the owner can merge into it.** In each suite repo, a branch ruleset
(Settings → Rules → Rulesets) targeting `dev`:

- **Restrict updates**: only actors on the bypass list may update `dev`. A PR merge is an update.
- **Bypass list**: the merge identity (for an App, add it under "Apps", pull requests only), and the owner (the
  Repository admin role, pull requests only) for releases and hand merges. Never "always" for the merge identity:
  it holds Contents write, and with an "always" bypass its token could also update `dev` by a direct push, past the
  route's checks. Which
  actors a bypass list can name depends on whether the repo belongs to a user or an organization. Check it there,
  and don't add a role that every collaborator holds.
- Keep the existing `dev` rules (require a PR, block force pushes and deletion).

Classic branch protection can do the same with "Restrict who can push", but only in organization repos.

**What reads it, read-only, with the read token:**

- `ai-audit merge-enforcement check` reports each suite repo's `dev` as one of:
  - `restricted`: updates are restricted, with the actors on the list where the token can read them;
  - `open`: anyone with write access can merge;
  - `unknown`: the token couldn't read the rules. Reading a bypass list or classic protection needs admin read.
  With a GitHub App as the merge credential, each repo also says whether the App is installed there and whether it
  is on `dev`'s bypass list (unknown where the list couldn't be read).
- `ai-audit merge-enforcement credential` says which merge credential is configured and, for an App, mints one
  token per repo and reports success or the reason, without printing a token.
- `ai-audit merge-enforcement reconcile`, which the nightly repo audit also runs, sorts every PR merged into `dev`
  in the last 14 days by who GitHub says merged it, against the route's log (`reports/server_merges.jsonl`) by
  merge commit sha. Set `AI_AUDIT_MERGE_IDENTITY` (the login the merge credential acts as; with an App and this
  unset, it is read from the App's slug) and `AI_AUDIT_MERGE_OWNER` (your login) beside it:
  - a merge by the merge identity must be in the route's log; one that isn't means the credential was used elsewhere;
  - a merge by the owner is a person's: listed and counted, never an alert;
  - a merge by anyone else bypassed the route.
  Until a merge identity is set, every merge outside the log is "a person's or unattributed" and nothing alerts,
  except that a merge whose merge-route call ended in error is named on its own (the command's output, the Overview,
  one watchdog notice per PR): who merged it is unproven until the identity is set.
  The route's share of merges is the metric that judges this change. It writes `reports/merge_reconciliation.json`.
- The hourly watchdog's `merges` check fails on a merge identity merge the log lacks, and sends a notice for one by
  anyone else.

**What is not the route.** These merge paths stay outside it, and how each is seen:

- **The owner's own login, through its admin bypass.** Refused where `dev` is `restricted`, except for the owner:
  the reconciliation lists that merge as the owner's and never alerts, as nothing separates a hand release from an
  agent using the owner's login. So an agent session should not carry the owner's GitHub login; the house rules
  forbid agents every merge but the route's.
- **Anyone else with write access where `dev` is `open`.** `merge-enforcement check` reports `open`, and the
  reconciliation and the watchdog's `merges` check report the merge the next morning.
- **The merge identity itself, outside the route.** Reported as soon as the reconciliation runs or the watchdog
  polls: a merge in GitHub's history that the route's log lacks.
- **Any PR merged where the token can't read the rules (`unknown`).** Only the reconciliation and the watchdog
  catch it, and only once a merge identity is set: with `AI_AUDIT_MERGE_IDENTITY` unset every merge outside the
  log reads as "a person's or unattributed" and nothing alerts, except a merge whose merge-route call ended in error.
- **A direct push to `dev`** (by the credential where its bypass is "always" or `dev` isn't restricted, or by
  anyone where `dev` is `open`). A known gap: a direct push is no PR merge, so neither the reconciliation nor the
  watchdog's `merges` check sees it, since both read only PRs merged into `dev`. Keep the bypass at pull requests only, and look for `dev` commits that
  no merged PR produced (`git log --first-parent origin/dev` against the PRs' merge commits) when in doubt.

Classic branch protection is an alternative to the ruleset, with the same bypass and the same gaps.

## Status reports and webhooks

At wrap-up the rest session writes a status envelope, served at `GET /reports/mithrandir/LATEST.json`, and posts it to
`AI_AUDIT_MITHRANDIR_WEBHOOK_URL` when set, with `AI_AUDIT_MITHRANDIR_WEBHOOK_TOKEN` as the bearer token (the same
value as mithrandir's `MITHRANDIR_EVENTS_TOKEN`). `AI_AUDIT_STATUS_WEBHOOKS` adds targets as a JSON list of
`{"name", "url", "token_env"}`. `token_env` names the variable with that target's bearer token; when it is empty the
target is skipped rather than sent without a token.

Events carry an `expires_at`, so an inbox that nobody clears doesn't fill up: 48 hours after it is sent, or 7
days for a new pack-loop error signature. An event that needs an acknowledgement and an autonomy suspension have none.

A token is sent only over https, to the same machine, or to a `host:port` listed in `ARGUS_PLAIN_HTTP_KEY_HOSTS`
(the suite file). A target on plain http to any other host is skipped (`plain_http_token`), and the watchdog's
services check reports it as down. The same holds for `RAG_CHAT_API_KEY` and rag-chat's URL: unlisted, search and
repair are refused before anything is sent. It holds for `AI_AUDIT_PUBLIC_BASE_URL` too: at an unlisted plain-http
address of another host, `ai-audit revalidate` is refused, and `ai-audit merge-poll` exits 1 when it could send none of
the merges it found, which the watchdog's jobs check reports. The merges are kept, and sent by the next poll after the
address is https or listed. `ai-audit merge-bot`, `pack-loop`, `compare run` and `pr-scanner` refuse to start there.
Some clients of other services (GitHub, model providers) don't check the address yet (#1148), and an agent you start
yourself sends its token wherever it is told, so give addresses as https.

Merge-triggered refreshes are in [the webhook notes](../contrib/github/merge-refresh-webhook.md), and the repair loop in
[the repair quick start](repair-quickstart.md).
