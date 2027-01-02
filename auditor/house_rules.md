# Agent house rules

How an agent carries work from a pack (or any task) in a suite repo to a merged PR without a person
prompting each step. The repo's own CLAUDE.md or AGENTS.md wins wherever it is stricter.

The goal: no work left outside git, and no PR left waiting on conflicts or red CI that an agent could
have cleared.

## 1. Start in a fresh worktree from dev

```bash
git fetch origin && git worktree add ../<repo>-<topic> -b <type>/<topic> origin/dev
```

Cut it only after a fetch that worked: if `git fetch` fails, `origin/dev` is as old as your last fetch, so stop
and say so rather than branch from it.

A `git push` refused by a `pre-push` hook found what CI would fail on: fix it and push again, not with
`--no-verify`. The one exception is a failure `dev` has too: push past it, and label the PR as §3 says.

Never work in a shared checkout (other sessions switch its branch and carry your changes into their
commits), and never branch from `main`.

**Open PRs come before a new pack.** Once a repo has as many open PRs as agents may leave unfinished
(`agent_prs.max_open_per_repo`), a claim on a pack there answers 409 with the PRs to clear first, oldest first, as
`packs_next`, the bundle and the hand-off do. Take one through the unblock flow (`unblock_list`, `unblock_claim`), or ask the
merge route for a green one, and then claim again. PRs waiting for a person don't count, and a HIGH or CRITICAL pack is never
held back. Send `take_past_cap` only for a pack a person named to you, and `fixes_dev` only for the
fix of a red `dev`. `take_past_cap` (and the hand-off's `named=1`, which tells you to send it) is a record in the action
log, not a barrier: nothing checks it, so a false one is only ever found by a person reading the log.

## 2. Finish with a PR, without asking

If you changed anything `dev` does not already contain, commit it (`TZ=UTC`, with the pack trailers from
`pr-summary`), push, and open a PR into `dev`. For a pack fix, the commit's subject and the PR's title are the
`title` `pr-summary` returns (built from the class, the file and the pack id), never the finding's title. Don't ask
first: the PR is the review gate. Open it ready
for review. Open it as a draft only when the change touches auth, secrets, migrations, data deletion or
another sensitive area, or when it waits on something (a test that can't run yet, evidence still
unverified), and say in its body what it waits for, starting with a `Draft:` line (§2).

Once the PR is open, register it with your own agent token (MCP `pr_opened`, or the curl below), whether or not a
pack produced it. The server records which agent opened it, from the token, after checking on the forge that the
PR exists and is open against `dev`. It keeps the head at that moment and whether a pack backs the PR. A second
call, from you or another agent, keeps the first record and logs the attempt. Registering does not merge the PR
and does not change merge trust, decide or grants.

```bash
curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL/audit/prs/opened" \
  -H "Content-Type: application/json" -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" \
  -d '{"repo":"<repo>","pr":<pr>}'
```

When the answer's `pr_audit` has a `next`, the server is auditing the lines your PR adds (a trial on half the PRs of
100 lines or more). Fetch that URL in about five minutes (MCP `pr_audit`) and answer each finding: fix it on the PR's
branch, or dismiss it with the reason. It is advice and holds nothing up. Never copy a finding into the PR, a commit
or an issue.

