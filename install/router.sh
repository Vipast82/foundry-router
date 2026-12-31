#!/bin/bash
# Foundry router installer: one run turns a Linux machine with Docker (or a fresh Debian or
# Ubuntu one, where it installs Docker) into a running Foundry router.
#
# On the new router machine, as root:
#   curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/main/install/router.sh
#   bash router.sh
#
# It asks for:
#   - the install folder (default /opt/foundry-router);
#   - the web UI port (default 11435);
#   - whether to turn on the HTTPS listener for secrets (port 11436);
#   - a backup file to restore, if you are moving a router (a .fbak from Logs -> Data);
# then installs Docker if needed, downloads the Foundry release, builds and starts the router,
# and prints the address. Open it: a new router shows its setup wizard; a restored one is
# back as it was (unlock its secret store with its passphrase).
#
# Layout: <dir>/app (the release, a git checkout), <dir>/config (config.yaml,
# provider-keys.env), <dir>/data (databases, secret store, HTTPS certificate).
#
# Options:
#   --dir DIR            install folder (default /opt/foundry-router)
#   --version X.Y.Z      release to install (default: the newest release)
#   --port N             web UI / API port (default 11435)
#   --https | --no-https turn the HTTPS listener for secrets on or off
#   --restore FILE       restore this backup (asks for its passphrase)
#   --upgrade            upgrade an installed router to --version (default: newest); its databases
#                        and settings are copied to <dir>/before-upgrade first, and a version
#                        that does not start is replaced by the one before. The training
#                        records (data/training) are not copied: they can be very large
#   --no-backup          upgrade without that copy (and without going back)
#   --yes                accept the defaults instead of asking
#   --no-start           stop before starting the router (for testing)
# Re-running is safe: config and data are kept.
set -euo pipefail

REPO="${FOUNDRY_REPO:-https://github.com/Vipast82/foundry-router.git}"   # FOUNDRY_REPO: a fork or a test copy
DIR=/opt/foundry-router ; VERSION="" ; PORT="" ; HTTPS="" ; RESTORE="" ; UPGRADE=0
YES=0 ; START=1 ; DIR_SET=0 ; BACKUP=1
while [ $# -gt 0 ]; do
    case "$1" in
        --dir) DIR="$2"; DIR_SET=1; shift 2 ;;
        --version) VERSION="${2#v}"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        --https) HTTPS=1; shift ;;
        --no-https) HTTPS=0; shift ;;
        --restore) RESTORE="$2"; shift 2 ;;
        --upgrade) UPGRADE=1; shift ;;
        --no-backup) BACKUP=0; shift ;;
        --yes|-y) YES=1; shift ;;
        --no-start) START=0; shift ;;
        -h|--help) sed -n '2,35p' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
