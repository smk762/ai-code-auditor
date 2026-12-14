#!/bin/sh
# Writes tinyproxy's config and host filter from BOX_EGRESS / BOX_ALLOW, then runs it in the foreground.
set -eu
: "${BOX_EGRESS:?BOX_EGRESS (comma-separated hosts) is required}"
: "${BOX_ALLOW:?BOX_ALLOW (the box network subnet) is required}"
conf=/tmp/tinyproxy.conf
filter=/tmp/filter
: > "$filter"
for host in $(echo "$BOX_EGRESS" | tr ',' ' '); do
  case "$host" in *[!A-Za-z0-9.-]*|'') echo "bad host: $host" >&2; exit 2;; esac
  printf '^%s$\n' "$(echo "$host" | sed 's/\./\\./g')" >> "$filter"
done
cat > "$conf" <<CONF
Port 8888
Listen 0.0.0.0
Timeout 900
MaxClients 64
Allow $BOX_ALLOW
FilterDefaultDeny Yes
Filter "$filter"
FilterType ere
FilterURLs Off
FilterCaseSensitive Off
ConnectPort 443
DisableViaHeader Yes
LogLevel Connect
CONF
exec tinyproxy -d -c "$conf"
