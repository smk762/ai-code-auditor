"""scripts/security/run-scanners.sh: with a relative SECURITY_OUT (the default) and a ROOT that isn't the current
directory, every scanner's SARIF lands where the script reads it, not replaced by an empty stub."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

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
