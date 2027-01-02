"""merge_bot: merges the green PRs the pack loop's agents opened, where the server says they may merge.

An agent's session ends when its PR is open, so a PR that goes green an hour later had nobody to ask for its merge: a
person merged it, also where the agent's rank or a person's merge grant already allowed it. Every 20 minutes this
bot of the cleanup crew (:mod:`auditor.pr_scanner`) looks at the agent PRs that are green and asks for them.

* **It decides nothing.** ``GET /audit/autonomy/decide`` says whether the merge route would merge the PR and for which
  agent; only then is ``POST /audit/autonomy/merge`` called, which checks everything again and more
  (:mod:`auditor.server_merge`). No ``gh pr merge``, no merge credential here, no other way round a refusal.
* **It asks as the PR's own agent**, with the work token this host's sessions run as (``agent_tokens.session_token``),
  because the route merges only for the agent it credits. So it asks only for a PR in the loop's ``prs.json`` whose
  author is an agent this host launches (:data:`HOSTED`) and is the one the server credits. An interactive agent asks
  for its own PRs. Its requests carry the origin ``merge-bot``, so the action log tells them from a session's.
* **Up to ``MAX_DISJOINT_MERGES_PER_REPO`` (5) strictly disjoint merges per repo a pass**, checked by the PRs' changed
  file sets (:func:`gh_pr_files`), falling back to 1 merge per repo whenever changed files cannot be read (error, empty,
  or truncated at 100 files) or a merge's outcome is uncertain. A refused merge moves nothing, so the repo's next PR is
  still asked about; a PR another session holds the lease on is passed over. A PR the server refused is asked about
  again after ``retry_minutes``; until then its reason stands in the status the PR fixes page shows.
* **A PR refused because dev changed the lines next to it** is marked for the conflict bot, which merges dev in
  (:mod:`auditor.dev_moved`). Its new head is then sent to ``validate_patch`` once, as its author, before the merge is
  asked for, but only where the new diff changes exactly the lines its author's run validated.
* **A red ``dev``** holds every merge but its fix (``dev_red``). The failed run is rerun once (:func:`rerun_dev`): with
  nothing merging, no later push would show that the failure was a flaky test, and the hold would never end.
* **A PR its author's own later session pushed to** (a CI fix, review fixes) is validated the same way at its new head,
  once, as its author (:mod:`auditor.followup_heads`): that session validates nothing, and a diff no agent's token
  validated credits nobody. These validations are the only calls here that aren't questions. GitHub is read with ``gh``, as everywhere else in the cleanup crew.

It runs no model and costs nothing. Every merge or refusal of the route is in ``server_merges.jsonl``, as ever.
"""
from __future__ import annotations

import http.client
import json
import logging
import re
import subprocess
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from argus_cortex.limits import read_response

from auditor import (action_log, agent_tokens, check_runs, dev_moved, followup_heads, http_credential, http_open, pack_loop,
                     pr_fixes, pr_lease, pr_scanner, standing_agents, suspension, unblock)
from auditor.textio import read_text_lenient
from auditor.trailers import CLAUDE_CODE_TOOL, parse_agent

logger = logging.getLogger(__name__)

NAME = "merge_bot"
HOSTED = (CLAUDE_CODE_TOOL, pack_loop.OUTSIDE_TOOL)  # the harnesses whose sessions this host launches
TIMEOUT_S = 180
READ_S = 60  # for the body, once the answer has begun
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # an answer is a few KB
# A pass asks about no further PR after this, so the last one's two calls (TIMEOUT_S and READ_S each) still end inside the unit's
# TimeoutStartSec (30min), which would kill the pass with nothing recorded and its lease left behind.
START_WITHIN_S = 1200
MAX_DISJOINT_MERGES_PER_REPO = 5
_PR_FILES_PAGE_LIMIT = 100
_PR_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)$")
NO_ANSWER = "no answer from the server"  # how the reason of a PR the server didn't answer about starts
NO_LEASE = "its lease couldn't be taken"  # and of one it would merge, but whose lease failed
# (method, path, body, the agent to ask as or "") → the answer's JSON
Api = Callable[[str, str, dict[str, Any] | None, str], dict[str, Any]]
FilesFn = Callable[[str], set[str] | None]


class Unanswered(Exception):
    """The audit API gave no usable answer: after a merge call, the PR may or may not have merged."""


