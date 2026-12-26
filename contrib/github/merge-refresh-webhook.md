# Merge-to-dev pack / RAG refresh

Nightly timers keep the full ecosystem world model fresh. After merges to **`dev`**,
a lightweight path keeps agent packs + `audit_docs` from going stale.

## Recommended: hourly GitHub API poll (no inbound webhook)

GitHub cannot reach a LAN IP. Instead, poll each mirror’s `dev` tip every hour and
enqueue a refresh when the SHA moves:

```bash
# One-shot (primes state on first run — no stampede)
ai-audit merge-poll --baseline-only

# Detect changes and POST into the running audit-api worker
ai-audit merge-poll --schedule

# systemd (installed by scripts/install_overnight_timers.sh)
systemctl --user list-timers | grep merge-poll
```

| Env | Default | Meaning |
|-----|---------|---------|
| `AI_AUDIT_MERGE_POLL_ENABLED` | `1` | Master switch for the poller |
| `AI_AUDIT_MERGE_POLL_STATE` | `reports/merge_poll_state.json` | Last-seen SHAs, unaudited merges and the last audited merge per repo |
| `GITHUB_TOKEN` / `GH_TOKEN` | _(empty)_ | **Required** for private repos + to avoid the 60 req/hr anonymous cap |
| `AI_AUDIT_MERGE_BRANCH` | `dev` | Branch tip to watch |

First sighting of a repo only **baselines** the tip (no refresh). Later SHA moves
enqueue `POST /audit/merge` with `before`/`after` and `force=true` (still serialised
with `AI_AUDIT_MERGE_GLOBAL_GAP_S` between repos).

## Merges a refresh couldn't audit

A refresh that couldn't audit its merge (a failed fetch, diff or export, a model that reviewed none of it, or an
exception) leaves it **pending** in the state file: the start of the range the refresh computed, the merge commit,
the number of attempts and the last error. A failure that never learned its merge commit records nothing.

- Each poll retries a pending merge whose repo didn't move while its attempts are below `nightly.merge_retry_max`
  in `config/limits.yaml` (default 3): the first run plus `merge_retry_max - 1` retries, an hour apart. Past that it waits for the nightly audit.
- Any later refresh of the repo (webhook, poll, API or CLI) starts its range at the pending start when that range
  leads to its merge, and clears the entry only once it audited it. A later refresh that fails keeps the pending
  start, and a new merge commit restarts the count.
- `GET /audit/merge` lists them under `unaudited`; `merge-poll` lists them, and what it retried, in `unaudited` and `retried`.

The host poll and the API worker share the file through `reports/`, so every write is under a lock
(`merge_poll_state.json.lock`) and ends in an atomic replace.

## Endpoints (still available)

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/audit/merge` | Explicit schedule `{repo, before?, after?, force?}` |
| `GET`  | `/audit/merge` | Pending / running / recent jobs |
| `POST` | `/audit/hooks/github` | Optional push webhook if you later expose a tunnel (needs the webhook secret). Before enqueueing, ignores any payload `ref` other than `refs/heads/<AI_AUDIT_MERGE_BRANCH>` |

## Debounce / burst control

| Env | Default | Meaning |
|-----|---------|---------|
| `AI_AUDIT_MERGE_HOOK_ENABLED` | `1` | Refresh worker switch |
| `AI_AUDIT_MERGE_DEBOUNCE_S` | `900` | Per-repo quiet window (webhook/manual) |
| `AI_AUDIT_MERGE_GLOBAL_GAP_S` | `120` | Pause between different repos in a burst |
| `AI_AUDIT_MERGE_WEBHOOK_SECRET` | _(empty)_ | Required for `/audit/hooks/github`: unset, the route refuses every request (401) |
| `AI_AUDIT_MERGE_PRE_EXISTING_PACKS` | `0` | `1`: every pre-existing finding becomes a pack. Off: only HIGH+ ones and those on files the nightly scan never reads; the rest are counted rows in `merge_report_rows.jsonl` |

## Optional webhook (tunnel / public URL only)

Prefer the hourly poll on LAN. The webhook route fails closed: until `AI_AUDIT_MERGE_WEBHOOK_SECRET` is
set it refuses every request (even with `AI_AUDIT_AUTH_OPEN=1`), and once set it reads the body under a
size limit (`GITHUB_WEBHOOK_MAX_BYTES`, 25 MB; over it, 413), then checks the `X-Hub-Signature-256` HMAC over
those raw bytes with a constant-time comparison, and only then parses the JSON or enqueues anything. A
signature can't be checked without the body, so the HMAC is never checked before the body is read. Expose **only** `/audit/hooks/github` through the
tunnel or reverse proxy, never the whole audit-api: the other routes are meant for the LAN.

1. Generate a secret (`openssl rand -hex 32`) and set `AI_AUDIT_MERGE_WEBHOOK_SECRET` in the API's `.env`  
2. Repo → Settings → Webhooks → Add webhook  
3. Payload URL: your **public** HTTPS URL + `/audit/hooks/github` (a path-restricted tunnel route)  
4. Secret: the same value  
5. Events: **Just the push event**

The push subscription covers the whole repo. GitHub delivers every branch and tag; the subscription
cannot be limited to the watched branch. Before enqueueing, the handler compares payload `ref` to
`refs/heads/<AI_AUDIT_MERGE_BRANCH>` (`AI_AUDIT_MERGE_BRANCH`, default `dev`, the same branch the poll
watches). Only that ref is enqueued. A push to any other ref is ignored (`accepted: false`) and is not
passed to the scheduler, so it does not consume the debounce (`AI_AUDIT_MERGE_DEBOUNCE_S`) or global-gap
(`AI_AUDIT_MERGE_GLOBAL_GAP_S`) budget and is not audited.

## CLI

```bash
ai-audit merge-refresh --repo argus-cortex --now       # immediate local refresh
ai-audit merge-refresh --repo argus-cortex --schedule  # one repo via API
ai-audit merge-poll --schedule                         # all mirrors via API
curl -s http://127.0.0.1:8765/audit/merge | jq
```

## What a refresh does (lightweight)

1. Fetch `dev` into the `validate_patch` cache repo (`reports/_validate_git`), never into the mirror, which the API mounts read-only and only the nightly run syncs  
2. Diff-audit `before..after` there, reading the code from an export of the merge commit (units keep their mirror paths, so the review cache and the prompt match the nightly scan). Without SHAs, `before` is the later of the last merge a refresh audited and the mirror's tip (what the nightly audit last saw), so three `--now` refreshes in a day don't each re-audit the day's earlier merges; a `before` that isn't an ancestor of the merge (a force-push) falls back to `after~1`. A merge that can't be fetched, found, placed or diffed, or with a changed file the model couldn't review, is reported as not audited (`ok: false`, no packs emitted), never as `findings=0`; importers of the change the model couldn't review are listed in `unreviewed_files`. A new repo's first push is diffed from the empty tree  
3. Emit specialist packs + `pack-world-<repo>` from the merged code (a merge not audited leaves the world pack alone)  
4. Slim-ingest to `audit_docs` when `AI_AUDIT_PACK_RAG_INGEST` is on  

It does **not** re-run the full ecosystem audit (that stays on the 02:00 timer).
