# MCP server

The audit API serves the agent pack loop as MCP tools at `/mcp`: fetch a bundle, claim a pack, validate a patch, get
the commit trailers, search the wiki, say why a pack couldn't be fixed, and register the PR you opened. It is the same flow as
[AGENTS.md](../AGENTS.md) describes over HTTP, with typed arguments and errors that say what to do next.

## Connect a client

The transport is streamable HTTP, stateless, on the API's own port. `$AI_AUDIT_PUBLIC_BASE_URL` is the API base from
your local `.env`.

```bash
claude mcp add --transport http --scope user ai-audit "$AI_AUDIT_PUBLIC_BASE_URL/mcp" \
  --header 'X-API-Token: ${AI_AUDIT_AGENT_TOKEN}'
```

The single quotes matter: the client stores the placeholder and reads the variable when it starts, so the token is in
neither the command line, the shell history nor the client's config file. Start the client with `AI_AUDIT_AGENT_TOKEN`
set in its environment.

Any MCP client that speaks streamable HTTP works the same way: point it at `/mcp` and send the token header.

- **Whose token.** Only the models in `agent_tokens.LISTED_MODELS` work packs; every surface that hands agents the
  loop lists them (or points at the served flow that does), and tells an agent on any other model to stop and ask the
  user to switch, not to ask for a token.
  An agent's own work-scoped token (`ai-audit agent-token add --agent <listed agent id> --scope work --suite-line`,
  kept as `AI_AUDIT_AGENT_TOKEN`), never the shared `AI_AUDIT_API_TOKEN`: that one is for people and the CLI (#270).
  The API then knows which agent made each change and can revoke one agent alone. The pack loop's sessions get
  their own agent's token in their environment (`auditor/pack_loop.py`), for the curl hand-off.

- **Auth.** Read-only tools need no token, like the GET routes they wrap, and their answers are public to anyone
  who can reach the API: that includes `merge_decide`'s `route` block, which names a person's live merge grant and
  whether the merge route would merge the PR now (the same facts the trust pages and
  `/audit/autonomy/grants.json` serve with no auth). Such an answer grants nothing: every step it describes, and
  `merge_pr` itself, still needs your own agent token. Tools that change state forward the
  connection's `X-API-Token` (or `X-Auth-Code`, or `Authorization: Bearer`) to the route's own check, so without it
  they answer with a message saying the token is missing.
- **Same rules as HTTP.** Each tool calls the HTTP route in-process: a claim another agent holds is refused, a pack
  resolves only through `validate_patch` with evidence, and full validation slots ask you to wait and retry.
  `pack_set_status` can claim, start, release or close a pack as `wontfix`, never resolve one.
- **Errors.** A route's 4xx comes back as its own message. Anything else comes back as "internal error", with the
  details in the audit-api log.
- **Long calls.** `validate_patch` runs the repo's tests twice and can take several minutes. Give your client a
  tool timeout to match (Claude Code: `MCP_TOOL_TIMEOUT`, in milliseconds), and don't call it again while one may
  still be running.

## Clear packs from an IDE

`/mcp__ai-audit__clear_packs high 44` in Claude Code (arguments in order: severity, count, repo) loads the
`clear_packs` prompt: the agent works the repo of its checkout one pack at a time, asking `packs_next` for each, until
44 are taken, none is left, or a stop condition holds, and ends with a tally. `/mcp__ai-audit__clear_packs` alone
works every severity until none is left. The same text is `GET /audit/work/clear-packs?severity=&count=&repo=&format=text`
for an agent without MCP, and the work page's "Clear packs from an IDE" form shows both lines. Cursor lists MCP
prompts as a supported capability; where it offers no way to pick one, paste the curl line instead.

## Tools

Generated from the server by `python scripts/gen_mcp_docs.py`; a test fails when this list drifts from it. The API's
`/ui/mcp` page shows the same tools with each argument's type and default.

### `agent_rankings(by, task_type, subclass, severity, min_sample)`

**Read-only.** Lifecycle economic and accuracy rankings by task_type x severity or bug_security subclass_severity (usd_per_resolved, resolve_rate, 95% Clopper-Pearson intervals, circuit breaker health, and read-only autonomy context).

### `chancellor_digest(include_deferred, limit)`

**Read-only.** Read the leverage-prioritized Chancellor human decision digest across needs-human PRs, unapplied harness commands, proposed ADRs, pending approvals, strict-Weismann eval proposals, and the packs agents refused (at most 5 have a card: feed_counts has them all, not_listed the rest). `unread_feeds` names each feed that couldn't be read and why: those are unknown, not empty. Read-only; never spends paid LLM tokens.

### `cleanup_status()`

**Read-only.** The cleanup crew's bots on the host. Every 15 minutes: conflict_resolution_bot, red_ci_bot and review_bot. Every 20: merge_bot (which asks the server to merge green PRs). Daily: issues_audit_bot (which open issues look fixed or stale). Each with whether it is on, its standing, its last pass, and why it left each PR it left.

### `merge_decide(repo, pr)`

**Read-only.** Whether the agent behind PR pr may merge it: its rank (report, pr, merge), may_merge, sensitive and the reason, derived on the server from the PR on GitHub and the validate_patch run that resolved packs on its exact diff (derived says what was found). Nothing you send but the repo and the PR number counts. route says whether the server's merge route would merge it now, a person's merge grant included: route.would_merge true (and you are route.agent) means call merge_pr; the route still checks route.not_checked (PR state, CI on the head) itself. Otherwise the PR waits for a person: say why in one line, from route.reasons. Never merge any other way. This is a read: it takes no token, and its answer, the person's grant it names included, is public to anyone who can reach the API, like GET /audit/autonomy/grants.json and the trust pages. It grants nothing: merging still needs merge_pr and your own agent token, and route.would_merge only previews what that call would do.

### `pack_brief(pack_id)`

**Read-only.** One pack's brief in markdown: what's wrong, where, what to change, what proves it ("Done means"), earlier validate_patch attempts and agent feedback.

### `packs_bundle(repo, token_budget, q, limit_specialists)`

**Read-only.** Start here: briefs_markdown, read first, holds the repo's world model and its top-ranked open specialist packs, capped at about token_budget tokens. specialists lists those packs by bundle_rank, in_brief false for one that didn't fit; titles has each one's path and title by that number. world_model is ids: pack_brief on one gives its whole text, which the briefs may cut. q boosts packs matching a keyword. Pick one specialist, read its pack_brief if it isn't in the briefs, and claim it with pack_set_status before you start. With clear_first, the repo has too many open PRs agents can finish: only HIGH and CRITICAL packs are listed, and the briefs open with the PRs to clear.

### `packs_list(repo, status, kind, q, limit)`

**Read-only.** List packs by repo, status (comma-separated: open, claimed, in_progress, unverified, resolved, wontfix, obsolete), kind or a substring of id/title/path. Each pack is a short row; pack_brief has the rest. packs_bundle is the better start.

### `packs_next(repo, severity, skip)`

**Read-only.** The next pack to take in repo, one at a time (the clear_packs loop): the most severe open pack the nightly loop would pick, with its brief, how many eligible packs are left per severity (remaining), and what it held back (a fixed comparison sample's packs, stale claims, packs you gave feedback on and released, your skip list). needs_decision counts the packs agents refused, never offered here: triage_list(repo, kind="decide") has them, to go through with the user. none says why there is nothing to take; with clear_first, too many open PRs wait for an agent there, and its prompt says which to clear before you ask again. With unlanded, fixes of yours left the landing queue: do what its prompt says first. It claims nothing: claim it with pack_set_status, and on a 409 for a held pack ask again with the pack in skip.

### `pr_audit(repo, pr)`

**Read-only.** The pre-merge audit of a PR you opened: its state, its findings on the lines the PR adds, and in `prompt` what to do with them. Advice: it doesn't hold up the merge. Answer each finding with pr_audit_answer.

### `pr_summary(packs, evidence, waiver, agent)`

**Read-only.** The commit trailer block (Pack:, Evidence:, Class:, Agent:) for a fix, the title for its commit subject and PR (built from server-side facts, never the finding's title), and the table for the PR's "Audit packs" section. evidence is the kind validate_patch reported (e.g. repro).

### `render_issue_body(problem, type, priority, areas, status, blocked_by, linked, acceptance_criteria, references)`

**Read-only.** Render a v1 structured GitHub issue body with top-of-body metadata table and acceptance criteria (#1458).

### `render_pr_body(summary, kind, draft, draft_reasons, waiting_on, waiting_detail, sensitive, evidence, dependencies, adr, origin, verification, packs, risks)`

**Read-only.** Render a v1 structured PR body with top-of-body status card, draft callout, and derived labels (#1458).

### `search(q, repo, kind, top_k)`

**Read-only.** Semantic search over the repos' wiki sections (kind "wiki") and agent packs (kind "agent_coding_pack"). Wiki text cites [path:Lx-Ly]: open the cited lines to confirm. For the whole page of a wiki hit fetch its markdown_url; its url is a web page that needs a browser.

### `tag_decide(repo, level)`

**Read-only.** Whether the server's tag route would tag repo at level (nightly, rc or release) now, and why or why not: would_tag, the tag and commit it would use, the person's tag grant that covers it, and every refusal code with its reason, read from GitHub and the server's own records. Only confirmed harm (a revert, or a fix-forward a person labelled harmful) refuses; facts.harm counts the packs that came back and the fix-forwards waiting for a label, which don't. not_checked lists what only the act checks. Never make a nightly-* or v* tag any other way: tags come only from the tag route.

### `triage_list(repo, kind, limit, sort)`

**Read-only.** The tasks most worth an interactive session in repo (omit: every repo), best first. kind: urgent (one CRITICAL or HIGH pack), file (a file with many open packs, worth one PR), person (a change the nightly loop may not make), decide (a pack agents refused, which nothing offers again until the user decides: put the options and what each costs to them, as its hand-off says; they answer on the page its decide_url names). Any task with a why, urgent ones included, needs a person and a harness-change record: agree it with the user first. reported has the categories a decide task's pack was refused with. Each task has its pack ids; about describes the tasks by number, with the latest refusal of a decide task. seen_at is when a task's packs were last reported and expires_at when the first of them may be closed for age; sort by either with expires or oldest. To pick one up, call work_handoff with its ids and repo and follow the prompt. This claims nothing.

### `unblock_list()`

**Read-only.** The PRs you opened that are blocked: red CI, a conflict with dev, or waiting only on the pre-merge review. Like works on like: an agent sees and takes only its own PRs, fixes and reviews alike. Each item has its state, its lease, and its steps; prompt is the whole procedure. Claim one with unblock_claim before working on it.

### `work_handoff(ids, repo, named)`

**Read-only.** Instructions for working the given packs (comma-separated ids, any kind; the 25 most severe per repo are handed over): the same text the work and findings pages copy for a person to paste. With repo, ids from other repos are skipped; without it, each repo gets its own part. prompt is the instructions, ids the packs handed over, skipped the ones left out and why (not open or unverified, another repo, unknown, over the cap). In a repo with too many open PRs the prompt opens with those to clear first; named says a person picked these packs, which come before them. Say so only when one did: it stops nobody, but the claim is in the action log as named.

### `chancellor_defer(item_id, duration, note, clear, fingerprint)`

**Changes state (needs the token).** Record or clear a 'Decide later' snooze on a Chancellor decision card (item_id prefixed with pr:, adr:, harness:, approval:, eval:, or pack:). Pass fingerprint to snapshot material state for until-change and smart auto-wake; omitted fingerprints snapshot the live card when present. until-change without a snapshot is refused. Person-authenticated write.

### `cleanup_run(bot)`

**Changes state (needs the token).** Ask for one bot's next pass (within 5 minutes; issues_audit_bot's is daily) to skip its wait: between two sessions on a PR, two asks for its merge, or for enough merged PRs. It starts nothing itself: the bot's switch, the day cap, the leases and each PR's number of attempts still hold.

### `merge_pr(repo, pr)`

**Changes state (needs the token).** Ask the server to merge your own PR into dev. It merges with its own GitHub identity only when decide (or a person's merge grant) allows it for the agent whose token validated the diff, and that is you; the PR is open, not a draft, based on dev, mergeable, CI is green on the head decide judged, and the repo's CI counts as a merge signal. The merge is pinned to that head, so a push in between fails it. Answers merged and the merge sha, outcome queued (the landing queue tests it on dev and merges it: you're done, don't push to it or ask again), or every reason it refused; attribution says which agent your connection's token is. A refusal is the answer: don't work around it.

### `pack_feedback(pack_id, category, message, agent, copied_from, blocked_on, owner_repo, evidence, evidence_at)`

**Changes state (needs the token).** Say why you couldn't fix a pack, before you move on: the finding is wrong (false_positive), no test could reproduce it, the tests can't run (blocked_by_env), the fix waits on something elsewhere (blocked_on_repo: with blocked_on the URL of the PR or issue it waits for, or owner_repo when there is none; hand-offs leave the pack out until that closes, or for two weeks; when the fix lives in another scanned repo, call pack_move instead), it needs more than one PR (too_big), dev already has the fix (already_fixed), our own tools or instructions failed you (harness_problem), or the brief is unclear. needs_human: what to do is a person's choice and you have nobody to ask; put the question, the options and what each costs in message. The pack is then offered to no agent until the user decides, on the decision page (/ui/decisions?item= and its id): only they record that answer, so give them the link. message (10-2000 chars) says what you saw and tried. The next agent sees it in the brief. It never changes the pack's status, so release your claim separately. Also call it, fixed or not, when the flagged code copies a pattern from elsewhere in the repo: category root_example, copied_from the repo-relative path:line of the original, so the root gets fixed, not each copy. A pack a person closed is only theirs to reopen: category reconsider asks them, with message saying why and evidence they didn't have (a commit, a PR or issue, path:line). Once they have kept it closed, only newer evidence asks again: evidence_at says when it came about.

### `pack_move(pack_id, owner_repo, reason, path)`

**Changes state (needs the token).** Hand a pack to the scanned repo whose code its fix changes, when that isn't the repo the pack is in: a copied or generated file, a shared library's behaviour, another service's API. The finding becomes a pack there, or joins the one that already says it, and this pack closes as its duplicate, so don't release or close it yourself. Check first that the finding is real: a wrong one is a wontfix, not a move. owner_repo is that repo's name, reason (20-1000 chars) why the fix lives there, path its path[:line] there when you know it. A move to a repo more people can read (a private repo's pack to a public one) is refused, and the refusal says what to do instead.

### `pack_set_status(pack_id, status, note, force, take_reserved, take_past_cap, fixes_dev)`

**Changes state (needs the token).** Claim a pack before working on it ("claimed"), mark it "in_progress", release it ("open"), or close it as "wontfix" with a note saying why. A claim fails when another agent holds the pack: pick another. force takes a claim over; use it only for your own earlier claim. A claim also fails on a pack reserved for a comparison between models; take_reserved takes it, only when a person named that pack to you. And it fails while the repo has too many open PRs agents can finish: the answer lists those to clear first (unblock_list). HIGH and CRITICAL packs pass; take_past_cap is for a pack a person named, fixes_dev for the fix of a red dev. A pack a person closed is refused whatever you send: ask with pack_feedback (reconsider). A pack resolves only through validate_patch, never here.

### `pr_audit_answer(repo, pr, answers)`

**Changes state (needs the token).** Answer your PR's pre-merge audit findings: each {id, answer: "fixed" or "dismissed", reason}. A dismissal needs its reason. A later answer replaces an earlier one. Information only: merge trust does not read it.

### `pr_opened(repo, pr)`

**Changes state (needs the token).** Register the PR you just opened, with your own agent token. The server takes the agent from the token, never from this call or the PR text, checks on the forge that the PR exists and is open against dev, and appends a record: agent, repo, PR, head sha, time, and whether a pack backs it. A second call keeps the first record and logs the attempt. Information only: it does not merge the PR and does not change merge trust. When the answer's pr_audit has a `next`, the server is auditing the lines your PR adds: follow it (pr_audit).

### `tag_repo(repo, level)`

**Changes state (needs the token).** Ask the server to tag repo at level: nightly (dev's tip, nightly-YYYY-MM-DD), rc (an aged nightly, vX.Y.Z-rc.N) or release (main's merge commit of a person-merged dev to main PR, vX.Y.Z). It tags with its own GitHub identity only when a person's live tag grant covers the repo at that level and every condition of the level holds now; it never merges anything. Answers tagged, the tag and the commit, or every reason it refused. Your work token may call it, but who asks decides nothing: call it only when a person or your task asks for a tag and tag_decide answers would_tag (the nightly step asks every night on its own). Never make a nightly-* or v* tag any other way. A refusal is the answer: don't work around it.

### `unblock_claim(repo, pr, release, lease_token)`

**Changes state (needs the token).** Take the lease on one of your blocked PRs before working on it; its answer's `token` releases it when you are done (release=true, lease_token=that token). A 409 means another session holds it: take the next. Only the PR's author may claim it. Push fixes to the PR's own head branch, never a new PR.

### `validate_patch(repo, patch, pack_id, pack_ids, pack_tests, evidence_waiver, base_ref, agent, way_in, python)`

**Changes state (needs the token).** Apply a unified diff to a clean copy of the repo's dev tip and run its tests, before and after. With pack_id (or pack_ids, up to 25), a pass resolves each pack only with evidence; otherwise it becomes unverified and pack.reason says what's missing. For a bug or security pack, include a test that fails on dev and passes with the fix. pack_tests names each pack's tests when they live outside a file named for its module. way_in says, per pack, where the failing input comes from and which code lets it through (recorded with the evidence). evidence_waiver (20+ chars) says why no test can exercise it. base_ref is the dev commit a fix that already merged was built on. agent is who made the fix, as `<tool>:<model>`. python (e.g. "3.12") runs the tests on that version instead of the default, for behaviour that differs by version: only one the repo's CI tests. A patch that re-lands what a recent revert removed stays unverified, waiver or not, until a person reviews it against the revert's reason; that review can't be sent through this tool. Takes up to several minutes; don't call it again while one may still be running.

## Prompts

A prompt is a ready-made instruction the client fills in and sends as your message. Claude Code lists each as a slash command, `/mcp__ai-audit__<name>`, its arguments given in order after it.

### `/mcp__ai-audit__clear_packs [severity] [count] [repo]`

Work a repo's audit packs one at a time until a count, nothing left, or a stop condition: next pack, claim, fix, validate_patch, PR, CI, merge only through merge_pr. Arguments: severity (critical, high, medium, low, all), count (a number, or all), repo (default: your checkout's). Pass help, or a bad argument, for the usage.

- `severity`: critical, high, medium, low or all (default)
- `count`: packs to take; all or empty: until none is left
- `repo`: the repo; empty: the one your checkout is of