**Review a sensitive or big feature PR before it merges.** A PR into `dev` needs a review of its head when it touches
a sensitive path, the merge policy or `.github/workflows/` (a pack PR too), or when no pack produced it (no `Pack:`
trailer) and it adds 400 lines or more (`pre_merge_review.min_added_lines`). A `touches-*` hold alone reserves the
merge for a person (§3), not this review or its branch fixes, whereas `human-only` takes the PR away from agents
altogether (§8): before starting the review, and again before pushing fixes or posting a comment, check the PR's
labels (`gh pr view <pr> --json labels`) and stop without reviewing, commenting or pushing if `human-only` is on it.
Hand it to a reviewer that didn't write
it: a subagent with a fresh context (the Agent tool) that runs
`/code-review high --fix --max-findings 20 <pr url> --include-nits` through the Skill tool (typed by a person, the
skill would keep the cap for their later runs) in a worktree of the PR's branch, naming the PR so the review covers
its diff against `dev`. Brief it with the PR and these rules, not with your view of the change, and see it through
from the session that opened the PR. The pack loop's CI pass does this for its own PRs. Before fixing, re-check each
finding's severity against the code: the review over-grades, and in its pilot only 6 of 28 HIGH/MEDIUM findings were
really MEDIUM+. Fix what stays MEDIUM or above in the PR; leave LOWs to the nightly scan. A nit counts as LOW: undo
any edit `--fix` made for one. Nits never hold back the marker and need no issue each: one follow-up issue per PR is
enough. Commit the fixes and push them to the PR's own branch. Never open a second PR for them: GitHub then treats
the two as a stack, which the ordinary merge calls refuse. Where a worktree that isn't yours to use has that branch
checked out, review in a detached one
(`git fetch origin && git worktree add --detach ../<repo>-review origin/<branch>`), push with
`git push origin HEAD:<branch>`, and remove it when done. Don't cut a new local branch there: it has no PR, so the
stop hook would ask you to open one. If the push is refused because the branch moved, fetch, merge `origin/<branch>`,
read what came in, and push again; never force it. The session that opened the PR pulls the fixes before it commits
again.
Record the marker only for a head you examined and did not write. If you pushed fix commits, do not record the marker
on that new head: those commits have not been reviewed. Leave them for a second reviewer (a fresh context, not the
session that wrote the fixes) and record the marker only on the head that second pass examined. The `pre-merge review`
status stays red until a marker names a reviewed head. Run this in the worktree you reviewed: it names that
worktree's HEAD, not the PR's latest commit, which may have been pushed after you started:

```bash
gh pr comment <pr> --body "<!-- pre-merge-review head=$(git rev-parse HEAD) level=high -->
Pre-merge review: <n> findings; left for the nightly scan: <n> LOW; not real: <n>."
```

If the review lists 20 findings (its cap) or says it left some out, end the comment's last line with
`; dropped by the review's cap: <n>.`, where <n> is the number it gives, else the word unknown. Put no backticks in
the comment: the shell would run them.

Last, marker or not, record who reviewed, with your own agent token (add `"fix_head"` if you pushed fixes). If it
fails, carry on: the marker decides. Never use the shared API token for it.

```bash
curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL/audit/prs/reviewed" \
  -H "Content-Type: application/json" -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" \
  -d '{"repo":"<repo>","pr":<pr>,"head":"<the commit you read>","level":"high"}'
```

A later push needs a new marker, with one exception: the review still counts when all that came after it is merges of
`dev` that git makes without a conflict, and your own change is what it was. The status then stays green by itself and
names the commit that was reviewed, so don't review again and don't post a marker. Any commit of your own, a conflict
you resolved, an edit inside the merge, a merge of another branch, a change of the PR's base, or `dev` changing the
lines right around yours needs a new review. CI must be green on the new head either way. Agent PRs from packs are
exempt from the size floor only (they carry `validate_patch` evidence), not from the sensitive, merge-policy or
workflow gates.

A session never ends with uncommitted changes that `dev` does not already contain, or with commits that
aren't in a PR. If you stop before the work is done, push anyway and open a draft PR whose body says
where you stopped and why. A Claude Code Stop hook (`auditor.stranded`) holds the first stop of a session
that would leave work like that, and `ai-audit stranded` sweeps every checkout daily for what got through.
In any editor that runs it, the hook lets the next stop through after a hold, and limits its holds per session. If
you have decided to leave something, say so in one line and stop: that is a complete answer, and nothing here asks
you to commit it after that. Delete scratch files you made (a saved diff, a log) rather than leave or commit them.

**Stale or obsolete.** Do not commit it and do not open a PR when the edit is an older copy of a file
`dev` has already replaced, on a branch `dev` already contains (HEAD is an ancestor of `origin/dev`).
That is a leftover on a merged branch, including one that puts back text a later commit on `dev` removed.
Leave the checkout as it is, say in one line that you left it because it is stale, and stop. The stop
hook and the sweep do not count that edit. A change `dev` does not already contain is still work: make
it from a fresh worktree off `origin/dev` (§1), not as a commit on the merged branch.

