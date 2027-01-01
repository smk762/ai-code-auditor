"""ai-audit revalidate: finding a merged fix's patch and base, and which packs it re-checks."""
from __future__ import annotations

import json
import locale
import subprocess
import urllib.error
from pathlib import Path

import pytest
import yaml

from auditor import revalidate as rv


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin"}).stdout.strip()


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for k, v in files.items():
        (repo / k).parent.mkdir(parents=True, exist_ok=True)
        (repo / k).write_text(v)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n", "app/other.py": "X = 1\n"}, "init")
    _git(repo, "checkout", "-qb", "fix")
    fix = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n",
                         "tests/test_calc.py": "def test_add():\n    pass\n"}, "fix calc")
    other = _commit(repo, {"app/other.py": "X = 2\n"}, "other pack")
    _git(repo, "checkout", "-q", "dev")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-ff", "fix", "-m", "Merge fix")
    return repo, {"merge_sha": _git(repo, "rev-parse", "HEAD"), "commit_shas": [fix, other],
                  "url": "u", "pack_ids": ["pack-a"], "merged_at": "2026-11-17T10:00:00Z"}, base


def test_fix_patch_takes_the_files_of_the_commits_that_touched_the_pack(tmp_path) -> None:
    repo, pr, base = _repo(tmp_path)
    got_base, patch, files = rv.fix_patch(repo / ".git", pr, "app/calc.py")
    assert got_base == base and files == ["app/calc.py", "tests/test_calc.py"]
    assert "+    return a + b" in patch and "other.py" not in patch
    assert rv.fix_patch(repo / ".git", pr, "app/missing.py")[1] == ""
    assert rv.fix_patch(repo / ".git", {**pr, "merge_sha": "0" * 40}, "app/calc.py") == ("", "", [])