# ---- release signature (phase 8, D66): the release key (v0.181.365); never taken from the environment
RELEASE_SIGNERS='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIERk8LVDH+fvBkYNt88uG1WJ9ZsQt5TZmqnfEM69L84V foundry-release'
SIGS_FROM='0.181.365'
sums_sig_check() {              # sums_sig_check <release> <sums file>: is that exact file signed?
    # Does nothing (no download, no output) while no key is pinned. With a key pinned: a release
    # before SIGS_FROM is not signed, so it stops unless FOUNDRY_ALLOW_UNVERIFIED=1 (a loud
    # warning); no sums file (SHA256SUMS not read) leaves it to the caller's own rules. A
    # signature that does not verify, or one for another release or file (its @release and
    # @file lines), always stops. No SHA256SUMS.sig, or no ssh-keygen with -Y verify, stops
    # too, unless FOUNDRY_ALLOW_UNVERIFIED=1 (a loud warning).
    local rv="$1" sums="$2" d u line i a b r="" f=""
    [ -n "$RELEASE_SIGNERS" ] || return 0
    if [ -n "$SIGS_FROM" ] && [[ "$rv" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]]; then
        IFS=. read -r -a a <<< "$rv"; IFS=. read -r -a b <<< "$SIGS_FROM"
        for i in 0 1 2; do
            [ "$((10#${a[$i]}))" -gt "$((10#${b[$i]:-0}))" ] && break
            if [ "$((10#${a[$i]}))" -lt "$((10#${b[$i]:-0}))" ]; then
                if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" = 1 ]; then
                    warn "!!! v$rv is older than v$SIGS_FROM, the first signed release: its SHA256SUMS is NOT VERIFIED, and"
                    warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway on GitHub's TLS alone"
                    return 0
                fi
                die "v$rv is older than v$SIGS_FROM, the first signed release, so its SHA256SUMS is not signed: stopped, nothing changed. Use a router at v$SIGS_FROM or later, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
            fi
        done
    fi
    [ -f "$sums" ] || return 0
    d=$(mktemp -d) || die "cannot make a temp folder to check v$rv's SHA256SUMS signature: stopped, nothing changed"
    if ! curl -fsSL -m 20 --max-filesize 1048576 -o "$d/SHA256SUMS.sig" \
            "https://github.com/Vipast82/foundry-router/releases/download/v$rv/SHA256SUMS.sig" 2>/dev/null \
            || ! [ -s "$d/SHA256SUMS.sig" ]; then
        rm -rf "$d"
        if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" = 1 ]; then
            warn "!!! v$rv's SHA256SUMS is NOT VERIFIED: its signature (SHA256SUMS.sig) could not be read, and"
            warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway on GitHub's TLS alone"
            return 0
        fi
        die "v$rv's SHA256SUMS is not signed, or its signature could not be read: stopped, nothing changed. Try again in a few minutes (a release's files appear a few minutes after its tag), or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
    fi
    : > "$d/allowed"
    while IFS= read -r line; do
        line="${line%$'\r'}"
        [ -n "$line" ] && printf 'foundry-release namespaces="foundry-release" %s\n' "$line" >> "$d/allowed"
    done <<< "$RELEASE_SIGNERS"
    u=""
    if command -v ssh-keygen >/dev/null 2>&1; then u=$(ssh-keygen '-?' 2>&1 || true); fi
    case "$u" in
        *"-Y verify"*) ;;
        *)
            rm -rf "$d"
            if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" = 1 ]; then
                warn "!!! v$rv's SHA256SUMS is NOT VERIFIED: there is no ssh-keygen with -Y verify here, and"
                warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway on GitHub's TLS alone"
                return 0
            fi
            die "cannot check v$rv's SHA256SUMS signature: there is no ssh-keygen with -Y verify here (OpenSSH 8.1 or newer: apt install openssh-client): stopped, nothing changed. Or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1" ;;
    esac
    if ! ssh-keygen -Y verify -f "$d/allowed" -I foundry-release -n foundry-release \
            -s "$d/SHA256SUMS.sig" < "$sums" >/dev/null 2>&1; then
        rm -rf "$d"
        die "v$rv's SHA256SUMS is not signed by the release key (its signature does not verify): stopped, nothing changed"
    fi
    rm -rf "$d"
    # the signed text names its release and file: a signed SHA256SUMS of another release (or
    # another signed file) put in its place stops
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            @release*) if [ "$line" = "@release  $rv" ] && [ -z "$r" ]; then r=ok; else r=bad; fi ;;
            @file*) if [ "$line" = "@file  SHA256SUMS" ] && [ -z "$f" ]; then f=ok; else f=bad; fi ;;
        esac
    done < "$sums"
    if [ "$r" != ok ] || [ "$f" != ok ]; then
        die "v$rv's SHA256SUMS is signed for another release or file (its lines must be '@release  $rv' and '@file  SHA256SUMS'): stopped, nothing changed"
    fi
    ok "v$rv's SHA256SUMS is signed by the release key"
}
# ---- end release signature
# questions come from the terminal, so `curl ... | bash` works too
TTY=/dev/tty
HAVE_TTY=0; if (exec < "$TTY") 2>/dev/null; then HAVE_TTY=1; fi   # opens, not just exists
ask() {   # ask VAR "question" default
    local var="$1" q="$2" def="$3" ans=""
    if [ "$YES" = 1 ] || [ "$HAVE_TTY" = 0 ]; then printf -v "$var" '%s' "$def"; return; fi
    read -r -p "$q${def:+ [$def]}: " ans < "$TTY" || true
    printf -v "$var" '%s' "${ans:-$def}"
}
yesno() { # yesno "question" default(y|n) -> 0 for yes
    local ans=""
    if [ "$YES" = 1 ] || [ "$HAVE_TTY" = 0 ]; then [ "$2" = y ]; return; fi
    read -r -p "$1 [$([ "$2" = y ] && echo Y/n || echo y/N)]: " ans < "$TTY" || true
    ans="${ans:-$2}"; case "$ans" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}
