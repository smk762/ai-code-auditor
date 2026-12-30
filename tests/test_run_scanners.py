"""scripts/security/run-scanners.sh: with a relative SECURITY_OUT (the default) and a ROOT that isn't the current
directory, every scanner's SARIF lands where the script reads it, not replaced by an empty stub."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from conductor import scanners

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "security" / "run-scanners.sh"

# Each fake writes a SARIF with one run to the path its real tool would be given.
FAKE = """#!/usr/bin/env bash
out=""
prev=""
for a in "$@"; do
  case "$a" in
    --sarif-output=*) out="${a#--sarif-output=}" ;;
  esac
  if [ "$prev" = "--report-path" ] || [ "$prev" = "--output-file" ]; then out="$a"; fi
  prev="$a"
done
[ "$1" = "--version" ] || [ "$1" = "version" ] && { echo "fake 0"; exit 0; }
[ -n "$out" ] && echo '{"version":"2.1.0","runs":[{"tool":{"driver":{"name":"%s"}},"results":[{"ruleId":"x"}]}]}' > "$out"
exit 1
"""


def test_a_relative_out_dir_keeps_semgreps_results(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("semgrep", "gitleaks", "osv-scanner"):
        exe = bin_dir / tool
        exe.write_text(FAKE % tool)
        exe.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    caller = tmp_path / "caller"
    caller.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("SECURITY_OUT", "GITHUB_SHA")}
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    subprocess.run(["bash", str(SCRIPT), str(repo)], cwd=caller, env=env, check=False, capture_output=True,
                   timeout=60)
    out = caller / "security-out"
    for tool in ("semgrep", "gitleaks", "osv"):
        sarif = (out / f"{tool}.sarif").read_text()
        assert '"results"' in sarif, (tool, sarif)  # the scanner's own output, not the empty stub
    assert not (repo / "security-out").exists()


# A fake whose exit code is set per tool by FAKE_RC_<tool>, writing no output; it logs its arguments.
SILENT = """#!/usr/bin/env bash
[ "$1" = "--version" ] || [ "$1" = "version" ] && { echo "fake 0"; exit 0; }
echo "$(basename "$0") $*" >> "$FAKE_LOG"
exit "${FAKE_RC_%s:-0}"
"""


def _run(tmp_path: Path, rcs: dict[str, int], *, git: bool = False, stale: bool = False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("semgrep", "gitleaks", "osv-scanner"):
        exe = bin_dir / tool
        exe.write_text(SILENT % tool.replace("-", "_"))
        exe.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    if git:
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
    out = tmp_path / "out"
    out.mkdir()
    if stale:
        for tool in ("semgrep", "gitleaks", "osv"):
            (out / f"{tool}.sarif").write_text('{"runs":[{"results":[{"ruleId":"old"}]}]}')
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_SHA"}
    env.update(PATH=f"{bin_dir}:{env.get('PATH', '')}", SECURITY_OUT=str(out), FAKE_LOG=str(tmp_path / "log"))
    env.update({f"FAKE_RC_{t.replace('-', '_')}": str(rc) for t, rc in rcs.items()})
    r = subprocess.run(["bash", str(SCRIPT), str(repo)], env=env, check=False, capture_output=True, timeout=60)
    return r, out, (tmp_path / "log").read_text()


def test_a_scanner_that_fails_without_output_leaves_no_clean_sarif(tmp_path: Path) -> None:
    # pack-ai-code-auditor-3043bfed1d, -17780f1157, -dd10d1c07f: a crash is neither a clean nor a stale result
    r, out, _ = _run(tmp_path, {"semgrep": 2, "gitleaks": 0, "osv-scanner": 128}, stale=True)
    assert r.returncode == 1
    assert not (out / "semgrep.sarif").exists()
    assert "semgrep=2" in (out / "exit-codes.txt").read_text()
    for tool in ("gitleaks", "osv"):  # ran clean (osv 128: nothing to scan): the empty SARIF, not the stale one
        assert (out / f"{tool}.sarif").read_text().strip() == '{"version":"2.1.0","runs":[]}'


def test_a_sarif_beside_a_failure_code_is_not_a_finished_scan(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-5451ae9d98: semgrep exits 2 on a broken rule and still writes a SARIF without results
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("semgrep", "gitleaks", "osv-scanner"):
        exe = bin_dir / tool
        exe.write_text((FAKE % tool).replace("exit 1\n", "exit 2\n") if tool == "semgrep" else FAKE % tool)
        exe.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    res = scanners.run_scanners(repo, tmp_path / "out")
    assert "semgrep failed (exit 2)" in res.error
    assert "gitleaks" not in res.error and "osv" not in res.error  # exit 1 is "found something", a finished scan
    assert res.exit_codes["run-scanners"] == 1  # the script itself said the run failed
    assert res.counts["semgrep"] == 1  # what it did find is kept


def test_clean_scanners_exit_zero(tmp_path: Path) -> None:
    r, out, _ = _run(tmp_path, {"semgrep": 0, "gitleaks": 0, "osv-scanner": 0})
    assert r.returncode == 0, r.stderr
    assert all((out / f"{t}.sarif").exists() for t in ("semgrep", "gitleaks", "osv"))


def test_gitleaks_scans_files_when_root_is_not_a_git_repo(tmp_path: Path) -> None:
    # pack-ai-code-auditor-7dd9677189: git mode on a plain directory fails and read as clean
    _, _, log = _run(tmp_path, {})
    assert any(line.startswith("gitleaks dir ") for line in log.splitlines()), log


def test_gitleaks_reads_history_in_a_git_repo(tmp_path: Path) -> None:
    _, _, log = _run(tmp_path, {}, git=True)
    assert any(line.startswith("gitleaks git ") for line in log.splitlines()), log


def test_a_missing_scanner_is_a_failed_run_not_a_clean_one(tmp_path: Path) -> None:  # d78d14ea57
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("semgrep", "osv-scanner"):  # gitleaks is not installed
        exe = bin_dir / tool
        exe.write_text(SILENT % tool.replace("-", "_"))
        exe.chmod(0o755)
    for tool in ("bash", "git", "dirname", "mkdir", "rm", "head"):  # what the script needs besides scanners
        if found := shutil.which(tool):
            (bin_dir / tool).symlink_to(found)
    repo = tmp_path / "repo"
    repo.mkdir()
    out = tmp_path / "out"
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_SHA"}
    env.update(PATH=str(bin_dir), HOME=str(tmp_path), SECURITY_OUT=str(out), FAKE_LOG=str(tmp_path / "log"))
    r = subprocess.run([str(bin_dir / "bash"), str(SCRIPT), str(repo)], env=env, check=False, capture_output=True,
                       timeout=60)
    assert r.returncode == 1, r.stderr
    assert not (out / "gitleaks.sarif").exists()
    assert "gitleaks=127" in (out / "exit-codes.txt").read_text()
    assert (out / "semgrep.sarif").exists() and (out / "osv.sarif").exists()
