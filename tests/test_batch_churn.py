"""The nightly batch defers files that are still changing, for at most MAX_DEFER_DAYS (auditor/batch_review.py)."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import auditor.batch_review as br
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit
from tests.test_llm_cache import _FakeBatches
from tests.fake_sdk import FakeSDK

H = 3600


def _commit(repo: Path, files: dict[str, str], hours_ago: float) -> None:
    for name, text in files.items():
        (repo / name).write_text(text)
    when = f"@{int(time.time() - hours_ago * H)} +0000"
    env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm",
                    "c"], check=True, env=env)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "dev", str(r)], check=True)
    _commit(r, {"noisy.py": "a=1\n", "once.py": "b=1\n", "settled.py": "c=1\n"}, 200)
    _commit(r, {"noisy.py": "a=2\n", "settled.py": "c=2\n"}, 48)
    _commit(r, {"settled.py": "c=3\n"}, 30)
    _commit(r, {"noisy.py": "a=3\n", "once.py": "b=2\n"}, 2)
    return r


def test_only_a_file_changed_again_within_a_day_counts_as_churning(repo: Path) -> None:
    # noisy: changed 48 h and 2 h ago. once: changed once in the window. settled: twice, but last 30 h ago.
    assert br.churning_files(repo) == {(repo / "noisy.py").resolve()}
    assert br.churning_files(repo / "missing") == set()  # not a checkout: nothing deferred


def test_a_path_starting_with_at_is_a_file_not_a_commit_time(repo: Path) -> None:
    # An npm scope directory (@types/..., @scope/...) printed by `git log --name-only` once read as a timestamp.
    (repo / "@scope").mkdir()
    _commit(repo, {"@scope/pkg.js": "x=1\n"}, 20)
    _commit(repo, {"@scope/pkg.js": "x=2\n"}, 1)
    assert br.churning_files(repo) == {(repo / "noisy.py").resolve(), (repo / "@scope" / "pkg.js").resolve()}


def test_rename_keeps_the_old_path_changes_in_the_churn_count(repo: Path) -> None:
    _commit(repo, {"legacy.py": "value = 1\n"}, 20)
    _commit(repo, {"legacy.py": "value = 2\n"}, 2)
    (repo / "legacy.py").rename(repo / "current.py")
    _commit(repo, {}, 1)

    assert (repo / "legacy.py").resolve() in br.churning_files(repo, min_changes=3)


def test_a_churning_file_waits_then_is_reviewed_after_max_defer_days(
        repo: Path, cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    files = [repo / "noisy.py", repo / "once.py"]
    units = {str(f): CodeUnit(id=f.stem, repo="r", file_path=str(f), symbol=f.stem, kind="module",
                              language="python", start_line=1, end_line=1, raw_text=f.read_text())
             for f in files}
    monkeypatch.setattr(br, "resolve_scan_root", lambda r: repo)
    monkeypatch.setattr(br, "scan_repo", lambda r: [str(f) for f in files])
    monkeypatch.setattr(br, "extract_code_units", lambda name, f: [units[str(f)]])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    fake = _FakeBatches("[]")
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: FakeSDK(SimpleNamespace(batches=fake)))
    repos = [RepoConfig(name="r", path=str(repo))]

    stats = br.prefetch_reviews(repos, poll_s=0)
    assert stats.submitted == 1 and stats.deferred_churn == 1  # once.py reviewed tonight, noisy.py waits
    assert [r["params"]["messages"][0]["content"][-1]["text"].count("b=2") for r in fake.created[0]] == [1]
    state_path = cache_env.with_name(br.DEFER_STATE)
    state = json.loads(state_path.read_text())
    assert list(state) == [f"r::{(repo / 'noisy.py').resolve()}"]

    # Three days after its first deferral, a file that is still churning is reviewed anyway, and leaves the state.
    state_path.write_text(json.dumps({k: v - br.MAX_DEFER_DAYS * 86400 for k, v in state.items()}))
    stats = br.prefetch_reviews(repos, poll_s=0)
    assert stats.submitted == 1 and stats.deferred_churn == 0
    assert json.loads(state_path.read_text()) == {}


def test_deferral_can_be_turned_off_and_a_dry_run_writes_no_state(
        repo: Path, cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    f = repo / "noisy.py"
    unit = CodeUnit(id="n", repo="r", file_path=str(f), symbol="n", kind="module", language="python",
                    start_line=1, end_line=1, raw_text=f.read_text())
    monkeypatch.setattr(br, "resolve_scan_root", lambda r: repo)
    monkeypatch.setattr(br, "scan_repo", lambda r: [str(f)])
    monkeypatch.setattr(br, "extract_code_units", lambda name, p: [unit])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    repos = [RepoConfig(name="r", path=str(repo))]

    assert br.prefetch_reviews(repos, dry_run=True).deferred_churn == 1
    assert not cache_env.with_name(br.DEFER_STATE).exists()
    monkeypatch.setenv("AI_AUDIT_BATCH_DEFER_CHURN", "0")
    stats = br.prefetch_reviews(repos, dry_run=True)
    assert stats.deferred_churn == 0 and stats.candidates == 1


def test_deferral_state_of_repos_not_scanned_tonight_is_kept(
        repo: Path, cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Only repos scanned tonight may drop entries: another repo's (not in this run, disabled, or unreadable) keep their
    # first-deferral date, or their MAX_DEFER_DAYS clock would restart.
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    f = repo / "once.py"
    unit = CodeUnit(id="o", repo="r", file_path=str(f), symbol="o", kind="module", language="python",
                    start_line=1, end_line=1, raw_text=f.read_text())

    def scan(r: RepoConfig) -> list[str]:
        if r.name == "broken":
            raise OSError("mirror unreadable")
        return [str(f)]

    monkeypatch.setattr(br, "resolve_scan_root", lambda r: repo)
    monkeypatch.setattr(br, "scan_repo", scan)
    monkeypatch.setattr(br, "extract_code_units", lambda name, p: [unit])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    fake = _FakeBatches("[]")
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: FakeSDK(SimpleNamespace(batches=fake)))
    state_path = cache_env.with_name(br.DEFER_STATE)
    first = time.time() - 86400
    prior = {"other::/m/a.py": first, "off::/m/b.py": first, "broken::/m/c.py": first,
             f"r::{(repo / 'gone.py').resolve()}": first}
    state_path.write_text(json.dumps(prior))
    repos = [RepoConfig(name="r", path=str(repo)), RepoConfig(name="off", path=str(repo), enabled=False),
             RepoConfig(name="broken", path=str(repo))]

    br.prefetch_reviews(repos, poll_s=0)
    # r was scanned: its entry for a file no longer deferred (here, gone) drops out.
    assert json.loads(state_path.read_text()) == {k: v for k, v in prior.items() if not k.startswith("r::")}


def test_an_overdue_file_the_budget_cuts_keeps_its_first_date(
        repo: Path, cache_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-ec25139a80: a churning file past MAX_DEFER_DAYS left the state before the budget fit, so
    # when the budget cut its units it went unreviewed and its next night restarted the MAX_DEFER_DAYS clock.
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    f = repo / "noisy.py"
    unit = CodeUnit(id="n", repo="r", file_path=str(f), symbol="n", kind="module", language="python",
                    start_line=1, end_line=1, raw_text=f.read_text())
    monkeypatch.setattr(br, "resolve_scan_root", lambda r: repo)
    monkeypatch.setattr(br, "scan_repo", lambda r: [str(f)])
    monkeypatch.setattr(br, "extract_code_units", lambda name, p: [unit])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    fake = _FakeBatches("[]")
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: FakeSDK(SimpleNamespace(batches=fake)))
    state_path = cache_env.with_name(br.DEFER_STATE)
    key = f"r::{f.resolve()}"
    first = time.time() - br.MAX_DEFER_DAYS * 86400 - 60
    state_path.write_text(json.dumps({key: first}))
    repos = [RepoConfig(name="r", path=str(repo))]

    real_ledger = br.get_ledger()
    monkeypatch.setattr(br, "get_ledger", lambda: SimpleNamespace(remaining=lambda lane: 0.0,
                                                                  mean_output_tokens=real_ledger.mean_output_tokens))
    stats = br.prefetch_reviews(repos, poll_s=0)
    assert stats.deferred_churn == 0 and stats.deferred_for_budget == 1 and stats.submitted == 0
    assert json.loads(state_path.read_text()) == {key: first}

    monkeypatch.setattr(br, "get_ledger", lambda: real_ledger)  # with budget it is sent, and only then leaves
    stats = br.prefetch_reviews(repos, poll_s=0)
    assert stats.submitted == 1
    assert json.loads(state_path.read_text()) == {}


def test_oversize_unit_does_not_keep_overdue_churn_state_forever(
        repo: Path, cache_env: Path, monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    """pack-ai-code-auditor-17b5008975: an oversize unit in an overdue churning file is never submitted, so
    it must not keep the file's entry in DEFER_STATE once its reviewable units are handled."""
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-haiku-5-5")
    set_limits({"scan.max_unit_chars": 50})
    f = repo / "noisy.py"
    small = CodeUnit(id="small", repo="r", file_path=str(f), symbol="small", kind="function", language="python",
                     start_line=1, end_line=1, raw_text="x = 1\n")
    huge = CodeUnit(id="huge", repo="r", file_path=str(f), symbol="huge", kind="function", language="python",
                    start_line=2, end_line=10, raw_text="y = '" + "a" * 100 + "'\n")
    monkeypatch.setattr(br, "resolve_scan_root", lambda r: repo)
    monkeypatch.setattr(br, "scan_repo", lambda r: [str(f)])
    monkeypatch.setattr(br, "extract_code_units", lambda name, p: [small, huge])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    fake = _FakeBatches("[]")
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: FakeSDK(SimpleNamespace(batches=fake)))
    state_path = cache_env.with_name(br.DEFER_STATE)
    key = f"r::{f.resolve()}"
    state_path.write_text(json.dumps({key: time.time() - br.MAX_DEFER_DAYS * 86400 - 60}))
    stats = br.prefetch_reviews([RepoConfig(name="r", path=str(repo))], poll_s=0)
    assert stats.submitted == 1 and stats.skipped_oversize == 1
    assert json.loads(state_path.read_text()) == {}