class Unleased(Exception):
    """A PR the server would merge, whose lease couldn't be taken: its merge was not asked for."""


def api(base: str) -> Api:
    """The audit API at *base*. A 409 is the merge route's refusal, an answer like any other. ``ValueError`` for a base
    no token may be sent to: judged here, once, or each PR waiting to be validated again would use up its tries on it."""
    if urllib.parse.urlsplit(base).scheme not in ("http", "https"):
        raise ValueError("the audit API base must be http(s)")
    http_credential.check(base, what="the agent's audit API token")

    def call(method: str, path: str, body: dict[str, Any] | None, agent: str) -> dict[str, Any]:
        req = http_credential.request(
            base.rstrip("/") + path, method=method, credential=("X-API-Token", agent_tokens.session_token(agent) if agent else ""),
            headers={"Content-Type": "application/json", **action_log.origin_headers("merge-bot")},
            data=None if body is None else json.dumps(body).encode(), what="the agent's audit API token")

        def read(resp: Any) -> Any:
            return json.loads(read_response(resp, MAX_RESPONSE_BYTES, deadline=READ_S,
                                            what="the audit API's answer").decode("utf-8", "replace"))

        try:
            with http_open.urlopen(req, timeout=TIMEOUT_S) as r:
                got = read(r)
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code != 409:
                    raise Unanswered(f"{method} {path.split('?')[0]} answered {exc.code}") from exc
                try:
                    got = read(exc).get("detail")
                except (OSError, ValueError, AttributeError, http.client.HTTPException) as bad:
                    raise Unanswered("the merge route's refusal can't be read") from bad
        except (OSError, ValueError, http.client.HTTPException) as exc:  # the last: an answer cut off part way
            raise Unanswered(f"{method} {path.split('?')[0]}: {type(exc).__name__}") from exc
        if not isinstance(got, dict):
            raise Unanswered(f"{method} {path.split('?')[0]} answered no object")
        return got

    return call


