"""The Chancellor's reads from GitHub: open PRs, and the PRs merged in its window (:mod:`auditor.chancellor`).

Everything goes over HTTPS through :func:`auditor.pr_intel.github_graphql`, with the credential
:func:`auditor.unblock.gh_view` uses: the process's token, else the read-only agent App where that token can't see a
repo. The API's image has no ``gh``; a host with a ``gh`` login and no token in its env uses that login's token.

A repo that can't be read is never an empty one: the listing raises :class:`FeedUnread`, which carries what was read
and, per repo, a short reason with nothing secret in it.

A page load stays small. Many repos' open PRs come in one request, an answer is kept for :data:`CACHE_S`, and one load
stops at :data:`PAGE_BUDGET_S` seconds. Thousands of PRs merge in a month, too many to read again on each load, so what
was read is kept in ``<output_dir>/chancellor_merged.json``: a repo's list is newest-updated first, and only what moved
since the last read is fetched. A first read that runs out of budget keeps its place, says it is unfinished, and the
next one goes on from there. The nightly timer reads with :data:`PATIENT_BUDGET_S`, so it finishes.
"""
from __future__ import annotations

import http.client
import json
import logging
import subprocess
import threading
import time
import urllib.error
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import pr_read, repo_paths
from auditor.fsutil import atomic_write_text
from auditor.git_ops import redact_secrets
from auditor.github_auth import github_token
from auditor.pr_intel import GraphQLError, github_graphql

logger = logging.getLogger(__name__)

MAX_CONCURRENT_FETCH = 8
CACHE_S = 60.0
CALL_TIMEOUT_S = 15.0
PAGE_BUDGET_S = 20.0
PAGE_MAX_CALLS = 20  # requests one page load may spend on the merged PRs
PATIENT_BUDGET_S = 600.0  # the timer and the CLI
MERGED_NAME = "chancellor_merged.json"
_REPOS_PER_CALL = 10
_PAGE = 50  # GitHub answers 502 to 100 PRs with their comments
_REASON_MAX = 200

_READ_ERRORS = (OSError, RuntimeError, ValueError, LookupError, http.client.HTTPException)


@dataclass(frozen=True)
class PullRequestRecord:
    """Normalized forge pull request record (live open or recently merged)."""

    repo: str
    slug: str
    number: int
    title: str
    url: str
    state: str = "open"
    draft: bool = False
    labels: tuple[str, ...] = ()
    body: str = ""
    head_sha: str = ""
    updated_at: str = ""
    created_at: str = ""
    merged_at: str = ""
    changed_files: tuple[str, ...] = ()
    comments: tuple[str, ...] = ()


class FeedUnread(RuntimeError):
    """All or part of a feed couldn't be read. *reasons*: what wasn't read (a repo, a file) and a short why, safe to
    show. *records*: what was. *nothing_read*: no part of it was."""

    def __init__(self, reasons: Mapping[str, str], records: Sequence[Any] = (), *, nothing_read: bool = False) -> None:
        self.reasons = dict(reasons)
        self.records = list(records)
        self.nothing_read = nothing_read
        super().__init__("; ".join(dict.fromkeys(self.reasons.values()))[:_REASON_MAX])


class _OutOfBudget(RuntimeError):
    """This load has spent its time or its requests; what it read is kept."""


