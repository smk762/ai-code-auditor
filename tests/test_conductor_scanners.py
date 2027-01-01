from __future__ import annotations

import json
from pathlib import Path

import pytest

from conductor.scanners import fingerprint, sarif_to_findings


def test_fingerprint_stable():
    assert fingerprint("semgrep", "a.py", "foo") == fingerprint("semgrep", "a.py", "foo")
    assert fingerprint("semgrep", "a.py", "foo") != fingerprint("semgrep", "b.py", "foo")


def test_sarif_to_findings(tmp_path: Path):
    sarif = {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "semgrep", "rules": [{"id": "x.y"}]}},
                "results": [
                    {
                        "ruleId": "x.y",
                        "level": "error",
                        "message": {"text": "bad thing"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "src/app.py"},
                                    "region": {"startLine": 10},
                                }
                            }
                        ],
                    }
                ],
            }
        ],
    }
    path = tmp_path / "semgrep.sarif"
    path.write_text(json.dumps(sarif), encoding="utf-8")
    findings = sarif_to_findings(path, source="semgrep", repo="argus-lens")
    assert len(findings) == 1
    assert findings[0].severity == "HIGH"
    assert findings[0].file_path == "src/app.py"
    assert findings[0].repo == "argus-lens"


def _result(rule: str, file: str, line: int, text: str) -> dict:
    return {
        "ruleId": rule,
        "message": {"text": text},
        "locations": [{"physicalLocation": {"artifactLocation": {"uri": file}, "region": {"startLine": line}}}],
    }


def _ids(tmp_path: Path, runs: list[list[dict]]) -> list[str]:
    path = tmp_path / "semgrep.sarif"
    path.write_text(json.dumps({"runs": [{"results": r} for r in runs]}), encoding="utf-8")
    return [f.id for f in sarif_to_findings(path, source="semgrep", repo="r")]


def test_finding_ids_do_not_shift_when_an_earlier_result_disappears(tmp_path: Path):
    a = _result("x.y", "a.py", 10, "first")
    b = _result("x.y", "a.py", 20, "second")
    both = _ids(tmp_path, [[a, b]])
    only_b = _ids(tmp_path, [[b]])
    assert both[1] == only_b[0]


def test_finding_ids_do_not_collide_across_runs(tmp_path: Path):
    ids = _ids(tmp_path, [[_result("x.y", "a.py", 10, "m")], [_result("x.y", "a.py", 99, "other")]])
    assert len(set(ids)) == 2
    dup = _result("x.y", "a.py", 10, "m")
    assert len(set(_ids(tmp_path, [[dup, dup]]))) == 2  # exact duplicates still get distinct ids


def test_failed_scanner_run_is_reported_not_clean(tmp_path: Path, monkeypatch):
    import conductor.scanners as sc

    def crash(*a, **kw):
        return 2

    monkeypatch.setattr(sc, "_run_in_group", crash)
    res = sc.run_scanners(tmp_path, tmp_path / "out")
    assert res.findings == []
    assert res.error
    assert res.exit_codes.get("run-scanners") == 2


def test_scanner_run_has_a_timeout(tmp_path: Path, monkeypatch):
    import subprocess

    import conductor.scanners as sc

    seen = {}

    def hang(*a, **kw):
        seen["timeout"] = kw.get("timeout")
        if kw.get("timeout") is None:
            raise AssertionError("scanner run without a timeout")
        raise subprocess.TimeoutExpired(a[0], kw["timeout"])

    monkeypatch.setattr(sc, "_run_in_group", hang)
    monkeypatch.setenv("AI_AUDIT_SCANNER_TIMEOUT_S", "5")
    res = sc.run_scanners(tmp_path, tmp_path / "out")
    assert seen["timeout"] == 5
    assert "timed out" in res.error
    assert res.exit_codes.get("run-scanners") == 124


