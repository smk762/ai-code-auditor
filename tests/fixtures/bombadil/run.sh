#!/usr/bin/env bash
# Build the demo and let Bombadil walk round it, checking spec.ts (#291). CI's `bombadil` job runs this file.
#
#   npm ci && ./run.sh            # 4 minutes
#   TIME_LIMIT=20m ./run.sh       # a longer hunt
#   REACH=optional ./run.sh       # a short walk: a state it never saw is a warning, not a failure
#   CHROME=/path/to/chrome ./run.sh
#
# Needs node, python3, and Chrome or Chromium (on PATH, or CHROME). The trace is the file out:
#   npx bombadil browser inspect out
set -euo pipefail
cd "$(dirname "$0")"
port=4173

chrome="${CHROME:-}"
for name in google-chrome google-chrome-stable chromium chromium-browser; do
  [ -n "$chrome" ] || chrome="$(command -v "$name" || true)"
done
[ -n "$chrome" ] || { echo "run.sh: no Chrome or Chromium found: install one, or set CHROME to its path" >&2; exit 2; }

./build.sh

work="$(mktemp -d)"
server=""
# shellcheck disable=SC2329 # trap EXIT invokes cleanup
cleanup() {
  if [ -n "$server" ]; then kill "$server" 2>/dev/null || true; fi
  rm -rf "$work"
}
trap cleanup EXIT

# Bombadil takes no Chrome flags, and Chrome gives a page no WebGL on a machine with no GPU unless it is told to draw
# in software: a wrapper that adds them, which Bombadil finds by CHROME.
printf '#!/bin/sh\nexec "%s" --use-gl=angle --use-angle=swiftshader --enable-unsafe-swiftshader "$@"\n' "$chrome" > "$work/chrome"
chmod +x "$work/chrome"

python3 -m http.server "$port" --bind 127.0.0.1 --directory ../out > "$work/server.log" 2>&1 &
server=$!
for _ in $(seq 50); do
  curl -sf "http://127.0.0.1:$port/" > /dev/null && break
  sleep 0.1
done
kill -0 "$server" 2>/dev/null || { echo "run.sh: port $port is taken: stop what is on it" >&2; cat "$work/server.log" >&2; exit 2; }

# Inline scripts only: instrumenting the files (the default) rewrites three.js and the player never gets a clip up.
status=0
CHROME="$work/chrome" npx bombadil browser test --headless --no-sandbox --instrument-javascript inline \
  --exit-on-violation --time-limit "${TIME_LIMIT:-4m}" --output-path out --output-path-overwrite \
  "http://127.0.0.1:$port/" spec.ts || status=$?
# The trace is binary since Bombadil 0.8: reached.mjs reads it as one JSON object per state.
{ npx bombadil trace --json out > "$work/trace.jsonl" && node reached.mjs "$work/trace.jsonl"; } || [ "$status" -ne 0 ] || {
  if [ "${REACH:-required}" = optional ]; then echo "::warning title=Bombadil reach::the reach check failed (see the log); the nightly run requires it"
  else status=1; fi
}
exit "$status"
