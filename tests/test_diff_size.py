"""auditor/diff_size.py and auditor/pr_sizes.py: a PR's own hand-written lines, its band, and the nightly cache
(no network)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from auditor import diff_size, pr_sizes

A, B, C, HEAD = "a" * 40, "b" * 40, "c" * 40, "d" * 40
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def _f(name: str, added: int) -> dict:
    return {"filename": name, "additions": added}


@pytest.mark.parametrize("path", [
    "web/package-lock.json", "uv.lock", "go.sum", "Cargo.lock", "web/openapi.json", "web/src/lib/api-types.ts",
    "schema/editor-api.openapi.json", "web/fixtures/runs/runs.json", "tests/fixtures/x.diff",
    "web/__snapshots__/a.snap", "static/app.min.js", "dist/bundle.js", "vendor/lib/x.go", "proto/x_pb2.py",
])
def test_generated_vendored_and_fixture_files_are_spurious(path):
    assert diff_size.is_spurious(path)


@pytest.mark.parametrize("path", [
    "auditor/diff_size.py", "web/src/app/ui/cost/CostPage.tsx", "config/limits.yaml", "package.json",
    "web/src/lib/types.ts", "docs/openapi.md", "frontend/public/curator-sample/scan.json", "distro/x.py",
])
def test_hand_written_files_count(path):
    assert not diff_size.is_spurious(path)


def test_a_prs_size_leaves_out_spurious_lines():
    files = [_f("auditor/x.py", 30), _f("web/openapi.json", 31_000), _f("web/package-lock.json", 8_000)]
    assert diff_size.counted(files) == 30


@pytest.mark.parametrize("lines,band", [(0, "<20"), (19, "<20"), (20, "20-49"), (99, "50-99"), (100, "100-249"),
                                        (499, "250-499"), (999, "500-999"), (1000, "1000+"), (None, None)])
def test_bands_cover_every_count_once(lines, band):
    assert diff_size.band(lines) == band
    assert diff_size.BANDS == ("<20", "20-49", "50-99", "100-249", "250-499", "500-999", "1000+")


def test_the_parent_is_the_nearest_stacked_pr_never_itself_or_its_own_branch():
    commits = [A, B, C, HEAD]
    # #1 at A, #2 at B: #2 is nearer. #3 shares the head (the same branch), #9 is this PR.
    assert diff_size.parent(commits, {1: A, 2: B, 3: HEAD, 9: HEAD}, own=9, own_head=HEAD) == (2, B)
    assert diff_size.parent(commits, {4: "e" * 40}, own=9, own_head=HEAD) is None


class _Hub:
    """GitHub's REST answers by path (query string ignored past the first page)."""

    def __init__(self, routes: dict[str, object]):
        self.routes, self.calls = routes, []

    def __call__(self, path: str):
        self.calls.append(path)
        base, _, query = path.partition("?")
        if "page=" in query and "page=1" not in query.split("&"):
            return []
        if base not in self.routes:
            raise LookupError(base)
        got = self.routes[base]
        if isinstance(got, Exception):
            raise got
        return got


def test_a_stacked_pr_counts_only_what_it_adds_over_its_parent():
    files = [_f("auditor/a.py", 900), _f("auditor/b.py", 120), _f("web/openapi.json", 5000)]
    get = _Hub({"/repos/o/r/pulls/9/commits": [{"sha": A}, {"sha": HEAD}],
                f"/repos/o/r/compare/{A}...{HEAD}": {"files": [_f("auditor/b.py", 120), _f("web/openapi.json", 9)]}})
    size = diff_size.measure(get, "o/r", 9, HEAD, files, {1: A})
    assert (size.added, size.parent, size.method, size.raw_added, size.spurious_added) == \
        (120, 1, "compare", 6020, 5000)
    assert size.band == "100-249"


def test_a_compare_too_big_to_list_falls_back_to_per_file_subtraction():
    files = [_f("auditor/a.py", 900), _f("auditor/b.py", 120)]
    get = _Hub({"/repos/o/r/pulls/9/commits": [{"sha": A}, {"sha": HEAD}],
                f"/repos/o/r/compare/{A}...{HEAD}": {"files": [_f(f"x{i}.py", 1) for i in range(300)]},
                "/repos/o/r/pulls/1/files": [_f("auditor/a.py", 850)]})
    size = diff_size.measure(get, "o/r", 9, HEAD, files, {1: A})
    assert (size.added, size.method) == (50 + 120, "per_file")


