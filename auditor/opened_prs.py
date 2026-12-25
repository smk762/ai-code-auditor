"""Who opened a PR (#1022): an append-only record, information only.

An agent calls ``POST /audit/prs/opened`` with its own token once the PR is open. The server takes the agent
from that token, checks on the forge that the PR exists and is open against ``dev``, and appends one record:
agent, repo, PR, the head sha at that moment, the time, and whether a pack backs the PR (a ``Pack:`` trailer
or a pr-summary pack id on the forge). A later call for the same PR, from the same agent or another, keeps
the first record and appends an attempt. Nothing is rewritten.

Merge trust, decide, the merge route and grants do not read this file. A pack backing the PR here is what the
PR showed on the forge, not a credit.

The labels put on at registration (``pr_labeller.label_pr``) are worked out from the same read of the PR
(:class:`PrReads`), so GitHub is asked once for both. The status card after them reads the PR again.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

LOG_NAME = "prs_opened.jsonl"
BASE = "dev"
LIST_LIMIT = 200
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")
_SHA = re.compile(r"^[0-9a-f]{40}\Z")
_RECORD_KEYS = ("at", "agent", "repo", "pr", "head", "pack_backed")


class Unavailable(Exception):
    """The forge could not be read. Nothing is recorded."""


class PrReads:
    """One PR's GitHub reads, started together, each outcome kept apart: a method waits for the reads it needs and
    raises only their errors, so a diff GitHub refuses can't stop a registration. *diff* False leaves out the diff and
    the file list, which only the labels need."""

    def __init__(self, hub: Any, slug: str, number: int, *, diff: bool) -> None:
        self._where = f"{slug}#{number}"
        path = f"/repos/{slug}/pulls/{int(number)}"
        ex = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gh-opened")
        self._meta = ex.submit(hub._call, "GET", path)
        self._commits = ex.submit(hub._pr_commits, slug, number)
        self._diff = ex.submit(hub._call, "GET", path, accept="application/vnd.github.diff") if diff else None
        self._files = ex.submit(hub._pr_files, slug, number) if diff else None
        ex.shutdown(wait=False)  # an answer that is ready doesn't wait for a slower read

    def meta(self) -> dict[str, Any]:
        """The PR's metadata. Raises LookupError on 404, Unavailable otherwise."""
        meta = self._registered(self._meta)
        if not isinstance(meta, dict):
            raise Unavailable("GitHub returned no pull request")
        return meta

    def messages(self) -> list[str]:
        """The commit messages; none at ``PR_COMMITS_CAP``, where GitHub lists no more: ``pack_backed`` then rests on
        the body."""
        if isinstance(cut := self._commits.exception(), RuntimeError):
            logger.info("opened PR %s: commits not read: %s", self._where, cut)
            return []
        return _messages(self._registered(self._commits))

    def _registered(self, read: Future[Any]) -> Any:
        import urllib.error

        try:
            return read.result()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise LookupError(f"no pull request {self._where}") from exc
            raise Unavailable(f"GitHub HTTP {exc.code}") from exc
        except Exception as exc:
            raise Unavailable(f"GitHub: {type(exc).__name__}") from exc

    @property
    def has_diff(self) -> bool:
        return self._diff is not None

    def labels(self) -> list[str] | None:
        """The label names in the metadata; None when it lists none of its own, which is unknown, not "no labels"."""
        got = self.meta().get("labels")
        return [str(x.get("name") or "") for x in got if isinstance(x, dict)] if isinstance(got, list) else None

    def pull(self, repo: str, number: int) -> dict[str, Any]:
        """The PR as ``GitHubHub.pull`` returns it (a test holds the two equal), for ``label_pr``'s *fetch*. As
        ``merge_trust.fetch_pr``, any failed read is PrUnavailable: labels are never judged on part of a PR."""
        from auditor.merge_trust import PrUnavailable

        if self._diff is None or self._files is None:
            raise PrUnavailable("the PR's diff was not read")
        try:
            meta, commits = self._meta.result() or {}, self._commits.result()
            diff, files = self._diff.result(), self._files.result()
        except Exception as exc:
            raise PrUnavailable(f"GitHub: {type(exc).__name__}: {exc}"[:300]) from exc
        return {"title": str(meta.get("title") or ""), "draft": bool(meta.get("draft")),
                "state": str(meta.get("state") or ""), "head": _part(meta, "head", "sha"),
                "node_id": str(meta.get("node_id") or ""), "body": str(meta.get("body") or ""),
                "author": _part(meta, "user", "login"), "head_ref": _part(meta, "head", "ref"),
                "labels": self.labels() or [], "messages": _messages(commits), "diff": str(diff or ""), "files": files}


