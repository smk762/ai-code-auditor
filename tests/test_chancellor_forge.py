"""The Chancellor's GitHub reads (auditor/chancellor_forge.py), against a fake GraphQL API: no network, no ``gh``."""
from __future__ import annotations

import json
import re
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from auditor import chancellor, chancellor_forge
from auditor.chancellor_forge import FeedUnread, GhForgeClient
from auditor.pr_intel import GraphQLError


def _at(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _node(number: int, *, merged: float | None = None, updated: float | None = None, body: str = "",
          labels: tuple[str, ...] = (), files: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"number": number, "title": f"PR {number}", "url": f"https://github.com/smk762/x/pull/{number}",
            "state": "OPEN" if merged is None else "MERGED", "isDraft": False, "body": body, "headRefOid": f"sha{number}",
            "updatedAt": _at(merged if updated is None and merged is not None else updated or 0), "createdAt": _at(40),
            "mergedAt": None if merged is None else _at(merged),
            "labels": {"nodes": [{"name": lb} for lb in labels]}, "files": list(files), "comments": []}


class GitHub:
    """Repos by slug, answering the reader's four queries in pages of *page*."""

    def __init__(self, **repos: list[dict[str, Any]]) -> None:
        self.repos = {f"smk762/{n.replace('_', '-')}": prs for n, prs in repos.items()}
        self.page = 2
        self.asked: list[tuple[str, str]] = []  # (token, what)
        self.hidden: dict[str, set[str]] = {}  # slug: tokens that can't see it
        self.fail: BaseException | None = None

    def client(self, token: str, *, timeout_s: float) -> Any:
        assert 0 < timeout_s <= chancellor_forge.CALL_TIMEOUT_S
        return lambda query, variables: self.answer(token, query, variables)

    def _pages(self, nodes: list[Any], after: str | None, size: int | None = None) -> dict[str, Any]:
        start, size = int(after or 0), size or self.page
        more = start + size < len(nodes)
        return {"totalCount": len(nodes), "nodes": nodes[start:start + size],
                "pageInfo": {"hasNextPage": more, "endCursor": str(start + size) if more else None}}

    def _repo(self, token: str, slug: str, query: str, after: str | None, path: str) -> dict[str, Any]:
        if slug not in self.repos or token in self.hidden.get(slug, ()):
            raise GraphQLError([{"path": [path], "message": f"Could not resolve to a Repository with the name '{slug}'."}])
        merged = "MERGED" in query
        rows = [n for n in self.repos[slug] if (n["mergedAt"] is not None) == merged]
        rows.sort(key=lambda n: n["updatedAt"], reverse=True)
        nodes = [{**n, "files": self._pages([{"path": f} for f in n["files"]], None),
                  "comments": self._pages(n["comments"], None)} for n in rows]
        return {"pullRequests": self._pages(nodes, after, 1 if "first: 1," in query else None)}

    def answer(self, token: str, query: str, v: dict[str, Any]) -> dict[str, Any]:
        self.asked.append((token, "merged page" if "comments(first" in query else "newest" if "totalCount" in query
                           else "one" if "$number" in query else "open"))
        if self.fail:
            raise self.fail
        if "$number" in query:
            slug = f"{v['owner']}/{v['name']}"
            if slug not in self.repos or token in self.hidden.get(slug, ()):
                raise GraphQLError([{"path": ["repository"], "message": f"Could not resolve to a Repository with the name '{slug}'."}])
            pr = next((n for n in self.repos[slug] if n["number"] == v["number"]), None)
            if pr is None:
                raise GraphQLError([{"message": f"Could not resolve to a PullRequest with the number of {v['number']}."}])
            if "files(first" in query:
                pr = {"files": self._pages([{"path": f} for f in pr["files"]], v["after"])}
            return {"repository": {"pullRequest": pr}}
        if aliases := re.findall(r"(r\d+): repository", query):
            return {a: self._repo(token, f"{v['o' + a[1:]]}/{v['n' + a[1:]]}", query, None, a) for a in aliases}
        return {"repository": self._repo(token, f"{v['owner']}/{v['name']}", query, v.get("after"), "repository")}


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> GitHub:
    fake = GitHub(a=[_node(n, labels=("needs-human",)) for n in range(1, 6)], b=[_node(9)])
    monkeypatch.setattr(chancellor_forge, "github_graphql", fake.client)
    monkeypatch.setattr(chancellor_forge, "github_token", lambda: "tok")
    monkeypatch.setattr(chancellor_forge.pr_read, "app_read_token_for", lambda _slug: "")
    return fake


def test_the_digest_reads_github_where_there_is_no_gh(tmp_path: Path, github: GitHub) -> None:
    sources = chancellor.DefaultChancellorSources(tmp_path, mirrors={"a": tmp_path, "b": tmp_path})
    digest = chancellor.build_digest(tmp_path, sources=sources)
    assert digest.feed_counts["needs_human_prs"] == 5
    assert digest.to_dict()["complete"] is True
    # both repos in one request, then a's two further pages; the five held PRs are not asked for one by one
    assert [what for _, what in github.asked].count("open") == 3
    assert [what for _, what in github.asked].count("one") == 0


def test_a_second_load_within_the_ttl_asks_github_nothing(tmp_path: Path, github: GitHub) -> None:
    def load() -> int:
        client = GhForgeClient(repos=("a", "b"), store=tmp_path)
        client.list_open_prs()
        client.list_merged_prs()
        return len(github.asked)

    first = load()
    assert 0 < first <= 4
    assert load() == first


def test_repo_order_is_kept(github: GitHub) -> None:
    assert [p.repo for p in GhForgeClient(repos=("b", "a")).list_open_prs()] == ["b"] + ["a"] * 5


def test_a_repo_payload_without_its_pull_requests_is_unread_alone(github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-68f58347d4: a repo whose payload had no pullRequests raised KeyError, and the error path
    then read a name never set, so the whole open listing died instead of marking that one repo unread."""
    answer = github.answer

    def without_a_pulls(token: str, query: str, v: dict[str, Any]) -> dict[str, Any]:
        out = answer(token, query, v)
        for alias, body in out.items():
            if v.get(f"n{alias[1:]}") == "a" and isinstance(body, dict):
                body.pop("pullRequests", None)
        return out

    monkeypatch.setattr(github, "answer", without_a_pulls)
    with pytest.raises(FeedUnread) as got:
        GhForgeClient(repos=("a", "b")).list_open_prs()
    assert list(got.value.reasons) == ["smk762/a"]
    assert {p.repo for p in got.value.records} == {"b"}


@pytest.mark.parametrize(("exc", "reason"), [
    (urllib.error.HTTPError("https://user:hunter2@api.github.com", 401, "Bearer hunter2", Message(), None),
     "GitHub answered HTTP 401"),
    (TimeoutError("hunter2"), "GitHub could not be reached (TimeoutError)"),
    (GraphQLError([{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]), "API rate limit exceeded"),
])
def test_an_outage_is_unread_for_every_repo_with_a_reason_and_no_secret(
    github: GitHub, exc: BaseException, reason: str
) -> None:
    github.fail = exc
    with pytest.raises(FeedUnread) as got:
        GhForgeClient(repos=("a", "b")).list_open_prs()
    assert got.value.reasons == {"smk762/a": reason, "smk762/b": reason}
    assert got.value.nothing_read and got.value.records == []
    assert len(github.asked) == 1, "an outage is everyone's: not asked again repo by repo"


def test_without_a_credential_nothing_reads_as_empty(github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chancellor_forge, "github_token", lambda: "")
    with pytest.raises(FeedUnread, match="no GitHub credential"):
        GhForgeClient(repos=("a",)).list_open_prs()


def test_a_host_with_only_a_gh_login_reads_with_it(github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chancellor_forge, "github_token", lambda: "")
    monkeypatch.setattr(chancellor_forge, "_gh_login_token", lambda: "login")
    assert len(GhForgeClient(repos=("a",)).list_open_prs()) == 5
    assert {token for token, _ in github.asked} == {"login"}


def test_a_repo_the_token_cannot_see_is_read_as_the_app_and_else_named_unread(
    github: GitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.hidden["smk762/b"] = {"tok"}
    with pytest.raises(FeedUnread) as got:
        GhForgeClient(repos=("a", "b")).list_open_prs()
    assert list(got.value.reasons) == ["smk762/b"] and len(got.value.records) == 5 and not got.value.nothing_read
    chancellor_forge.forget()
    monkeypatch.setattr(chancellor_forge.pr_read, "app_read_token_for", lambda _slug: "app")
    assert len(GhForgeClient(repos=("a", "b")).list_open_prs()) == 6


def test_a_pr_not_listed_is_read_and_a_missing_one_is_none(github: GitHub) -> None:
    client = GhForgeClient(repos=("a",))
    got = client.get_pr("smk762/a", 3)
    assert got is not None and got.head_sha == "sha3" and got.labels == ("needs-human",)
    assert client.get_pr("smk762/a", 404) is None
    github.fail = TimeoutError()
    with pytest.raises(FeedUnread):
        client.get_pr("smk762/a", 3)


def test_a_listed_open_pr_is_re_read_after_the_ttl(github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(chancellor_forge.time, "monotonic", lambda: now)
    client = GhForgeClient(repos=("a",))
    listed = client.list_open_prs()
    assert listed and listed[0].number == 1 and listed[0].head_sha == "sha1"
    github.asked.clear()

    pr = github.repos["smk762/a"][0]
    pr["headRefOid"] = "sha1-new"
    pr["state"] = "MERGED"
    pr["mergedAt"] = _at(0)

    # A second client reading the cached listing keeps the original fetch timestamp (hit[0]).
    now += chancellor_forge.CACHE_S - 10.0
    client2 = GhForgeClient(repos=("a",))
    client2.list_open_prs()
    assert github.asked == []

    # At exactly CACHE_S old: still served from the listing without asking GitHub.
    now = 100.0 + chancellor_forge.CACHE_S
    still_cached = client.get_pr("smk762/a", 1)
    assert still_cached is not None and still_cached.head_sha == "sha1" and still_cached.state == "open"
    assert github.asked == []

    # Past CACHE_S: both clients must fall through to the single-PR query.
    now += 1.0
    fresh = client.get_pr("smk762/a", 1)
    fresh2 = client2.get_pr("smk762/a", 1)
    assert fresh is not None and fresh.head_sha == "sha1-new" and fresh.state == "merged"
    assert fresh2 is not None and fresh2.head_sha == "sha1-new" and fresh2.state == "merged"
    assert [what for _, what in github.asked] == ["one", "one"]


def test_a_single_pr_respects_repo_visibility(github: GitHub) -> None:
    github.hidden["smk762/a"] = {"tok"}
    with pytest.raises(FeedUnread):
        GhForgeClient(repos=("a",)).get_pr("smk762/a", 3)

    with pytest.raises(GraphQLError, match="Could not resolve to a Repository"):
        github.answer("tok", "query($number: Int!) { repository { pullRequest { number } } }",
                      {"owner": "smk762", "name": "missing", "number": 3})
    # the positive half: a token the repo is not hidden from still resolves that same PR
    query = "query($number: Int!, $owner: String!, $name: String!) { repository(owner: $owner, name: $name) { pullRequest(number: $number) { number } } }"
    got = github.answer("other", query, {"owner": "smk762", "name": "a", "number": 3})
    assert got["repository"]["pullRequest"]["number"] == 3
    with pytest.raises(GraphQLError, match="Could not resolve to a Repository"):
        github.answer("tok", query, {"owner": "smk762", "name": "a", "number": 3})


def test_the_merged_window_is_read_whole_then_only_what_moved(tmp_path: Path, github: GitHub) -> None:
    prs = github.repos["smk762/a"] = [_node(n, merged=n) for n in range(1, 29)]
    # merged long ago and labelled today, and merged in the window: only the second is in it
    prs += [_node(90, merged=60, updated=0.5), _node(91, merged=31)]
    client = GhForgeClient(repos=("a",), store=tmp_path)
    assert {p.number for p in client.list_merged_prs()} == set(range(1, 29))
    github.asked.clear()
    chancellor_forge.forget()
    client.list_merged_prs()
    assert [w for _, w in github.asked] == ["newest"]
    prs.append(_node(40, merged=0, body="new"))
    prs[4].update(body="edited", updatedAt=_at(0))
    github.asked.clear()
    chancellor_forge.forget()
    got = {p.number: p for p in GhForgeClient(repos=("a",), store=tmp_path).list_merged_prs()}
    assert len(got) == 29 and got[40].body == "new" and got[5].body == "edited"
    assert len(github.asked) <= 3


def test_a_first_read_over_budget_says_so_and_the_next_goes_on_from_there(
    tmp_path: Path, github: GitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    prs = github.repos["smk762/a"] = [_node(n, merged=n) for n in range(1, 29)]
    monkeypatch.setattr(chancellor_forge, "PAGE_MAX_CALLS", 6)
    for loads in range(1, 6):  # bounded: a read that never resumes must fail, not hang
        github.asked.clear()
        try:
            got = GhForgeClient(repos=("a",), store=tmp_path).list_merged_prs()
            break
        except FeedUnread as exc:
            assert "not all read yet" in str(exc) and len(github.asked) == 6
            if loads == 1:  # merged while the first read was unfinished
                prs.append(_node(50, merged=0))
    else:
        pytest.fail("the merged window was not read whole in 5 loads")
    assert {p.number for p in got} == {*range(1, 29), 50}
    chancellor_forge.forget()
    github.repos["smk762/a"] = [_node(n, merged=1) for n in range(1, 60)]
    assert len(GhForgeClient(repos=("a",), patient=True).list_merged_prs()) == 59


def test_a_pr_with_more_than_one_page_of_files_is_read_whole(github: GitHub) -> None:
    github.repos["smk762/a"] = [_node(1, merged=1, files=("a", "b", "c", "d", "auditor/autonomy.py"))]
    assert GhForgeClient(repos=("a",)).list_merged_prs()[0].changed_files[-1] == "auditor/autonomy.py"


def test_only_prs_worth_keeping_are_stored_and_other_rules_read_again(tmp_path: Path, github: GitHub) -> None:
    github.repos["smk762/a"] = [_node(1, merged=1, body="keep"), _node(2, merged=1, body="private text")]

    def read(rules: str) -> list[int]:
        chancellor_forge.forget()
        return [p.number for p in GhForgeClient(repos=("a",), store=tmp_path, rules=rules,
                                                keep=lambda p: p.body == "keep").list_merged_prs()]

    assert read("1") == [1]
    assert "private text" not in (tmp_path / chancellor_forge.MERGED_NAME).read_text(encoding="utf-8")
    github.asked.clear()
    assert read("1") == [1] and len(github.asked) == 1
    assert read("2") == [1] and len(github.asked) > 2
    (tmp_path / chancellor_forge.MERGED_NAME).write_text(json.dumps({"rules": "2", "repos": {"smk762/a": {}}}))
    assert read("2") == [1]


def test_a_server_error_is_tried_once_more(github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    failed: list[int] = []

    def client(token: str, *, timeout_s: float) -> Any:
        def call(query: str, variables: dict[str, Any]) -> dict[str, Any]:
            if not failed:
                failed.append(502)
                raise urllib.error.HTTPError("https://api.github.com", 502, "", Message(), None)
            return github.answer(token, query, variables)
        return call

    monkeypatch.setattr(chancellor_forge, "github_graphql", client)
    assert len(GhForgeClient(repos=("a",)).list_open_prs()) == 5
