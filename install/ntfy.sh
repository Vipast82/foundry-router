#!/bin/bash
# Your own ntfy, so Foundry's alerts reach a phone: one small container beside the router that
# answers on this machine's home address only. On the router's machine, as root:
#   bash /opt/foundry-router/app/install/ntfy.sh
#
# It starts the ntfy version pinned in install/pins.env, closed to everybody, with a long random
# topic and three users: the router and the Foundry Client may only write to it, the phone may only
# read. It shows the phone's password once and leaves the rest for the router's page (Monitor,
# "Alerts & digest", "Connect it"). Messages are kept for three days for a phone that is away.
# This script opens no port to the internet, and ntfy sends nothing out.
#
# Options:
#   --dir DIR        the folder that holds the router's config folder (default: found by itself)
#   --address IP     this machine's address in the home network (default: found by itself)
#   --port N         port (default 8090)
#   --outside URL    the https address under which your own proxy reaches it, for the phone when it
#                    is not at home. Topic, users and passwords stay, and it is kept in later runs
#   --no-outside     forget that address
#   --again          new topic, new users, new password (connect the page and the phone again)
#   --remove         stop it and delete all it kept
#   --yes            accept the defaults instead of asking
# Run it again without --again to take the pinned version of a newer Foundry; all else is kept.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
DIR="" ; ADDR="" ; PORT="" ; OUT="" ; NO_OUT=0 ; AGAIN=0 ; REMOVE=0 ; YES=0
while [ $# -gt 0 ]; do
    case "$1" in
        --dir) DIR="${2:?--dir needs a folder}"; shift 2 ;;
        --address) ADDR="${2:?--address needs an address}"; shift 2 ;;
        --port) PORT="${2:?--port needs a number}"; shift 2 ;;
        --outside) OUT="${2:?--outside needs an address}"; shift 2 ;;
        --no-outside) NO_OUT=1; shift ;;
        --again) AGAIN=1; shift ;;
        --remove) REMOVE=1; shift ;;
        --yes|-y) YES=1; shift ;;
        -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
TTY=/dev/tty
HAVE_TTY=0; if (exec < "$TTY") 2>/dev/null; then HAVE_TTY=1; fi
ask() {   # ask VAR "question" default
    local ans=""
    if [ "$YES" = 0 ] && [ "$HAVE_TTY" = 1 ]; then read -r -p "$2 [$3]: " ans < "$TTY" || true; fi
    printf -v "$1" '%s' "${ans:-$3}"
}
[ "$(id -u)" = 0 ] || die "run this as root: bash ntfy.sh"
command -v docker >/dev/null 2>&1 || die "Docker is not here: run this on the router's machine"

if [ -z "$DIR" ]; then              # <dir>/app/install/ntfy.sh, or a checkout with its own config
    DIR="$(dirname "$HERE")"
    [ -d "$DIR/config" ] || DIR="$(dirname "$DIR")"
fi
NAME=foundry-ntfy
HOME_DIR="$DIR/foundry-ntfy"        # settings (server.yml), what was chosen (chosen), data/
MARK="# written by Foundry's install/ntfy.sh"
SETUP="$DIR/config/ntfy-setup.json" # for the router's page, which deletes it once it has read it

[ -d "$DIR/config" ] || die "no router in $DIR (its config folder is missing): name its folder with --dir"
# only a folder this script made is changed or deleted
if [ -e "$HOME_DIR" ] && [ -n "$(ls -A "$HOME_DIR")" ] && ! grep -qxF "$MARK" "$HOME_DIR/server.yml" 2>/dev/null; then
    die "$HOME_DIR was not made by this script: it is left as it is. Move it away, then run this again"
fi

if [ "$REMOVE" = 1 ]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    if docker inspect "$NAME" >/dev/null 2>&1; then die "the container $NAME could not be removed"; fi
    # only what this script made, by name
    rm -rf "$HOME_DIR/data"
    rm -f "$HOME_DIR/server.yml" "$HOME_DIR/chosen" "$SETUP"
    rmdir "$HOME_DIR" 2>/dev/null || true
    ok "ntfy is gone. Remove its place on the router's page too (Alerts & digest)"
    exit 0
fi