def _messages(commits: Sequence[Any]) -> list[str]:
    return [str((c.get("commit") or {}).get("message") or "") for c in commits if isinstance(c, dict)]


@dataclass(frozen=True)
class ForgePr:
    """What the forge said about one open PR into ``dev``. ``reads`` is the read it came from."""

    head: str
    pack_backed: bool
    reads: PrReads | None = field(default=None, compare=False, repr=False)


def check_repo(repo: str) -> str:
    """*repo* as a scanned-repo name, or ValueError. A quote or a slash cannot reach a curl or a path."""
    repo = (repo or "").strip()
    if not _REPO.match(repo):
        raise ValueError("repo must be a name like ai-code-auditor")
    return repo


def _part(meta: Mapping[str, Any], key: str, child: str) -> str:
    raw = meta.get(key)
    if isinstance(raw, Mapping):
        return str(raw.get(child) or "")
    return str(raw or "")


def judge(meta: Mapping[str, Any], messages: Sequence[str]) -> ForgePr:
    """The head and whether a pack backs the PR, when it is open against ``dev``.

    A ``Pack:`` trailer or a pr-summary pack id on the forge sets ``pack_backed``. An ``Agent:`` trailer is
    ignored: the agent is the token that registers, never the PR text. Raises ValueError otherwise."""
    from auditor import pre_merge_review, trailers

    state = str(meta.get("state") or "")
    base = _part(meta, "base", "ref")
    head = _part(meta, "head", "sha")
    if state != "open":
        raise ValueError(f"the PR is {state or 'not open'}")
    if base != BASE:
        raise ValueError(f"the PR is based on {base or 'an unknown branch'}, not {BASE}")
    if not _SHA.match(head):
        raise ValueError("the PR has no head commit")
    body = str(meta.get("body") or "")
    backed = pre_merge_review.is_pack_pr(body) or any(trailers.pack_ids(m) for m in messages)
    return ForgePr(head=head, pack_backed=backed)


def lookup(repo: str, number: int) -> ForgePr:
    """Read PR *number* of *repo* from the forge. LookupError when the repo or the PR is unknown, ValueError when it
    isn't open against ``dev``, Unavailable otherwise. With PR labels on, the labels' reads start here too."""
    from auditor.awaiting_evidence import GitHubHub
    from auditor.github_auth import github_token
    from auditor.merge_trust import github_slug
    from auditor.pr_labels import enabled

    repo = check_repo(repo)
    slug = github_slug(repo)
    if not slug:
        raise LookupError(f"{repo} has no GitHub mirror")
    token = github_token()
    if not token:
        raise Unavailable("the API has no GitHub token (GITHUB_TOKEN / GH_TOKEN)")
    try:
        reads = PrReads(GitHubHub(token), slug, number, diff=enabled())
    except RuntimeError as exc:  # no thread to read it with: nothing was read, so nothing is recorded
        raise Unavailable(f"GitHub: {type(exc).__name__}") from exc
    meta = reads.meta()
    judge(meta, ())  # a closed PR or a wrong base is refused as that, whatever became of the other reads
    return replace(judge(meta, reads.messages()), reads=reads)


def path(output_dir: str | Path) -> Path:
    return Path(output_dir) / LOG_NAME


def _read(file: Path) -> list[dict[str, Any]]:
    lines = read_text_lenient(file, default="").splitlines()
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _kept(row: dict[str, Any]) -> dict[str, Any] | None:
    """A record line as the page and the usage count show it, or None when it is not one."""
    if row.get("kind") != "record" or not isinstance(row.get("pr"), int):
        return None
    head = str(row.get("head") or "")
    agent, repo, at = (str(row.get(k) or "") for k in ("agent", "repo", "at"))
    if not (agent and repo and at and _SHA.match(head)):
        return None
    return {"at": at, "agent": agent, "repo": repo, "pr": row["pr"], "head": head,
            "pack_backed": row.get("pack_backed") is True}