[ "$(id -u)" = 0 ] || die "run this as root (bash router.sh)"

echo
echo "Foundry router installer"
echo "------------------------"
[ "$DIR_SET" = 1 ] || ask DIR "Install folder" "$DIR"
APP="$DIR/app" ; CONF="$DIR/config" ; DATA="$DIR/data"
if [ -d "$APP/.git" ] && [ "$UPGRADE" = 0 ]; then
    echo "   A router is already installed in $DIR."
    yesno "   Upgrade it to the newest (or --version) release?" y && UPGRADE=1 || true
fi

# -- 1. Docker ------------------------------------------------------------------------------
bold "1/5 Docker and git"
if ! command -v docker >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1 \
        || ! command -v ssh-keygen >/dev/null 2>&1; then
    command -v apt-get >/dev/null 2>&1 || die "install Docker (with compose) and git first, then run this again"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq ca-certificates curl git openssh-client docker.io >/dev/null
fi
if ! docker compose version >/dev/null 2>&1; then
    command -v apt-get >/dev/null 2>&1 || die "Docker compose (v2) is missing: install it, then run this again"
    apt-get install -y -qq docker-compose >/dev/null 2>&1 || apt-get install -y -qq docker-compose-v2 >/dev/null 2>&1 \
        || apt-get install -y -qq docker-compose-plugin >/dev/null
fi
systemctl enable --now docker >/dev/null 2>&1 || true
if docker info >/dev/null 2>&1; then
    ok "Docker $(docker version --format '{{.Server.Version}}' 2>/dev/null), compose $(docker compose version --short 2>/dev/null)"
elif [ "$START" = 0 ]; then
    warn "Docker is not running here (--no-start: carrying on)"
else
    die "Docker does not start (in a Proxmox LXC it needs features: nesting=1,keyctl=1)"
fi

# -- 2. the release -------------------------------------------------------------------------
bold "2/5 Foundry release"
if [ -z "$VERSION" ]; then
    VERSION=$(git ls-remote --tags --refs "$REPO" 'v*' 2>/dev/null | sed 's#.*refs/tags/v##' \
              | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -1) || VERSION=""
    [ -n "$VERSION" ] || die "cannot read the releases from $REPO: is there internet access?"