PINS="$HERE/pins.env"
[ -f "$PINS" ] || die "install/pins.env is not beside this script: run it from the router's own copy"
# shellcheck disable=SC1090
. "$PINS"
[[ "${NTFY_DIGEST:-}" =~ ^sha256:[0-9a-f]{64}$ ]] || die "install/pins.env names no ntfy version"
IMAGE="docker.io/binwiederhier/ntfy@$NTFY_DIGEST"

old() { if [ -f "$HOME_DIR/chosen" ]; then sed -n "s/^$1=//p" "$HOME_DIR/chosen" | head -n 1; fi; }
# the outside address: a proxy with a certificate in front, so https and a name, nothing behind it
[ -z "$OUT" ] || [ "$NO_OUT" = 0 ] || die "--outside or --no-outside, not both"
OUT="${OUT,,}" ; OUT="${OUT%/}" ; HEADER=""
[ "$NO_OUT" = 1 ] || OUT="${OUT:-$(old OUTSIDE)}"
if [ -n "$OUT" ]; then
    [[ "$OUT" =~ ^https://([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]([a-z0-9-]*[a-z0-9])(:[0-9]{2,5})?$ ]] && [ "${#OUT}" -le 200 ] \
        || die "'$OUT' is not an address like https://ntfy.example.com (https, a name, nothing behind it)"
    HEADER="$(old HEADER)"
fi

FRESH=1
if [ -n "$(old TOPIC)" ] && [ "$AGAIN" = 0 ]; then
    FRESH=0
    ADDR="${ADDR:-$(old ADDR)}" ; PORT="${PORT:-$(old PORT)}" ; TOPIC="$(old TOPIC)"
    if [ "$ADDR" != "$(old ADDR)" ] || [ "$PORT" != "$(old PORT)" ]; then
        die "the address or port changes: use --again, the page and the phone must be connected again"
    fi
fi
if [ -z "$ADDR" ]; then
    FOUND=$(ip -4 route get 192.0.2.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1) || FOUND=""
    ask ADDR "This machine's address in your home network" "$FOUND"
fi
[ -n "$PORT" ] || ask PORT "Port" 8090
# a home network's own addresses only (10/8, 172.16/12, 192.168/16): never a public one, never all
[[ "$ADDR" =~ ^(10\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])|192\.168)\.[0-9]{1,3}\.[0-9]{1,3}$ ]] \
    || die "'$ADDR' is not an address of a home network (10.x, 172.16-31.x or 192.168.x)"
[[ "$PORT" =~ ^[0-9]{2,5}$ ]] && [ "$PORT" -ge 80 ] && [ "$PORT" -le 65535 ] || die "'$PORT' is not a port"
URL="http://$ADDR:$PORT"

rand() {   # rand N: letters and digits nobody mixes up
    local s=""
    while [ "${#s}" -lt "$1" ]; do
        s="$s$(head -c 300 /dev/urandom | LC_ALL=C tr -dc 'A-HJ-NP-Za-km-z2-9')"
    done
    printf '%s' "${s:0:$1}"
}

[ -z "$OUT" ] || [ -n "$HEADER" ] || HEADER="X-Foundry-$(rand 24)"
PROXY=""
if [ -n "$OUT" ]; then
    # ntfy counts wrong passwords by address and refuses an address with too many of them, before it
    # looks at the password. Through a proxy all visitors have one address, so the proxy names the
    # real one in a header. ntfy takes that header from whoever sends it (proxy-trusted-hosts only
    # leaves addresses out of a list): so it has a name that only the proxy and ntfy know. The proxy
    # writes the address that really called into it, not one that the caller names (see below)
    PROXY="behind-proxy: true
proxy-forwarded-header: \"$HEADER\""
fi

docker pull -q "$IMAGE" >/dev/null || die "ntfy $NTFY_VERSION could not be downloaded; nothing changed"
ok "ntfy $NTFY_VERSION"
docker rm -f "$NAME" >/dev/null 2>&1 || true
umask 077
if [ "$FRESH" = 1 ]; then
    TOPIC="foundry-$(rand 20)"
    rm -rf "$HOME_DIR/data"
    rm -f "$HOME_DIR/chosen" "$SETUP"
