#!/usr/bin/env bash
# Install the Docker MCP Gateway inspect companion as a systemd service.
#
# Run as ROOT on the GATEWAY host — the machine where `docker mcp catalog server
# inspect` works (the host running your Docker MCP Gateway). It fetches the
# service, writes a systemd unit, and starts it.
#
#   curl -fsSL https://raw.githubusercontent.com/Vipast82/foundry-router/main/contrib/gateway-admin-service/install.sh | bash
#
# Run from a checkout of a release, the service file beside this script is installed.
#
# Env (all optional):
#   REPO_RAW               raw repo base       (default: GitHub main)
#   DEST                   install dir         (default /opt/gateway-inspect)
#   GATEWAY_INSPECT_BIND   bind address (asked; default: this machine only, or what an earlier run set)
#   GATEWAY_INSPECT_PORT   port                (default 8899)
#   GATEWAY_INSPECT_TOKEN  bearer token (default: an earlier run's, else generated)
#   GATEWAY_INSPECT_CATALOG default catalog    (default docker-mcp)
#   GATEWAY_DOCKER         docker binary       (default: docker on PATH)
#   SERVICE                systemd unit name   (default gateway-inspect)
set -euo pipefail

FROM="${REPO_RAW:-}"
REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/Vipast82/foundry-router/main}"
DEST="${DEST:-/opt/gateway-inspect}"
SERVICE="${SERVICE:-gateway-inspect}"
UNIT="${UNIT_DIR:-/etc/systemd/system}/$SERVICE.service"
ENVF="$DEST/service.env"                    # the settings and the token; mode 600, root only
was() { sed -n "s/^\(Environment=\)\{0,1\}$1=//p" "$ENVF" "$UNIT" 2>/dev/null | head -n 1 || true; }
BIND="${GATEWAY_INSPECT_BIND:-$(was GATEWAY_INSPECT_BIND)}"
if [ -z "$BIND" ]; then
  if (exec </dev/tty) 2>/dev/null; then
    read -r -p "Address to listen on (this machine's LAN address when Foundry runs in Docker or on another machine) [127.0.0.1]: " BIND </dev/tty || true
  fi
  BIND="${BIND:-127.0.0.1}"
fi
PORT="${GATEWAY_INSPECT_PORT:-$(was GATEWAY_INSPECT_PORT)}"
PORT="${PORT:-8899}"
TOKEN="${GATEWAY_INSPECT_TOKEN:-$(was GATEWAY_INSPECT_TOKEN)}"
TOKEN="${TOKEN:-$(openssl rand -hex 16)}"
# (systemd reads quotes and backslashes in its own way: the service would hold another token)
case "$TOKEN" in *[!A-Za-z0-9._~+/=-]*)
  echo "the token has a character the service's settings file cannot carry: set GATEWAY_INSPECT_TOKEN to letters, digits and . _ ~ + / = - only"; exit 1 ;; esac
case "$BIND$PORT" in *[!A-Za-z0-9.:-]*) echo "not an address and a port: $BIND $PORT"; exit 1 ;; esac
CATALOG="${GATEWAY_INSPECT_CATALOG:-docker-mcp}"
DOCKER_BIN="${GATEWAY_DOCKER:-$(command -v docker || echo docker)}"

echo "==> Installing $SERVICE to $DEST (bind $BIND:$PORT)"
command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
command -v "$DOCKER_BIN" >/dev/null 2>&1 || \
  echo "WARNING: 'docker' not found on PATH — set GATEWAY_DOCKER if it lives elsewhere"

mkdir -p "$DEST"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-/nowhere/x}")" 2>/dev/null && pwd || true)"
# a file beside a script that lies in any other folder (/tmp) may be anybody's
if [ -z "$FROM" ] && [ -n "$HERE" ] && [ -f "$HERE/../../foundry_router/__init__.py" ] && [ -f "$HERE/gateway_inspect_service.py" ]; then
  cp -- "$HERE/gateway_inspect_service.py" "$DEST/gateway_inspect_service.py.new"
else
  curl -fsSL "$REPO_RAW/contrib/gateway-admin-service/gateway_inspect_service.py" -o "$DEST/gateway_inspect_service.py.new"
fi
mv -f -- "$DEST/gateway_inspect_service.py.new" "$DEST/gateway_inspect_service.py"

rm -f -- "$ENVF.new"
(umask 077; cat >"$ENVF.new" <<EOF
GATEWAY_INSPECT_BIND=$BIND
GATEWAY_INSPECT_PORT=$PORT
GATEWAY_INSPECT_TOKEN=$TOKEN
GATEWAY_INSPECT_CATALOG=$CATALOG
GATEWAY_DOCKER=$DOCKER_BIN
EOF
)
mv -f -- "$ENVF.new" "$ENVF"

cat >"$UNIT" <<EOF
[Unit]
Description=Docker MCP Gateway inspect companion for Foundry Router
After=network.target docker.service

[Service]
EnvironmentFile=$ENVF
ExecStart=/usr/bin/python3 $DEST/gateway_inspect_service.py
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
echo "In Foundry Router → MCP → Gateway Servers → Inspect companion service:"
echo "   inspect URL : http://$([ "$BIND" = 0.0.0.0 ] && echo "<this-host-LAN-ip>" || echo "$BIND"):$PORT"
echo "   token       : $TOKEN"
echo
echo "SECURITY: bound to $BIND. Firewall port $PORT to Foundry's host/subnet only."
case "$BIND" in 127.*|localhost) echo "Only programs on this machine itself reach it: for Foundry in Docker or on another machine, run this again with GATEWAY_INSPECT_BIND=<this machine's LAN address>." ;; esac