def test_a_compare_github_refuses_falls_back_too():
    get = _Hub({"/repos/o/r/pulls/9/commits": [{"sha": A}, {"sha": HEAD}],
                f"/repos/o/r/compare/{A}...{HEAD}": LookupError("404"),
                "/repos/o/r/pulls/1/files": [_f("auditor/a.py", 10)]})
    assert diff_size.measure(get, "o/r", 9, HEAD, [_f("auditor/a.py", 40)], {1: A}).added == 30


def test_an_unstacked_pr_is_its_whole_hand_written_diff():
    get = _Hub({"/repos/o/r/pulls/9/commits": [{"sha": HEAD}]})
    size = diff_size.measure(get, "o/r", 9, HEAD, [_f("a.py", 7), _f("uv.lock", 70)], {1: A})
    assert (size.added, size.parent, size.method) == (7, None, "files")


# ── the cache ────────────────────────────────────────────────────────────────

class _ReadHub:
    def __init__(self, routes):
        self.get_json = _Hub(routes)

    def get(self, path):
        try:
            return 200, self.get_json(path)
        except LookupError:
            return 404, {}


def test_the_cache_sizes_each_named_pr_once_and_an_open_one_again(tmp_path, monkeypatch):
    at = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    old = (NOW - timedelta(days=60)).isoformat(timespec="seconds")
    u1, u2, u3 = (f"https://github.com/o/r/pull/{n}" for n in (1, 2, 3))
    monkeypatch.setattr("auditor.agent_usage.load_loop_runs",
                        lambda out: [{"started_at": at, "pr_url": u1, "session_id": "s1"},
                                     {"started_at": old, "pr_url": u3, "session_id": "s0"}])  # outside the window
    monkeypatch.setattr("auditor.action_record.load_ci_runs",
                        lambda out: [{"started_at": at, "url": u2, "session_id": "c1"}])
    routes = {"/repos/o/r/pulls": [{"number": 1, "head": {"sha": A}}, {"number": 2, "head": {"sha": B}}],
              "/repos/o/r/pulls/1": {"state": "closed", "head": {"sha": A}},
              "/repos/o/r/pulls/1/files": [_f("a.py", 40)], "/repos/o/r/pulls/1/commits": [{"sha": A}],
              "/repos/o/r/pulls/2": {"state": "open", "head": {"sha": B}},
              "/repos/o/r/pulls/2/files": [_f("a.py", 40), _f("b.py", 300)],
              "/repos/o/r/pulls/2/commits": [{"sha": A}, {"sha": B}],
              f"/repos/o/r/compare/{A}...{B}": {"files": [_f("b.py", 300)]}}
    got = pr_sizes.refresh(tmp_path, hub=_ReadHub(routes), now=NOW)
    assert (got["named"], got["sized"], got["failed"]) == (2, 2, 0)
    cache = pr_sizes.load(tmp_path)
    assert cache[u1]["added"] == 40 and cache[u2]["added"] == 300 and cache[u2]["parent"] == 1
    assert pr_sizes.due([u1, u2], cache) == [u2]  # the open one is sized again, the closed one never


def test_one_pr_github_cant_read_is_counted_and_the_rest_go_on(tmp_path, monkeypatch):
    at = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    u1, u2 = "https://github.com/o/r/pull/1", "https://github.com/o/r/pull/2"
    monkeypatch.setattr("auditor.agent_usage.load_loop_runs",
                        lambda out: [{"started_at": at, "pr_url": u1}, {"started_at": at, "pr_url": u2}])
    monkeypatch.setattr("auditor.action_record.load_ci_runs", lambda out: [])
    routes = {"/repos/o/r/pulls": [], "/repos/o/r/pulls/2": {"state": "merged", "head": {"sha": B}},
              "/repos/o/r/pulls/2/files": [_f("a.py", 5)], "/repos/o/r/pulls/2/commits": [{"sha": B}]}
    got = pr_sizes.refresh(tmp_path, hub=_ReadHub(routes), now=NOW)
    assert (got["sized"], got["failed"]) == (1, 1)
    cache = pr_sizes.load(tmp_path)
    assert set(cache) == {u1, u2} and cache[u1]["state"] == "unsized" and "added" not in cache[u1]
    # the one GitHub wouldn't size is tried again only after RETRY_AFTER
    assert pr_sizes.due([u1, u2], cache, now=NOW) == []
    assert pr_sizes.due([u1, u2], cache, now=NOW + pr_sizes.RETRY_AFTER) == [u1]