fi
mkdir -p "$HOME_DIR"
cat > "$HOME_DIR/server.yml" <<YML
$MARK
base-url: "${OUT:-$URL}"
listen-http: ":8090"
cache-file: "/var/lib/ntfy/cache.db"
cache-duration: "72h"
auth-file: "/var/lib/ntfy/user.db"
auth-default-access: "deny-all"
web-root: "disable"
$PROXY
YML
# (a first run that ends early: the next one still knows the outside address)
[ "$FRESH" = 0 ] || printf 'OUTSIDE=%s\nHEADER=%s\n' "$OUT" "$HEADER" > "$HOME_DIR/chosen"
mkdir -p "$HOME_DIR/data"
# the container runs as "nobody" and can write its data folder only
chown -R 65534:65534 "$HOME_DIR/data"
chown 65534 "$HOME_DIR/server.yml"
chmod 711 "$HOME_DIR"
docker run -d --name "$NAME" --restart unless-stopped --user 65534:65534 --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges --memory 256m \
    --log-opt max-size=5m --log-opt max-file=2 -p "$ADDR:$PORT:8090" \
    -v "$HOME_DIR/server.yml:/etc/ntfy/server.yml:ro" -v "$HOME_DIR/data:/var/lib/ntfy" \
    "$IMAGE" serve >/dev/null \
    || die "ntfy did not start: is $ADDR this machine's address, and port $PORT free? (docker logs $NAME)"
UP=0
for _ in $(seq 1 30); do
    if curl -fsS -m 3 "$URL/v1/health" >/dev/null 2>&1; then UP=1; break; fi
    sleep 1
done
[ "$UP" = 1 ] || die "ntfy does not answer on $URL (docker logs $NAME)"
ok "it answers on $URL"

keep() {   # what was chosen, and what the router's page takes over
    printf 'ADDR=%s\nPORT=%s\nTOPIC=%s\nOUTSIDE=%s\nHEADER=%s\n' "$ADDR" "$PORT" "$TOPIC" "$OUT" "$HEADER" \
        > "$HOME_DIR/chosen.new"
    # (the page may not have read the last one yet: then its tokens go along)
    left() { if [ -f "$SETUP" ]; then sed -n "s/.*\"$1\": \"\([^\"]*\)\".*/\1/p" "$SETUP" | head -n 1; fi; }
    ROUTER_TOKEN="${ROUTER_TOKEN:-$(left router_token)}" ; CLIENT_TOKEN="${CLIENT_TOKEN:-$(left client_token)}"
    printf '{"url": "%s", "topic": "%s", "phone_user": "phone", "outside": "%s", "proxy_header": "%s", "router_token": "%s", "client_token": "%s"}\n' \
        "$URL" "$TOPIC" "$OUT" "$HEADER" "$ROUTER_TOKEN" "$CLIENT_TOKEN" > "$SETUP.new"
    if [ -f "$DIR/config/config.yaml" ]; then chown --reference="$DIR/config/config.yaml" "$SETUP.new"; fi
    mv -f "$SETUP.new" "$SETUP"
    mv -f "$HOME_DIR/chosen.new" "$HOME_DIR/chosen"
}
open_to() {   # open_to WHAT curl-options: somebody without a sign-in must get a 403
    [ "$(status "${@:2}")" = 403 ] || stop "ntfy lets somebody without a sign-in $1"
}
check() {   # asked of the running server, before anything is told to the router or the owner
    open_to read "$URL/$TOPIC/json?poll=1"
    open_to write -d "" "$URL/$TOPIC"
    [ "$(docker port "$NAME" 2>/dev/null)" = "8090/tcp -> $ADDR:$PORT" ] || stop "ntfy answers somewhere else than on $ADDR:$PORT"
    if [ "$FRESH" = 1 ] || [ -n "$OUT" ]; then
        rights router write-only ; rights client write-only ; rights phone read-only
    fi
}
run() { docker exec "$NAME" ntfy "$@" 2>&1; }
rights() {   # rights USER ACCESS: that one right and no other, as the running server has it
    [ "$(run access "$1" | sed -n 's/^- \(.*\) access to topic \(.*\)$/\1 \2/p')" = "$2 $TOPIC" ] \
        || stop "the ntfy user $1 may do something else than $2 on Foundry's topic"
}
ROUTER_TOKEN="" ; CLIENT_TOKEN=""
stop() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    if [ "$FRESH" = 1 ]; then die "$1: ntfy was stopped (bash $0 --remove takes the rest away)"; fi
    die "$1: ntfy was stopped. To start it for your home only, with all it has: bash $0 --no-outside"
}
status() { curl -sS -m 5 -o /dev/null -w '%{http_code}' "$@" 2>/dev/null || true; }
if [ "$FRESH" = 1 ]; then
    PHONE_PW="$(rand 16)"
    user() {   # user NAME PASSWORD ACCESS (the password goes by environment, not on the command line)
        NTFY_PASSWORD="$2" docker exec -e NTFY_PASSWORD "$NAME" ntfy user add --role=user "$1" >/dev/null 2>&1 \
            || die "the ntfy user $1 could not be made"
        run access "$1" "$TOPIC" "$3" >/dev/null || die "the rights of the ntfy user $1 could not be set"
    }
    token() {  # token NAME: a write token that never ends
        local t; t=$(run token add "$1" | grep -oE 'tk_[A-Za-z0-9]{20,60}' | head -n 1) || t=""
        [ -n "$t" ] || die "no token for the ntfy user $1"
        printf '%s' "$t"
    }
    user router "$(rand 40)" write-only
    user client "$(rand 40)" write-only
    user phone "$PHONE_PW" read-only
    ROUTER_TOKEN=$(token router) ; CLIENT_TOKEN=$(token client)
    # closed to everybody, and the phone's sign-in reads
    check
    [ "$(printf 'header = "Authorization: Bearer %s"\n' "$ROUTER_TOKEN" | status -K - "$URL/$TOPIC/json?poll=1")" = 403 ] \
        || stop "the router's token can read, not only write"
    [ "$(printf 'user = "phone:%s"\n' "$PHONE_PW" | status -K - "$URL/$TOPIC/json?poll=1")" = 200 ] \
        || stop "the phone's sign-in does not work"
    ok "closed to everybody; the router and the Foundry Client only write, the phone only reads"
    keep
    echo
    echo "Next:"
    echo "  1. On the router's page: Monitor, \"Alerts & digest\", \"Connect it\"."
    echo "  2. On the phone, in the ntfy app: Settings, Manage users, add"
    echo "        server    ${OUT:-$URL}"
    echo "        user      phone"
    echo "        password  $PHONE_PW      (shown only now)"
    echo "  3. Subscribe with the QR code or the topic shown on the router's page, then \"Send a test\"."
