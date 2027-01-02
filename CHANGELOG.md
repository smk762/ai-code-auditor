# Changelog

All notable changes to `ai-code-auditor` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Triage shows dates:** each task on `/ui/work/triage` says when it was last reported and when it expires, and the list
  can be ordered by either (`sort=expires` or `oldest` on `GET /audit/work/triage` and MCP `triage_list`). Only diff-audit
  and invariants packs expire, and not while they wait for your decision.
- **A weekly look for triage packs already solved:** `ai-audit triage-prescan` (free) lists the packs whose code changed on
  dev since they were reported. The standing job `triage-prescan` has an agent read them and close the solved ones with the
  commit that fixed each. What it finds still open isn't listed again until its code changes.
- **A cap on open PRs agents can finish (two-week trial):** in a repo with 15 or more of them (`agent_prs.max_open_per_repo`
  in `config/limits.yaml`), an agent takes no new pack below HIGH. `packs_next`, the bundle, the claim route (409
  `open_pr_cap`) and the work page answer with the PRs to clear first, oldest first; the night loops skip new packs there and
  say so. PRs waiting for a person never count, an agent none of them is open to may still claim, and so may anyone while
  GitHub can't be read. Instructions for an agent: `GET /audit/work/clear-first`. A pack said to be named by a person
  (`take_past_cap`, `named=1`) passes: that is a record in the action log, not a barrier.
- **The PRs ready for you to approve, in one list:** the pull requests page (and `GET /audit/prs/approvals.json`) shows the held
  PRs that miss only the owner's word, with the steps that land each, and counts what the other held ones still miss. It
  only reads.
- **Ask an agent to propose a fix for a module cycle:** the cycle page has a "Request proposed fix" button and a list of
  agents. It copies a line for the one picked, which fetches its instructions from `GET /audit/cycles/{id}/handoff?agent=`;
  the proposal it posts shows on the page for a person to approve, edit or dismiss.
- **Packs held by a dead claim are released every night** (`ai-audit release-stuck`, `--dry-run` to look): a pack claimed
  or in progress for 7 days with no status change, no open PR that names it and nobody on it goes back to `open`. Before,
  only the pack loop did that, and only for a pack it was about to work. Feedback stays, so a refused pack is still refused.
  One whose fix already merged goes to `unverified` instead, and the nightly revalidation proves it first; pack GC gives the
  others their whole 30 days from the release, once.
- **Stale agent PRs are the nightly sweeper's (`ai-audit stale-prs`):** an agent PR with no commit, review or comment for
  5 days (`nightly.stale_pr_days`) is closed when merging it would change nothing on `dev`, is told when other commits
  fixed its packs, gets `dev` merged in when it is behind, or is listed for the cleanup bots, which until now passed over
  every draft. 5 days later it says what it needs from a person. At most 10 a night (`nightly.stale_prs`; 0 turns it
  off). The bots' caps are unchanged: they take these last, and only in the first half of the day's budget.
- **A validation slot for every repo:** when `validate.max_concurrent` validations run, one more still starts for a repo
  that has none running, up to `validate.repo_floor_slots` (4 here, 0 by default). One repo's burst no longer keeps the
  others waiting. Both limits now apply without an API restart.
- **`validation-in-progress`:** while `validate_patch` runs on a PR that lacks evidence, the PR carries this blue label and is a
  draft. When the run ends its evidence labels are worked out again, it is made ready if it was ready before, and the label
  comes off. Its other labels stay. Off with `AI_AUDIT_VALIDATION_LABEL=0`.
- **A write can say which agent makes it (`X-Audit-Agent`):** the API refuses it when the token is another agent's, instead
  of crediting that agent. The hand-offs send it, and tell agents to load their token in the same command as every write.
- **PRs merged on an agent's rank go through the landing queue (#2660):** where the queue takes a repo's PRs (`by_rank` in
  `config/landing_queue.yaml`, on for this repo), `POST /audit/autonomy/merge` no longer merges a PR that meets every
  condition: it answers 202 with `outcome: queued`, and the queue tests the PR with the others on current `dev`, asks the
  same conditions again just before each merge, and merges it. The merge log still credits the agent. Decide's `route` block
  says `lands: queue` or `merge`. Nothing changes while the ceiling is `pr` and no grant is live.
