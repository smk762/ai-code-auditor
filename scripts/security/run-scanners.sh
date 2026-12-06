#!/usr/bin/env bash
# Pinned deterministic scanners for night conductor.
# Versions: semgrep 1.180.0 (the .[rules] pin), gitleaks 8.30.1, osv-scanner 2.6.0 (bump in own PR).
set -u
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
: > "$out/exit-codes.txt"
echo "commit=${GITHUB_SHA:-$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown)}" > "$out/run-meta.txt"
{
  command -v semgrep >/dev/null && semgrep --version
  command -v gitleaks >/dev/null && gitleaks version
  command -v osv-scanner >/dev/null && osv-scanner --version | head -1
} > "$out/tool-versions.txt" 2>/dev/null || true

if command -v semgrep >/dev/null 2>&1; then
  (cd "$ROOT" && semgrep scan --config p/default --metrics=off --error --sarif-output="$out/semgrep.sarif")
  echo "semgrep=$?" >> "$out/exit-codes.txt"
else
  echo "semgrep=127" >> "$out/exit-codes.txt"
  echo '{"version":"2.1.0","runs":[]}' > "$out/semgrep.sarif"
fi

if command -v gitleaks >/dev/null 2>&1; then
  gitleaks git --redact --report-format sarif --report-path "$out/gitleaks.sarif" "$ROOT"
  echo "gitleaks=$?" >> "$out/exit-codes.txt"
else
  echo "gitleaks=127" >> "$out/exit-codes.txt"
  echo '{"version":"2.1.0","runs":[]}' > "$out/gitleaks.sarif"
fi

if command -v osv-scanner >/dev/null 2>&1; then
  osv-scanner scan source -r --format sarif --output-file "$out/osv.sarif" "$ROOT"
  echo "osv=$?" >> "$out/exit-codes.txt"
else
  echo "osv=127" >> "$out/exit-codes.txt"
  echo '{"version":"2.1.0","runs":[]}' > "$out/osv.sarif"
fi

for f in semgrep gitleaks osv; do
  test -s "$out/$f.sarif" || echo '{"version":"2.1.0","runs":[]}' > "$out/$f.sarif"
done