else
    check
    ok "topic, users and passwords are as they were"
    WAS="$(old OUTSIDE)"
    if [ "$OUT" != "$WAS" ] || [ "$HEADER" != "$(old HEADER)" ]; then
        keep
        echo
        echo "Next: on the router's page, Monitor, \"Alerts & digest\", \"Take it over\"."
        echo "      Then change the server in the phone's ntfy app to ${OUT:-$URL}, under"
        echo "      \"Manage users\" and in the subscription. User and password stay."
        [ -n "$OUT" ] || [ -z "$WAS" ] || warn "delete the proxy host for ${WAS#https://}: until then ntfy is still reached from outside"
    fi
fi
if [ -n "$OUT" ]; then
    if curl -fsS -m 5 "$OUT/v1/health" 2>/dev/null | grep -q '"healthy":true'; then
        ok "your proxy reaches it at $OUT"
    else
        warn "ntfy does not answer at $OUT yet: set up the proxy (or this machine cannot reach your outside address)"
    fi
    cat <<TXT

Your proxy (Nginx Proxy Manager, a new proxy host for ${OUT#https://}):
  Details    http, $ADDR, port $PORT, "Websockets Support" on, "Cache Assets" off,
             Access List "Publicly Accessible" (ntfy asks for the sign-in itself)
  SSL        a certificate, "Force SSL" on
  Advanced   paste this. It tells ntfy who is calling; without it all callers from outside count
             as one, and a stranger who tries passwords locks your phone out for a while:

location / {
    proxy_set_header $HEADER \$realip_remote_addr;
    proxy_set_header Upgrade \$http_upgrade;
    proxy_set_header Connection \$http_connection;
    proxy_http_version 1.1;
    proxy_buffering off;
    include conf.d/include/proxy.conf;
}

Do not forward port $PORT in your internet router. The router's page shows the same.
TXT
fi
