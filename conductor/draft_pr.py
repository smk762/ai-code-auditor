"""Draft PR remediation via git_ops + gh."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

from auditor.api_models.runs import Severity
from auditor.git_ops import (
    GitError,
    commit_repair,
    create_repair_branch,
    push_repair_branch,
    sanitize_branch_slug,
)
from auditor.textio import LENIENT_TEXT
from auditor.trailers import code_span
from conductor.schemas import CodeReviewSummary, DraftPr

logger = logging.getLogger(__name__)

# gh must never wait on a prompt or a stalled network: the conductor worker runs unattended.
GH_TIMEOUT_S = 120
# Local git in the scratch clone. A lock, or a grandchild holding the pipe, must not stall the worker.
_GIT_TIMEOUT_S = 30
# The clone and its checkout write a whole tree.
_CLONE_TIMEOUT_S = 300
# ``subprocess.run(..., timeout=)`` kills the child and then waits with no timeout. Bound that wait too.
_KILL_WAIT_S = 5


@dataclass(slots=True)
class DraftPrResult:
    draft: DraftPr | None
    branch: str = ""
    error: str = ""


def _gh_available() -> bool:
    try:
        r = subprocess.run(["gh", "--version"], capture_output=True, check=False, timeout=_GIT_TIMEOUT_S,
                           **LENIENT_TEXT)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _git_out(args: list[str], cwd: Path) -> str:
    """git's output, or "" when it refuses. A timeout raises: read as "no such ref", it would send a repair branch to
    another base."""
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, check=False,
                       timeout=_bounded_seconds(_GIT_TIMEOUT_S), **LENIENT_TEXT)
    return r.stdout.strip() if r.returncode == 0 else ""


def _bounded_seconds(default: float) -> float:
    """``AI_AUDIT_DRAFT_GIT_TIMEOUT_S`` overrides *default* (tests, and an operator who must fail faster)."""
    raw = os.environ.get("AI_AUDIT_DRAFT_GIT_TIMEOUT_S", "")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def _run_bounded(args: list[str], *, cwd: str | None = None, check: bool = False,
                 timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run *args*, and if it overruns *timeout* kill it and wait again with a timeout.

    The second wait is what ``subprocess.run(..., timeout=)`` leaves unbounded: a child that
    does not die, or a drain blocked on a grandchild still holding the pipe, would hang the caller
    after the kill just as surely as no timeout at all."""
    if timeout is None:
        timeout = _bounded_seconds(_GIT_TIMEOUT_S)
    proc = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=_bounded_seconds(_KILL_WAIT_S))
        raise
    finally:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, args, output=out, stderr=err)
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def _said(r: subprocess.CompletedProcess[bytes]) -> str:
    return r.stderr.decode("utf-8", "replace").strip()[:300]