def _before(out: Path) -> dict[str, Any]:
    """The last pass's status: when each PR was asked about, and what the server said."""
    try:
        got = json.loads(read_text_lenient(out / pack_loop.REPORT_DIR / pr_fixes.scanner_status(NAME)))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _recently(at: Any, who: pr_scanner.Bot, now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(str(at)) < who.retry
    except (TypeError, ValueError):
        return False


def _why(answer: dict[str, Any]) -> str:
    reasons = [str(r) for r in answer.get("reasons") or []] if isinstance(answer.get("reasons"), list) else []
    return ("the server won't merge it: " + "; ".join(reasons) if reasons else "the server gave no reason")[:500]


def gh_pr_files(url: str) -> set[str] | None:
    """Changed file paths of GitHub PR *url* via ``gh api``, or ``None`` whenever the set cannot be trusted.

    Fails safe (returns ``None``) on an invalid URL, subprocess/network error, non-zero exit, unreadable JSON, empty
    file list, or a page of ``>= 100`` files (potentially truncated), so callers fall back to 1 merge per repo.
    Renames include both ``filename`` and ``previous_filename`` so a sibling PR editing the old path is never batched.
    """
    m = _PR_URL.match(str(url or ""))
    if not m:
        return None
    slug, number = m.group(1), m.group(2)
    try:
        got = subprocess.run(
            ["gh", "api", f"repos/{slug}/pulls/{number}/files?per_page={_PR_FILES_PAGE_LIMIT}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("merge_bot: gh api files for %s failed: %s", url, exc)
        return None
    if got.returncode != 0:
        logger.warning("merge_bot: gh api files for %s exited %d: %s", url, got.returncode, got.stderr.strip()[:200])
        return None
    try:
        rows = json.loads(got.stdout)
    except ValueError as exc:
        logger.warning("merge_bot: gh api files for %s returned invalid JSON: %s", url, exc)
        return None
    if not isinstance(rows, list) or not rows or len(rows) >= _PR_FILES_PAGE_LIMIT:
        return None
    paths: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        fname = row.get("filename")
        if not isinstance(fname, str) or not fname.strip():
            return None
        paths.add(fname)
        prev = row.get("previous_filename")
        if isinstance(prev, str) and prev.strip():
            paths.add(prev)
    return paths or None


def _gh_json(path: str, *args: str) -> Any:
    got = subprocess.run(["gh", "api", *args, path], capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                         check=True).stdout
    return json.loads(got) if got.strip() else {}


def rerun_dev(slug: str, red: dict[str, str], *, gh: Callable[..., Any] = _gh_json) -> list[int]:
    """Rerun the failed jobs of the ``dev`` push runs behind *red* (``{check: dev commit}``, the merge route's
    ``red_on_dev``), each once ever: only a run on its first attempt, and only while no recent run of its workflow on
    ``dev``, whatever started it, is unfinished: a rerun would cancel it in a repo whose workflows keep one run per
    branch. The runs it started again. Never raises: the hold stands either way."""
    started: list[int] = []
    for check, sha in red.items():
        try:
            query = urllib.parse.urlencode({"check_name": check, "filter": "latest"})
            for c in gh(f"repos/{slug}/commits/{sha}/check-runs?{query}").get("check_runs") or []:
                m = check_runs.RUN_URL.match(str(c.get("details_url") or ""))
                if not m or not check_runs.is_red(c) or (number := int(m.group(1))) in started:
                    continue
                run = gh(f"repos/{slug}/actions/runs/{number}")
                if (run.get("event"), run.get("head_branch"), run.get("status"), run.get("run_attempt")) != (
                        "push", "dev", "completed", 1):
                    continue
                # every event's runs: a scheduled or hand-started one can share the push run's one-per-branch group
                recent = gh(f"repos/{slug}/actions/workflows/{run.get('workflow_id')}/runs"
                            "?branch=dev&per_page=100").get("workflow_runs") or [{}]
                if all(r.get("status") == "completed" for r in recent):
                    gh(f"repos/{slug}/actions/runs/{number}/rerun-failed-jobs", "--method", "POST")
                    started.append(number)
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
            logger.warning("merge_bot: couldn't rerun %s on dev of %s: %s", check, slug, exc)
    return started


def gh_compare(slug: str, head: str) -> tuple[str, str]:
    """``(merge base, diff)`` of *head* against ``dev`` on GitHub, read with the ``gh`` CLI as the bot's other GitHub
    reads are. Both reads are pinned to commit SHAs: *head* is resolved to one commit first, the merge base is read
    from the compare of ``dev`` against that commit, and the diff is the compare of that merge base against it. So a
    dev or head push between the calls can't split the base from the diff. Raises :class:`Unanswered` for anything
    that stops it."""
    def get(path: str, accept: str) -> str:
        try:
            got = subprocess.run(["gh", "api", "-H", f"Accept: {accept}", f"repos/{slug}/{path}"],
                                 capture_output=True, timeout=120, check=False)  # bytes: text mode would rewrite CRLF
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unanswered(f"gh api compare: {type(exc).__name__}") from exc
        if got.returncode:
            raise Unanswered(f"gh api compare: {got.stderr.decode('utf-8', 'replace').strip()[:200] or got.returncode}")
        return got.stdout.decode("utf-8", "surrogateescape")

    def sha_of(path: str) -> str:
        try:
            return str((json.loads(get(path, "application/vnd.github+json")) or {}).get("sha") or "")
        except (ValueError, AttributeError) as exc:
            raise Unanswered("gh api compare answered no object") from exc

    commit = sha_of(f"commits/{urllib.parse.quote(head, safe='')}")
    if not commit:
        raise Unanswered("gh api compare: head didn't resolve to a commit")
    try:
        base = str((json.loads(get(f"compare/dev...{commit}", "application/vnd.github+json")).get("merge_base_commit")
                    or {}).get("sha") or "")
    except (ValueError, AttributeError) as exc:
        raise Unanswered("gh api compare answered no object") from exc
    if not base:
        raise Unanswered("gh api compare: no merge base")
    return base, get(f"compare/{base}...{commit}", "application/vnd.github.diff")


def _revalidate(rep: pr_scanner.Pass, item: dict[str, Any], refused: str, *, ask: Api, out: Path) -> None:
    """Send the PR's diff against dev at its new head to validate_patch as its author, once, where it changes exactly
    the lines the author's run on the *refused* head validated (:mod:`auditor.dev_moved`). A run longer than this call
    goes on in the server; the merge is asked for on a later pass, once it is recorded."""
    from auditor import merge_trust

    url, head, repo = item["url"], str(item.get("head") or ""), item["repo"]
    author = parse_agent(str(item["author"]))
    slug = merge_trust.github_slug(repo)
    if not (slug and author):
        dev_moved.clear(out, url)
        rep.left[url] = "its head moved, but it can't be validated again here (no GitHub mirror or author)"
        return
    try:
        old = gh_compare(slug, refused)[1]
        base, new = gh_compare(slug, head)
        same = bool(new.strip()) and (merge_trust.fingerprint(old), merge_trust.binary_fingerprint(old)) == (
            merge_trust.fingerprint(new), merge_trust.binary_fingerprint(new))
    except (Unanswered, merge_trust.DiffError) as exc:
        again = dev_moved.failed(out, url, str(exc))
        rep.left[url] = f"its head moved, but GitHub's diff couldn't be read ({exc})" + (
            "; tried again next pass" if again else "; left for its author to validate")
        return
    packs = merge_trust.author_packs(out, repo, old, author) if same else []
    if not (same and packs and base):
        dev_moved.clear(out, url)
        rep.left[url] = ("its head moved and its diff changes other lines than its author validated: the author "
                         "validates the new diff itself" if not same else
                         f"its head moved, but no passing run of {author} on the refused diff names its packs: the "
                         "author validates the new diff itself")
        return
    body = {"repo": repo, "patch": new, "base_ref": base, "agent": author, "replay": True,
            **({"pack_id": packs[0]} if len(packs) == 1 else {"pack_ids": packs})}
    try:
        got = ask("POST", "/audit/validate_patch", body, author)
    except (OSError, ValueError, yaml.YAMLError, agent_tokens.TokenRefused) as exc:  # the author's token: unsent
        again = dev_moved.failed(out, url, f"{type(exc).__name__}: {exc}")
        rep.left[url] = f"dev was merged in, but its author's token couldn't be had ({type(exc).__name__})" + (
            "; tried again next pass" if again else "; left for its author to validate")
        return
    except Unanswered as exc:
        if "Timeout" in str(exc):  # the server has it and goes on with it
            dev_moved.clear(out, url)
            followup_heads.tried(out, url, head)
            rep.left[url] = f"dev was merged in and validate_patch is running on the new diff ({exc}); asked later"
        else:
            again = dev_moved.failed(out, url, str(exc))
            rep.left[url] = f"dev was merged in, but validate_patch gave no answer ({exc})" + (
                "; tried again next pass" if again else "; left for its author to validate")
        return
    dev_moved.clear(out, url)
    followup_heads.tried(out, url, head)  # the session that merged dev in noted this head too: once is enough
    rep.left[url] = ("dev was merged in and the new diff validated: the merge is asked for next pass"
                     if got.get("passed") else f"dev was merged in, and the new diff didn't pass validate_patch "
                     f"(left for its author): {'; '.join(map(str, got.get('failure_summary') or []))[:300] or 'no reason given'}")


def _validate_followup(rep: pr_scanner.Pass, item: dict[str, Any], since: str, *, ask: Api, out: Path) -> None:
    """Send the PR's diff at its head, which its author's own sessions pushed, to validate_patch once as that author,
    where the author's run validated the diff at *since*, the head they started on (:mod:`auditor.followup_heads`).
    While the author is suspended nothing is sent and no try is counted."""
    from auditor import merge_trust

    url, head, repo = item["url"], str(item.get("head") or ""), item["repo"]
    author = parse_agent(str(item["author"]))

    def again(error: str) -> str:
        return "; tried again next pass" if followup_heads.failed(out, url, head, error) else "; left for a person"

    slug = merge_trust.github_slug(repo)
    if not slug:
        followup_heads.tried(out, url, head)
        rep.left[url] = "its author's session pushed to it, but it can't be validated here (no GitHub mirror)"
        return
    if halted := suspension.covering(repo, "", author, output_dir=out):  # the server would refuse it with a 423
        rep.left[url] = (f"what its author's session pushed waits: autonomy is suspended for {author} "
                         f"({halted['id']}): {halted['reason']}")[:500]
        return
    try:
        packs = merge_trust.author_packs(out, repo, gh_compare(slug, since)[1], author)
        base, new = gh_compare(slug, head)
    except (Unanswered, merge_trust.DiffError) as exc:
        rep.left[url] = f"its author's session pushed to it, but GitHub's diff couldn't be read ({exc}){again(str(exc))}"
        return
    if not (packs and new.strip()):
        followup_heads.tried(out, url, head)
        rep.left[url] = (f"its author's session pushed to it, but no passing run of {author} covers the diff that "
                         "session started on, so the new one isn't validated as its author")
        return
    body = {"repo": repo, "patch": new, "base_ref": base, "agent": author, "replay": True,
            **({"pack_id": packs[0]} if len(packs) == 1 else {"pack_ids": packs})}
    try:
        got = ask("POST", "/audit/validate_patch", body, author)
    except (OSError, ValueError, yaml.YAMLError, agent_tokens.TokenRefused) as exc:  # the author's token: unsent
        rep.left[url] = (f"its author's session pushed to it, but its author's token couldn't be had "
                         f"({type(exc).__name__}){again(type(exc).__name__)}")
        return
    except Unanswered as exc:
        if "Timeout" in str(exc):  # the server has it and goes on with it
            followup_heads.tried(out, url, head)
            rep.left[url] = f"validate_patch is running on what its author's session pushed ({exc}); asked later"
        elif str(exc).endswith("answered 429"):  # every slot is taken: says nothing of the PR, so no try is counted
            rep.left[url] = "what its author's session pushed waits for a free validation slot; tried again next pass"
        else:
            rep.left[url] = f"validate_patch gave no answer on what its author's session pushed ({exc}){again(str(exc))}"
        return
    followup_heads.tried(out, url, head)
    rep.left[url] = ("what its author's session pushed is validated: the merge is asked for next pass"
                     if got.get("passed") else "what its author's session pushed didn't pass validate_patch: "
                     f"{'; '.join(map(str, got.get('failure_summary') or []))[:300] or 'no reason given'}")


def _one(rep: pr_scanner.Pass, item: dict[str, Any], *, ask: Api, out: Path, dry_run: bool) -> bool:
    """Ask about one PR, and for its merge where the server says it would. Whether that moved the repo's dev, or may
    have (a dry run: would have)."""
    url, repo, number = item["url"], item["repo"], int(item["number"])
    author = parse_agent(str(item["author"]))
    if refused := dev_moved.due(out, url, str(item.get("head") or "")):
        if not dry_run:
            _revalidate(rep, item, refused, ask=ask, out=out)
        else:
            rep.left[url] = "its head moved since dev moved next to it: would validate the new diff"
        return False
    if author and (since := followup_heads.due(out, url, str(item.get("head") or ""), author)):
        if not dry_run:
            _validate_followup(rep, item, since, ask=ask, out=out)
        else:
            rep.left[url] = "its author's session pushed to it: would validate the new diff"
        return False
    route = ask("GET", "/audit/autonomy/decide?" + urllib.parse.urlencode({"repo": repo, "pr": number}), None,
                "").get("route")
    if not isinstance(route, dict) or route.get("would_merge") is not True:
        rep.left[url] = _why(route if isinstance(route, dict) else {})
        return False
    if not credited(author, route):
        rep.left[url] = f"the server credits {route.get('agent') or 'no agent'} with it, not its author {author}"
        return False
    if dry_run:
        rep.todo.append(url)
        return True
    try:
        lease = pr_lease.claim(out, url, author)
    except pr_lease.Held:
        rep.leased.append(url)
        return False
    except (OSError, ValueError) as exc:  # the merge isn't asked for, so the repo's other PRs don't wait on it
        raise Unleased(f"{NO_LEASE}: {type(exc).__name__}: {exc}") from exc
    rep.todo.append(url)  # from here the merge may have gone through, whatever fails next
    try:
        got = ask("POST", "/audit/autonomy/merge", {"repo": repo, "pr": number}, author)
    finally:
        try:
            pr_lease.release(out, url, author, lease["token"])
        except (OSError, ValueError) as exc:  # it ends by itself; the server's answer must not be lost to it
            logger.warning("merge_bot: could not release the lease on %s: %s", url, exc)
    if got.get("merged") is True:
        rep.merged.append(url)
        dev_moved.clear(out, url)
        return True
    if got.get("outcome") == "queued":  # the landing queue merges it, once it is tested on dev
        rep.left[url] = "; ".join(map(str, got.get("reasons") or ["handed to the landing queue"]))[:500]
        return False
    rep.left[url] = _why(got)
    if code := next((c for c in got.get("codes") or [] if c in dev_moved.CODES), ""):
        dev_moved.mark(out, url, str(got.get("head") or item.get("head") or ""), code)
        rep.left[url] += "; handed to the conflict bot to merge dev in"
    if "dev_red" in (got.get("codes") or []) and (m := _PR_URL.match(url)) and rerun_dev(
            m.group(1), {str(k): str(v) for k, v in (got.get("red_on_dev") or {}).items()}):
        rep.left[url] += "; the failed run on dev was started again, once"
    return got.get("outcome") != "refused"  # "error": the route doesn't know whether it merged


def halted(out: Path, who: pr_scanner.Bot, now: datetime) -> str:
    """Why this bot asks for no merge at all now, or ``""``."""
    if not who.enabled:
        return f"{who.name} is off (runtime.enabled in config/agents.yaml)"
    if sus := suspension.covering(output_dir=out):
        return f"autonomy suspended ({sus['id']}): {sus['reason']}"
    st = standing_agents.state(standing_agents.get(who.agent_id), out, now=now)
    return f"standing agent {who.agent_id} is {st.status}: {st.why}" if st.status in ("stopped", "ended", "expired", "waiting") else ""


def asks_for(author: str, url: str, followed: Collection[str]) -> bool:
    """Whether the merge of the PR *author* opened is this bot's to ask for: one the loop follows, by an agent this
    host launches. An interactive agent asks for its own."""
    return url in followed and parse_agent(author).partition(":")[0] in HOSTED


def credited(author: str, route: Mapping[str, Any]) -> bool:
    """Whether the server credits the PR to its *author*, the only agent this bot may ask as."""
    return bool(who := parse_agent(author)) and parse_agent(str(route.get("agent") or "")) == who


def run(output_dir: str | Path, who: pr_scanner.Bot, *, ask: Api, dry_run: bool = False,
        view: Callable[[str], dict[str, Any]] | None = None, now: datetime | None = None,
        files_fn: FilesFn | None = None, max_per_repo: int = MAX_DISJOINT_MERGES_PER_REPO) -> pr_scanner.Pass:
    """One pass. *ask* is :func:`api`; *view*, *now*, *files_fn* and *max_per_repo* are for tests/tuning."""
    if max_per_repo < 1:
        raise ValueError(f"max_per_repo must be >= 1, got {max_per_repo}")
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    rep = pr_scanner.Pass(started_at=now.isoformat(timespec="seconds"), bot=who.name)
    failed = ""
    try:
        failed = _run(out, rep, who, ask=ask, dry_run=dry_run, view=view, now=now,
                      files_fn=files_fn, max_per_repo=max_per_repo)
    except Exception as exc:
        logger.exception("%s: the pass failed", who.name)
        failed = rep.stopped = f"{type(exc).__name__}: {exc}"[:500]
        raise
    finally:
        rep.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
        if not dry_run:
            pr_scanner.write_status(out, rep)
            if failed or not _still_unanswered(rep):
                pr_scanner.record_pass(out, rep, who, now=now, failed=failed)
    return rep


def _still_unanswered(rep: pr_scanner.Pass) -> bool:
    """Whether the pass asked nothing because PRs it got nowhere with last time wait for their next ask. It says
    nothing about the server, so it isn't recorded: a quiet run would break the run of failures that stops the bot."""
    return (not rep.stopped and rep.started_at not in rep.asked.values()
            and any(why.startswith((NO_ANSWER, NO_LEASE)) for why in rep.left.values()))


def _run(out: Path, rep: pr_scanner.Pass, who: pr_scanner.Bot, *, ask: Api, dry_run: bool,
         view: Callable[[str], dict[str, Any]] | None, now: datetime,
         files_fn: FilesFn | None = None, max_per_repo: int = MAX_DISJOINT_MERGES_PER_REPO) -> str:
    """The pass; why it counts as failed, or ``""``."""
    began = time.monotonic()
    before = _before(out)
    rep.asked = dict(before.get("asked") or {})  # kept through a pass that stops early
    if why := halted(out, who, now):
        rep.stopped = why
        return ""
    if not dry_run:
        rep.requested_by = pr_scanner.take_request(out, who.name)

    followed = pack_loop._load_prs(out)
    if not dry_run:
        followup_heads.prune(out, {u for u, p in followed.items() if p.get("state") not in ("merged", "closed")})
    green = unblock.selection(out, view=view, now=now, states=(who.state,), with_head=True)
    rep.looked_at = len(green)
    rep.asked = {i["url"]: rep.asked[i["url"]] for i in green if i["url"] in rep.asked}
    said = before.get("left") or {}
    get_files = files_fn or gh_pr_files

    def _safe_files(pr_url: str) -> set[str] | None:
        try:
            return get_files(pr_url)
        except Exception as exc:
            logger.warning("%s: changed files for %s failed: %s", who.name, pr_url, exc, exc_info=True)
            return None

    merged_count: dict[str, int] = {}
    touched_files: dict[str, set[str]] = {}
    repo_halted: set[str] = set()
    errors: dict[str, str] = {}
    unleased: list[str] = []
    asked = 0
    # the longest unasked first: a slow server's pass ends before its last PRs, which the next pass then starts with
    for item in sorted(green, key=lambda i: str(rep.asked.get(i["url"]) or "")):
        url, repo = item["url"], item["repo"]
        if item.get("lease"):
            rep.leased.append(url)
            continue
        if not asks_for(str(item["author"]), url, followed):
            rep.left[url] = f"{item['author']} opened it interactively, and asks for its merge itself"
            continue
        if repo in repo_halted:
            rep.later[url] = f"dev of {repo} just moved (changed files unknown or merge uncertain)"
            continue
        if merged_count.get(repo, 0) >= max_per_repo:
            rep.later[url] = f"reached {max_per_repo} disjoint merges for {repo} this pass"
            continue
        if not rep.requested_by and _recently(rep.asked.get(url), who, now):
            rep.left[url] = str(said.get(url) or "asked a short while ago; the server is asked again later")
            continue
        if time.monotonic() - began > START_WITHIN_S:
            rep.later[url] = "this pass has run too long to ask about it: the next pass does"
            continue

        cand_files: set[str] | None = None
        if merged_count.get(repo, 0) > 0:
            cand_files = _safe_files(url)
            if not cand_files:
                rep.later[url] = "changed files unknown; waits for next pass"
                continue
            if cand_files & touched_files.get(repo, set()):
                rep.later[url] = "overlaps a PR merged earlier in this pass"
                continue

        asked += 1
        if not dry_run:
            rep.asked[url] = rep.started_at
        try:
            may_have_moved = _one(rep, item, ask=ask, out=out, dry_run=dry_run)
        except Unleased as exc:
            may_have_moved = False
            rep.left[url] = errors[url] = str(exc)[:300]
            unleased.append(url)
            logger.warning("%s: %s: %s", who.name, url, exc)
        except (Unanswered, OSError, ValueError, yaml.YAMLError, agent_tokens.TokenRefused) as exc:
            may_have_moved = url in rep.todo  # the merge was asked for, and may have gone through
            rep.left[url] = f"{NO_ANSWER}: {exc}"[:300]
            errors[url] = rep.left[url]
            logger.warning("%s: %s: %s", who.name, url, exc)
        if may_have_moved:
            merged_count[repo] = merged_count.get(repo, 0) + 1
            uncertain = url in errors or (not dry_run and url not in rep.merged)
            if uncertain:
                repo_halted.add(repo)
            elif merged_count[repo] < max_per_repo:
                merged_files = cand_files if cand_files is not None else _safe_files(url)
                if not merged_files:
                    logger.warning("%s: changed files for %s unavailable; halting %s for this pass",
                                   who.name, url, repo)
                    repo_halted.add(repo)
                else:
                    touched_files.setdefault(repo, set()).update(merged_files)
    if errors and len(errors) == asked:
        return f"all {asked} PR(s) asked about got no answer: {list(errors.values())[-1]}"[:500]
    # decide answers without a token, so a token the merge route refuses shows only here
    allowed = [*rep.todo, *unleased]
    if allowed and all(u in errors for u in allowed):
        return f"all {len(allowed)} merge(s) the server allowed failed: {errors[allowed[-1]]}"[:500]
    return ""


def render(rep: pr_scanner.Pass, *, dry_run: bool = False) -> str:
    lines = [f"{rep.bot} {rep.started_at}: {rep.looked_at} green agent PR(s), {len(rep.merged)} merged, "
             f"{len(rep.left)} left, {len(rep.leased)} held"]
    if rep.stopped:
        lines.append(f"  stopped: {rep.stopped}")
    lines += [f"  merged {u}" for u in rep.merged]
    lines += [f"  would ask the route to merge {u}" for u in rep.todo if dry_run]
    lines += [f"  left {u}: {w}" for u, w in rep.left.items()]
    lines += [f"  later {u}: {w}" for u, w in rep.later.items()]
    return "\n".join(lines)
