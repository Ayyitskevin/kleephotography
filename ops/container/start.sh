#!/bin/bash
# Run the site and, with MISE_TUNNEL=on, its Cloudflare tunnel. If either stops, both stop and
# Docker's restart policy brings them back together.
#
# They share one container on purpose. app/security.py client_ip() trusts CF-Connecting-IP only from
# 127.0.0.1. With the tunnel on another address, every visitor looks like one person and shares one
# PIN lockout. A second container on the site's network fixes that, but loses it when the site restarts.
set -euo pipefail

bind="${MISE_BIND:-127.0.0.1}"
tunnel="${MISE_TUNNEL:-off}"
config=/run/tunnel/config.yml

case "$tunnel" in
  off) ;;
  on)
    [ "$bind" = 127.0.0.1 ] || { echo "MISE_TUNNEL=on needs MISE_BIND=127.0.0.1" >&2; exit 64; }
    [ -r "$config" ] || { echo "MISE_TUNNEL=on but $config is missing or unreadable" >&2; exit 66; }
    # db.migrate() would create an empty database: never put an empty site on the public address.
    [ -s /opt/mise/data/mise.db ] || { echo "MISE_TUNNEL=on but data/mise.db is missing" >&2; exit 66; }
    ;;
  *) echo "MISE_TUNNEL must be on or off, not '$tunnel'" >&2; exit 64 ;;
esac

mkdir -p "$TMPDIR"
trap 'kill -TERM $(jobs -p) 2>/dev/null || true' TERM INT

uvicorn app.main:app --host "$bind" --port 8400 &

if [ "$tunnel" = on ]; then
  healthy=
  for _ in $(seq 60); do
    if python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8400/healthz', timeout=2)" 2>/dev/null; then
      healthy=1
      break
    fi
    sleep 1
  done
  [ -n "$healthy" ] || { echo "site not healthy after 60 tries; tunnel not started" >&2; kill -TERM $(jobs -p); exit 69; }
  # A clean environment: the tunnel does not need the site's settings.
  env -i PATH="$PATH" HOME=/tmp cloudflared tunnel --no-autoupdate --grace-period 10s --config "$config" run &
fi

code=0
wait -n || code=$?
kill -TERM $(jobs -p) 2>/dev/null || true
wait || true
exit "$code"