fi
# ---- what runs
KEEP="$DIR/before-upgrade"                    # one copy: the version before, its databases and settings
RUNS="$DIR/runs-at"                           # the commit and image that last answered: a run that ended
WAS_AT=$(git -C "$APP" rev-parse HEAD 2>/dev/null || true)       # early may have moved the checkout only
WAS_IMG=""
if [ -n "$WAS_AT" ]; then                     # WAS_AT, WAS_IMG: the version an upgrade can go back to
    P=$(sed -n 's/^FOUNDRY_PORT=//p' "$APP/.env" 2>/dev/null | tail -1 || true)
    NOW=$(curl -fsS --max-time 5 "http://127.0.0.1:${P:-11435}/health" 2>/dev/null \
          | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' || true)
    WAS_IMG=$(docker inspect -f '{{.Image}}' foundry-router 2>/dev/null || true)
    if [ -n "$NOW" ] && [ ! -s "$KEEP/needed" ] \
            && grep -qF "__version__ = \"$NOW\"" "$APP/foundry_router/__init__.py"; then
        rm -f -- "$KEEP/needed"               # the checked-out version answers: it did start
    elif [ -e "$KEEP/needed" ]; then          # (with "back" in it: the databases were being put back)
        die "the last upgrade did not end well, and $KEEP may hold the only good copy of the databases before it: put them back (docs/INSTALL_ROUTER.md, Upgrades), or move that folder away, and run this again. Nothing was changed"
    elif [ -n "$NOW" ] && AT=$(git -C "$APP" rev-parse -q --verify "refs/tags/v$NOW^{commit}" 2>/dev/null); then
        WAS_AT=$AT                            # the checkout is ahead of what answers
    elif [ -s "$RUNS" ] && read -r AT IMG < "$RUNS" && git -C "$APP" cat-file -e "$AT^{commit}" 2>/dev/null; then
        WAS_AT=$AT WAS_IMG=$IMG
    fi
    printf '%s %s\n' "$WAS_AT" "$WAS_IMG" > "$RUNS"
fi
# ---- end what runs
# ---- release fetch
# v0.181.372 (13/R1): the router takes a release only when its SHA256SUMS is signed by the release
# key, and only the commit that signed file names (@commit). Checked before anything is checked
# out: a tag that points elsewhere changes nothing. FOUNDRY_REPO (a fork or a test copy, by hand)
# is taken as it is, as in the other installers.
WANT=""
if [ -z "${FOUNDRY_REPO:-}" ]; then
    SD=$(mktemp -d) || die "cannot make a temp folder to read v$VERSION's SHA256SUMS: stopped, nothing changed"
    curl -fsSL -m 20 --max-filesize 1048576 -o "$SD/SHA256SUMS" \
        "https://github.com/Vipast82/foundry-router/releases/download/v$VERSION/SHA256SUMS" 2>/dev/null \
        || rm -f "$SD/SHA256SUMS"
    ( sums_sig_check "$VERSION" "$SD/SHA256SUMS" ) || { rm -rf "$SD"; exit 1; }
    if [ -f "$SD/SHA256SUMS" ]; then
        WANT=$(awk '$1 == "@commit" && $2 ~ /^[0-9a-f]+$/ && (length($2) == 40 || length($2) == 64) {print $2; exit}' "$SD/SHA256SUMS")
    fi
    rm -rf "$SD"
    if [ -z "$WANT" ]; then
        if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" != 1 ]; then
            die "v$VERSION's signed SHA256SUMS (the commit it names) could not be read: stopped, nothing changed. Try again in a few minutes (a release's files appear a few minutes after its tag), or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
        fi
        warn "!!! v$VERSION is NOT VERIFIED: its SHA256SUMS names no commit or could not be read, and"
        warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway on GitHub's TLS alone"
    fi
else
    warn "FOUNDRY_REPO is set: $REPO is taken as it is, with no signature check"
fi
same_commit() {                 # same_commit <commit>: is it the one the signed SHA256SUMS names?
    [ -z "$WANT" ] && return 0
    [ "$1" = "$WANT" ] && return 0
    die "release v$VERSION from $REPO is commit ${1:-?}, not $WANT that its signed SHA256SUMS names: stopped, nothing changed"
}
if [ -d "$APP/.git" ]; then
    OLD=$(git -C "$APP" describe --tags --always 2>/dev/null || echo "?")
    git -C "$APP" fetch -q -f --no-tags --depth 1 origin "refs/tags/v$VERSION" \
        || die "release v$VERSION not found"
    TAGOBJ=$(git -C "$APP" rev-parse FETCH_HEAD)
    same_commit "$(git -C "$APP" rev-parse "$TAGOBJ^{commit}" 2>/dev/null || true)"
    git -C "$APP" update-ref "refs/tags/v$VERSION" "$TAGOBJ"
    git -C "$APP" -c advice.detachedHead=false checkout -q "v$VERSION"
    ok "upgraded $OLD -> v$VERSION"
else
    install -d -m 755 "$DIR"
    rm -rf -- "$APP.new"
    git -c advice.detachedHead=false clone -q --no-checkout --depth 1 --branch "v$VERSION" "$REPO" "$APP.new" \
        || { rm -rf -- "$APP.new"; die "cannot download release v$VERSION"; }
    HAVE=$(git -C "$APP.new" rev-parse "HEAD^{commit}" 2>/dev/null || true)
    [ -z "$WANT" ] || [ "$HAVE" = "$WANT" ] || rm -rf -- "$APP.new"
    same_commit "$HAVE"
    mv -- "$APP.new" "$APP"
    git -C "$APP" reset -q --hard HEAD
    ok "v$VERSION in $APP"
fi
# ---- end release fetch
INSTALLED=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$APP/foundry_router/__init__.py")

# -- 3. settings ------------------------------------------------------------------------------
bold "3/5 settings"
install -d -m 750 -o 1000 -g 1000 "$CONF" "$DATA"
ENVF="$APP/.env"
getenv() { [ -f "$ENVF" ] && sed -n "s/^$1=//p" "$ENVF" | tail -1 || true; }
setenv() {
    touch "$ENVF"; chmod 600 "$ENVF"
    if grep -q "^$1=" "$ENVF"; then sed -i "s#^$1=.*#$1=$2#" "$ENVF"; else echo "$1=$2" >> "$ENVF"; fi
}
[ -n "$PORT" ] || PORT=$(getenv FOUNDRY_PORT)
[ -n "$PORT" ] || ask PORT "Web UI port" 11435
case "$PORT" in ''|*[!0-9]*) die "the port must be a number" ;; esac
TLS_PORT=$(getenv FOUNDRY_TLS_PORT); TLS_PORT="${TLS_PORT:-11436}"
setenv FOUNDRY_PORT "$PORT"
setenv FOUNDRY_TLS_PORT "$TLS_PORT"
setenv FOUNDRY_CONFIG_DIR "$CONF"
setenv FOUNDRY_DATA_DIR_HOST "$DATA"
FRESH=0; [ -f "$CONF/config.yaml" ] || FRESH=1
if [ -z "$HTTPS" ] && [ "$FRESH" = 1 ] && [ -z "$RESTORE" ]; then
    if yesno "Turn on the HTTPS listener for secrets (port $TLS_PORT, a self-signed certificate)?" n; then HTTPS=1; else HTTPS=0; fi
