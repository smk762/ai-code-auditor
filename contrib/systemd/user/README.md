# systemd user units

## Overnight timers (rest + ecosystem)

Preferred install (idempotent):

```bash
bash scripts/install_overnight_timers.sh
systemctl --user list-timers | grep ai-audit
```

| Timer | When (local) | What |
|-------|--------------|------|
| `ai-audit-rest.timer` | 00:30 | Night conductor `rest-run` (host venv) |
| `ai-audit-docker-ecosystem.timer` | 02:00 | Full ecosystem audit via `docker compose run --build auditor` (rebuilt each night, since the image carries `config/`) |
| `ai-audit-tag-nightly.timer` | 09:30 (01:30 UTC on a UTC+8 host) | `ai-audit tag nightly`: for each repo with a person's live tag grant, asks the tag route for nightly, then rc, then release, up to the grant's level (#608). After the pack loop's 08:00 cutoff and dev's CI; a refusal is an answer, not a failure; no grant, no tag call. Runs `ai-audit trust recompute` first (ExecStartPre, #641; it re-lists the agent PRs on GitHub, grant or not): a recompute whose trust report or ranks failed fails the unit and nothing is tagged, and the tag route refuses on a trust report older than `tag.trust_max_age_hours` (`config/autonomy.yaml`, 1h) |
| `ai-audit-pack-loop-day.timer` | 15:00, opt-in | The pack loop by day on Claude alone, under its own $5 (`--claude-only`: outside models' packs wait for the night). Spends every day, so only `install_overnight_timers.sh --day-pack-loop` installs it |
| `ai-audit-conflict-resolution-bot.timer`, `ai-audit-red-ci-bot.timer`, `ai-audit-review-bot.timer` | hourly, opt-in | The cleanup crew, `ai-audit pr-scanner --bot NAME`: a session, as the agent that opened it, for each conflicting, red or unreviewed agent PR (`auditor/pr_scanner.py`), each bot switched in `config/cleanup_crew.yaml`, all under one `spend.pr_scanner_day_usd` ($10). Never another model: an interactive agent's PR is taken on by the same model over the API. A PR being worked is a draft labelled `<task>-in-progress`. A pass with nothing to do spends nothing. Spends every day, so only `install_overnight_timers.sh --cleanup-crew` installs them, in place of `ai-audit-pr-scanner.timer` |
| `ai-audit-merge-bot.timer` | every 20m, opt-in | `ai-audit merge-bot`: asks the server to merge each green pack-loop PR it says its agent may merge (`auditor/merge_bot.py`). No model, no cost. Installed with the cleanup crew |
| `ai-audit-landing-queue.timer` | every 3m, opt-in | `ai-audit landing-queue`: the server tests the PRs a person labelled `approved-to-land` together on current `dev`, and merges a batch that passes (`auditor/landing_queue.py`, `config/landing_queue.yaml`). No model, no cost. Installed with the cleanup crew |
| `ai-audit-issues-audit-bot.timer` | 08:45, opt-in | `ai-audit issues-audit`: which open issues of this repo look fixed or stale (`auditor/issues_audit.py`), at most `spend.issues_audit_run_usd` ($3) a run. Skipped until 10 PRs have merged since its last. It closes nothing, and only lists its verdicts until `comment: true` in `config/cleanup_crew.yaml`. Installed with the cleanup crew |
| `ai-audit-eval-bot.timer` | 09:00, opt-in | `ai-audit eval-bot --json`: daily deterministic (`$0`) strict-Weismann evaluation refreshing `reports/eval_proposals.json` (never writes to `config/`) and recording to the `eval-bot` standing agent. Installed with `install_overnight_timers.sh --governance-crew` |
| `ai-audit-chancellor.timer` | 09:30, opt-in | `ai-audit chancellor digest --limit 25 --json`: daily deterministic (`$0`) Chancellor human decision digest refreshing `reports/chancellor_latest.json` across all 5 feeds (no LLM call) and recording to the `chancellor` standing agent. Installed with `install_overnight_timers.sh --governance-crew` |
| `ai-audit-dependency-sweeper.timer` | hourly (:10), opt-in | `python -m auditor.governance_surfaces dependency-sweep --json`: hourly deterministic (`$0`) pass releasing `blocked-by-dev` and `waiting-for-pr` PRs once their blockers clear and recording to the `dependency-sweeper` standing agent. Installed with `install_overnight_timers.sh --governance-crew` |
| `ai-audit-session-usage.timer` | 18:00 | `ai-audit session-usage collect` (#1611): what each interactive Claude Code session on this host used, kept in `index/interactive_usage.db` before Claude Code deletes its transcript (after 30 days by default). Counts and identifiers only; an estimate at list prices, never in the spend ledger or its caps. No model, no network. `--dry-run` writes nothing and prints the totals |
| `ai-audit-pr-state.timer` | every 5 minutes | `ai-audit pr-state` (#2552): the labels and status card of each open PR whose head, packs, recorded runs, labels or text changed since the last pass. No model, no cost |
| `ai-audit-merge-poll.timer` | hourly | GitHub API `dev` tip poll → pack/RAG refresh |
| `ai-audit-profile@NAME.timer` | per profile (default 06:30) | `repo-run --sync-mirrors --batch` for the audit profile NAME; installed only by `install_overnight_timers.sh --profile NAME --at HH:MM`, which checks the time against the others |

`loginctl enable-linger "$USER"` so timers fire without an interactive login.

Manual copy:

```bash
cp contrib/systemd/user/ai-audit-rest.{service,timer} ~/.config/systemd/user/
cp contrib/systemd/user/ai-audit-docker-ecosystem.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ai-audit-rest.timer ai-audit-docker-ecosystem.timer
```

Between nights, merges to **`dev`** can refresh packs/RAG via the lightweight merge hook
(`POST /audit/hooks/github` / `ai-audit merge-refresh`) — see
[`contrib/github/merge-refresh-webhook.md`](../../github/merge-refresh-webhook.md).