def test_an_unexpected_error_on_one_pr_is_counted_and_earlier_sizes_are_kept(tmp_path, monkeypatch):
    """A transport or HTTP error that is not a LookupError is one PR's failure: the rest are sized, and sizes
    already computed are written. Anything else used to abort refresh() before atomic_write_text."""
    urls = [f"https://github.com/o/r/pull/{n}" for n in (1, 2, 3)]
    _runs(monkeypatch, urls)
    routes = {"/repos/o/r/pulls": [],
              "/repos/o/r/pulls/1": {"state": "closed", "head": {"sha": A}},
              "/repos/o/r/pulls/1/files": [_f("a.py", 40)], "/repos/o/r/pulls/1/commits": [{"sha": A}],
              "/repos/o/r/pulls/2": OSError("connection reset"),
              "/repos/o/r/pulls/3": {"state": "merged", "head": {"sha": B}},
              "/repos/o/r/pulls/3/files": [_f("a.py", 5)], "/repos/o/r/pulls/3/commits": [{"sha": B}]}
    got = pr_sizes.refresh(tmp_path, hub=_ReadHub(routes), now=NOW)
    assert (got["sized"], got["failed"], got["left"]) == (2, 1, 0)
    cache = pr_sizes.load(tmp_path)
    assert cache[urls[0]]["added"] == 40 and cache[urls[2]]["added"] == 5
    assert cache[urls[1]]["state"] == "unsized" and "connection reset" in cache[urls[1]]["error"]


def test_a_refused_token_stops_the_run_instead_of_failing_every_pr(tmp_path, monkeypatch):
    at = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    urls = [f"https://github.com/o/r/pull/{n}" for n in range(1, 6)]
    monkeypatch.setattr("auditor.agent_usage.load_loop_runs", lambda out: [{"started_at": at, "pr_url": u} for u in urls])
    monkeypatch.setattr("auditor.action_record.load_ci_runs", lambda out: [])

    class Limited:
        calls = 0

        def get(self, path):
            Limited.calls += 1
            return 429, {}

    got = pr_sizes.refresh(tmp_path, hub=Limited(), now=NOW)
    assert (got["sized"], got["failed"], got["left"], Limited.calls) == (0, 0, 5, 1) and "429" in got["stopped"]


def test_the_nightly_step_never_fails_over_a_size(tmp_path, monkeypatch):
    monkeypatch.setattr(pr_sizes, "refresh", lambda out: 1 / 0)
    assert "error" in pr_sizes.refresh_quietly(tmp_path)


def test_a_stacked_pr_that_merged_dev_is_never_bigger_than_its_whole_diff():
    """The compare from the parent's head then holds dev's new lines too: they aren't this PR's."""
    get = _Hub({"/repos/o/r/pulls/9/commits": [{"sha": A}, {"sha": HEAD}],
                f"/repos/o/r/compare/{A}...{HEAD}": {"files": [_f("auditor/b.py", 50), _f("auditor/dev.py", 3000)]}})
    size = diff_size.measure(get, "o/r", 9, HEAD, [_f("auditor/a.py", 200), _f("auditor/b.py", 50)], {1: A})
    assert (size.added, size.method) == (250, "compare")


def test_a_pr_opened_into_or_from_this_prs_branch_is_no_parent():
    pr = {"head": {"sha": HEAD, "ref": "feat/x"}}
    cands = {1: (A, "feat/base", "dev"), 2: (B, "review-fix", "feat/x"), 3: (C, "feat/x", "dev")}
    assert pr_sizes.parents_of(pr, cands) == {1: A}


def test_candidates_normalizes_non_utc_cutoff_before_comparing_github_timestamps():
    since = datetime(2026, 12, 22, 14, 0, tzinfo=timezone(timedelta(hours=2)))
    calls = []

    def get(path):
        calls.append(path)
        page = int(path.rsplit("page=", 1)[1])
        if page == 1:
            at = "2026-12-22T13:30:00Z"
            return [{"number": 100 + i, "created_at": at} for i in range(100)]
        return [{"number": 201, "created_at": "2026-12-22T12:30:00Z"}]

    got = pr_sizes.candidates(get, "o/r", since=since)
    assert len(calls) == 2 and 201 in got