def test_a_missing_scanner_makes_the_run_incomplete(tmp_path: Path, monkeypatch):
    import conductor.scanners as sc

    def script(args, *, env, stdout, timeout):
        out = Path(env["SECURITY_OUT"])
        for t in sc.SCANNER_TOOLS:
            (out / f"{t}.sarif").write_text('{"version":"2.1.0","runs":[]}', encoding="utf-8")
        (out / "exit-codes.txt").write_text("semgrep=1\ngitleaks=127\nosv=0\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(sc, "_run_in_group", script)
    res = sc.run_scanners(tmp_path, tmp_path / "out")
    assert "gitleaks not installed" in res.error
    assert "semgrep" not in res.error  # 1 means it found something, not that it failed
    assert res.exit_codes["run-scanners"] == 1


def _stub(bin_dir: Path, name: str, rc: int) -> None:
    # Writes an empty SARIF to the path after the output flag, then exits with rc.
    body = (
        "#!/usr/bin/env bash\n"
        'while [ $# -gt 0 ]; do case "$1" in --sarif-output=*) f="${1#*=}";;'
        ' --report-path|--output-file) shift; f="$1";; esac; shift; done\n'
        '[ -n "${f:-}" ] && echo \'{"version":"2.1.0","runs":[]}\' > "$f"\n'
        f"exit {rc}\n"
    )
    p = bin_dir / name
    p.write_text(body, encoding="utf-8")
    p.chmod(0o755)


def test_the_script_records_each_scanners_real_exit_code(tmp_path: Path):
    import os
    import subprocess

    import conductor.scanners as sc

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "semgrep", 1)
    _stub(bin_dir, "gitleaks", 2)
    _stub(bin_dir, "osv-scanner", 0)
    repo = tmp_path / "repo"
    repo.mkdir()
    out = tmp_path / "out"
    script = Path(sc.__file__).resolve().parents[1] / "scripts" / "security" / "run-scanners.sh"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "SECURITY_OUT": str(out)}
    r = subprocess.run(["bash", str(script), str(repo)], env=env, check=False, capture_output=True)
    assert r.returncode == 1  # gitleaks 2 is a failed scan, though it left a SARIF
    codes = (out / "exit-codes.txt").read_text(encoding="utf-8").split()
    assert codes == ["semgrep=1", "gitleaks=2", "osv=0"]


def test_the_script_finds_scanners_outside_the_units_path():
    import conductor.scanners as sc

    script = Path(sc.__file__).resolve().parents[1] / "scripts" / "security" / "run-scanners.sh"
    text = script.read_text(encoding="utf-8")
    assert '/.venv/bin' in text and '$HOME/.local/bin' in text


def test_run_scanners_cleanup_refuses_paths_outside_output_dir(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-428df7150e: stale output cleanup must join under output_dir with safe_join."""
    import pytest
    from argus_cortex.fs import PathRefused

    import conductor.scanners as sc

    outside = tmp_path / "outside.sarif"
    outside.write_text("keep")
    monkeypatch.setattr(sc, "SCANNER_TOOLS", ("../outside",))
    with pytest.raises(PathRefused):
        sc.run_scanners(tmp_path, tmp_path / "out")
    assert outside.exists()


def test_kill_group_waits_with_a_timeout_after_sigkill(tmp_path: Path, monkeypatch):
    """pack-ai-code-auditor-23d7f5c28a: _kill_group must pass a timeout to proc.wait() after SIGKILL."""
    import subprocess

    import conductor.scanners as sc

    timeouts: list[float | None] = []

    class _HungProc:
        pid = 999999

        def wait(self, timeout=None):
            timeouts.append(timeout)
            if timeout is None:
                raise AssertionError("proc.wait() called without a timeout")
            raise subprocess.TimeoutExpired(["scanner"], timeout)

    monkeypatch.setattr(sc.subprocess, "Popen", lambda *a, **kw: _HungProc())
    monkeypatch.setattr(sc.os, "killpg", lambda pid, sig: None)
    res = sc.run_scanners(tmp_path, tmp_path / "out")
    assert "timed out" in res.error
    assert len(timeouts) == 3 and all(t is not None and t > 0 for t in timeouts)


@pytest.mark.parametrize("name", ["exit-codes.txt", "run-meta.txt", "run-scanners.log"])
def test_run_scanners_refuses_symlinked_output_file_outside_output_dir(tmp_path: Path, name: str) -> None:
    from argus_cortex.fs import PathRefused

    import conductor.scanners as sc

    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / name).symlink_to(outside)
    with pytest.raises(PathRefused):
        sc.run_scanners(tmp_path, out_dir)
    assert outside.read_text(encoding="utf-8") == "keep"


def test_run_scanners_refuses_intra_dir_symlink_without_deleting_target(tmp_path: Path) -> None:
    import pytest
    from argus_cortex.fs import PathRefused

    import conductor.scanners as sc

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    keep = out_dir / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    (out_dir / "exit-codes.txt").symlink_to(keep)
    with pytest.raises(PathRefused):
        sc.run_scanners(tmp_path, out_dir)
    assert keep.read_text(encoding="utf-8") == "keep"