- **A landing queue, on trial (#2660):** a person approves a PR with the `approved-to-land` label instead of merging it.
  The server tests up to 10 approved PRs together on current `dev`, merges them when CI passes, and halves a failed batch
  to find the bad one. A push after the label, or a validation that fails, can't be finished or is refused, takes the approval away. An
  approval of a PR that already carries a blocking label (`needs-human`, `waiting-for-pr`, `needs-evidence` and the like) is
  turned down: the label comes off, with a comment and a log line. PRs that change a code-owned file are still merged by hand. `config/landing_queue.yaml`, `ai-audit landing-queue`, `GET /audit/landing.json`.
- **A pre-push hook** (`python scripts/pre_push.py --install`, once per clone): the lint workflow's ruff checks and the
  quick static tests run before a push, in about ten seconds. CI still runs everything.
- **A harm label can name one commit of the PR** (`/ui/harm-labels`, `harm-label add --fix`). Recorded only: ranks
  still count harm per PR.
- **A fourth harm label, `deferred`:** what the follow-up fixes was known before the merge and left on purpose.
  Counts for nothing, so filing a review's nits as an issue doesn't demote an agent.

### Fixed

- **A burst of pack briefs no longer stalls the audit API:** each brief (`GET /audit/packs/{id}/brief`) built its repo's whole
  import graph and read every open PR's diff again. On 2027-01-02, 96 at once kept the API from answering anything for about
  8 minutes. The graph is now kept until the repo's commit changes, and requests at the same moment share one build.
- **A date the rankings can't read is refused, not ignored:** `ai-audit rankings --since` or `--until` with a typo, and
  `GET /audit/rankings` (422), now say so. Before, the report covered every run ever.
- **Updating the checkout no longer ends a running pack loop over a new limit:** a key in `config/limits.yaml` that the running
  process's code doesn't know is left out with a warning, and the rest of the file applies. At a start, and for any other
  fault in a limits file, it still refuses.
- **Checksums of vendored files are no longer reported as leaked keys:** a gitleaks hit on a `.dh-shared.json` or vendored
  `manifest.json` line is left out when the value is the sha256 of the file that line names, at the same commit. Any other
  hit stands. The frozen rule files in `tests/fixtures/pack_awareness_drift` are no longer scanned as live instructions.
- **A severity filter now holds for rankings grouped by task:** the accuracy floor, primary and standby eligibility and
  the autonomy rank are those of the requested severity, not of no severity.
- **A `torch.load` without `weights_only=True` is reported again:** semgrep's rule for it is left out because it also
  flags the safe calls, and nothing replaced it. The scans now run bandit's B614, which tells them apart.
- **Trust ranks read every merged agent PR again:** the list came from a GitHub search per repo and month, and a search
  returns at most 1000 results without saying so. This repo passed that in December, so about 600 merged PRs fell off
  their agents' records. A range over the cap is now split by date, and a listing that can't be whole,
  or is shorter than GitHub's own count, keeps the saved one.
- **`validate_patch` no longer runs a Bombadil package's browser test (#3084):** it drives the real app in Chrome, which
  the validator doesn't have, so every patch to such a folder failed. Its `.js` files get a syntax check and the patch's
  other tests decide; a `.ts` or JSON file there with no other check still can't pass. An npm check that fails on `dev` too
  is now discounted when its output names a file outside the npm project.
- **The evidence sweeper no longer passes old PRs over:** it took 5 PRs a night, newest first, so a PR could wait on
  stale evidence for good. It now takes the PRs no person holds first, then the longest-waiting, up to 15 a night
  (`nightly.awaiting_evidence_prs`), and starts none after 90 minutes (`nightly.awaiting_evidence_minutes`) or
  6.5 hours into the night's run, which is stopped at 8. Its result says how many it did not reach.
- **Landing queue:** a CODEOWNERS line with no owner no longer clears the owner of a file it does not match.
- **PR intel:** a PR with more than 50 checks was read only up to the 50th, so a failing one past it was missed. It now
  reads 100, and past that goes by the state GitHub gives the whole commit.
- **A failed `ai-audit repair` run now exits non-zero:** an error event, a stream that ends without a final result, or an
  `--apply`, `--commit` or `--push` that did not happen used to be printed and exit 0.
- **Night briefing:** when the rest of the briefing leaves no room for a pending decision, it now says decisions are
  waiting instead of leaving them out.
- **Verification targets:** a C++ function with a trailing return type (`auto f() -> State`) is read by that type,
  so one that returns the next state is found.
- **A validation now treats the agents' work tokens as this host's secrets:** the check that a patch's code printed no
  credential of the API's own went by words in a variable's name, and `AUDIT_WORK_<MODEL>` has none of them.
- **`validate_patch`:** a confined run may open only the standard devices (null, zero, full, random, urandom, terminals,
  shared memory), no longer everything under `/dev`. A test that needs the GPU now finds none, as on a CI runner.
- **The PR review pilot** cleans its clone before each review, so one session's files are not in the next one's tree.
- **A skip reason no longer stops `validate_patch`'s one-process rerun:** where pytest's workers collect different
  tests, a skip whose reason names an import error is not read as a missing module, so the suite runs again.
- **Stranded work:** a `git` command pointed at another checkout after other global options (`git --no-pager -C …`),
  or through `GIT_DIR` / `GIT_WORK_TREE`, is no longer read as touching the shared checkout's files.
- **Red `dev` rerun:** a failed `dev` run is no longer rerun while a scheduled or hand-started run of the same
  workflow on `dev` is unfinished. A rerun could cancel it.
- **Publishing the docs bundle** refuses a bundle that holds a `.git` entry, before the checkout is touched.
- **`verification-targets` reads the return type past a brace in type parameters:** a Go or TypeScript function with a
  `{ ... }` in its type parameters is no longer read as having no return type.
- **A PR parked on a broken `dev`** goes to a person after 48 hours also when `dev` has passed its red checks and another check of its own never finishes.
- **Chancellor digest:** an open pack whose file path is blank or only `./` is no longer listed as covering a
  proposed ADR's cited files.
- **`validate_patch` no longer fails a docs, config or workflow patch for the repo's old test failures:** a patch with no
  Python or JS file ran the repo's whole suite (pytest, `go test`, `cargo test`) and was charged with every failure. A
  failing run is now compared with the same run on the base commit, and only what the patch broke counts.
- **Security scanners:** a scanner that stops with an error but still leaves a report (semgrep on a broken rule) now
  makes the night's scan incomplete and is named in it. It used to read as clean. What it did find is kept.
- **Merge bot token:** the merge bot no longer sends an agent's token over plain http to another host. Use an https
  audit API URL, or list the host in `ARGUS_PLAIN_HTTP_KEY_HOSTS`.
- **Pack loop token:** `ai-audit pack-loop` and `ai-audit compare run` no longer send the audit API's token over plain http
  to another host.
- **Remote embedder key:** the API key is no longer sent over plain http to another host. Use an https endpoint, or list
  the host in `ARGUS_PLAIN_HTTP_KEY_HOSTS`.
- **Re-validation's GitHub token:** it is no longer sent over plain http to another host.
- **Stranded work:** a command that moved elsewhere with `pushd`, `git --git-dir`/`--work-tree` or `git -c … -C` no
  longer counts as one run in the main checkout.
- **The fix loop can edit large files:** `replace_in_file` refused any file over 200,000 bytes, so outside models gave up on
  real findings in `cli.py` and `auditor/audit_api.py`. The limit now applies to the text one call writes, not to the file
  an edit lands in.
- **A merge grant that ends while the landing queue is at work stops counting then (#2660):** the queue compared it with the
  time its run began, so it counted for the minutes that were left of the run.
- **A blank `CLAUDE_CODE_PROMPT_CACHE_TTL` counts as unset:** a session in the agent box lost the one-hour prompt cache.
  A value other than `5m` or `1h` now refuses the boxed session.
- **`docker compose up`:** both services create and migrate the audit database as they start. Now one does it while the
  other waits. Before, one could exit with an error, and on SQLite the version table could be left with two rows, which
  stops every later `alembic upgrade head`. On a file that has them, delete the older row (`ai_audit_alembic_version`).
- **Pack loop:** packs another session claimed or closed while the loop ran no longer end a provider's night. The
  hand-off's refusal counted as a session without a decision, and a few in a row stopped a provider that was working.
  Such a pack no longer uses up a place under the run's caps either.
- **validate_patch:** a failing test's message was read as a run timeout when it said "timed out". A run is now timed
  out only when it was killed at its limit. The timeout circuit and the fix loop still go by the text.
- **Tier-up:** a pack raised to HIGH after its PR was closed can be worked again: the closed attempt's worktree and
  branches are removed first, unless they hold work no closed PR has. A tier-up no longer reopens the pack of a PR
  that has merged, or closes a PR an interactive agent opened.
- **The nightly trust refresh recovers when a repo leaves the mirror config:** a removed or renamed mirror refused every
  refresh, so ranks, gates and tags stayed on an old report. A mirror that git can't read now refuses it, where it used
  to count as one with no commits.
- **The `classes.precision` gate counts a same-family answer as right again** (#651, #724; the bar stays 95%). #2008 had
  switched it to exact matches on 2026-12-25. A harness change is judged on it only where its baseline and the later
  reading count the same way.
- **A parked PR whose blocker is gone no longer waits forever when its own checks are red:** `blocked-by-dev` and
  `waiting-for-pr` come off and the PR gets its CI fix session. `blocked-by-dev` also comes off when a person is asked.
- **Fix loop:** a request to an outside model that gets no answer (a read timeout, a connection lost after it was made)
  is charged its worst case, in the session and the ledger, and is sent again only if both caps still have room. Until
  now it was sent up to twice more with nothing charged. A connection that was never made is still retried free.
  A session no turn of which was answered counts as money spent, but not as an attempt on its pack.
- **Pack loop:** a review session that can't fix a finding now gets a fixed sentence on its PR, which says where the
  session's record is on the audit host, as the fix loop's reviews already did. The session's own line stays in the
  run log. CI-fix and conflict sessions still give their reason on the PR.
- **The merge route no longer merges onto a red `dev`:** it refuses (`dev_red`) while a check the PR passed fails in
  its newest finished run on `dev`. The fix still merges, once `origin/dev` is merged into it. The merge bot reruns the
  failed run once, and the watchdog says so when a hold lasts an hour.
- **Comparisons and trust policy with task routing on** show what the pack loop does: only fixed samples count as running,
  the other comparisons read "not in use since task routing", the policy page's model rules come from
  `config/routing.yaml`, and "where does a pack fall" answers with the loop's own route.
- **Weekly hunt:** a finding an open pack already covers is counted as known, also when the pack carries the mirror's
  absolute path. Until now all were counted new, so `new_per_usd` read too high.
- **Google usage:** a failed Cloud Monitoring read always shows "Not up to date"; a stale Antigravity quota no longer
  hides it.
- **Findings over time:** "left to do" takes off the resolved and obsolete packs of every repo it counts, also after a
  run that scanned only some of them.
- **Night summary:** "every mission completed" shows only when every mission did. Partial missions and ones with no
  result are counted, and scanners and decisions are mentioned only when the night left a record.
- **A test that failed on a busy CI runner** (`test_solve_dense_k20_scc…`, a 0.5 s limit) now bounds the work, not the
  time.
- **Routing proposals** no longer drop a cell's other models: the snippet is the cell's current shares with points moved
  between the two models it compares. One made before this, or whose cell has changed since, is marked `superseded` and
  leaves the digest until the next run makes it again.
- **Model rankings** no longer count a session the provider turned away before any work (no credit, a rate limit, an
  outage) as the model failing the pack. What a session its provider never answered was charged stays in the spend
  totals, in no attempt count or price.
- **Status events expire:** each one sent to mithrandir or an `AI_AUDIT_STATUS_WEBHOOKS` target carries an
  `expires_at` (48 hours; 7 days for a new error signature), so old watchdog notices no longer pile up in an inbox.
  An event that needs an acknowledgement and an autonomy suspension still stay open.
- **Standing agents:** the nightly pack loop and the evidence sweeper record their runs, so the watchdog doesn't report
  both as missing from January. Their `term`, spend cap and failure stop in `config/agents.yaml` still stop nothing:
  after failed runs in a row they show as `failing`, not `stopped`, until a run goes well.
- **Watchdog:** an alert, notice or "cleared" line that no status webhook took is sent again by the next hourly run
  instead of counting as sent for a day. One that some target took isn't repeated to it, and with no target configured
  nothing is retried.
- **Web app:** typing an agent's token no longer leaves the tab stuck. A refusal that a person's token would get
  past carries `X-Person-Only`, and the page forgets the token and asks for a person's.
- **`alembic upgrade head` works on SQLite:** on a new file, on one an earlier version made (its rows stay; a file
  from before v0.2.0 also gets the unique run-state keys, which keep the newest of duplicate rows) and when run again.
  It failed with "table audit_runs already exists", so `docker compose` never started the API on SQLite. There,
  set `DATABASE_URL=sqlite:///./index/audit.db`, which the containers and the host both open, and move an existing
  `audit.db` into `index/` first. With `DATABASE_URL` unset, alembic now uses the app's own SQLite file, not the
  Postgres placeholder in `alembic.ini`. Nothing changes on Postgres.
- **Shared-helper copy packs resolve only when the copy is gone:** `validate_patch` runs the rule that reported the
  copy on dev and on the patched tree, and a renamed, moved or exempted copy stays `unverified`. A resolved pack
  reopens when its PR merged and `dev` still holds the copy, or its PR was closed unmerged; while that isn't known it
  stays resolved and the emit names it.
- **Chancellor:** the API reads GitHub itself instead of through `gh`, which its image doesn't have, so PRs that need
  the owner show there. A feed that couldn't be read is named in `unread_feeds` with the reason and its count is null,
  not 0. "Defer until it changes" now holds until the item changes, and is refused when its state couldn't be read;
  one stored earlier without a state comes back. A merged PR listed only for the harness paths it touched ranks below
  the PRs that wait for a person.

### Changed

- **Landing without a PR validates less (still off, #2660):** a fix whose lines `dev` only shifted now lands, where its lines
  match in exactly one place, instead of counting as a conflict. One that does conflict may be submitted again once, after a
  new `validate_patch` run. A queued fix is no longer shown as stale because `dev` moved: its batch tests it on current `dev`.
  The limit counts per pack, a rewritten fix included. `packs_next` tells an agent of its fixes that left the queue
  (`unlanded`), a hold outlasts a conflict, and a file only a PR can change no longer asks for another validation (#3219).
  Switching it off sends the fixes still queued to PRs.
- **Packs only a person may work no longer expire:** the nightly pack GC closed them 30 days after they were last reported,
  though no agent may take them. They now stay open until someone works them or the code they cite is gone.
- **A pre-merge review survives a merge of `dev`:** the `pre-merge review` status stays green on the new head when only
  clean merges of `dev` came after the reviewed commit and the PR's own change is the same, and it names that commit.
  Anything else still needs a new review (`auditor/review_carry.py`).
- **The cleanup crew's three PR bots run every 15 minutes, not hourly:** a blocked agent PR waits less for its fix or
  review session. The 30 minutes between two sessions on one PR, the two sessions a pass and the $10 a day are
  unchanged. On the host: `scripts/install_overnight_timers.sh --cleanup-crew`.
- **Spend caps moved out of git:** `config/limits.yaml` now holds only the default `spend` values. Before upgrading, put
  your own in `~/.config/ai-code-auditor/limits/limits.yaml` ([docs/cost-control.md](docs/cost-control.md)). Without
  that file the default caps apply, and the nightly pack loop skips its run, since its default night budget is null.
- **Each standing agent's spend cap too:** `config/agents.yaml` now holds $10 for an agent that may spend and 0 for one
  that may not. Put your own in `~/.config/ai-code-auditor/limits/agent_caps.yaml`.
- **`config/limits.yaml` waits for a person's merge:** it holds the highest token scope each model may have.
- **The conflict, red-CI and review bots run until 31 January 2027** (was 31 December). A bot stops
  earlier if it reaches its spend cap.
- **Pack briefs for this repo state the private-access rule:** tests must not add access to private names. Agents met the rule only when `validate_patch` failed on it (107 of 945 cheaper models' first patches here, 2026-12-21 to 30).
- **More files wait for a person's merge:** the list was missing modules the merge decision reads (whether CI is green,
  the pre-merge review check, the merge credential's host and what a patch's tests can read, who is a person, which
  GitHub repo a merge or tag acts on, which file the policy is read from, whether `dev` was just fetched, which
  directory and commit a repo is read at, whose token the evidence sweep sends, which model an
  agent is, what counts as code or as a finding that came back). A test now fails when a gate imports a module
  that is neither protected nor reviewed. A repo's `Dockerfile` and compose files wait too: this repo's say what the API
  runs with. So do the seccomp profile, install script and semgrep files those two use,
  `uv.lock`, the geo files, the web image with its packages, routes and build scripts, and the agent box with its
  images, proxy, config and checks. Each path is matched in every repo.
- **Box or host is decided in one file that waits for a person:** `auditor/agent_box.py` now also sets up each session's
  box and gives the pack loop the command to start, and it refuses a Claude session on the host while the box is on.
- **The work hand-off says how to group several packs:** one commit per root cause, a PR of its own for gated work,
  one validation per PR.

### Removed

- **`config/cleanup_crew.yaml` and `config/standing_agents.yaml`:** `config/agents.yaml` replaced both, so a switch set
  in them did nothing, though messages still named them. Set a bot's `enabled`, its timing and its term in
  `config/agents.yaml`. A profile's own `standing_agents.yaml` isn't read any more either: name it `agents.yaml`.
- **BREAKING: the agent PR label `awaiting-evidence` is renamed `needs-evidence`:** the old name is gone from what the
  server writes, so anything that filters on it — dashboards, MCP clients, the merge bot's own checks, external
  automation — must switch to `needs-evidence`. The nightly sweeper (`ai-audit awaiting-evidence`, `ai-audit
  pr-labels`) still selects the old label and swaps it for `needs-evidence` plus a reason (`test-missing`,
  `test-timeout`, `test-env-error`, ...), so an open PR carrying `awaiting-evidence` is migrated on its next pass and
  has the old label removed once it is proven. Until then, filter on `needs-evidence` (or on both names) to see every
  such PR.
- **The ecosystem run no longer writes a graph database:** nothing read `graph/ecosystem_graph.db`, which had grown to
  1 GB. The `graph_db_path` setting, `AI_AUDIT_GRAPH_DB_PATH` and the `./graph` mount are gone; an old value left in a
  config file or `.env` is ignored. The run's stage is now named `embedding_index`. Rebuild and recreate `audit-api`
  as soon as you pull: with no database file in it, git removes the `./graph` folder the old container has mounted, and
  its merge refreshes fail until it is recreated. Delete the file, if it is still there, after deploying.

### Changed

- **BREAKING: the calls below no longer send a credential over plain `http://` to another host** unless
  `ARGUS_PLAIN_HTTP_KEY_HOSTS` lists it. Some clients of GitHub and model providers don't check yet (#1148), so prefer
  `https://`.
  v0.3.0's `.env.example` set `AI_AUDIT_PUBLIC_BASE_URL=http://<AGENT_HOST>:8765`, so an install that kept that line is
  affected. At an unlisted plain-http address these stop: the merge refreshes `ai-audit merge-poll` and `merge-refresh`
  schedule and the calls of `ai-audit revalidate` (a token set), `ai-audit pack-loop`, `ai-audit compare run`,
  `ai-audit pr-scanner` and `ai-audit merge-bot` (they refuse to start), a status webhook with a token
  (skipped), search and repair with a `RAG_CHAT_API_KEY`, and an LLM or code embedding endpoint on the LAN with an API
  key, Claude's included (its configured endpoint, or `ANTHROPIC_BASE_URL`). This machine (`localhost`, `127.0.0.1`) is
  not affected. To migrate, either give the address as `https://`, or,
  if you trust that network, list its `host:port` (comma-separated) in `ARGUS_PLAIN_HTTP_KEY_HOSTS`, in the suite file
  or `.env`. `merge-poll` now exits 1 when it could send none of the merges it found for this reason; it keeps them,
  and the next poll after the fix sends them.
- **OpenRouter may work 80 packs of a severity a night, up from 40:** the 80 sessions left in the `low-openrouter-1`
  sample can fit one night. Its $3 night budget and its month cap are unchanged.
- **`ai-audit prompt-gate` counts only the waivers given on that run:** one kept in the gate file from an earlier run is
  dropped and named, so give it again with `--waive` if you still accept the loss.
- **MCP `packs_list` answers in short rows:** a 20-pack answer was 1.5 MB on the wire, most of it the id of every pack
  there is (`layers`), and agents got it as a file instead of an answer. `layers` is gone from the tool and a row keeps
  ten fields: 14 kB. `pack_brief` has the rest of a pack, and `GET /audit/packs` answers as before.
- **Finding the next pack is ten times faster:** `GET /audit/work/next` (MCP `packs_next`) and the pack loop's selection
  parsed every open pack of a repo up to three times a call. A pack is now parsed once, and again only when its file
  changes: 3.8 s became 0.4 s for 990 open packs, 1.9 s on the first call after a restart. The answer is the same.
- **The write-time guard hook no longer holds up an edit:** it runs in the background (`asyncRewake`) and its hits reach
  the agent when they are ready. Checks of one file take turns, and only on text that held still meanwhile. Run
  `bash scripts/install_agent_pack_awareness.sh --hook-only` to update the checkouts' settings.
- **`ai-audit packs` lists from the index:** it re-read every pack file first (30 s at 19,500 packs). Every write keeps
  the index in step, and a missing or unreadable one is still rebuilt. `--reindex` re-reads the files, after one was
  edited by hand.

### Added

- **Suite rule `credential-plain-http` has a finding class:** a hit is filed as `secret_exposure` without a model call,
  once argus-ci ships the rule (argus-ci#164).
- **The nightly audit ingests the repos' Bombadil runs:** until now only a person running `ai-audit bombadil` did, so a
  failed scheduled run became no finding. It runs before the pack loop starts, at most 5 minutes a repo and 15 in all,
  with no model call. Findings stay on the page when a newer audit run is recorded, a run made
  less than 3 days after a property's pack resolved makes no new pack for it, and the watchdog's new `bombadil` check fails when a repo couldn't be ingested or the
  step stopped running. A scheduled Bombadil workflow whose command can't be found (its script is gone, a link or too
  long, or the command moved) is such a failure too.
- **validate_patch runs a repo's quick guard files first** (`validate.first_tests`, now: ai-code-auditor's private-access
  guard). A patch that breaks one is refused without the whole suite; every other answer runs the whole suite as before.
- **Several models work packs side by side:** `ai-audit pack-loop --assign <model>=<pack id>` (repeatable) works each
  pack on the model named, up to `pack_loop.night_sessions` at once, under one run lock and one CI pass; `--model` is
  as it was. `ai-audit compare run` gives each arm of a router (OpenRouter) a lane of its own, and its lanes may share
  a repo, so a sample no longer waits for one session at a time. A provider's sessions share its night budget, each
  capped at its part of what is left. Three sessions in a row without a decision end that model on a router, and the
  router only when all its models miss. The fix loop's push now takes the repo's git lock, and a worktree that another
  push kept from being made is tried once more, in every pack loop.
- **validate_patch splits only the repos named in `validate.split_repos`** (now: ai-code-auditor), where it split any
  whose CI runs `pytest -n`. Every other suite runs in one process. For a listed repo, a failure that comes from the
  split alone is no longer charged to the patch, and no longer excuses it on the base tree: runs in one process decide
  both. A suite whose workers collect different tests, which ran nothing, is run again in one process.
- **A pack-loop model that is down hands its packs to the others:** when a provider's credit is spent, its key is
  refused, or three sessions in a row end on its server errors, the packs it hasn't started go to the other models of their
  tier, by their relative shares and a hash of the pack's id, once those have done their own and every security pack.
  Each provider still running may then work up to 10 of them per severity past its cap
  (`pack_loop.hand_over_packs_per_severity`, 0 = off). Night and month budgets and repo opt-in still bind. Our own
  budgets and caps running out, and rate limits, hand nothing over, so a night with every provider up costs what it did.
  CRITICAL and security packs, a fixed sample's, a Claude plan's, and packs with any recorded attempt wait. No
  comparison counts a handed-over pack: the run log and the comparisons report show them apart. The first credit or key
  refusal now ends a provider's night (it took three), and the watchdog alerts on the session that ended one.
- **Interactive usage is kept (#1611):** `ai-audit session-usage collect` records each interactive Claude Code
  session's tokens and list-price estimate, its repo and the PRs it created, before Claude Code deletes the transcript.
  A daily host timer runs it, and the watchdog fails when it hasn't run in full for 3 days. The estimate has its own
  store and never counts toward a spend cap.
- **A live isolation probe of the agent box (#1158):** once a day, and when the box image, proxy or network changed,
  the watchdog's new `box` check starts a real box as a session is started, with a probe script in place of the
  session and dummy tokens, and tries from inside what the box must refuse: the host's environment and files (a
  random canary), the Docker socket, a write to the root filesystem, the host and the LAN, a host off the egress
  list, a route past the proxy. An allowed host must still answer. Each property that fails is one alert; a probe
  that couldn't run is a failure too, never a pass. `ai-audit agent-box probe` runs it now. No model call.
  Which property fails is told only to a person's credential, the CLI and the alert: `GET /audit/watchdog.json`,
  `/audit/alerts.json` and `/audit/summary.json` say without one only that the check is failing and since when.
  The host is tried on ports an ordinary container was seen to reach, a property that couldn't be tried is tried
  again the next hour (three times), and a change to `agent_box.py` or its config is probed at once.
- **Pre-merge reviews report up to 20 findings, minor ones included (#1597):** the pack loop, the unblock steps and the
  house rules give one review command, from one constant (`pre_merge_review.REVIEW_CAP`). Nits never hold back the
  marker. A cap count the status can't read shows as `unknown`, not as no cap. A reviewer that isn't the pack loop's
  also records its review through `POST /audit/prs/reviewed`.
- **A capped pre-merge review says so (#1451):** when the review's list of findings is as long as its cap (or its
  report says it left some out), the marker comment gives the number, or `unknown` (`dropped by the review's cap:
  <n>`), and the `pre-merge review` status repeats it. The status's state, and what counts as a reviewed head, are
  unchanged.
- **The server labels agent PRs (#1456):** `needs-human` and `needs-evidence`, each with a second label that says
  why (`touches-auth`, `touches-workflows`, `test-missing`, `test-timeout` and others: house rules §8). The labels
  come from the PR's diff, title and packs, and from the validate_patch runs on its exact diff. They go on when an
  agent registers the PR, and every night through `ai-audit pr-labels`. (The label the server used to put on such a
  PR, `awaiting-evidence`, is renamed: see Removed.)
  A PR that the nightly re-validation hands to a person keeps it, so the PR shows both labels. The pack loop's
  `needs-human` label now goes on through the REST API: `gh pr edit --add-label` had failed on every repo, leaving the
  comment without the label. A draft's body now starts with a `Draft:` line saying why it is one (`evidence`,
  `sensitive`, `blocked`). Once its packs are proven on its diff, code marks it ready only when that line says
  `evidence` alone and no `needs-human` is on it.
- **Fixer eval, hard tasks:** the report also compares fixers over the tasks whose pack a pack-loop session failed on
  before it was fixed, apart from the rest. Report only; it changes no pack.
- **Review findings per head (#1451):** each pre-merge review the pack loop runs now records what it found against
  the commit it read (`pack_loop/review_findings.jsonl`, on the audit host only), so a review of a later head can be
  compared with the earlier one (`python -m auditor.review_findings --repo R --pr N`). Information only: no status,
  merge or trust decision reads it.
- The README compares what the auditor catches with Bandit, Ruff and Skylos.
- The hosted demo's content security policy allows the Cloudflare Web Analytics script.
- **Time limits and spread-out retries:** a Grok or Gemini fix session ends after 90 minutes. Retried model calls wait up
  to half as long again at random, so sessions refused together don't all return at once. Every `git` and `gh` call the
  auditor and the conductor wait on has a timeout, kept by a check.
- **Fix loop, extra turns:** a Grok or Gemini session that has edited a file by its 30-turn cap gets 10 more turns, once,
  to finish and validate the edit. Its dollar cap still applies.
- **Next steps you can paste:** on `/ui/timers`, each command a failed job needs is in its own copy box, apart from the
  words (`commands` on `GET /audit/alerts.json`). The nightly pack loop is no longer to be started again once tonight's
  one run is used. Interrupting that loop now ends it as a normal stop once its running sessions finish, not a failure.
- The hosted demo serves `robots.txt` and `sitemap.xml`; the sitemap lists each page's canonical link.
- **Replayable agent sessions:** each pack-loop, CI-fix and review session's conversation is kept, screened for
  credentials, in `reports/pack_loop/transcripts/` (local only). A boxed session's used to be deleted with its box once
  its PR was open. The run logs also name the prompt version, the auditor's commit and the models that answered.
- **Self-judging warning in model evals:** a run where the judge is the same model family as an arm says so before it
  spends, in its summary and in `prompt_gate.json`.
- **issues_audit_bot:** a daily look at this repo's open issues, once 10 PRs have merged since the last. It comments on
  the ones already fixed or stale with the evidence, and labels them `closable`. It closes nothing.
- **Triage page:** `/ui/work/triage` (`GET /audit/work/triage`, MCP `triage_list`) lists, per repo, the tasks most worth
  a daytime session: urgent packs, files with many open packs, and what the nightly loop leaves to a person.
  Urgent ones come in the order the loop works packs, a task says what agents already reported on its packs, and the
  hand-off names the packs that need a person's agreement first.
- **Claude running out before morning:** the watchdog sends one notice when Anthropic's recorded credit or monthly
  total won't cover what is due by 08:00, with about when it runs out, and a weekly one when no recent credit balance
  is recorded. Retried provider errors (a 429, a 5xx) are now logged.
- **Pack loop, three at a time:** the nightly loop runs `pack_loop.night_sessions` sessions at once (3), at most
  `pack_loop.night_sessions_per_provider` (2) on one provider, so Grok and Gemini work side by side. The batch review
  now starts at 00:45 (was 01:30), which gives the loop 45 more minutes.
- **merge_bot:** asks the server every 5 minutes to merge the green pack-loop PRs whose agent may merge them, by rank
  or a person's grant. Every other green PR shows the server's reason on `/ui/prs/fixes`.
- **Cleanup crew:** the PR scanner is now three bots, each on its own timer and switch
  (`config/agents.yaml`): `conflict_resolution_bot`, `red_ci_bot` and `review_bot`. They share one day cap, and
  MCP `cleanup_status` and `cleanup_run` show and prompt them. The fix loop can now review its own models' PRs.
- **PR fixes page and tracking:** `/ui/prs/fixes` (`GET /audit/prs/fixes.json`) shows each session sent to a blocked
  agent PR and whether it unblocked it. The result feeds the cost report and the trust report's history.
- **PR scanner covers Grok and Gemini:** fix-loop PRs, and registered Cursor Grok PRs blocked for 30 minutes, under the
  same day cap. The fix loop now resolves text merge conflicts with `dev`.
- **Autonomy, trust ranks, and server-side merge & tagging:** Trust ranks (`pr` → `merge` → `tag`),
  server-side PR merge (`POST /audit/autonomy/merge`, MCP `merge_pr`) backed by a GitHub App token
  with per-agent token attribution, and server-side tagging (`POST /audit/autonomy/tag`, MCP
  `tag_repo`) plus nightly auto-tagging under human grants (#558, #562, #586, #609, #610, #1022).
- **Pre-merge review gate:** Automated pre-merge review workflow and marker check for high-risk or
  large non-pack PRs (#654).
- **Standing agents and sandboxed agent-box:** Containerised agent-box runtime, standing agent loop,
  and automatic CI-fix loop (#925, #957, #969, #978).
- **Bombadil nightly UI property ingest:** Ingest scheduled GitHub Actions Bombadil runs into
  findings and agent coding packs with replay commands and leak-check detection (#50, #1031).
- **PR scanner and diff-audit origin tracking:** Diff-audit origin tracking, PR review pilot, and PR
  scanner (#620, #622, #1070).
- **Spend and usage tracking:** Google Cloud BigQuery / Cloud Monitoring usage collectors, day-before
  spend warnings, per-severity pack-loop caps, and consolidated Spend UI (#561, #569, #581, #1019,
  #1066).
- **Secret screening:** In-process `detect-secrets` screening before outbound model requests, stored
  text screening, and secret-exposure findings (#759, #768, #1057, #1059).
- **Class guard coverage & suite rules:** Full repo-coverage tracking for class packs (`#771`),
  suite-rules CI checks, guard seeds, `data_path_join` and `admin_fail_open` classes, and
  root-example `copied_from` feedback tracking (#773, #776, #784, #790, #918, #1009, #1042).
- **Evaluation and calibration tooling:** Judge evaluation and replay, fixer quality evaluation,
  blind classifier settle/recheck pages, introduced-by-agent and recurrence labelling UIs, and
  harness-change gulf tracking (#644, #662, #677, #683, #730, #743, #820).
- **Next.js web UI cutover and live view:** Full web UI cutover replacing legacy HTML templates,
  consolidated Work (merging Packs) and Trust pages, live status view, and one-click agent handoff
  (#984, #1061, #1065, #1067, #1073).
- **Were fixes corrected before they merged?** `ai-audit trust fixes` shows, per agent, how many pack fixes merged as
  first committed and validated, how many were changed before that, and who those count against today. Information only.

### Changed

- **The usage page adds up the ledger in SQL:** building it takes about a third of the time, and it no longer stalls while
  another job runs in the API process. Every figure is the same.
- **The image installs its dependencies before it copies the code**, so a code-only rebuild reuses them, semgrep and
  scan-python, and successive images share those layers.
- **A refused session no longer uses up a sampled pack's one attempt:** in a comparison's fixed sample, a session the
  provider turned away before any work (key refused, credit spent, or the account at its API usage limit, by the
  provider's own answer) leaves the pack to its arm for a later night and is in no rate. `ai-audit compare report` and
  the comparisons page show how many. A session that did any work, a rate limit, a server error, no answer, or a model
  that ran out of turns, went silent or gave up still counts.
- **The host has no address on the agent box's network:** `ai-audit agent-box setup` creates it with Docker's
  `isolated` gateway mode, and the fixer eval's `--up` does the same for its own. This needs Docker Engine 28.0 or
  newer. An existing network without the mode is refused, and the message says how to recreate it. Until then no box
  session starts, and none runs on the host instead.
- argus-cortex 0.23 (from 0.21) and argus-ci v1.4.0 (from v1.2.0). The suite rules new since v1.2.0
  (`inter-path-join`, `subprocess-timeout`, `unbounded-read`) start with today's hits in the baseline. A directory
  fsync that really fails now raises instead of being ignored.
- **validate_patch runs a suite in parallel** where the repo's own CI does (`pytest -n`), on `validate.test_workers`
  (6) workers. This repo's suite took under 5 minutes in the API container, against a median of 11.
- **BREAKING: listed models and per-agent work tokens:** pack claims and validations are restricted to the models in
  `models.allow` and to per-agent work-scoped tokens (`AI_AUDIT_AGENT_TOKEN`), plus launcher token checks and
  validation result reuse (#933, #1012, #1021, #1069). Automation that claimed, held or validated packs with the shared
  `AI_AUDIT_API_TOKEN`, or as a model that is no longer listed, is refused: issue each agent its own work token
  (`ai-audit agent-token add --agent <model> --scope work`) and put it in the checkout's `.env` as
  `AI_AUDIT_AGENT_TOKEN`.
- **Host job token authentication:** Added host-job token auth for automated maintenance endpoints
  (#310, #1058).
- **Gateway spend caps:** Enforced gateway allowlist and cap guards across uncapped provider call
  sites (#760, #1054, #1055).

### Fixed

- **"No new session after HH:MM" covers CI-fix and review sessions too:** the CI passes of `pack-loop --until` and
  `compare run` now get the run's deadline. They stop waiting for checks and start no session once it has passed; one
  already running finishes. The PRs left are untouched, for the next pass or the hourly PR bots, and the run prints and
  records how many (`ci_left_past_deadline`).
- **An agent box that refuses a session no longer uses up a PR's attempt (#1647):** a CI-fix or review session the box
  wouldn't start gives its attempt back, and the pass starts no other boxed session. The watchdog's `refusals` check
  tells a person once, for PRs and packs together.
- **Cost report and refused sessions:** a CI-fix session its provider turned away before it cost anything is no longer
  a failed fix there, so a provider out of credit doesn't lower a model's success rate.
- **CI-fix sessions see the failure:** the pack loop reads each failed job's own log, up to its last error. It used to
  ask for the run's log, which is empty for many runs, and paid for sessions that had nothing to go on. If no log can be
  read, no session starts.
- **A refused session costs a PR no attempt:** when the model's provider turns a session away before it costs anything
  (no credit, a dead key, a rate limit), the PR keeps its attempt instead of going to a person after three.
  The alerts bar and the status webhooks say when a provider keeps refusing.
- **Failed installs in `validate_patch`:** the cause is read from the installer's own wording, so a package named
  `pytest-timeout` no longer reads as a timeout, nor version `2.403.0` as refused access. An index that can't be
  reached is said to be that. The error of a sandbox that fails to start loses this host's folders.
- **`validate_patch` reasons:** what `pip` or `npm` printed when a test environment failed to build no longer goes into a
  pack's reason or a skip reason, which are posted on PRs. A missing package that shares its name with a folder in the
  repo (`alembic/`) is no longer called repo code, and one named like `circuitbreaker` no longer ends a fix session.
- **Lint-only results say why:** when `validate_patch` can only lint a patch, the pack's reason (and the `needs-human`
  comment on its PR) now names the cause, such as the modules the test env lacks. It used to say only "lint only".
- The API image has `make`, so a repo's tests of its own Makefile run in `validate_patch`.
- **`validate_patch` on another Python:** a project that needs a Python the image lacks gets its own test environment on
  the host and in the API container. They shared one whose links only worked where it was built, so such a project was
  only linted. A cached environment whose interpreter doesn't start is now rebuilt (#1294).
- **Agent box:** a session rebuilds an out-of-date box image itself instead of refusing its pack, unless another box
  session is running. The egress proxy takes 512 connections at once (was 64).
- **Agent box brief:** a session leaves tests that need torch or another Python version to `validate_patch` (#1296).
- **Credential screen:** a private key is replaced in `grep` output with a path, a line number or both before each line,
  on matches and context lines.
- **Pull requests page:** a private repo whose issues the GitHub token may not read no longer loses its pull requests
  too. The page names such repos in one sentence, and their issue count on the repos page shows as unknown.
- **Class-pack concurrency and guard proof integrity:** Locked fresh load/write for guard proofs
  and child status updates, stricter proof-test repro attribution, and collection-error resilience
  in validation runs (#972, #990, #1011, #1028, #1035).
- **Honest scan and findings readings:** Preserved last-scanned findings per repo, separated
  unreviewed files from fixed findings, and prevented Bombadil attachments from masquerading as
  code scans (#985, #986, #987, #988, #998, #1005).
- **Node/TS repro and CI-declared dependencies:** Aligned Node repro runs and declared CI test
  dependencies in `validate_patch` (#839, #1045, #1046).
- **What merge trust records:** a validated run is kept by the change git made when it applied the patch, not by the
  patch's text. A patch is applied as sent; whitespace is repaired only when it wouldn't apply otherwise.
  A run that needed the repair is not recorded, and the response says so (`merge_trust_note`). The revert guard reads
  both the patch as sent and the change git made, and a binary file's bytes no longer count towards the patch's size.
- **Reading diffs:** merge trust and patch staging end a diff's lines only where git does.
- **What merge trust matches:** a PR matches a validated run only when the lines around its changes are the same too. If
  the branch has since merged a `dev` that changed those lines, the PR is validated again.

## [0.3.0] - 2026-12-01

### Added

- **Merging onto a moved `dev`:** the merge route refuses a PR when `dev` has since changed the lines next to its changes.
  The merge bot now hands such a PR to the conflict bot to merge `dev` in. Where the new diff changes exactly the lines
  its author's run validated, the bot validates it once as that author and asks for the merge again; otherwise the
  author validates it.
- **MCP server (`/mcp`):** Exposed the agent coding pack workflow (`packs_bundle`, `pack_set_status`,
  `validate_patch`, `pr_summary`, `search`, `pack_feedback`) as MCP tools with the same token auth
  and validation rules (#244).
- **Work page and findings handoff API:** Added the `/ui/work` page and findings handoff endpoint
  for picking and handing off open packs (#264, #266).
- **Public demo and GitHub Pages deploy:** Added a scrubbed public demo mode (`auditor.dragonhound.dev`),
  public topology view, Open Graph tags, IndexNow pings, and Pages deploy workflow (#188, #209,
  #211, #228, #238).
- **Write-time guard hook:** Added Claude Code post-edit guard hook (`ai-audit guard-check`) with
  `--hook-only` install mode (#205, #208).
- **Harness telemetry and outcome labelling:** Added pack attempt logging (`Agent:` trailer and
  per-attempt history), harness change log with activity window, outcome cause classification and
  labelling UI, repro-fidelity labelling, and Gemini outside judge (#214, #215, #217, #218, #229,
  #233, #235, #236, #257).
- **Pinned refs and static guards:** Added CI enforcement pinning every workflow action to a
  commit SHA and every container image to a digest (`scripts/check_pinned_refs.py`), blind-except
  guard (`BLE001`), Semgrep and loose-import rules, and `.mjs` scanning (#197, #213, #245, #246).
- **Validator enhancements:** Added GDAL/PDAL/PROJ geo tools in the validator image, skipped-test
  evidence checks, Vitest/Node TAP test ID parsing, prompt gate, and provider-cap overflow eval
  (#183, #184, #221, #237, #255, #256).

### Changed

- **Package version from metadata:** Read the package version from `importlib.metadata` instead of
  hardcoding it (#276).
- **Validator environment parity:** Aligned `validate_patch` environment with CI, giving tests their
  own isolated `HOME` and reading full base failure lists (#187, #193, #195).
- **Structure scanning:** Included `__init__.py` re-exports in structure analysis and expanded
  cycle-proposal reads (#182, #194).

### Fixed

- **Validation cache and merge-refresh safety:** Fixed validation cache eviction races, per-run
  cache touches, read-only mirror handling in merge-refresh, and merge-hook ancestry checks (#191,
  #279, #284, #286, #287).
- **Evidence and status-route integrity:** Prevented rescans from wiping recorded evidence, blocked
  direct `resolved` overrides on the status route without evidence, and fixed lone-pack own-test
  matching and repro new-API dodges (#202, #232, #234, #253, #275).
- **Test runners and parser edge cases:** Fixed test IDs containing spaces, Node TAP IDs, Semgrep
  `HOME` inside the container, and unread files during architecture scans (#181, #196, #198, #201,
  #206).

## [0.2.1] - 2026-11-24

### Added

- **More specific pack briefs:** Enriched specialist coding pack briefs with sharper context and
  acceptance criteria (#178).

### Changed

- **Home-relative paths:** Normalized host path handling around home-relative paths (#179).

### Fixed

- **Structure parser Python version:** Fixed Python version selection in the structure parser so
  newer syntax parses cleanly (#174).
- **Relative repo paths and pack evidence IDs:** Fixed repo-relative path normalization and pack
  evidence ID handling (#175, #176).
- **Conductor budget accounting:** Fixed repair conductor budget enforcement (#177).

## [0.2.0] - 2026-11-24

### Added

- **Trust metrics, evidence bar, and trust-gated autonomy:** Added `auditor/trust_metrics.py`,
  repro-based evidence validation (`auditor/evidence.py`), commit trailers (`Pack:`, `Evidence:`,
  `Class:`, `Agent:`), `pr-summary`, trust evals, and trust-gated autonomy checks (#65, #66, #70,
  #75, #150).
- **Finding classes and class-guard packs:** Added finding classification, `pack-class-*` guard
  packs, suite rules, rule-attributed guard closure, seeded guard recall, and `silent_failure`
  class guards (#72, #74, #76, #122, #126, #132, #133).
- **Structure scanning and cycle breaking:** Added static module-cycle / private-import structure
  scanner, structural evidence validation, cycle cut-sets, cycle proposals, and cycle approvals
  (#156, #157, #160, #161, #169).
- **Multi-language and multi-pack validation:** Added per-project Python/TypeScript validation,
  per-project Python interpreter selection via `uv`, multi-pack `pack_ids` validation, `base_ref`
  validation for already-merged fixes, `ai-audit revalidate`, and test-env readiness checks (#45,
  #49, #94, #98, #99, #119, #142).
- **Pack garbage collection and deduplication:** Added pack deduplication, pack GC (including stale
  `wontfix` cleanup), actionable extraction packs, linchpin scan, workaround detector, and
  architecture contracts gate (#41, #68, #71, #111, #124, #149, #151).
- **Web UI and visibility:** Added findings trend chart, pack board columns, repos PRs/issues view,
  wiki Ask modal, usage summary, status webhook targets, and `argus-iris` GPU lease integration
  (#34, #46, #69, #90, #118, #125, #129).

### Changed

- **Expanded repo coverage and hygiene:** Added `argus-echo`, `argus-scout`, and `argus-puppet`
  coverage, rewrote README docs, removed LAN addresses from tracked files, and shared
  `argus-cortex` hashing/name helpers (#105, #135, #137, #140, #145, #152, #153, #163, #168).

### Fixed

- **Validator sandbox and evidence accuracy:** Fixed fresh base exports, per-pack evidence matching,
  validator sandbox environment, CI test extras, npm cache isolation, git `HEAD` resolution, and
  silent-failure guard dodges (#48, #82, #86, #87, #95, #100, #120, #130, #148, #158).
- **API auth, pack integrity, and reliability:** Completed API auth sweep, fixed atomic pack writes,
  fast status index updates, LLM circuit breaker, topology timeout reaping, mirror sync on rewritten
  `dev`, and honest run deltas (#38, #81, #84, #88, #96, #107, #138).

## [0.1.0] - 2026-11-14

### Added

- **Core multi-repo audit engine and pipelines:** Nightly repository audit, ecosystem audit,
  architecture and semantic analysis, pattern proposals, extraction candidates, agent coding packs,
  and conductor repair loop (#2, #3, #4).
- **Web UI and reporting:** FastAPI audit API and initial web UI shell covering runs, findings,
  repos, packs, pack savings, nightly/architecture summaries, and interactive ecosystem map (#11,
  #12, #13, #16, #17, #18, #19, #22).
- **Living wiki and RAG search:** Automated repo wiki generator and viewer, incremental and
  budget-aware refresh, scrubbed public export and publishing bundle, RAG ingestion and retirement,
  "Ask this repo", and `ai-audit search` (#20, #21, #23, #24, #25, #26, #27, #29, #30, #31).

### Fixed

- **Initial release stability:** Fixed test database isolation, `argus-core` alias handling, and
  module-level `Path` import in the RAG client (#14, #15, #32).

[Unreleased]: https://github.com/smk762/ai-code-auditor/compare/v0.3.0...dev
[0.3.0]: https://github.com/smk762/ai-code-auditor/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/smk762/ai-code-auditor/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/smk762/ai-code-auditor/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/smk762/ai-code-auditor/releases/tag/v0.1.0
