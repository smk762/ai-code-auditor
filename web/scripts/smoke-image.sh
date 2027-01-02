#!/usr/bin/env bash
# The built image, with a stand-in API: pages are served with the API down, ids find their placeholder page, and the
# API's paths reach it.   web/scripts/smoke-image.sh <image>
set -euo pipefail
image=${1:?image}
net="audit-web-smoke-$$"
cleanup() { docker rm -f "$net-web" "$net-api" >/dev/null 2>&1 || true; docker network rm "$net" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker network create "$net" >/dev/null
docker run -d --name "$net-web" --network "$net" -p 127.0.0.1::8080 --read-only --tmpfs /tmp --cap-drop ALL "$image" >/dev/null
base="http://$(docker port "$net-web" 8080/tcp | head -1)"

want() { # want <status> <path> [text in the answer]
  local got; got=$(curl -s -m 10 -o /tmp/smoke-body-$$ -w '%{http_code}' "$base$2" || true)
  if [ "$got" != "$1" ]; then echo "FAIL ${2:0:80}: $got, want $1"; docker logs "$net-web" | tail -5; exit 1; fi
  if [ -n "${3:-}" ] && ! grep -q -- "$3" /tmp/smoke-body-$$; then echo "FAIL ${2:0:80}: no '$3' in the answer"; exit 1; fi
  echo "ok   $1 ${2:0:80}"
}
for _ in $(seq 50); do curl -sf -o /dev/null "$base/healthz" && break; sleep 0.2; done

want 200 /healthz
want 200 / 'Content-Security-Policy'
want 200 /ui/runs 'Content-Security-Policy'
want 200 /ui/runs/any-run-id 'Content-Security-Policy'
want 404 /_next/static/gone.js
if grep -qi '^cache-control:.*immutable' <<<"$(curl -sI "$base/_next/static/gone.js")"; then echo "FAIL a missing script must not be cached"; exit 1; fi
script=$(curl -s "$base/ui/runs" | grep -o '/_next/static/[^"]*\.js' | head -1)
grep -qi '^cache-control:.*immutable' <<<"$(curl -sI "$base$script")" || { echo "FAIL a hashed script must be cached: $script"; exit 1; }
want 502 /audit/health   # the API is down; the pages above were not

docker run -d --name "$net-api" --network "$net" --network-alias audit-api --entrypoint sh "$image" -c '
  printf "server { listen 8765; large_client_header_buffers 4 64k; location / { default_type text/plain; return 200 \"api \$request_uri \$http_host\"; } }" > /tmp/api.conf
  printf "pid /tmp/p; events {} http { include /tmp/api.conf; }" > /tmp/n.conf; exec nginx -c /tmp/n.conf -g "daemon off;"' >/dev/null
for _ in $(seq 60); do [ "$(curl -s -o /dev/null -w '%{http_code}' "$base/audit/health")" = 200 ] && break; sleep 0.5; done
want 200 '/audit/runs.json?limit=5' 'api /audit/runs.json?limit=5'
want 200 /audit/health "${base#http://}"   # the Host the browser used
want 200 /mcp 'api /mcp'
want 200 /openapi.json 'api /openapi.json'
want 404 /ui/not-in-the-app 'No such page'   # the app's own 404, not the API's
want 302 '/audit/prs?repo=x'
grep -qi '^location: /ui/runs?status=failed' <<<"$(curl -sI "$base/ui/runs/?status=failed")" || { echo "FAIL a slash at the end must lead to the page"; exit 1; }
grep -qi '^location: /ui/prs?repo=x' <<<"$(curl -sI "$base/audit/prs?repo=x")" || { echo "FAIL an old address must keep its query"; exit 1; }
[ "$(curl -s -X POST "$base/audit/agents/tokens" | cut -d' ' -f1,2)" = "api /audit/agents/tokens" ] || { echo "FAIL issuing a token must reach the API"; exit 1; }
want 200 /audit/usage.json 'api /audit/usage.json'   # only the page moved, not its data
want 200 "/audit/work/handoff?ids=$(printf '0123456789%%2C%.0s' $(seq 1500))" 'api /audit/work/handoff'   # a long hand-off
grep -qi "^cache-control: no-cache" <<<"$(curl -sI "$base/ui/runs")" || { echo "FAIL pages must be revalidated"; exit 1; }
rm -f /tmp/smoke-body-$$
echo "image ok"
