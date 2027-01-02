#!/bin/sh
# Writes tinyproxy's config and host filter from BOX_EGRESS / BOX_ALLOW, then runs it in the foreground.
# HTTPS only: the filter is matched against the whole request URL (FilterURLs On), and a CONNECT's URL is
# host:port, so only `CONNECT <allowed host>:443` matches. A plain `GET http://host:port/...` never does.
set -eu
: "${BOX_EGRESS:?BOX_EGRESS (comma-separated hosts) is required}"
: "${BOX_ALLOW:?BOX_ALLOW (the box network subnet) is required}"
: "${TMPDIR:?TMPDIR (writable tmpfs for the proxy) is required}"
# MaxClients is shared by every running session, and one npm install opens hundreds of connections; past it,
# tinyproxy drops new ones.
conf="$TMPDIR/tinyproxy.conf"
filter="$TMPDIR/filter"
: > "$filter"
for host in $(echo "$BOX_EGRESS" | tr ',' ' '); do
  case "$host" in
    *[!A-Za-z0-9.-]* | "") echo "bad host: $host" >&2; exit 2 ;;
  esac
  printf '^%s:443$\n' "$(echo "$host" | sed 's/\./\\./g')" >> "$filter"
done
cat > "$conf" <<CONF
Port 8888
Listen 0.0.0.0
Timeout 900
MaxClients 512
Allow $BOX_ALLOW
FilterDefaultDeny Yes
Filter "$filter"
FilterType ere
FilterURLs On
FilterCaseSensitive Off
ConnectPort 443
DisableViaHeader Yes
LogLevel Connect
CONF
exec tinyproxy -d -c "$conf"