fi
ok "port $PORT, config in $CONF, data in $DATA"

# -- 4. build (and a restore) -------------------------------------------------------------------
bold "4/5 build"
if [ -z "$RESTORE" ] && [ "$FRESH" = 1 ] && [ "$UPGRADE" = 0 ] && [ "$HAVE_TTY" = 1 ] && [ "$YES" = 0 ]; then
    ask RESTORE "Moving a router? Path of its backup (.fbak) to restore, or Enter for a new router" ""
fi
if [ "$START" = 0 ]; then
    warn "--no-start: not building or starting"
    exit 0
fi
cd "$APP"
# ---- upgrade
NOT_KEPT="The training records in $DATA/training are not part of it."
db_files() { find "$DATA" -maxdepth 1 -type f \( -name '*.sqlite*' -o -name '*.db' -o -name '*.db-*' \); }
keep_data() {                                 # the router is stopped; 1: no room or not copied
    local need free
    need=$(db_files | tr '\n' '\0' | du -ck --files0-from=- 2>/dev/null | tail -1 | cut -f1) || need=0
    rm -rf -- "$KEEP.new"
    free=$(df -Pk "$DIR" | awk 'NR == 2 {print $4}')
    [ "${free:-0}" -gt "$((${need:-0} + 1048576))" ] || { warn "not enough room in $DIR for the copy (about $((${need:-0} / 1048576 + 1)) GB, and 1 GB to spare)"
        [ ! -d "$KEEP" ] || warn "the copy of the last upgrade, $KEEP, takes $(du -sh "$KEEP" 2>/dev/null | cut -f1): delete it when the router has run well since"
        return 1; }
    install -d -m 700 "$KEEP.new" "$KEEP.new/data" "$KEEP.new/config" || return 1
    db_files | while IFS= read -r f; do cp -a -- "$f" "$KEEP.new/data/" || exit 1; done || return 1
    cp -a -- "$CONF/." "$KEEP.new/config/" || return 1
    : > "$KEEP.new/complete"
    rm -rf -- "$KEEP" && mv -- "$KEEP.new" "$KEEP"      # the last copy goes once this one is whole
}
old_version() {                               # the checkout and the image of the version before
    git -C "$APP" -c advice.detachedHead=false checkout -q "$WAS_AT" || return 1
    [ "$HAVE_PREV" = 0 ] || docker tag foundry-router:previous foundry-router:latest || return 1
}
as_before() {                                 # stopped from outside before the new version ran
    trap - HUP INT TERM
    old_version || true
    docker compose start >/dev/null 2>&1 || true
    die "stopped: nothing was upgraded, and the router runs as before"
}
still_starting() {                            # it runs and never crashed: it may convert its databases
    [ "$(docker inspect -f '{{.State.Status}}:{{.RestartCount}}' foundry-router 2>/dev/null)" = running:0 ]
}
go_back() {                                   # the new version did not start
    warn "v$VERSION did not start (its last lines: $DIR/upgrade-failed.log): going back to the version before"
    docker compose logs --no-color --tail 200 >"$DIR/upgrade-failed.log" 2>&1 || true
    docker compose stop -t 30 >/dev/null 2>&1 || true
    [ -f "$KEEP/complete" ] || return 1
    echo back > "$KEEP/needed" || return 1    # until they are back, an answer proves nothing
    db_files | while IFS= read -r f; do rm -f -- "$f" || exit 1; done || return 1
    # file by file: "data/." would give $DATA the copy's own owner and mode, which shut the router out
    find "$KEEP/data" -maxdepth 1 -type f -exec cp -a -t "$DATA/" -- {} + || return 1
    cp -a -- "$KEEP/config/." "$CONF/" || return 1
    : > "$KEEP/needed"
    old_version && docker compose up -d >/dev/null 2>&1
}
[ -z "$RESTORE" ] || [ -f "$RESTORE" ] || die "no such file: $RESTORE"
HAVE_PREV=0
# (the same version again: the image and the copy of the version before stay what they are)
if [ -n "$WAS_AT" ] && [ "$WAS_AT" != "$(git rev-parse HEAD 2>/dev/null || true)" ] \
        && docker tag "${WAS_IMG:-foundry-router:latest}" foundry-router:previous >/dev/null 2>&1; then HAVE_PREV=1; fi
