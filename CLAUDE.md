# CLAUDE.md

This file holds only what no check catches. What a check enforces is listed in [INVARIANTS.md](INVARIANTS.md): a
failing test there names its row. How a subsystem works is in its module docstring. The pack loop (bundle → claim →
fix → `validate_patch`) is in [AGENTS.md](AGENTS.md).

## Commands

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .[dev]            # ai-audit CLI; .[semantic] adds faiss-cpu; semgrep: `uv tool install semgrep==` the Dockerfile's `SEMGREP_VERSION`
python scripts/pre_push.py --install    # once per clone: CI's quick static checks run before each push
alembic upgrade head             # audit DB (Postgres or SQLite)
python -m pytest tests/test_<area>.py -q     # the tests you touched; CI runs the whole suite (`-n auto`) on the PR
docker compose up -d --build audit-api        # API on :8765
docker compose up -d --build audit-web        # web app on :8766, the API behind it
cd web && npm ci && npm run build && npm run e2e   # the web app, against fixtures; also lint, typecheck, test
```

A route the web app reads lives in `auditor/routes/`, tagged `ui`, with its shape in `auditor/api_models/`. After
changing one: `python scripts/ui_contract.py`, then `npm run api:types` in `web/`.

`ai-audit --help` lists every command. Config is `config/*.yaml`; any key in `auditor/config.py` can be overridden by
an `AI_AUDIT_*` env var (copy `.env.example` to `.env`). Real hosts and `AI_AUDIT_PUBLIC_BASE_URL` live only in the
local `.env`.

## Judgment calls

- Scanned repos are read from their mirrors at `~/mirrors/<name>`, never from a working checkout. Only the mirror
  sync (`conductor/mirrors.py`) writes a mirror: the nightly full sync, and the pack loop's fetch of refs and tags.
  `../argus-core` is a symlink alias for the cortex mirror: suite repos import `@../argus-core/SUITE.md` on purpose.
- Anything that calls a paid model (scan, wiki, evals, `--llm` passes) has a `--dry-run` that prices it. Run that
  first, and state the cost and the expected gain before spending.
- Record every change to a prompt, guard, seed, evidence rule or autonomy setting with `ai-audit harness-change add`:
  why, the metric that judges it, and whether that metric should get `better` or `hold`.
- Never tune a seed (`config/guard_seeds.yaml`, the seeded evals) until a guard or the evidence bar passes. A miss is
  a finding about the guard.
- The scan prompt is `AUDIT_INSTRUCTIONS_V2` in `auditor/llm_client.py`.
  A candidate prompt is promoted only through the prompt gate (`scripts/model_eval.py --compare`, `--dry-run` first),
  and switching the default stays a person's commit.
- A new public export or suite-only target (publishing, RAG, webhooks, labels) must call `profile.refuse` at its
  entry point. The profile tests cover the existing ones, not yours.
- Suite repos commit only a stub that fetches `GET /audit/agent-flow`; the flow text (`pack_awareness._body`) is
  served, so changing it needs no PR in any repo. Only a change to the stub itself (`_stub`, the route or its
  variable) needs `scripts/migrate_pack_awareness_stub.py`, after the API serving it is deployed.
- Every agent hand-off is a UI form plus an API route: the page copies a line that fetches its instructions from
  the route, so a loop can call it without the page (`auditor/work.py`).
- UI pages render markdown through `render_markdown()` (raw HTML escaped), never their own renderer.
- A new rule goes in as a check plus an INVARIANTS.md row, not as prose here.

## Known gaps

No check catches these. Rely on review here, and close a gap with a check rather than more prose.

- `validate_patch` dependency installs have the network (pip's are file-confined, so build code can't read the
  tree; it can still reach out). `go test`/`cargo test` run only with network isolation switched off.
- A profile's name or repo in a commit message or PR text.
- dragonhound-site (another repo): no deploy hooks and no docs committed there. Docs go live only by a
  `docs.lock.json` pin bump on its `dev`.
- The fix loop (`auditor/fix_loop.py`) talks to xAI and Gemini only through fakes in the tests. A provider that
  changes its tool-call format is reported the night it starts (`auditor/error_signatures.py`: a notice naming the
  new error signature), not caught by a check before release. A change that fails the way a known failure does
  still shows only as sessions ending in an error (three in a row end that provider's night).
- A direct push to `main` is caught after the fact (`scripts/check_branch_rules.py`), not refused.
- Merge on the forge: `dev` lets only the merge route's App, and the admin role through a PR, merge
  (`ai-audit merge-enforcement check`). An agent session carrying the owner's GitHub login can still merge with that
  admin bypass, and the nightly reconciliation counts it as the owner's merge. Only the house rules forbid it.
- The agent box (`auditor/agent_box.py`, on in `config/agent_box.yaml`) closes that for the pack loop's Claude
  sessions: a pack's first session and every CI-fix or review session after it (plan billing is refused while it is
  on). The fix loop (Grok, Gemini) runs on the host, with file tools and no shell; a box-opened PR it would fix goes
  to a person instead. An interactive session still runs as the owner (#1143). In the box a session still holds the API key and its agent App token (an hour, one repo), and the egress proxy allows by host
  name, so it could push them to its own PR branch.
- Agents authenticate with their own work-scoped token (`AI_AUDIT_AGENT_TOKEN`); `AI_AUDIT_API_TOKEN` is for people
  and the CLI. This repo's own launchers are checked, but an interactive agent's env and MCP header come from the
  user's own config.
- Who gave a `decided` answer on a refused pack: an agent records it for the user, and the server can't tell whether
  the user was asked. It refuses one from a token minted for the sessions this host launches (`agent_tokens.launched`).
  An agent on a person's own token, a scheduled one too, is held back only by its instructions.
- A recurring agent job scheduled with a hand-written prompt instead of an entry in `config/agents.yaml`: no
  check sees it. An entry's `ask_first` and spend cap are told to the agent, not enforced on its session.

## Branches

`dev` is the default branch and every PR's base. Cut branches from `origin/dev` and update them by merging
`origin/dev`, never `main`. Commit with `TZ=UTC`. A release is a reviewed PR from `dev` into `main`, then a tag.
Its merge commit is the only thing `main` may hold that `dev` lacks. Never merge `main` back into `dev`.