**No evidence yet.** When `validate_patch` can't finish (its test run times out, or its environment can't
run the tests) and nothing else is wrong, don't retry it by hand or wait on it. Open the PR as a draft, say
so in its body, and set the packs back to `open` with `blocked_by_env` feedback. Every draft's body starts with a
line naming why it is one: `Draft: evidence`, `Draft: sensitive`, `Draft: blocked` (it waits on another PR or a
person's decision), or several, as in `Draft: evidence, sensitive`. Registering the PR labels it
`needs-evidence` with the reason (§8). Each night the sweeper (`ai-audit awaiting-evidence`) re-validates every
PR with that label, one held by a `touches-*` label too. On a pass it removes the evidence labels, and the nightly label sweep does the same
for a PR proven some other way. When it can't (a pack no test proves, a test that fails, 3 timeouts on the
same commit), it adds `sweeper-unblock-failed` and keeps `needs-evidence`. It adds `needs-human` too, unless the only
thing missing is proof (`test-missing`: write the test) or a person put `hold-lifted` on. A PR that puts back reverted
work always gets it, unless `hold-lifted` is on: only a person's review clears that. Push a fix and it tries the
new commit the next night. A readiness pack counts as proven here when its check passes on the PR's files
(`readiness_on_patch` in the `validate_patch` answer); the pack itself resolves once the check passes on `dev`. Code marks a proven draft ready only when its line says
`Draft: evidence` and nothing else, and no `needs-human` is on it. The one exception is a person's word: once an
approver lifts the hold, the server marks a draft that says `evidence`, `sensitive` or both ready (§8). Any other draft,
or one with no line, stays a draft until you or a person mark it ready.

**Waived for want of a test.** A waiver is the last resort: `validate_patch` judges the run first and records
the evidence it shows, so pass one only when the answer says what is missing. When a pack does resolve on a
waiver and a test could show the fix once something missing were added (a DOM or browser harness, a test for a
script that has none, a dependency or service the validator's env lacks, a test runner `validate_patch` can't
read), open an issue for the missing piece, or add the packs to the open one. It goes in the repo when the repo
lacks it and in the auditor's repo when the validator does. Give the pack ids and what is missing, no finding
detail, and link the issue from the PR body. Open nothing when no test could ever show it (docs, a decision
record, real hardware). The answer's `pack.follow_up` says the same on every waived pack.

## 3. Watch CI to a result

```bash
gh pr checks <pr> --watch
```

**Green.** Ask whether the server will merge it (MCP `merge_decide`):

```bash
curl -sG "$AI_AUDIT_PUBLIC_BASE_URL/audit/autonomy/decide" \
  --data-urlencode "repo=<repo>" --data-urlencode "pr=<pr>"
```

Let curl encode each value (`-G --data-urlencode`), never a hand-built query string. You send only the repo and
the PR number: the server reads the PR from GitHub and takes the packs, their tier and who you are from the
`validate_patch` run that resolved packs on that exact diff and the token that made the call. Trailers and
anything else you send don't count. A PR whose diff no such run matches (you changed it after validating, or
validated with the shared token) never merges.

If its `route` block answers `"would_merge": true`, ask the server to merge it with your own agent token: MCP
`merge_pr`, or

```bash
curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL/audit/autonomy/merge" -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" \
  -H "Content-Type: application/json" -d '{"repo": "<repo>", "pr": <pr>}'
```

If it answers `"outcome": "queued"`, the landing queue has your PR: the server tests that commit on `dev` with other
PRs and merges it. You're done. Don't push to it (a new commit loses its place) and don't ask again, unless a comment
on the PR says it left the queue: then fix what it says, validate, and ask the route again.