def why(exc: BaseException) -> str:
    """A short reason a read failed, for a person: no URL credential, no header, no traceback."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"GitHub answered HTTP {exc.code}"
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return f"GitHub could not be reached ({type(exc).__name__})"
    if isinstance(exc, RuntimeError):
        return " ".join(redact_secrets(str(exc)).split())[:_REASON_MAX] or type(exc).__name__
    return f"GitHub's answer could not be read ({type(exc).__name__})"


def _gh_login_token() -> str:
    """The token of this host's ``gh`` login, "" where there is no ``gh`` or no login."""
    try:
        proc = subprocess.run(["gh", "auth", "token"], capture_output=True, encoding="utf-8", errors="replace",
                              timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _refused(exc: BaseException) -> bool:
    """Whether the credential can't see the repo, so another one may."""
    return isinstance(exc, GraphQLError) and ("not accessible by" in str(exc)
                                              or "Could not resolve to a Repository" in str(exc))


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_PR_FIELDS = """number title url state isDraft body headRefOid updatedAt createdAt mergedAt
  labels(first: 100) { nodes { name } }"""
_OPEN = "pullRequests(states: OPEN, first: 50, after: %s, orderBy: {field: CREATED_AT, direction: DESC})"
_OPEN_BODY = f"{{ pageInfo {{ hasNextPage endCursor }} nodes {{ {_PR_FIELDS} }} }}"
_OPEN_PAGE = f"""query($owner: String!, $name: String!, $after: String) {{
  repository(owner: $owner, name: $name) {{ {_OPEN % "$after"} {_OPEN_BODY} }} }}"""
_ONE_PR = f"""query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{ pullRequest(number: $number) {{ {_PR_FIELDS} }} }} }}"""
_NEWEST_MERGED = """pullRequests(states: MERGED, first: 1, orderBy: {field: UPDATED_AT, direction: DESC}) {
  totalCount nodes { updatedAt } }"""
_MERGED_PAGE = f"""query($owner: String!, $name: String!, $after: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequests(states: MERGED, first: {_PAGE}, after: $after, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ {_PR_FIELDS}
        files(first: 100) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ path }} }}
        comments(first: 50) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ body }} }}
      }} }} }} }}"""
_REST_OF_PR = """query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    %s(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { %s } } } } }"""


def _next(page: Mapping[str, Any]) -> str:
    """The cursor of the page after *page*, "" at the end. More pages with no cursor is an unfinished list, an error."""
    info = page.get("pageInfo") or {}
    if not info.get("hasNextPage"):
        return ""
    if not info.get("endCursor"):
        raise ValueError("a further page with no cursor")
    return str(info["endCursor"])


def _nodes(page: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [n for n in page.get("nodes") or [] if isinstance(n, dict)]


@dataclass
class _Merged:
    """What has been read of one repo's merged PRs: all those updated from *since* to *seen_to*, once *done*."""

    since: str
    seen_to: str = ""
    total: int = -1
    cursor: str = ""  # where the first read stopped
    done: bool = False
    prs: dict[int, PullRequestRecord] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {**{k: getattr(self, k) for k in ("since", "seen_to", "total", "cursor", "done")},
                "prs": [asdict(p) for p in self.prs.values()]}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _Merged:
        names = {f.name for f in fields(PullRequestRecord)}
        rows: list[dict[str, Any]] = [
            {k: tuple(v) if isinstance(v, list) else v for k, v in p.items() if k in names} for p in raw["prs"]]
        prs = [PullRequestRecord(**row) for row in rows]
        return cls(since=str(raw["since"]), seen_to=str(raw["seen_to"]), total=int(raw["total"]),
                   cursor=str(raw["cursor"]), done=raw["done"] is True, prs={p.number: p for p in prs})


# One listing at a time in a process, and its answer (or its FeedUnread) kept for CACHE_S: two tabs read once.
_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], tuple[float, list[PullRequestRecord], FeedUnread | None]] = {}


def forget() -> None:
    """Drop the answers kept for :data:`CACHE_S`: the next listing asks GitHub."""
    _CACHE.clear()