def test_the_candidate_parents_reach_back_past_the_window_and_no_further():
    since = NOW - timedelta(days=44)

    def page(n, days_ago):
        at = (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")
        return [{"number": n * 100 + i, "head": {"sha": A, "ref": "h"}, "base": {"ref": "dev"}, "created_at": at}
                for i in range(100)]

    calls = []

    def get(path):
        calls.append(path)
        n = int(path.rsplit("page=", 1)[1])
        return page(n, 4 * n)  # page n is 4n days old: page 12 is the first to reach past the cut

    got = pr_sizes.candidates(get, "o/r", since=since)
    assert len(calls) == 12 and len(got) == 1200


def _runs(monkeypatch, urls):
    at = (NOW - timedelta(days=1)).isoformat(timespec="seconds")
    monkeypatch.setattr("auditor.agent_usage.load_loop_runs", lambda out: [{"started_at": at, "pr_url": u} for u in urls])
    monkeypatch.setattr("auditor.action_record.load_ci_runs", lambda out: [])


def test_a_pr_the_token_cant_read_is_one_failure_and_a_run_of_them_stops(tmp_path, monkeypatch):
    urls = [f"https://github.com/o/r/pull/{n}" for n in range(1, 10)]
    _runs(monkeypatch, urls)
    routes = {"/repos/o/r/pulls": [], "/repos/o/r/pulls/2": {"state": "merged", "head": {"sha": B}},
              "/repos/o/r/pulls/2/files": [_f("a.py", 5)], "/repos/o/r/pulls/2/commits": [{"sha": B}]}

    class Forbidden(_ReadHub):
        def get(self, path):
            status, body = super().get(path)
            return (403, {}) if status == 404 else (status, body)

    got = pr_sizes.refresh(tmp_path, hub=Forbidden(routes), now=NOW)
    # #1 fails, #2 is sized, #3-#7 fail in a row and stop the run before #8
    assert (got["sized"], got["failed"], got["left"]) == (1, 6, 2) and "in a row" in got["stopped"]


def test_github_unreachable_stops_the_run_at_once(tmp_path, monkeypatch):
    _runs(monkeypatch, [f"https://github.com/o/r/pull/{n}" for n in range(1, 6)])

    class Down:
        calls = 0

        def get(self, path):
            Down.calls += 1
            return 0, {}

    got = pr_sizes.refresh(tmp_path, hub=Down(), now=NOW)
    assert (got["sized"], got["failed"], Down.calls) == (0, 0, 1) and "unreachable" in got["stopped"]


def test_prs_github_cant_read_dont_stop_every_later_night(tmp_path, monkeypatch):
    """A run of unreadable PRs stops one night's run, not every night's: the next night goes past them."""
    urls = [f"https://github.com/o/r/pull/{n}" for n in range(1, 8)]
    _runs(monkeypatch, urls)
    routes = {"/repos/o/r/pulls": [], "/repos/o/r/pulls/7": {"state": "closed", "head": {"sha": B}},
              "/repos/o/r/pulls/7/files": [_f("a.py", 5)], "/repos/o/r/pulls/7/commits": [{"sha": B}]}
    first = pr_sizes.refresh(tmp_path, hub=_ReadHub(routes), now=NOW)
    assert (first["sized"], first["failed"]) == (0, pr_sizes.STOP_AFTER) and "in a row" in first["stopped"]
    second = pr_sizes.refresh(tmp_path, hub=_ReadHub(routes), now=NOW + timedelta(days=1))
    assert second["sized"] == 1 and pr_sizes.load(tmp_path)[urls[-1]]["added"] == 5


def test_two_prs_on_one_head_tie_to_the_lower_number_whatever_the_order():
    """The parent must not depend on the order the candidates were listed in."""
    commits = [A, B, C, HEAD]
    assert diff_size.parent(commits, {7: B, 4: B}, own=9, own_head=HEAD) == (4, B)
    assert diff_size.parent(commits, {4: B, 7: B}, own=9, own_head=HEAD) == (4, B)