def scratch_clone(repo_path: Path, base_branch: str | None) -> Path:
    """A throwaway clone of *repo_path* checked out at the base, for repair work.

    *repo_path* is usually a mirror the scans read, and nothing may be written there (CLAUDE.md):
    a repair branch checked out in it was scanned instead of ``dev``, and its commits blocked the
    sync. The clone borrows objects (``--shared``), starts from the source's ``origin/<base>``
    (else its ``<base>``, else ``HEAD``), and takes over its ``origin`` URLs and committer, so the
    push and ``gh`` behave as in the source. The caller deletes ``result.parent``.
    """
    src = Path(repo_path)
    tmp = Path(tempfile.mkdtemp(prefix="draft-pr-"))
    clone = tmp / (src.name or "repo")
    try:
        r = _run_bounded(["git", "clone", "--quiet", "--shared", "--no-checkout", str(src), str(clone)],
                         timeout=_bounded_seconds(_CLONE_TIMEOUT_S))
        if r.returncode != 0:
            raise GitError(f"clone of {src} failed: {_said(r)}")
        sha = ""
        for ref in ([f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"] if base_branch else []) + ["HEAD"]:
            sha = _git_out(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], src)
            if sha:
                break
        if not sha:
            raise GitError(f"no base commit for {base_branch or 'HEAD'} in {src}")
        name = base_branch if base_branch and not base_branch.startswith("-") else "base"
        for args in (["checkout", "--quiet", "-B", name, sha], ["remote", "remove", "origin"]):
            r = _run_bounded(["git", *args], cwd=str(clone), timeout=_bounded_seconds(_CLONE_TIMEOUT_S))
            if r.returncode != 0:
                raise GitError(f"git {' '.join(args[:2])} in scratch clone failed: {_said(r)}")
        url = _git_out(["config", "--get", "remote.origin.url"], src)
        if url:
            _run_bounded(["git", "remote", "add", "origin", url], cwd=str(clone), check=True)
            push_url = _git_out(["config", "--get", "remote.origin.pushurl"], src)
            if push_url:
                _run_bounded(["git", "config", "remote.origin.pushurl", push_url], cwd=str(clone), check=True)
        for key in ("user.name", "user.email"):
            if val := _git_out(["config", "--local", "--get", key], src):
                _run_bounded(["git", "config", key, val], cwd=str(clone), check=True)
        return clone
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def shorten(text: str, limit: int) -> str:
    """*text* in at most *limit* characters, cut at a word and marked with "…" when it had to be cut."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut[limit // 2:]:
        cut = cut[: cut.rindex(" ")]
    return cut.rstrip(" ,;:-") + "…"


# GitHub allows 256; past ~100 a title stops reading as one in lists.
PR_TITLE_CHARS = 100


def create_draft_pr(
    repo_path: Path,
    *,
    repo_name: str,
    title: str,
    body: str,
    slug: str,
    severity: str = "MEDIUM",
    action: str = "review",
    base_branch: str | None = None,
    dry_run: bool = False,
    draft: bool = True,
    agent: str = "",
) -> DraftPrResult:
    """Create repair branch, notes commit, push, open draft PR: all in a throwaway clone of
    *repo_path* (``scratch_clone``), which is never itself branched, committed to or checked out.
    ``draft=False`` opens it ready for review: only where trust-gated autonomy allows (#61).
    *agent* goes on the commit as an ``Agent:`` trailer, so the PR counts towards that agent's scope."""
    if dry_run:
        return DraftPrResult(
            draft=DraftPr(
                url=f"https://example.invalid/{repo_name}/pull/0",
                title=title,
                severity=severity,
                repo=repo_name,
                action=action,  # type: ignore[arg-type]
            ),
            branch=f"repair/{sanitize_branch_slug(slug)}",
        )

    try:
        work = scratch_clone(repo_path, base_branch)
    except (GitError, OSError, subprocess.SubprocessError) as exc:
        return DraftPrResult(draft=None, error=f"scratch clone failed: {exc}")
    try:
        return _draft_pr_in(work, repo_name=repo_name, title=title, body=body, slug=slug,
                            severity=severity, action=action, base_branch=base_branch, draft=draft,
                            agent=agent)
    finally:
        shutil.rmtree(work.parent, ignore_errors=True)


def _draft_pr_in(
    repo_path: Path,
    *,
    repo_name: str,
    title: str,
    body: str,
    slug: str,
    severity: str,
    action: str,
    base_branch: str | None,
    draft: bool = True,
    agent: str = "",
) -> DraftPrResult:
    """The draft PR flow inside *repo_path*, a scratch clone already at the base.

    ``gh`` is checked before anything is pushed, and a pushed branch whose PR could not be
    opened is deleted again, so a failed run leaves no orphan branch on the remote."""
    if not _gh_available():
        return DraftPrResult(draft=None, error="gh CLI not available")
    from auditor import secret_screen

    # leaves the host: the intent note, the commit and the PR all carry it (#759 task 3)
    try:
        title = secret_screen.redact(title, where=f"draft PR {slug} title")
        body = secret_screen.redact(body, where=f"draft PR {slug} body")
    except secret_screen.ScreenUnavailable as exc:  # fails closed, as a result like every other failure here
        return DraftPrResult(draft=None, error=f"secret screen unavailable: {exc}")
    try:
        br = create_repair_branch(repo_path, slug)
    except GitError as exc:
        return DraftPrResult(draft=None, error=str(exc))

    # Namespaced notes path, so a repo's own intent.md is never overwritten.
    intent_rel = f".audit/{sanitize_branch_slug(slug) or 'repair'}/intent.md"
    intent = repo_path / intent_rel
    try:
        intent.parent.mkdir(parents=True, exist_ok=True)
        intent.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        message = shorten(title, PR_TITLE_CHARS) + (f"\n\nAgent: {agent}" if agent else "")
        commit_repair(repo_path, message=message, paths=[intent_rel])
        push = push_repair_branch(repo_path, branch=br.branch)
    except (GitError, OSError, TypeError, ValueError) as exc:
        return DraftPrResult(draft=None, branch=br.branch, error=str(exc))

    if not push.pushed:
        # gh pr create --head would fail on a branch the remote doesn't have; report why.
        reason = push.skipped_reason or "push did not happen"
        logger.warning("push skipped: %s", reason)
        return DraftPrResult(draft=None, branch=br.branch, error=f"push skipped: {reason}")

    url = ""
    try:
        r = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                *(["--draft"] if draft else []),
                "--title",
                shorten(title, PR_TITLE_CHARS),
                "--body",
                body[:MAX_PR_BODY],
                "--head",
                br.branch,
                *(["--base", base_branch] if base_branch else []),
            ],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=GH_TIMEOUT_S,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
    except subprocess.TimeoutExpired:
        # A slow CLI is not "no PR": the create may have landed, and deleting the branch would close it.
        url = _open_pr_url(repo_path, br.branch)
        error = "" if url else f"gh pr create timed out after {GH_TIMEOUT_S}s"
    except OSError as exc:
        # gh can vanish after _gh_available() (removed, or PATH changed). The create never started,
        # so set error and take the delete path: otherwise the pushed branch is left on the remote.
        error = f"gh pr create failed: {exc}"[:500]
    else:
        lines = (r.stdout or "").strip().splitlines()
        url = lines[-1].strip() if lines else ""
        if r.returncode != 0:
            logger.warning("gh pr create failed: %s", (r.stderr or "")[:500])
            error = (r.stderr or "gh pr create failed")[:500]
        elif not url:
            error = "gh pr create printed no PR URL"
        else:
            error = ""
    if error:
        _delete_pushed_branch(repo_path, push.remote, br.branch)
        return DraftPrResult(draft=None, branch=br.branch, error=error)

    return DraftPrResult(
        draft=DraftPr(
            url=url,
            title=title,
            severity=severity,
            repo=repo_name,
            action=action,  # type: ignore[arg-type]
        ),
        branch=br.branch,
    )


def _open_pr_url(repo_path: Path, branch: str) -> str:
    """The URL of an open PR whose head is *branch*, or "" when there isn't one or gh can't say."""
    try:
        r = subprocess.run(
            ["gh", "pr", "list", "--head", branch, "--json", "url", "--jq", ".[0].url"],
            cwd=str(repo_path), capture_output=True, encoding="utf-8", errors="replace", check=False,
            timeout=GH_TIMEOUT_S, env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    if r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def _delete_pushed_branch(repo_path: Path, remote: str, branch: str) -> None:
    """Best effort: delete *branch* on *remote* again, only while it still points at the commit
    this run pushed (``--force-with-lease``), so a branch someone else moved is left alone."""
    try:
        sha = _git_out(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo_path)
        if not sha:
            return
        r = subprocess.run(
            ["git", "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{sha}", "--", remote,
             f":refs/heads/{branch}"],
            cwd=str(repo_path), capture_output=True, text=True, check=False, timeout=GH_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError) as exc:
        # It runs after a failed `gh pr create`: raising here would hide that error from the caller.
        logger.warning("could not delete orphan branch %s on %s: %s", branch, remote, exc)
        return
    if r.returncode != 0:
        logger.warning("could not delete orphan branch %s on %s: %s", branch, remote, (r.stderr or "")[:300])


def fetch_pr_diff(url: str, repo_path: str | Path) -> str:
    """The PR's unified diff from ``gh pr diff``, or '' when gh is missing, fails or times out. Read-only:
    nothing is written to *repo_path*, which only gives gh a repo context."""
    cwd = str(repo_path) if repo_path and Path(repo_path).is_dir() else None
    try:
        # A diff can hold any bytes (a binary or Latin-1 file): decoded leniently, never a decode error.
        r = subprocess.run(["gh", "pr", "diff", url], cwd=cwd, capture_output=True, check=False, **LENIENT_TEXT,
                           timeout=GH_TIMEOUT_S, env={**os.environ, "GH_PROMPT_DISABLED": "1"})
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("gh pr diff %s failed: %s", url, exc)
        return ""
    if r.returncode != 0:
        logger.warning("gh pr diff %s failed: %s", url, (r.stderr or "")[:300])
        return ""
    return r.stdout or ""


def annotate_pr_review(draft: DraftPr, review: CodeReviewSummary) -> DraftPr:
    draft.code_review = review
    if review.status == "clean":
        draft.action = "merge_ready"
    elif review.status in ("escalate", "review_skipped_time_budget"):
        draft.action = "blocked"
    else:
        draft.action = "review"
    return draft


# A host path that survived the repo-root rewrite (another mirror, a home dir): only its file name is kept.
_HOST_PATH_RE = re.compile(r"(?<![\w/.~-])(?:/home/[^/\s]+|/Users/[^/\s]+|/root(?![\w.-]))(?:/[^\s\"'`<>()\[\]{},;]*)?")
# Field values are cut before serialising (never the JSON itself), so the block stays whole and the body
# under the 4000 characters `gh pr create` is given: each limit is tried until the JSON fits.
_FIELD_CHAR_LIMITS = (600, 200, 60)
# Fields that say what the finding is and whether it holds keep this much at every limit: a cut
# missing_evidence dropped the worker's own "downgrade to LOW if ..." from argus-cull#154.
_KEEP_LONG = frozenset({"title", "missing_evidence"})
_KEEP_LONG_CHARS = 1500
_MAX_FINDING_JSON = 3000
_MAX_LIST_ITEMS = 20
# What `gh pr create` is given; the worker summary is the part that gives way.
MAX_PR_BODY = 4000
_MAX_OTHER_FINDINGS = 5


def _redact(text: str, repo_path: str = "", root_as: str = ".") -> str:
    """*text* with nothing about the machine that scanned it (#128): the repo root dropped wherever it
    appears (the root itself becomes *root_as*), any other home-directory path cut to its file name, and the
    audit API's base URL removed."""
    root = (repo_path or "").rstrip("/")
    if root:
        text = text.replace(root + "/", "")
        text = re.sub(re.escape(root) + r"(?![\w.-])", root_as, text)
    base = os.getenv("AI_AUDIT_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if base:
        text = text.replace(base, "<audit API>")
    return _HOST_PATH_RE.sub(lambda m: Path(m.group(0)).name or "<home>", text)


def _public_value(key: str, value: Any, repo_path: str, limit: int) -> Any:
    if isinstance(value, str):
        if value.startswith("/") and key in ("file", "file_path", "path") and not (
            repo_path and value.startswith(repo_path.rstrip("/") + "/")
        ):
            value = Path(value).name  # an absolute path outside the repo: keep only the file name
        value = _redact(value, repo_path)
        if key in _KEEP_LONG:
            limit = max(limit, _KEEP_LONG_CHARS)
        return value if len(value) <= limit else value[:limit] + "…"
    if isinstance(value, dict):
        return {k: _public_value(str(k), v, repo_path, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public_value(key, v, repo_path, limit) for v in list(value)[:_MAX_LIST_ITEMS]]
    return value


def _public_finding(
    finding: dict[str, Any], repo_path: str = "", limit: int = _FIELD_CHAR_LIMITS[0]
) -> dict[str, Any]:
    """*finding* fit for a public PR body: host paths made repo-relative wherever they appear (free text,
    nested lists and dicts too), so the body names files the way the repo does and says nothing about the
    machine that scanned it (#128). Long strings are cut here, before serialising."""
    return {k: _public_value(str(k), v, repo_path, limit) for k, v in finding.items()}


def _no_mentions(text: str) -> str:
    """*text* with a zero-width space after each "@", so GitHub notifies nobody the model or the scanned repo named."""
    return text.replace("@", "@\u200b")


def _fence(text: str) -> str:
    """A backtick fence longer than any backtick run in *text*, so the text can't close it early."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def finding_to_pr_body(
    finding: dict[str, Any],
    worker_summary: str,
    *,
    pack_id: str = "",
    repo_path: str = "",
    others: list[dict[str, Any]] | None = None,
) -> str:
    """The draft PR body. It is public: packs are named by id and never linked, because the audit
    API's base URL is a private host (#128). The worker's summary is free text, so it gets the same
    redaction as the finding, and its mentions are defused. *others* are the same worker's other findings,
    listed one line each so the PR doesn't hide them. The whole body fits :data:`MAX_PR_BODY`: the summary is shortened to make
    room, never the finding."""
    pack_lines = ""
    if pack_id:
        pack_lines = (
            "\n### Agent work pack\n"
            f"- id: `{pack_id}` (look it up in the audit API's pack list)\n"
        )
    for limit in _FIELD_CHAR_LIMITS:
        payload = json.dumps(_public_finding(finding, repo_path, limit), indent=2)
        if len(payload) <= _MAX_FINDING_JSON:
            break
    fence = _fence(payload)
    other_lines = ""
    rest = [f for f in (others or []) if isinstance(f, dict)]
    if rest:
        items = []
        for f in rest[:_MAX_OTHER_FINDINGS]:
            where = _redact(str(f.get("file") or f.get("file_path") or ""), repo_path)
            where = Path(where).name if where.startswith("/") else where
            line = f":{f['line']}" if isinstance(f.get("line"), int) and f.get("line") else ""
            title = shorten(_redact(str(f.get("title") or f.get("symbol") or "finding"), repo_path), 140)
            # repo text, so code spans it can't leave (trailers.code_span, #311)
            severity = str(f.get("severity") or "").strip().upper()
            items.append(" ".join(x for x in (f"- [{severity if severity in get_args(Severity) else '?'}]",
                                              code_span(where + line, 160, table=False),
                                              code_span(title, 140, table=False)) if x))
        more = len(rest) - _MAX_OTHER_FINDINGS
        if more > 0:
            items.append(f"- and {more} more in the pack list")
        # Model text: no mentions or links may fire from it, so it reads as code-ish plain text.
        other_lines = "\n### Other findings in this pass (no PR)\n" + _no_mentions("\n".join(items)) + "\n"
    from auditor import github_schema

    header = github_schema.render_pr_header(
        github_schema.PrDocument(
            summary="",
            kind="pack-fix",
            draft=True,
            draft_reasons=("sensitive",),
            waiting_on=("human-review",),
            waiting_detail="Night conductor draft remediation — human review required before merge",
            sensitive=("touches-security",),
            evidence="none yet",
            origin="conductor",
        )
    )
    head = f"{header}\n\n## Summary\n\n"
    tail = (
        "\n\n### Finding\n"
        f"{fence}json\n{payload}\n{fence}\n"
        f"{other_lines}"
        f"{pack_lines}\n"
        "Draft PR — do not auto-merge.\n"
    )
    summary = _no_mentions(_redact(worker_summary or "", repo_path, root_as="the repo"))
    room = max(0, MAX_PR_BODY - len(head) - len(tail))
    if len(summary) > room:
        summary = summary[: max(0, room - 1)].rstrip() + "…" if room else ""
    return head + summary + tail