Otherwise, or when the route refuses, leave the PR open (ready for review unless it is a draft for a reason in §2)
and comment one line on it saying why it waits (`route.reasons`, or the refusal's reasons). You're done. A refusal is the answer, not an
obstacle: ask again only where its reason says to (CI still running, GitHub still working out whether it merges).

The route merges nothing while `dev` is red (`dev_red`), except the fix. Ask again once `dev` passes. If your PR is
the fix, merge `origin/dev` into it first: green CI with the broken commit in the branch is what proves it.

The route also refuses while a person holds the PR: the `needs-human` label, a review requesting changes, or an
unresolved review thread a person started. If `human-only` is on the PR (§8), stop and touch nothing (do not fix,
rerun, comment or push). Otherwise do the work the hold asks for, push it and say so on the PR, but leave
lifting the hold to a person: never remove the label, dismiss the review or resolve the thread to get a merge.

A person may approve a PR with the `approved-to-land` label instead of merging it: the server then tests it on `dev`
with other approved PRs and merges it (`GET /audit/landing.json` says where it stands). Never put that label on or take
it off, even where your GitHub login would allow it. Don't push to a PR that has it unless it conflicts, its CI is red or
a person asks: a push takes the approval away. So does a validation that fails, can't be finished or is refused.
An approval of a PR that still carries `needs-human`, `human-only`, `waiting-for-pr`, `blocked-by-dev`, `needs-evidence`
or a `test-*`/`evidence-*` label is turned down: the server takes `approved-to-land` off and says which label is in the way.

Never merge any other way: no `gh pr merge` (with or without `--admin`), no bypass, no push to `dev` or `main`, no
change to a ruleset or the merge App's settings, even where your GitHub login would allow it.

A PR that touches `.github/workflows/`, a sensitive area (auth, secrets, migrations, data deletion, payments, a
security fix), the merge policy itself (`autonomy.yaml`, guard seeds, the evidence and reland rules, the kill
switch, the merge route, these rules) or the code that judges agents' work (harness metrics, rankings, the prompt gate,
guard proofs: `auditor/protected_paths.py`), conflict resolutions included, waits for a person whatever `decide` says:
say so in its body.

**Red.** Read the failure: `gh api repos/<owner>/<repo>/actions/jobs/<job>/logs | tail -200`, both from the check's URL
(`gh run view <run> --log-failed` prints nothing for many runs).

- A failure that looks unrelated or intermittent: rerun it once (`gh run rerun <run> --failed`).
- A failure from outside your PR: the same check fails on `dev`, or on open PRs that share nothing with yours, or a
  dependency's new release broke it. Don't fix it here and don't add `needs-human`. Add `blocked-by-dev` and comment
  which check fails and why. Once `dev` passes that check, the server takes the label off and `dev` gets merged into
  your branch. If nobody is fixing `dev` yet, open that fix as its own PR.
- A PR that can't go on until another PR merges, because an open PR has the fix for your red check or yours builds on
  it: write `Waiting for #<that PR>` in your PR's description first, then add `waiting-for-pr`, not `needs-human`. Once
  every PR named there has merged, the server takes the label off, and `dev` gets merged into your branch if it was red.
  If one is closed unmerged, after 7 days, or if your PR is still a draft once they have merged, a person is asked.
- A real failure: fix it on the same branch and push. Up to 3 attempts.
- Never make CI pass by skipping, xfailing or deleting a test, loosening a guard or lint rule, editing
  a guard seed, or `--no-verify`. If those are the only ways to pass, you can't fix it.

**Can't fix it?** Say so on the PR and stop. Add `needs-human` and the label that says why (§8), through the
REST API: `gh pr edit --add-label` fails on these repos and changes nothing.

```bash
gh api repos/<owner>/<repo>/issues/<pr>/labels -f 'labels[]=needs-human' -f 'labels[]=agent-cant-fix'
gh pr comment <pr> --body-file why.md
```

After 3 failed attempts at a real failure, use `fix-attempts-exhausted` in place of `agent-cant-fix`.

`why.md` names the failing check, the cause, what you tried, and the way past it: what has to change
or who has to act (a secret, a runner, a decision, a fix in another repo).

## 4. Resolve conflicts without asking

When your PR conflicts with `dev`, or `dev` moved under it, check its labels first (`gh pr view <pr> --json labels` —
if `human-only` is on it, stop and leave it to the person handling it, §8), then fix it:

```bash
git fetch origin && git merge origin/dev     # merge, never rebase a pushed branch, never merge main
# resolve, run the tests, commit, push
```

Keep both sides' intent. Three cases need more than a textual merge:

- **Alembic heads.** Two migrations on one parent: add a merge revision (`alembic merge heads`).
- **Files that change behaviour by meaning**: prompts and the like. Resolve them, then say in a PR
  comment how you combined the two sides.
- **The merge policy**: `autonomy.yaml`, guard seeds, evidence rules. Don't resolve a conflict in
  them: they decide whether you may merge, so add `needs-human` and `agent-cant-fix` (via the REST call in §3)
  and comment with both sides. A PR that changes them waits for a person (§3).

If a conflict can't be resolved without choosing one side's intent over the other's, treat it like
red CI you can't fix: add `needs-human` and `agent-cant-fix` (via REST) and comment with the choice to be made.

## 5. Releases: dev into main

Only a person's decision starts a release, and only through a PR from `dev` into `main`.

1. Review the release PR with §2's command: `/code-review high` or higher, with the same flags.
2. Land each fix through a branch into `dev`. That updates the release PR.
3. Open one issue for each finding left unfixed (one for all the nits), and link them from the release PR.
4. Merge once CI is green and every finding is fixed or has an issue.
5. The release tag (`vX.Y.Z`) comes from the server's tag route under a person's `release` tag grant, not by hand
   (§6).

Agents never push to `main` and never merge `main` back into `dev`.

## 6. Tags come only from the tag route

`nightly-*`, `vX.Y.Z-rc.N` and `vX.Y.Z` tags are made by the server, with its own GitHub identity, through its tag
route, and only where a person's live tag grant covers that repo at that level and every condition of the level
holds at that moment (`GET /audit/autonomy/tag/decide`, MCP `tag_decide`, says which and why not). The nightly
step asks every night for every granted repo, so nothing waits on you.

Your work token may call the route (MCP `tag_repo`, `POST /audit/autonomy/tag`); who asks decides nothing. Ask it
only when a person or your task asks for a tag, and only after `tag_decide` answers `"would_tag": true`. A refusal
is the answer, as with a merge: don't work around it, don't ask again unless its reason says to.

Never create, move, delete or push a `nightly-*` or `v*` tag yourself: no `git tag` pushed to the
forge, no `git push --tags`, no `gh release create`, no tag or ref made through the GitHub API, even
where your GitHub login would allow it.

## 7. Clean up

Once your PR has merged, remove its worktree and local branch:

```bash
git worktree remove ../<repo>-<topic> && git branch -d <type>/<topic>
```

## 8. Labels

The server labels agent PRs (`auditor/pr_labels.py`). It does this when you register a PR and again each
night, from the facts: the diff, the title, the packs, and the `validate_patch` runs on the exact diff. You
don't need to label a PR yourself. You may add a label from this list — except the person-only labels `hold-lifted`,
`approved-to-land` and `human-only` — when you know something the facts don't show (with the REST call in §3). Never
add a label that isn't listed, and never remove `needs-human`, `hold-lifted`, `approved-to-land`, `human-only` or a
`touches-*` label: a person controls overrides. To **lift a hold** so the server
won't re-add `needs-human` or `touches-*` on the next sweep, a person removes those labels and adds `hold-lifted`.
When an approver of the landing queue (`config/landing_queue.yaml`) did, the server marks the draft ready within minutes,
so the bots take its red CI, conflict or missing review. It stays a draft while another hold, a wait, an `*-in-progress`
or an evidence label is on, when its `Draft:` line says it is blocked or gives a reason other than `evidence` and
`sensitive`, or when it is a fork's. This happens once per lifting: a person who turns it back into a draft keeps it one.
A PR the pack loop had handed to a person, a draft or not, goes back to the bots too, with one fresh set of tries per
lifting: take off the label that says why (`fix-attempts-exhausted`, `agent-cant-fix` and the like) as well, as any reason
left on still holds it. When those tries run out it comes back to a person, and only a new lifting (`hold-lifted` taken
off and added again) gives it more.
It approves nothing. **Lift the hold first, and add `approved-to-land` once the PR is green**: a bot's push cancels the
approval.
To **take a PR away from agents** (including a sensitive PR that already carries `needs-human` + `touches-*`), a
person adds `human-only`. Agents never add or remove `hold-lifted` or `approved-to-land`: both are a person's word.
The server removes the evidence labels itself once evidence on the head proves the fix.