CAN_GO_BACK=0
[ "$UPGRADE" = 0 ] || [ "$BACKUP" = 0 ] || [ -n "$RESTORE" ] || [ "$HAVE_PREV" = 0 ] || CAN_GO_BACK=1
[ "$UPGRADE" = 0 ] || [ "$CAN_GO_BACK" = 1 ] || warn "no copy of the databases is made, and this run does not go back by itself"
# ---- end upgrade
[ "$UPGRADE" = 0 ] || trap as_before HUP INT TERM
echo "   building the image (a few minutes the first time)…"
docker compose build -q >"$DIR/build.log" 2>&1 || {
    tail -20 "$DIR/build.log"
    [ -z "$WAS_AT" ] || old_version || true
    die "the build failed (log: $DIR/build.log)"; }
ok "image built"
if [ "$CAN_GO_BACK" = 1 ]; then
    docker compose stop -t 30 >/dev/null 2>&1 || true
    if ! keep_data; then
        old_version || true
        docker compose start >/dev/null 2>&1 || true
        die "the databases could not be copied, so nothing was upgraded and the router runs as before: free space, or upgrade without the copy (--no-backup)"
    fi
    ok "the databases and settings are copied to $KEEP. $NOT_KEPT"
fi
trap - HUP INT TERM
if [ -n "$RESTORE" ]; then
    # asked first: the router stops only once there is something to restore
    PASS=""
    if [ "$HAVE_TTY" = 1 ]; then read -r -s -p "   Backup passphrase (typing is hidden): " PASS < "$TTY" || true; echo
    else read -r PASS || true; fi   # no terminal: the first line on stdin
    [ -n "$PASS" ] || die "no backup passphrase"
    WAS_UP=$(docker compose ps -q foundry-router 2>/dev/null || true)
    docker compose stop -t 30 >/dev/null 2>&1 || true
    install -d -m 750 -o 1000 -g 1000 "$DATA/restore"
    install -m 600 -o 1000 -g 1000 "$RESTORE" "$DATA/restore/upload.fbak"
    SAID=$(printf '%s\n' "$PASS" | docker compose run --rm -T --no-deps foundry-router \
        python -m foundry_router.backup restore /data/restore/upload.fbak) \
        || { rm -f "$DATA/restore/upload.fbak"
             [ -z "$WAS_UP" ] || docker compose start >/dev/null 2>&1 || true
             die "the restore was refused (above)${WAS_UP:+: the router was started again as it was}"; }
    PASS=""
    rm -f "$DATA/restore/upload.fbak"
    printf '%s\n' "$SAID"
    # former admins and projects with another owner are named before it is put in place
    if [[ "$SAID" == *"Before it is put in place:"* ]] && [ "$HAVE_TTY" = 1 ]; then
        YES=""; read -r -p "   Go on with the restore? (y/N) " YES < "$TTY" || true
        case "$YES" in y|Y|yes|Yes) ;; *)
            rm -rf -- "${DATA:?}/restore/pending"
            [ -z "$WAS_UP" ] || docker compose start >/dev/null 2>&1 || true
            die "the restore was cancelled${WAS_UP:+: the router was started again as it was}" ;; esac
    fi
    ok "restore staged: it is put in place as the router starts"
