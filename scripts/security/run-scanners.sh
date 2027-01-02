#!/usr/bin/env bash
# Pinned deterministic scanners for night conductor.
# Versions: semgrep 1.190.0 (the Dockerfile's SEMGREP_VERSION), gitleaks 8.30.1, osv-scanner 2.6.0 (bump in own PR).
#
# Exit contract (conductor/scanners.py): findings are reported in the SARIF files and each tool's own exit code
# in exit-codes.txt, not in this script's status. The script exits 1 when a scanner isn't installed, ran but left
# no SARIF (a crash, a config or network error; that SARIF is then absent, never an empty "clean" stub), or left one
# beside an exit code that means it failed (that SARIF is kept, but it isn't the whole scan).
# SECURITY_TOOLS names the scanners to run (default: all three); one left out writes nothing and isn't a failure.
set -u
TOOLS=" ${SECURITY_TOOLS:-semgrep gitleaks osv} "
wanted() { [[ "$TOOLS" == *" $1 "* ]]; }
# The night conductor runs from a systemd unit whose PATH has neither the venv nor ~/.local/bin,
# so without this every scanner was "missing" (exit 127) and every night read as clean.
_repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PATH="$PATH:$_repo/.venv/bin:$HOME/.local/bin"
ROOT="${1:-.}"
out="${SECURITY_OUT:-security-out}"
mkdir -p "$out"
# Absolute before any cd: semgrep runs inside ROOT, so a relative path had it write its SARIF under ROOT while
# the stub loop below found nothing here and wrote an empty "clean" SARIF over the real results.
out="$(cd "$out" && pwd)"
# An earlier run's SARIF must not stand in for this one when a scanner fails without writing its own.
rm -f "$out/semgrep.sarif" "$out/gitleaks.sarif" "$out/osv.sarif"
: > "$out/exit-codes.txt"
echo "commit=${GITHUB_SHA:-$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown)}" > "$out/run-meta.txt"
{
  command -v semgrep >/dev/null && semgrep --version
  command -v gitleaks >/dev/null && gitleaks version
  command -v osv-scanner >/dev/null && osv-scanner --version | head -1
} > "$out/tool-versions.txt" 2>/dev/null || true

EMPTY='{"version":"2.1.0","runs":[]}'
failed=0

# done_tool <name> <exit code> <exit codes meaning "ran, nothing to report">...: record the code; with no SARIF,
# write the empty one only when the tool said it ran clean, else leave it absent and mark the run failed. A SARIF
# counts as a finished scan only beside one of those codes or 1 ("found something"): semgrep exits 2 on a broken
# rule and still writes a SARIF without results.
done_tool() {
  local name=$1 rc=$2 ok
  shift 2
  echo "$name=$rc" >> "$out/exit-codes.txt"
  if test -s "$out/$name.sarif"; then
    for ok in 1 "$@"; do
      [ "$rc" = "$ok" ] && return
    done
    echo "$name exited $rc: $name.sarif is not a finished scan" >&2
    failed=1
    return
  fi
  rm -f "$out/$name.sarif"
  for ok in "$@"; do
    if [ "$rc" = "$ok" ]; then echo "$EMPTY" > "$out/$name.sarif"; return; fi
  done
  echo "$name exited $rc without writing $name.sarif" >&2
  failed=1
}

# missing <name> <binary>: a scanner not on PATH didn't scan. Its SARIF stays absent (an empty one would read as
# clean) and the run is marked failed.
missing() {
  echo "$1=127" >> "$out/exit-codes.txt"
  echo "$2 not found on PATH: $1 did not run" >&2
  failed=1
}

if ! wanted semgrep; then :
elif command -v semgrep >/dev/null 2>&1; then
  (cd "$ROOT" && semgrep scan --config p/default --metrics=off --error --sarif-output="$out/semgrep.sarif")
  done_tool semgrep $? 0
else
  missing semgrep semgrep
fi

if ! wanted gitleaks; then :
elif command -v gitleaks >/dev/null 2>&1; then
  # git mode reads history; a ROOT that isn't a git repository has none, so scan its files instead
  mode=dir
  git -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1 && mode=git
  gitleaks "$mode" --redact --report-format sarif --report-path "$out/gitleaks.sarif" "$ROOT"
  done_tool gitleaks $? 0
else
  missing gitleaks gitleaks
fi

if ! wanted osv; then :
elif command -v osv-scanner >/dev/null 2>&1; then
  osv-scanner scan source -r --format sarif --output-file "$out/osv.sarif" "$ROOT"
  # 128: no lockfile or manifest to scan, which is a clean result for a repo without dependencies
  done_tool osv $? 0 128
else
  missing osv osv-scanner
fi

exit "$failed"