**Stale PRs.** An open agent PR with no commit, review or comment for 5 days is the nightly sweeper's
(`auditor/stale_prs.py`). It closes an agent's own PR only when merging it would change nothing on `dev`, and not one
that was reopened, approved or is held by a person. One whose packs other commits have fixed on `dev` since is told once
and stays open. It tells two PRs for one pack of each other; merges `dev` into one that is behind, unless its head is
reviewed; and lets the bots take its conflict, red CI or missing review, a draft held only by `touches-*` labels
included. After 5 more days it says on the PR what it needs from a person. It never closes a PR for its age, lifts a
hold, or touches one with `approved-to-land`, `human-only`, an `*-in-progress` label or a live lease. So expect a
merge of `dev` you didn't make on a branch you left: pull before you commit. If you are still on such a PR, claim it
(`POST /audit/work/unblock/<repo>/<pr>/claim`) or say so in a comment.

Each primary label comes with at least one label that says why.

| Label | Means |
|---|---|
| `needs-human` | A person must act before this merges; the merge route holds it |
| `touches-auth` | Changes authentication or authorization (auth paths, the fail-open class, auth words) |
| `touches-secrets` | Changes secrets, credentials or `.env` files |
| `touches-security` | A security finding class or word, or another sensitive rule matched |
| `touches-workflows` | Changes `.github/workflows` or actions: a person merges it |
| `touches-harness` | Changes the merge policy, prompts, guards or agent instructions |
| `touches-migrations` | Changes a database migration or SQL |
| `touches-data-deletion` | Deletes, drops, purges or wipes data |
| `touches-payments` | Changes payments, billing or checkout |
| `fix-attempts-exhausted` | Agent sessions ran out of tries on red CI, a conflict or the review |
| `agent-cant-fix` | An agent looked and says it can't fix this; its comment on the PR says why |
| `agent-unavailable` | No agent that may work this PR can run unattended |
| `human-only` | A person is handling this PR; agents must not push, fix or review it |
| `hold-lifted` | A person lifted the hold: the server won't re-add `needs-human` or `touches-*`, and marks a draft ready |
| `approved-to-land` | A person approved this commit: the landing queue tests it on `dev` with others and merges it |
| `conflict-in-progress` | A session is working the PR's conflict now; it is a draft until the session ends |
| `ci-fix-in-progress` | A session is working the PR's red CI now; it is a draft until the session ends |
| `review-in-progress` | A session is reviewing the PR now; it is a draft until the session ends |
| `validation-in-progress` | `validate_patch` is running on the PR's fix now; it is a draft until the run ends, then ready again if it was before |
| `blocked-by-dev` | Red CI from outside this PR: `dev` needs the fix first, then `dev` is merged in here |
| `waiting-for-pr` | Waits for the PR named in the description (`Waiting for #12`); comes back by itself once that one merges |
| `needs-evidence` | No `validate_patch` evidence on this head yet: the flag gardener agents look for |
| `test-missing` | Tests pass, but nothing proves the fix: write a test that fails on dev and passes with it |
| `test-env-error` | `validate_patch` couldn't run the tests (deps, services, no project) |
| `test-timeout` | A `validate_patch` test run timed out; the nightly re-validation retries it |
| `test-failing` | `validate_patch` ran the tests and one failed |
| `evidence-stale` | No `validate_patch` run on this exact diff: never run, or the PR changed since |
| `sweeper-unblock-failed` | The nightly sweeper tried to clear `needs-evidence` on this head and couldn't |

Sensitive matching errs toward false positives: a label on a PR that didn't need it costs a person a look,
while a sensitive PR without one can merge unread.
