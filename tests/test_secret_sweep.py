"""conductor/secret_sweep.py: repos scanned for committed secrets and nothing else."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

import conductor.mirrors as cm
import conductor.scanners as sc
import conductor.secret_sweep as sw
from auditor.contracts import Finding
from conductor.briefing import build_briefing
from conductor.scanner_failures import scanner_keys
from conductor.schemas import FindingsSummary, RestWindowInfo
from conductor.wrapup import build_status

ROOT = Path(__file__).resolve().parents[1]
URL = "https://github.com/o/demo.git"


def _list(tmp_path: Path, text: str = f"repos:\n  - name: demo\n    url: {URL}\n") -> list[Path]:
    path = tmp_path / "list.yaml"
    path.write_text(text, encoding="utf-8")
    return [path]


def _finding(line: int = 3) -> Finding:
    return Finding(id="1", type="secret", severity="HIGH", repo="demo.git", file_path="a.py", line=line, title="t",
                   description="d", evidence="VALUE", recommendation="", source="gitleaks")


def _scan(monkeypatch: pytest.MonkeyPatch, findings: list[Finding], error: str = "") -> list[tuple]:
    calls: list[tuple] = []

    def run(repo: Path, out: Path, tools: tuple[str, ...]) -> sc.ScannerResult:
        calls.append((repo, tools))
        return sc.ScannerResult(out, {"gitleaks": len(findings)}, findings, "", {}, error)

    monkeypatch.setattr(sw, "fetch_bare_clone", lambda _url, _clone: "")
    monkeypatch.setattr(sw, "run_scanners", run)
    return calls


def test_the_listed_repos_are_not_in_the_scan_set() -> None:
    listed = sw.load_repos([ROOT / sw.CONFIG])
    scanned = {r["name"] for r in yaml.safe_load((ROOT / "config/ecosystem.yaml").read_text(encoding="utf-8"))["repos"]}
    assert listed and not set(listed) & scanned


def test_a_hit_is_a_decision_without_its_value(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _scan(monkeypatch, [_finding(n) for n in range(1, 8)])
    res = sw.sweep(tmp_path, {}, _list(tmp_path))
    assert [c[1] for c in calls] == [("gitleaks",)]  # no other scanner
    assert res.scanned == ["demo"] and res.hits == 7 and not res.errors
    assert [d.id for d in res.decisions] == ["secret-demo"]
    assert "a.py:1" in res.decisions[0].summary and "and 2 more" in res.decisions[0].summary
    assert "VALUE" not in res.decisions[0].summary


def test_a_hit_names_its_rule_and_commit_and_the_briefing_stays_speakable(monkeypatch: pytest.MonkeyPatch,
                                                                         tmp_path: Path) -> None:
    hit = _finding()
    hit.file_path = "web/vendor/dh/manifest.json"
    hit.title = f"generic-api-key has detected secret for file {hit.file_path} at commit {'ab' * 20}."
    _scan(monkeypatch, [hit])
    res = sw.sweep(tmp_path, {}, _list(tmp_path))
    assert "generic-api-key in web/vendor/dh/manifest.json:3 at commit abababababab." in res.decisions[0].summary
    status = build_status(run_id="r", ended_reason="completed", window=RestWindowInfo("22:00", "06:00"), repos=[],
                          scanner_counts={}, findings=FindingsSummary(), draft_prs=[], decisions_needed=res.decisions,
                          worker_stats={})
    said, speakable = build_briefing(status)
    assert speakable and "manifest.json:3" in said and "web/vendor" not in said


def test_a_dispositioned_hit_is_dropped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _scan(monkeypatch, [_finding()])
    res = sw.sweep(tmp_path, {sc.fingerprint("secret", "a.py", "t"): {"decision": "rejected"}}, _list(tmp_path))
    assert not res.decisions and res.hits == 0


def test_a_failed_scan_is_an_error_not_a_clean_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _scan(monkeypatch, [], error="gitleaks failed (exit 2)")
    res = sw.sweep(tmp_path, {}, _list(tmp_path))
    assert res.scanned == [] and res.errors == ["demo: gitleaks failed (exit 2)"]


def test_a_failed_fetch_is_gitleaks_error_and_the_next_repo_still_runs(monkeypatch: pytest.MonkeyPatch,
                                                                        tmp_path: Path) -> None:
    lists = _list(tmp_path, f"repos:\n  - {{name: demo, url: '{URL}'}}\n  - {{name: two, url: '{URL}'}}\n")
    _scan(monkeypatch, [])
    monkeypatch.setattr(sw, "fetch_bare_clone", lambda _url, clone: "fetch failed (auth)" if clone.name == "demo.git" else "")
    res = sw.sweep(tmp_path, {}, lists)
    assert res.scanned == ["two"]
    assert [scanner_keys(e) for e in res.errors] == [{"gitleaks"}]


@pytest.mark.parametrize("text", ["repos: demo\n", "[]\n", "a: [\n", "repos:\n  - name: ../x\n    url: " + URL,
                                  "repos:\n  - name: demo\n"])
def test_a_list_that_cannot_be_read_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    calls = _scan(monkeypatch, [])
    res = sw.sweep(tmp_path, {}, _list(tmp_path, text))
    assert calls == [] and res.scanned == []
    assert scanner_keys(res.errors[0]) == {"gitleaks"}


def test_a_missing_host_list_is_no_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _scan(monkeypatch, [])
    res = sw.sweep(tmp_path, {}, [*_list(tmp_path), tmp_path / "none.yaml"])
    assert res.scanned == ["demo"] and not res.errors


def test_a_profile_sweeps_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _scan(monkeypatch, [])
    monkeypatch.setattr(sw.profile, "active", object)
    assert sw.sweep(tmp_path, {}, _list(tmp_path)).scanned == [] and calls == []


def test_fetch_clones_then_follows_the_remote(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    origin, clone = tmp_path / "origin", tmp_path / "c" / "demo.git"

    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                              check=True, capture_output=True, text=True, timeout=30).stdout.strip()

    origin.mkdir()
    git(origin, "init", "-q", "-b", "dev")
    git(origin, "commit", "-q", "--allow-empty", "-m", "one")
    assert cm.fetch_bare_clone(str(origin), clone).startswith("refusing to clone")  # https and ssh only
    for i, (key, value) in enumerate([(f"url.{tmp_path}/.insteadOf", "https://forge.test/"),
                                      ("protocol.file.allow", "always")]):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    url = "https://forge.test/origin"
    assert cm.fetch_bare_clone(url, clone) == ""
    git(origin, "commit", "-q", "--allow-empty", "-m", "two")
    assert cm.fetch_bare_clone(url, clone) == ""
    assert git(clone, "rev-parse", "dev") == git(origin, "rev-parse", "dev")
    assert cm.fetch_bare_clone("https://forge.test/gone", tmp_path / "c" / "x.git").startswith("fetch failed (")


def test_only_the_named_scanner_runs_and_counts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bin_dir, repo = tmp_path / "bin", tmp_path / "repo"
    bin_dir.mkdir()
    repo.mkdir()
    for tool in ("semgrep", "gitleaks", "osv-scanner"):
        exe = bin_dir / tool
        exe.write_text(f'#!/bin/sh\necho "$0" >> "{tmp_path}/ran.$1"\nexit 0\n')
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    res = sc.run_scanners(repo, tmp_path / "out", tools=("gitleaks",))
    assert res.error == "" and res.counts == {"gitleaks": 0}
    assert set(res.exit_codes) == {"gitleaks"}
    assert not (tmp_path / "ran.scan").exists()  # semgrep and osv-scanner both start with `scan`
    with pytest.raises(ValueError, match="unknown scanners"):
        sc.run_scanners(repo, tmp_path / "out", tools=("nope",))