class GhForgeClient:
    """Production :class:`auditor.chancellor.ForgeClient`, over the GitHub API.

    *store* is the directory the merged PRs are kept in (none: read afresh). *keep* says which merged PRs are worth
    keeping, and *rules* names that choice, so a store made under other rules is read again. *patient* is for a
    caller nobody waits on: it reads to the end instead of stopping at a page load's budget."""

    def __init__(self, *, owner: str = "smk762", repos: Sequence[str] = (), store: str | Path | None = None,
                 keep: Callable[[PullRequestRecord], bool] | None = None, rules: str = "",
                 patient: bool = False) -> None:
        self.owner = owner
        self.repos = tuple(repos)
        self.store = Path(store) / MERGED_NAME if store is not None else None
        self.keep = keep
        self.rules = rules
        self.patient = patient
        self._token: str | None = None
        self._tokens: dict[str, str] = {}  # a repo's own credential, where the first one can't see it
        self._open: tuple[float, dict[tuple[str, int], PullRequestRecord]] = (float("-inf"), {})
        self._calls = threading.Lock()
        self._until = float("inf")
        self._left: float = float("inf")

    # ── one request ──────────────────────────────────────────────────────────

    def _start(self, max_calls: int | None = None) -> None:
        self._until = time.monotonic() + (PATIENT_BUDGET_S if self.patient else PAGE_BUDGET_S)
        self._left = float("inf") if self.patient or max_calls is None else max_calls

    def _send(self, token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        for last in (False, True):
            with self._calls:
                room = self._until - time.monotonic()
                if room <= 0 or self._left <= 0:
                    raise _OutOfBudget("not all read yet: this load's budget is spent, and the next one goes on from here")
                self._left -= 1
            try:
                return github_graphql(token, timeout_s=min(CALL_TIMEOUT_S, max(room, 1.0)))(query, variables)
            except urllib.error.HTTPError as exc:
                if last or exc.code < 500:
                    raise
        raise AssertionError("unreachable")

    def _first_token(self) -> str:
        if self._token is None:
            self._token = github_token() or _gh_login_token()
        if not self._token:
            raise RuntimeError("no GitHub credential: no token is set, and there is no gh login")
        return self._token

    def _ask(self, slug: str, query: str, **variables: Any) -> dict[str, Any]:
        """The ``repository`` *query* answers with for *slug*, with the first credential that can see it."""
        owner, name = slug.split("/", 1)
        asked = {"owner": owner, "name": name, **variables}
        first = self._tokens.get(slug) or self._first_token()
        try:
            data = self._send(first, query, asked)
        except GraphQLError as exc:
            if slug in self._tokens or not _refused(exc):
                raise
            for other in (pr_read.app_read_token_for(slug), _gh_login_token()):
                if not other or other == first:
                    continue
                try:
                    data = self._send(other, query, asked)
                except GraphQLError as again:
                    if not _refused(again):
                        raise
                    continue
                self._tokens[slug] = other
                break
            else:
                raise
        repo = data.get("repository")
        if not isinstance(repo, dict):
            raise LookupError(f"no repository {slug}")
        return repo

    def _ask_many(self, slugs: Sequence[str], body: str) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        """*body* of each repo in *slugs*, several to a request, and why for each that couldn't be read."""
        got: dict[str, dict[str, Any]] = {}
        bad: dict[str, str] = {}

        def query(part: Sequence[str]) -> tuple[str, dict[str, Any]]:
            names = {f"o{i}": s.split("/", 1)[0] for i, s in enumerate(part)}
            names |= {f"n{i}": s.split("/", 1)[1] for i, s in enumerate(part)}
            wanted = " ".join(f"r{i}: repository(owner: $o{i}, name: $n{i}) {{ {body} }}" for i in range(len(part)))
            return f"query({', '.join(f'${v}: String!' for v in names)}) {{ {wanted} }}", names

        def read(part: Sequence[str]) -> None:
            alone: list[str] = []
            try:
                try:
                    data = self._send(self._first_token(), *query(part))
                except GraphQLError as exc:
                    # Errors that name repos are those repos' own: ask for them alone (another credential may see
                    # them) and for the rest again. Any other error (a rate limit) is everyone's.
                    named = {str((e.get("path") or [""])[0]) for e in exc.errors}
                    alone = [s for i, s in enumerate(part) if f"r{i}" in named]
                    if not alone or not named <= {f"r{i}" for i in range(len(part))}:
                        raise
                    part = [s for s in part if s not in alone]
                    data = self._send(self._first_token(), *query(part)) if part else {}
                for i, slug in enumerate(part):
                    if not isinstance(data.get(f"r{i}"), dict):
                        raise LookupError(f"no repository {slug}")
                    got[slug] = data[f"r{i}"]
            except _READ_ERRORS as exc:
                bad.update(dict.fromkeys(part, self._log(", ".join(part), exc)))
            for slug in alone:
                try:
                    got[slug] = self._ask(slug, "query($owner: String!, $name: String!) "
                                                f"{{ repository(owner: $owner, name: $name) {{ {body} }} }}")
                except _READ_ERRORS as exc:
                    bad[slug] = self._log(slug, exc)

        self._each(read, [slugs[i:i + _REPOS_PER_CALL] for i in range(0, len(slugs), _REPOS_PER_CALL)])
        return got, bad

    @staticmethod
    def _each(fn: Callable[[Any], None], items: Sequence[Any]) -> None:
        if items:
            with ThreadPoolExecutor(max_workers=min(MAX_CONCURRENT_FETCH, len(items))) as pool:
                list(pool.map(fn, items))

    @staticmethod
    def _log(what: str, exc: BaseException) -> str:
        reason = why(exc)
        logger.warning("chancellor: couldn't read %s: %s", what, reason)
        return reason

    # ── records ──────────────────────────────────────────────────────────────

    def _slugs(self, repo: str | None) -> list[str]:
        names = (repo,) if repo else self.repos or tuple(sorted(repo_paths.mirror_paths()))
        return [n if "/" in n else f"{self.owner}/{n}" for n in names]

    @staticmethod
    def _to_record(slug: str, raw: Mapping[str, Any]) -> PullRequestRecord:
        return PullRequestRecord(
            repo=slug.split("/", 1)[-1],
            slug=slug,
            number=int(raw.get("number") or 0),
            title=str(raw.get("title") or ""),
            url=str(raw.get("url") or ""),
            state="merged" if raw.get("mergedAt") else str(raw.get("state") or "open").lower(),
            draft=bool(raw.get("isDraft")),
            labels=tuple(str(n["name"]) for n in _nodes(raw.get("labels") or {}) if n.get("name")),
            body=str(raw.get("body") or ""),
            head_sha=str(raw.get("headRefOid") or ""),
            updated_at=str(raw.get("updatedAt") or ""),
            created_at=str(raw.get("createdAt") or ""),
            merged_at=str(raw.get("mergedAt") or ""),
            changed_files=tuple(str(n["path"]) for n in _nodes(raw.get("files") or {}) if n.get("path")),
            comments=tuple(str(n["body"]) for n in _nodes(raw.get("comments") or {}) if n.get("body")),
        )

    def _cached(self, kind: str, slugs: list[str], window: int,
                read: Callable[[], tuple[list[PullRequestRecord], dict[str, str]]]) -> list[PullRequestRecord]:
        key = (kind, tuple(slugs), window, str(self.store), self.rules)
        with _LOCK:
            hit = _CACHE.get(key)
            if hit is None or time.monotonic() - hit[0] > CACHE_S:
                records, bad = read()
                unread = FeedUnread(bad, records, nothing_read=len(bad) == len(slugs)) if bad else None
                hit = (time.monotonic(), records, unread)
                if self._left > 0 and time.monotonic() < self._until:  # else the next load goes on reading
                    _CACHE[key] = hit
        if kind == "open":
            self._open = (hit[0], {(p.slug.lower(), p.number): p for p in hit[1]})
        if hit[2] is not None:
            raise FeedUnread(hit[2].reasons, hit[2].records, nothing_read=hit[2].nothing_read)
        return list(hit[1])

    # ── the three reads ──────────────────────────────────────────────────────

    def list_open_prs(self, repo: str | None = None) -> list[PullRequestRecord]:
        slugs = self._slugs(repo)

        def read() -> tuple[list[PullRequestRecord], dict[str, str]]:
            self._start()
            pages, bad = self._ask_many(slugs, f"{_OPEN % 'null'} {_OPEN_BODY}")
            found: dict[str, list[dict[str, Any]]] = {}

            def rest(slug: str) -> None:
                nodes: list[dict[str, Any]] = []  # a read that fails before its first page has none
                try:
                    page = pages[slug]["pullRequests"]
                    nodes = _nodes(page)
                    while after := _next(page):
                        page = self._ask(slug, _OPEN_PAGE, after=after)["pullRequests"]
                        nodes += _nodes(page)
                except _READ_ERRORS as exc:
                    bad[slug] = self._log(slug, exc)
                found[slug] = nodes

            self._each(rest, list(pages))
            return [self._to_record(s, n) for s in slugs for n in found.get(s, ())], bad

        return self._cached("open", slugs, 0, read)

    def get_pr(self, slug: str, number: int) -> PullRequestRecord | None:
        """The PR now, None where there is no such PR. One this client just listed as open is not asked for again:
        the listing is the forge's own answer, at most :data:`CACHE_S` old."""
        read_at, open_prs = self._open
        if time.monotonic() - read_at <= CACHE_S and (listed := open_prs.get((slug.lower(), number))):
            return listed
        self._start()
        try:
            raw = self._ask(slug, _ONE_PR, number=number).get("pullRequest")
        except GraphQLError as exc:
            if "Could not resolve to a PullRequest" in str(exc):
                return None
            raise FeedUnread({slug: self._log(f"{slug}#{number}", exc)}) from exc
        except _READ_ERRORS as exc:
            raise FeedUnread({slug: self._log(f"{slug}#{number}", exc)}) from exc
        return self._to_record(slug, raw) if isinstance(raw, dict) else None

    def list_merged_prs(self, repo: str | None = None, *, since_days: int = 30) -> list[PullRequestRecord]:
        slugs = self._slugs(repo)

        def read() -> tuple[list[PullRequestRecord], dict[str, str]]:
            self._start(PAGE_MAX_CALLS)
            cutoff = _iso(datetime.now(UTC) - timedelta(days=since_days))
            kept = self._load()
            newest, bad = self._ask_many(slugs, _NEWEST_MERGED)
            for slug in newest:
                if slug not in kept or cutoff < kept[slug].since:
                    kept[slug] = _Merged(since=cutoff)

            def catch_up(slug: str) -> None:
                try:
                    self._catch_up(slug, kept[slug], newest[slug]["pullRequests"], cutoff)
                except _READ_ERRORS as exc:
                    bad[slug] = self._log(slug, exc)

            self._each(catch_up, list(newest))
            self._save(kept)
            return [p for s in slugs if s in kept
                    for p in sorted(kept[s].prs.values(), key=lambda p: -p.number) if p.merged_at >= cutoff], bad

        return self._cached("merged", slugs, since_days, read)

    def _catch_up(self, slug: str, st: _Merged, newest: Mapping[str, Any], cutoff: str) -> None:
        """Read what *st* lacks: the rest of the window the first time, then only what was updated since."""
        def walk(floor: str, after: str, *, keep_place: bool) -> str:
            top = ""
            while True:
                page = self._ask(slug, _MERGED_PAGE, after=after or None)["pullRequests"]
                nodes = _nodes(page)
                top = top or (str(nodes[0].get("updatedAt") or "") if nodes else "")
                for node in nodes:
                    self._whole(slug, node)
                    pr = self._to_record(slug, node)
                    if pr.merged_at >= st.since and (self.keep is None or self.keep(pr)):
                        st.prs[pr.number] = pr
                    else:
                        st.prs.pop(pr.number, None)
                if keep_place and not st.seen_to:
                    st.seen_to = top
                after = _next(page)
                if not after or not nodes or str(nodes[-1].get("updatedAt") or "") < floor:
                    return top
                if keep_place:
                    st.cursor = after

        last = next((str(n.get("updatedAt") or "") for n in _nodes(newest)), "")
        total = int(newest.get("totalCount") or 0)
        if not st.done and total:
            walk(st.since, st.cursor, keep_place=True)
        # the list was read to its end from where it stood at seen_to; anything updated since is at its head
        if total and (last > st.seen_to or (st.done and total != st.total)):
            st.seen_to = walk(st.seen_to or st.since, "", keep_place=False) or st.seen_to
        st.done, st.cursor, st.total = True, "", total
        st.since = cutoff
        st.prs = {n: p for n, p in st.prs.items() if p.merged_at >= cutoff}

    def _whole(self, slug: str, node: dict[str, Any]) -> None:
        """Fill in the files and comments of a PR with more than one page of them."""
        for name, what in (("files", "path"), ("comments", "body")):
            page = node.get(name) or {}
            nodes = _nodes(page)
            while after := _next(page):
                pr = self._ask(slug, _REST_OF_PR % (name, what), number=node["number"], after=after)["pullRequest"]
                page = pr[name]
                nodes += _nodes(page)
            node[name] = {"nodes": nodes}

    def _load(self) -> dict[str, _Merged]:
        if self.store is None:
            return {}
        try:
            raw = json.loads(self.store.read_text(encoding="utf-8"))
            if raw["rules"] != self.rules:
                return {}
            return {str(s): _Merged.from_dict(r) for s, r in raw["repos"].items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("chancellor: %s is unreadable, reading the merged PRs again: %s", self.store, exc)
            return {}

    def _save(self, kept: Mapping[str, _Merged]) -> None:
        if self.store is None:
            return
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.store, json.dumps(
                {"rules": self.rules, "repos": {s: kept[s].to_dict() for s in sorted(kept)}}) + "\n")
        except OSError as exc:
            logger.warning("chancellor: couldn't keep the merged PRs read in %s: %s", self.store, exc)