@contextmanager
def _locked(file: Path) -> Iterator[None]:
    file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(file.with_name(file.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _append(file: Path, row: dict[str, Any]) -> None:
    """Append *row* as a line of its own: a torn last line (a crash mid-write) is closed first, so it can't swallow
    this one."""
    with file.open("ab") as fh:
        if fh.tell():
            with file.open("rb") as rd:
                rd.seek(-1, os.SEEK_END)
                torn = rd.read(1) != b"\n"
            if torn:
                fh.write(b"\n")
        fh.write((json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
        fh.flush()


def register(output_dir: str | Path, *, agent: str, repo: str, pr: int, head: str, pack_backed: bool,
             request: str = "", now: datetime | None = None) -> dict[str, Any]:
    """Append the first record for *repo* *pr*, or an attempt when one already stands.

    The first line is never rewritten. *agent* is the token's agent; this function has no other source for it."""
    repo = check_repo(repo)
    if not agent or "/" in agent or len(agent) > 80:
        raise ValueError("agent must be the token's agent")
    if not isinstance(pr, int) or not 1 <= pr <= 100_000_000:
        raise ValueError("pr must be a pull request number")
    if not _SHA.match(head):
        raise ValueError("head must be the PR's commit sha")
    at = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")
    file = path(output_dir)
    with _locked(file):
        first = next((row for row in _read(file) if row.get("kind") == "record"
                      and row.get("repo") == repo and row.get("pr") == pr), None)
        if first is None:
            _append(file, {"kind": "record", "at": at, "agent": agent, "repo": repo, "pr": pr, "head": head,
                           "pack_backed": bool(pack_backed), "request": request})
            return {"recorded": True, "agent": agent, "repo": repo, "pr": pr, "head": head,
                    "pack_backed": bool(pack_backed), "at": at, "attempt_logged": False,
                    "note": ""}
        _append(file, {"kind": "attempt", "at": at, "agent": agent, "repo": repo, "pr": pr, "head": head,
                       "pack_backed": bool(pack_backed), "request": request, "kept": False,
                       "first_agent": str(first.get("agent") or ""), "first_at": str(first.get("at") or "")})
    return {"recorded": False, "agent": str(first.get("agent") or ""), "repo": repo, "pr": pr,
            "head": str(first.get("head") or ""), "pack_backed": first.get("pack_backed") is True,
            "at": str(first.get("at") or ""), "attempt_logged": True,
            "note": "already recorded; the first record stands"}


def records(output_dir: str | Path) -> list[dict[str, Any]]:
    """The kept records, oldest first. Attempt lines are not records."""
    return [r for row in _read(path(output_dir)) if (r := _kept(row))]


def listing(output_dir: str | Path, *, limit: int = LIST_LIMIT) -> dict[str, Any]:
    """The newest kept records, and how many attempts were logged beside them."""
    rows = _read(path(output_dir))
    kept = [r for row in rows if (r := _kept(row))]
    kept.sort(key=lambda r: r["at"], reverse=True)
    return {"records": [{k: r[k] for k in _RECORD_KEYS} for r in kept[:limit]],
            "total": len(kept), "attempts": sum(1 for row in rows if row.get("kind") == "attempt")}


def handoff(base_url: str, repo: str, pr: int) -> dict[str, Any]:
    """The instruction the pull requests page copies: one line that fetches this text, and the text itself."""
    repo = check_repo(repo)
    if not isinstance(pr, int) or not 1 <= pr <= 100_000_000:
        raise ValueError("pr must be a pull request number")
    base = base_url.rstrip("/")
    query = f"repo={quote(repo, safe='')}&pr={pr}"
    url = f"{base}/audit/prs/opened/handoff?{query}"
    prompt = "\n".join([
        (
            f"Register PR {repo}#{pr} with your own agent token. The server takes the agent from the token, "
            f"checks on the forge that the PR is open against {BASE}, and appends a record: agent, repo, PR, "
            "the head sha, the time, and whether a pack backs it. A second call keeps the first record and "
            "logs the attempt. Registering does not merge the PR and does not change merge trust."
        ),
        "",
        (
            f"curl -s -X POST {base}/audit/prs/opened -H 'Content-Type: application/json' "
            "-H \"X-API-Token: $AI_AUDIT_AGENT_TOKEN\" "
            f"-d '{{\"repo\":\"{repo}\",\"pr\":{pr}}}'"
        ),
    ])
    return {"repo": repo, "pr": pr, "prompt": prompt, "url": url,
            "instruction": "Fetch your instructions from the ai-code-auditor and follow them: "
                           f"curl -s \"{url}&format=text\""}
