#!/usr/bin/env bash
# Install the Meridian auth companion as a systemd service.
#
# Run as ROOT on the Meridian host — the LXC/VM where the `meridian` CLI works
# (the one you `pct enter` into and run `meridian profile login` on). It fetches
# the service, writes a systemd unit, and starts it.
#
#   curl -fsSL https://raw.githubusercontent.com/Vipast82/foundry-router/main/contrib/meridian-auth-service/install.sh | bash
#
# Or download and run with overrides:
#   MERIDIAN_AUTH_PORT=8898 MERIDIAN_AUTH_TOKEN=$(openssl rand -hex 16) bash install.sh
#
# Run from a checkout of a release, the service file beside this script is installed.
#
# Env (all optional):
#   REPO_RAW             raw repo base (default: GitHub main)
#   DEST                 install dir           (default /opt/meridian-auth)
#   MERIDIAN_AUTH_BIND   bind address (asked; default: this machine only, or what an earlier run set)
#   MERIDIAN_AUTH_PORT   port                  (default 8898)
#   MERIDIAN_AUTH_TOKEN  bearer token (default: an earlier run's, else generated)
#   MERIDIAN_BIN         meridian CLI path     (default: meridian on PATH)
#   SERVICE              systemd unit name     (default meridian-auth)
set -euo pipefail

FROM="${REPO_RAW:-}"
REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/Vipast82/foundry-router/main}"
DEST="${DEST:-/opt/meridian-auth}"
SERVICE="${SERVICE:-meridian-auth}"
UNIT="${UNIT_DIR:-/etc/systemd/system}/$SERVICE.service"
ENVF="$DEST/service.env"                    # the settings and the token; mode 600, root only
was() { sed -n "s/^\(Environment=\)\{0,1\}$1=//p" "$ENVF" "$UNIT" 2>/dev/null | head -n 1 || true; }
BIND="${MERIDIAN_AUTH_BIND:-$(was MERIDIAN_AUTH_BIND)}"
if [ -z "$BIND" ]; then
  if (exec </dev/tty) 2>/dev/null; then
    read -r -p "Address to listen on (this machine's LAN address when Foundry runs in Docker or on another machine) [127.0.0.1]: " BIND </dev/tty || true
  fi
  BIND="${BIND:-127.0.0.1}"
fi
PORT="${MERIDIAN_AUTH_PORT:-$(was MERIDIAN_AUTH_PORT)}"
PORT="${PORT:-8898}"
TOKEN="${MERIDIAN_AUTH_TOKEN:-$(was MERIDIAN_AUTH_TOKEN)}"
TOKEN="${TOKEN:-$(openssl rand -hex 16)}"
# (systemd reads quotes and backslashes in its own way: the service would hold another token)
case "$TOKEN" in *[!A-Za-z0-9._~+/=-]*)
  echo "the token has a character the service's settings file cannot carry: set MERIDIAN_AUTH_TOKEN to letters, digits and . _ ~ + / = - only"; exit 1 ;; esac
case "$BIND$PORT" in *[!A-Za-z0-9.:-]*) echo "not an address and a port: $BIND $PORT"; exit 1 ;; esac
MERIDIAN_BIN="${MERIDIAN_BIN:-$(command -v meridian || echo meridian)}"

echo "==> Installing $SERVICE to $DEST (bind $BIND:$PORT)"
command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
command -v "$MERIDIAN_BIN" >/dev/null 2>&1 || \
  echo "WARNING: 'meridian' not found on PATH — set MERIDIAN_BIN if it lives elsewhere"

mkdir -p "$DEST"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-/nowhere/x}")" 2>/dev/null && pwd || true)"
# a file beside a script that lies in any other folder (/tmp) may be anybody's
if [ -z "$FROM" ] && [ -n "$HERE" ] && [ -f "$HERE/../../foundry_router/__init__.py" ] && [ -f "$HERE/meridian_auth_service.py" ]; then
  cp -- "$HERE/meridian_auth_service.py" "$DEST/meridian_auth_service.py.new"
else
  curl -fsSL "$REPO_RAW/contrib/meridian-auth-service/meridian_auth_service.py" -o "$DEST/meridian_auth_service.py.new"
fi
mv -f -- "$DEST/meridian_auth_service.py.new" "$DEST/meridian_auth_service.py"

rm -f -- "$ENVF.new"
(umask 077; cat >"$ENVF.new" <<EOF
MERIDIAN_AUTH_BIND=$BIND
MERIDIAN_AUTH_PORT=$PORT
MERIDIAN_AUTH_TOKEN=$TOKEN
MERIDIAN_BIN=$MERIDIAN_BIN
EOF
)
mv -f -- "$ENVF.new" "$ENVF"

cat >"$UNIT" <<EOF
[Unit]
Description=Meridian auth companion for Foundry Router
After=network.target

[Service]
EnvironmentFile=$ENVF
ExecStart=/usr/bin/python3 $DEST/meridian_auth_service.py
Restart=on-failure
User=root

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1 || true
# restart (not just enable --now) so RE-RUNNING the installer picks up the updated
# script — enable --now leaves an already-running old process in place.
systemctl restart "$SERVICE"
sleep 1
systemctl --no-pager --full status "$SERVICE" | head -n 6 || true

echo
echo "==> Done. Health check:"
curl -fsS "http://$([ "$BIND" = 0.0.0.0 ] && echo 127.0.0.1 || echo "$BIND"):$PORT/health" && echo
echo
echo "In Foundry Router → Backend Pool → Meridian re-authentication → Auth companion service:"
echo "   companion URL : http://$([ "$BIND" = 0.0.0.0 ] && echo "<this-host-LAN-ip>" || echo "$BIND"):$PORT"
echo "   token         : $TOKEN"
echo
echo "SECURITY: bound to $BIND. Firewall port $PORT to Foundry's host/subnet only."
case "$BIND" in 127.*|localhost) echo "Only programs on this machine itself reach it: for Foundry in Docker or on another machine, run this again with MERIDIAN_AUTH_BIND=<this machine's LAN address>." ;; esac