def test_a_file_whose_name_git_quotes_is_found_and_sent(tmp_path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    base = _commit(repo, {"app/caf\u00e9.py": "X = 1\n", 'app/a"b.py': "Y = 1\n"}, "init")
    fix = _commit(repo, {"app/caf\u00e9.py": "X = 2\n", 'app/a"b.py': "Y = 2\n"}, "fix")
    got, patch, files = rv.fix_patch(repo / ".git", {"merge_sha": fix, "commit_shas": [fix]}, "app/caf\u00e9.py")
    assert got == base and files == ['app/a"b.py', "app/caf\u00e9.py"]
    assert "+X = 2" in patch and "+Y = 2" in patch


def test_a_failed_git_call_is_an_error_not_a_pr_that_changed_nothing(tmp_path) -> None:
    repo, pr, _ = _repo(tmp_path)
    tree = _git(repo, "rev-parse", f"{pr['merge_sha']}^{{tree}}")
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()  # a damaged cache: the commit is there, its files aren't
    out = tmp_path / "out"
    _pack(out, "pack-a", "resolved", "waiver")
    (out / "trust_prs.json").write_text(json.dumps({"prs": [pr]}))
    rep = rv.run(out, post=lambda _b: pytest.fail("nothing to send"), git_dirs={"r": repo / ".git"})
    (got,) = rep["outcomes"]
    assert got["result"] == "error" and "git diff failed" in got["detail"]


def test_a_renamed_file_is_moved_not_copied(tmp_path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    body = "".join(f"def f{i}(a, b):\n    return a + b + {i}\n" for i in range(20))
    base = _commit(repo, {"app/calc.py": body}, "init")
    _git(repo, "checkout", "-qb", "fix")
    _git(repo, "mv", "app/calc.py", "app/math_ops.py")
    fix = _commit(repo, {"app/math_ops.py": body.replace("+ 3\n", "+ 33\n")}, "rename and fix")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "-q", "--no-ff", "fix", "-m", "Merge fix")
    pr = {"merge_sha": _git(repo, "rev-parse", "HEAD"), "commit_shas": [fix], "url": "u", "pack_ids": ["pack-a"]}

    got_base, patch, files = rv.fix_patch(repo / ".git", pr, "app/math_ops.py")
    assert got_base == base and files == ["app/calc.py", "app/math_ops.py"]
    # applied to the base, the patch leaves the tree the merge left: the old path is gone
    _git(repo, "checkout", "-q", base)
    (tmp_path / "fix.patch").write_text(patch)
    _git(repo, "apply", str(tmp_path / "fix.patch"))
    assert not (repo / "app/calc.py").exists() and "+ 33" in (repo / "app/math_ops.py").read_text()


def _pack(out: Path, pid: str, status: str, kind: str = "", repo: str = "r", ptype: str = "nightly") -> None:
    d = {"work_item_id": pid, "kind": ptype, "status": status, "repo": {"name": repo},
         "location": {"file_path": f"/m/{repo}/app/calc.py"},
         "verification": {"evidence": {"kind": kind}} if kind else {}}
    (out / "agent_packs").mkdir(parents=True, exist_ok=True)
    (out / "agent_packs" / f"{pid}.yaml").write_text(yaml.safe_dump(d))


def test_run_picks_waived_and_unverified_packs_and_reports_each(tmp_path) -> None:
    repo, pr, base = _repo(tmp_path)
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    _pack(out, "pack-b", "unverified")
    _pack(out, "pack-c", "resolved", "repro")  # proven already: not a candidate
    _pack(out, "pack-d", "open")
    _pack(out, "pack-e", "resolved", "waiver", ptype="architecture")
    (out / "trust_prs.json").write_text(__import__("json").dumps({"prs": [pr]}))
    sent = []

    def post(body):
        sent.append(body)
        return {"passed": True, "tool": "pytest", "pack": {"updated": True, "evidence": "repro", "reason": "1 test"}}

    rep = rv.run(out, post=post, git_dirs={"r": repo / ".git"})
    assert rep["candidates"] == 2 and rep["counts"] == {"upgraded": 1, "no_pr": 1}
    [body] = sent
    assert body["pack_id"] == "pack-a" and body["revalidate"] and body["base_ref"] == base
    assert (out / rv.REPORT_NAME).exists()
    assert rv.run(out, post=post, git_dirs={"r": repo / ".git"}, dry_run=True)["counts"] == {"unchanged": 1, "no_pr": 1}


def _tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def test_run_with_ids_rechecks_only_those_and_names_the_ones_it_cannot(tmp_path) -> None:
    repo, pr, _ = _repo(tmp_path)
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    _pack(out, "pack-b", "resolved", "waiver")
    _pack(out, "pack-c", "resolved", "repro")
    (out / "trust_prs.json").write_text(json.dumps({"prs": [{**pr, "pack_ids": ["pack-a", "pack-b", "pack-c"]}]}))
    sent = []

    def post(body):
        sent.append(body["pack_id"])
        return {"passed": True, "tool": "pytest", "pack": {"updated": True, "evidence": "repro"}}

    kw = {"post": post, "git_dirs": {"r": repo / ".git"}}
    rep = rv.run(out, ids=["pack-b", "pack-c", "pack-typo"], **kw)
    assert sent == ["pack-b"] and rep["not_candidates"] == ["pack-c", "pack-typo"]
    assert rv.run(out, repo="other", ids=["pack-a"], **kw)["not_candidates"] == ["pack-a"] and sent == ["pack-b"]
    assert rv.run(out, **kw)["not_candidates"] == [] and sorted(sent[1:]) == ["pack-a", "pack-b"]


def test_the_command_passes_its_packs_and_says_which_it_did_not_recheck(tmp_path, monkeypatch, capsys) -> None:
    import cli

    got = {}
    monkeypatch.setattr(rv, "run", lambda out, **kw: got.update(kw) or {
        "candidates": 0, "counts": {}, "outcomes": [], "not_candidates": ["pack-x"]})
    cli._run_revalidate(cli._build_parser().parse_args(["revalidate", "--pack", "pack-x", "--pack", "pack-y"]))
    assert got["ids"] == ["pack-x", "pack-y"] and "pack-x" in capsys.readouterr().out
    cli._run_revalidate(cli._build_parser().parse_args(["revalidate"]))
    assert got["ids"] is None  # no --pack: every candidate, as before


@pytest.mark.parametrize("cached", [True, False])
def test_a_dry_run_writes_nothing_and_fetches_nothing(tmp_path, monkeypatch, cached) -> None:
    """It used to fetch into the cache repository, and with --refresh-prs replace the saved PR list."""
    from auditor import trust_metrics as tm, validate_base

    origin, pr, base = _repo(tmp_path)
    mirror = tmp_path / "mirrors" / "r"
    mirror.parent.mkdir()
    _git(tmp_path, "clone", "-q", str(origin), str(mirror))
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    (out / "trust_prs.json").write_text(json.dumps({"prs": [pr]}))
    monkeypatch.setattr(rv, "mirror_paths", lambda p=None: {"r": mirror})
    asked = []
    monkeypatch.setattr(tm, "suite_repos", lambda p=None: {"r"})
    monkeypatch.setattr(tm, "fetch_agent_prs", lambda *a, **k: asked.append(a) or [])
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.delenv("AI_AUDIT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("AI_AUDIT_VALIDATE_GIT_DIR", raising=False)
    monkeypatch.setenv("AI_AUDIT_VALIDATE_FETCH_TTL_S", "0")
    if cached:
        assert validate_base.resolve_base(mirror, output_dir=out).source == "fetched"
    before = _tree(tmp_path)

    rep = rv.run(out, dry_run=True, refresh_prs=True)
    assert _tree(tmp_path) == before and asked == []
    [o] = rep["outcomes"]  # found from the saved PR list and the git objects already here
    assert (o["result"], o["base"], o["files"]) == ("unchanged", base, ["app/calc.py", "tests/test_calc.py"])


def test_a_pr_without_pack_ids_matches_by_file_when_it_merged_after_the_work_began(tmp_path) -> None:
    repo, pr, base = _repo(tmp_path)
    anon = {**pr, "pack_ids": [], "repo": "r"}
    c = rv.Candidate("pack-a", "r", "app/calc.py", "resolved", "waiver", since="2026-11-17T08:00:00+00:00")
    [(how, got)] = rv.prs_for(c, rv.prs_by_pack([anon]), [anon])
    assert how == "file" and got is anon
    assert rv.prs_for(rv.Candidate("pack-a", "r", "app/calc.py", "resolved", "waiver",
                                   since="2026-11-18T00:00:00+00:00"), {}, [anon]) == []  # merged before
    o = rv.revalidate_one(c, [("file", anon)], repo / ".git", lambda b: {}, dry_run=True)
    assert (o.result, o.matched, o.base) == ("unchanged", "file", base)


def test_retry_days_skips_packs_sent_recently_with_nothing_to_show(tmp_path) -> None:
    repo, pr, _ = _repo(tmp_path)
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    (out / "trust_prs.json").write_text(__import__("json").dumps({"prs": [pr]}))
    calls = []

    def post(body):
        calls.append(body)
        return {"passed": True, "tool": "lint_only", "pack": {"updated": False, "reason": "no stronger evidence"}}

    kw = {"post": post, "git_dirs": {"r": repo / ".git"}}
    assert rv.run(out, retry_days=7, **kw)["counts"] == {"unchanged": 1}
    again = rv.run(out, retry_days=7, **kw)
    assert again["skipped_recent"] == 1 and again["candidates"] == 0 and len(calls) == 1
    assert rv.run(out, **kw)["counts"] == {"unchanged": 1} and len(calls) == 2  # by hand: no wait


def test_poster_waits_out_busy_slots_then_gives_up(monkeypatch) -> None:
    import io
    import urllib.error

    calls, slept = [], []

    def busy(code=429):
        return urllib.error.HTTPError("u", code, "busy", {"Retry-After": "30"}, io.BytesIO(b'{"detail":"busy"}'))

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    replies = [busy(), busy(), _Resp(b'{"passed": true}')]

    def urlopen(req, timeout):
        calls.append(req)
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(rv.urllib.request, "urlopen", urlopen)
    post = rv.api_poster("http://x", busy_wait_s=100, sleep=slept.append)
    assert post({}) == {"passed": True} and slept == [30.0, 30.0] and len(calls) == 3

    replies[:] = [busy()] * 10
    slept.clear()
    try:
        rv.api_poster("http://x", busy_wait_s=45, sleep=slept.append)({})
        raise AssertionError("should give up")
    except urllib.error.HTTPError as exc:
        assert exc.code == 429 and sum(slept) == 45
    replies[:] = [busy(500)]
    try:
        rv.api_poster("http://x", busy_wait_s=100, sleep=slept.append)({})
        raise AssertionError("a 500 is not busy")
    except urllib.error.HTTPError as exc:
        assert exc.code == 500


def test_an_error_is_not_an_attempt(tmp_path) -> None:
    repo, pr, _ = _repo(tmp_path)
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    (out / "trust_prs.json").write_text(__import__("json").dumps({"prs": [pr]}))

    def post(body):
        raise OSError("refused")

    kw = {"post": post, "git_dirs": {"r": repo / ".git"}, "retry_days": 7}
    assert rv.run(out, **kw)["counts"] == {"error": 1}
    assert rv.run(out, **kw)["skipped_recent"] == 0  # retried on the next run


def test_a_pack_that_raises_does_not_lose_the_attempts_already_sent(tmp_path) -> None:
    repo, pr, _ = _repo(tmp_path)
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    _pack(out, "pack-b", "resolved", "waiver")
    pr["pack_ids"] = ["pack-a", "pack-b"]
    (out / "trust_prs.json").write_text(__import__("json").dumps({"prs": [pr]}))
    calls = []

    def post(body):
        calls.append(body["pack_id"])
        if len(calls) == 2:
            raise RuntimeError("the validator's answer could not be read")
        return {"passed": True, "tool": "lint_only", "pack": {"updated": False, "reason": "no stronger evidence"}}

    kw = {"post": post, "git_dirs": {"r": repo / ".git"}, "retry_days": 7}
    rep = rv.run(out, **kw)
    assert rep["counts"] == {"unchanged": 1, "error": 1}
    assert list(rep["attempts"]) == calls[:1]  # the one that was sent waits retry_days
    again = rv.run(out, **kw)  # only the pack that failed is sent again
    assert again["skipped_recent"] == 1 and calls[2:] == calls[1:2]


@pytest.mark.parametrize("fail", [TimeoutError("timed out"), urllib.error.URLError(TimeoutError("timed out"))])
def test_no_answer_in_time_is_an_attempt_not_a_nightly_retry(tmp_path, fail) -> None:
    """A client timeout was an error, retried every night while the server ran the same slow suite again."""
    repo, pr, _ = _repo(tmp_path)
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    (out / "trust_prs.json").write_text(__import__("json").dumps({"prs": [pr]}))

    def post(body):
        raise fail

    kw = {"post": post, "git_dirs": {"r": repo / ".git"}, "retry_days": 7}
    assert rv.run(out, **kw)["counts"] == {"timeout": 1}
    again = rv.run(out, **kw)
    assert again["skipped_recent"] == 1 and again["counts"] == {}  # waits retry_days like a judged run


def test_the_per_run_timeout_and_the_http_wait_follow_the_validator_limit(tmp_path, set_limits) -> None:
    from auditor import validate_client

    set_limits({"validate.test_timeout_s": 1000})
    assert validate_client.request_timeout_s() == 3 * 1000 + 600
    assert validate_client.request_timeout_s(200) == 3 * 200 + 600
    repo, pr, _ = _repo(tmp_path)
    out = tmp_path / "reports"
    _pack(out, "pack-a", "resolved", "waiver")
    (out / "trust_prs.json").write_text(__import__("json").dumps({"prs": [pr]}))
    sent: list = []
    rv.run(out, post=lambda body: sent.append(body) or {"passed": False, "errors": ["tests timed out after 1000s"]},
           git_dirs={"r": repo / ".git"})
    assert sent[0]["timeout_s"] is None  # the route applies validate.test_timeout_s


def test_api_poster_refuses_without_an_audit_api_base(monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setattr(rv.urllib.request, "urlopen", lambda *a, **k: pytest.fail("no request without a base"))
    with pytest.raises(ValueError, match="AI_AUDIT_PUBLIC_BASE_URL"):
        rv.api_poster(busy_wait_s=0)({})


def test_a_pr_listed_twice_is_tried_once() -> None:
    pr = {"url": "u/pull/9", "repo": "r", "merge_sha": "a" * 40, "merged_at": "2026-11-18T00:00:00+00:00",
          "pack_ids": []}
    c = rv.Candidate("pack-a", "r", "app/calc.py", "resolved", "waiver", since="2026-11-17T08:00:00+00:00")
    assert rv.prs_for(c, {}, [pr, dict(pr)]) == [("file", pr)]


def test_url_less_prs_are_not_deduplicated_into_one() -> None:
    # pack-ai-code-auditor-09ac91f508: a PR with no url gave the dedup key None, so every later
    # url-less PR was dropped as a repeat of the first
    prs = [{"repo": "r", "merge_sha": "a" * 40, "merged_at": "2026-11-18T00:00:00+00:00", "pack_ids": []},
           {"repo": "r", "merge_sha": "b" * 40, "merged_at": "2026-11-18T01:00:00+00:00", "pack_ids": []}]
    c = rv.Candidate("pack-a", "r", "app/calc.py", "resolved", "waiver", since="2026-11-17T08:00:00+00:00")
    assert [pr["merge_sha"] for _, pr in rv.prs_for(c, {}, prs)] == ["a" * 40, "b" * 40]
    # a url-less named PR must not swallow the url-less file-matched ones either
    assert [pr["merge_sha"] for _, pr in rv.prs_for(c, {"pack-a": [prs[0]]}, prs)] == ["a" * 40, "b" * 40]


def test_a_url_less_pr_listed_twice_is_still_tried_once() -> None:
    pr = {"repo": "r", "number": 12, "merge_sha": "a" * 40, "merged_at": "2026-11-18T00:00:00+00:00", "pack_ids": []}
    c = rv.Candidate("pack-a", "r", "app/calc.py", "resolved", "waiver", since="2026-11-17T08:00:00+00:00")
    assert rv.prs_for(c, {}, [pr, dict(pr)]) == [("file", pr)]


def test_api_poster_refuses_a_non_http_base(monkeypatch) -> None:
    # a file:// API base would read a local file instead of calling the audit API
    monkeypatch.setattr(rv.urllib.request, "urlopen", lambda *a, **k: pytest.fail("no request to a file: URL"))
    with pytest.raises(ValueError, match="only http"):
        rv.api_poster("file:///etc/passwd#", busy_wait_s=0)({})


def test_api_poster_caps_the_validate_patch_response(monkeypatch) -> None:
    # pack-ai-code-auditor-8132acb6a0
    from auditor import validate_client

    huge = b'{"passed": true, "pad": "' + b"a" * (10 * 1024 * 1024 + 64) + b'"}'
    seen: list[int | None] = []

    class _Huge:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n: int | None = None) -> bytes:
            seen.append(n)
            return huge if n is None or n < 0 else huge[:n]

    monkeypatch.setattr(validate_client.http_open, "urlopen", lambda req, timeout=None: _Huge())
    with pytest.raises(ValueError, match="exceeded"):
        validate_client.api_poster("http://api.test", timeout_s=1, busy_wait_s=0)({})
    assert seen and seen[0] is not None and seen[0] > 0


def test_fix_patch_rejects_rebased_chain_whose_code_differs_despite_an_empty_commit(tmp_path) -> None:
    """pack-ai-code-auditor-0e6c638866: one empty commit must not drop patch-id comparison on the other commits."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n"}, "init")
    _git(repo, "checkout", "-qb", "pr")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty marker")
    c1 = _git(repo, "rev-parse", "HEAD")
    c2 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty marker")
    d2 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a * b\n"}, "fix add")
    pr = {"merge_sha": d2, "commit_shas": [c1, c2], "number": 7, "url": "u", "pack_ids": ["pack-a"]}
    assert rv.fix_patch(repo / ".git", pr, "app/calc.py") == ("", "", [])


def test_a_hung_patch_id_is_unidentifiable_and_does_not_abort(tmp_path, monkeypatch) -> None:
    """A git patch-id that exceeds its timeout must mark that commit unidentifiable, not abort the pass.

    Nightly revalidate reaches ``_patch_id`` from ``revalidate_one`` while matching a rebase merge.
    ``subprocess.run(..., timeout=120)`` raises ``TimeoutExpired``; that used to propagate out of the
    pass. The empty string is the same sentinel as an empty or binary diff, so message fallback still runs.
    """
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n"}, "init")
    _git(repo, "checkout", "-qb", "pr")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty marker")
    c1 = _git(repo, "rev-parse", "HEAD")
    c2 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty marker")
    d2 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    pr = {"merge_sha": d2, "commit_shas": [c1, c2], "number": 7, "url": "u", "pack_ids": ["pack-a"]}

    real = subprocess.run
    hung: list[list[str]] = []

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "patch-id" in cmd:
            hung.append(list(cmd))
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 120))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(rv.subprocess, "run", run)
    c = rv.Candidate("pack-a", "r", "app/calc.py", "resolved", "waiver")
    o = rv.revalidate_one(c, [("named", pr)], repo / ".git",
                          lambda body: {"passed": True, "tool": "pytest", "pack": {}}, dry_run=True)
    assert hung and o.result == "unchanged" and o.files == ["app/calc.py"]


def test_fix_patch_distinguishes_binary_commits_even_with_the_same_message(tmp_path) -> None:
    """pack-ai-code-auditor-46169d5753: binary-only commits produce distinct content patch-ids."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    (repo / "assets").mkdir()
    (repo / "assets/logo.bin").write_bytes(b"\x00\x01\x02\x03")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n"}, "init")
    base = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-qb", "pr")
    c1 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    (repo / "assets/logo.bin").write_bytes(b"\x00\x01\x02\xff")
    _git(repo, "add", "assets/logo.bin")
    _git(repo, "commit", "-qm", "update asset")
    c2 = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-q", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    (repo / "assets/logo.bin").write_bytes(b"\x00\x01\x02\xee")
    _git(repo, "add", "assets/logo.bin")
    _git(repo, "commit", "-qm", "update asset")
    d2 = _git(repo, "rev-parse", "HEAD")

    pr = {"merge_sha": d2, "commit_shas": [c1, c2], "number": 7, "url": "u", "pack_ids": ["pack-a"]}
    assert rv.fix_patch(repo / ".git", pr, "app/calc.py") == ("", "", [])

    # Identical binary replay still matches even if its commit message changed
    _git(repo, "reset", "--hard", "-q", base)
    e1_base = base
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    (repo / "assets/logo.bin").write_bytes(b"\x00\x01\x02\xff")
    _git(repo, "add", "assets/logo.bin")
    _git(repo, "commit", "-qm", "update asset [rebased]")
    e2 = _git(repo, "rev-parse", "HEAD")
    got_base, patch, files = rv.fix_patch(repo / ".git", {**pr, "merge_sha": e2}, "app/calc.py")
    assert got_base == e1_base and files == ["app/calc.py"] and "+    return a + b" in patch


def test_fix_patch_refuses_to_match_on_mode_change_or_git_diff_failure(tmp_path, monkeypatch) -> None:
    """pack-ai-code-auditor-46169d5753: unidentifiable diffs (mode change, git failure) return None and never match."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n", "app/other.py": "X = 1\n"}, "init")

    _git(repo, "checkout", "-qb", "pr")
    c1 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    (repo / "app/calc.py").chmod(0o755)
    _git(repo, "add", "app/calc.py")
    _git(repo, "commit", "-qm", "chmod")
    c2 = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-fq", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    (repo / "app/other.py").chmod(0o755)
    _git(repo, "add", "app/other.py")
    _git(repo, "commit", "-qm", "chmod")
    d2 = _git(repo, "rev-parse", "HEAD")

    pr = {"merge_sha": d2, "commit_shas": [c1, c2], "number": 7, "url": "u", "pack_ids": ["pack-a"]}
    assert rv.fix_patch(repo / ".git", pr, "app/calc.py") == ("", "", [])

    # Also verify a diff-tree failure returns None and refuses to match by commit message
    _git(repo, "checkout", "-qb", "pr2", "pr~2")
    p1 = _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    p2 = _commit(repo, {"app/other.py": "X = 2\n"}, "other")
    _git(repo, "checkout", "-qb", "dev2", "pr~2")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a + b\n"}, "fix add")
    q2 = _commit(repo, {"app/other.py": "X = 999\n"}, "other")

    real_git = rv._git

    def failing_diff_tree(git_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "diff-tree" and "-p" in args:
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: bad object")
        return real_git(git_dir, *args)

    monkeypatch.setattr(rv, "_git", failing_diff_tree)
    pr2 = {"merge_sha": q2, "commit_shas": [p1, p2], "number": 8, "url": "u", "pack_ids": ["pack-a"]}
    assert rv.fix_patch(repo / ".git", pr2, "app/calc.py") == ("", "", [])


def _commit_bytes(repo: Path, name: str, body: bytes, msg: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_non_ascii_diff_keeps_a_real_patch_id(tmp_path) -> None:
    """pack-ai-code-auditor-74a24d2b67: non-ASCII diffs must not be decoded with the C/ASCII locale codec.

    Nightly revalidate reaches patch-id from ``revalidate_one`` while matching a rebase merge.
    ``diff-tree`` and ``patch-id`` ran with ``text=True`` and no encoding, so Python used the process
    locale. Under the C locale that is ASCII: a patch with non-ASCII bytes (or any byte the locale
    codec rejects) raised ``UnicodeDecodeError``, or was swallowed as ``""`` — the empty-commit
    sentinel — so two different commits with the same message looked identical.
    """
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _commit(repo, {"app/calc.py": "def add(a, b):\n    return a - b\n"}, "init")
    left = "def add(a, b):\n    return a + b  # café\n".encode() + b"\xff\n"
    right = "def add(a, b):\n    return a * b  # café\n".encode() + b"\xfe\n"

    _git(repo, "checkout", "-qb", "pr")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty marker")
    c1 = _git(repo, "rev-parse", "HEAD")
    c2 = _commit_bytes(repo, "app/calc.py", left, "fix add")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty marker")
    d2 = _commit_bytes(repo, "app/calc.py", right, "fix add")
    pr = {"merge_sha": d2, "commit_shas": [c1, c2], "number": 7, "url": "u", "pack_ids": ["pack-a"]}

    saved = locale.setlocale(locale.LC_ALL)
    try:
        locale.setlocale(locale.LC_ALL, "C")
        c = rv.Candidate("pack-a", "r", "app/calc.py", "resolved", "waiver")
        o = rv.revalidate_one(c, [("named", pr)], repo / ".git",
                              lambda body: {"passed": True, "tool": "pytest", "pack": {}}, dry_run=True)
        # Different non-ASCII bodies, same message: a collapsed "" id would match via the message
        # fallback and dry-run as unchanged. Undecodable input must not do that, nor abort the pass.
        assert o.result == "no_patch"
    finally:
        locale.setlocale(locale.LC_ALL, saved)