fi

# -- 5. start -------------------------------------------------------------------------------------
bold "5/5 start"
UP=1
[ "$CAN_GO_BACK" = 0 ] || : > "$KEEP/needed"  # until a version answers: whatever ends this run, the next one knows
docker compose up -d >/dev/null 2>&1 || UP=0
[ "$UP" = 1 ] || [ "$CAN_GO_BACK" = 1 ] || die "docker compose up failed: cd $APP && docker compose up"
URL="http://127.0.0.1:$PORT"
wait_up() {
    for _ in $(seq 1 90); do
        V=$(curl -fsS --max-time 3 "$URL/health" 2>/dev/null | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p')
        [ -n "$V" ] && return 0
        sleep 2
    done
    return 1
}
UP_NOW=0
[ "$UP" = 0 ] || ! wait_up || UP_NOW=1
if [ "$UP" = 1 ] && [ "$UP_NOW" = 0 ] && [ "$UPGRADE" = 1 ]; then
    for _ in 1 2 3 4 5 6 7 8 9; do            # 27 minutes more, while it runs
        still_starting || break
        echo "   it is still starting (a new version may convert its databases first)…"
        if wait_up; then UP_NOW=1; break; fi
    done
fi
if [ "$UP_NOW" = 0 ]; then
    [ "$CAN_GO_BACK" = 1 ] || die "the router did not answer within 3 minutes: docker logs foundry-router"
    if go_back && wait_up; then
        rm -f -- "$KEEP/needed"
        die "v$VERSION did not start: the router runs v$V again, with its databases as they were (why: $DIR/upgrade-failed.log). $NOT_KEPT"
    fi
    die "v$VERSION did not start and going back did not work either: the databases and settings of the version before are in $KEEP (docker logs foundry-router)"
fi
rm -f -- "$KEEP/needed"
[ -z "$WAS_AT" ] || printf '%s %s\n' "$(git rev-parse HEAD)" "$(docker inspect -f '{{.Image}}' foundry-router 2>/dev/null)" > "$DIR/runs-at" || true
ok "router v$V answers"
if [ "$HTTPS" = 1 ]; then
    if curl -fsS --max-time 10 -X POST -H 'Content-Type: application/json' \
            -d '{"https_enabled": true}' "$URL/admin/api/secrets/settings" >/dev/null 2>&1; then
        docker compose restart >/dev/null 2>&1
        wait_up || die "the router did not come back after turning HTTPS on"
        ok "HTTPS listener on port $TLS_PORT"
    else
        warn "could not turn HTTPS on here (the web UI may already need an admin key): Access -> Secrets -> Transport"
    fi
fi
FP=$(curl -fsS --max-time 5 "$URL/admin/api/secrets" 2>/dev/null \
     | sed -n 's/.*"fingerprint": *"\([0-9A-F:]*\)".*/\1/p' || true)

IP=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
IP="${IP:-$(hostname)}"
echo
printf '\033[1m\033[32mThe Foundry router is running.\033[0m\n'
echo
echo "   Open:    http://$IP:$PORT/ui"
if [ -n "$RESTORE" ]; then
    echo "            It is restored. Unlock its secret store on Access -> Secrets with the old router's passphrase."
elif [ "$FRESH" = 1 ]; then
    echo "            The setup wizard opens: admin key, secret store, backends, personas, game, machines."
fi
[ -n "$FP" ] && echo "   HTTPS:   https://$IP:$TLS_PORT  certificate SHA-256 $FP"
echo "   Version: v${V:-$INSTALLED}   Folder: $DIR"
echo "   Upgrade: bash $APP/install/router.sh --upgrade    Logs: docker logs -f foundry-router"
echo
echo "   Only expose this on your LAN: the API has no internet-grade protection."
