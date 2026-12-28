#!/bin/bash
# Foundry Studio slot installer: one run turns a fresh Debian 13 machine (a Proxmox LXC; see
# create-slot-lxc.sh, which makes one and runs this inside it) into a connected, running slot.
#
# Before you run it: Foundry router → Access → Machines → "Add a Studio slot". That gives you a
# one-time ENROLLMENT CODE (FNDR-XXXX-XXXX-XXXX).
#
# Run as root on the slot machine:
#   apt-get update -qq && apt-get install -y -qq curl
#   curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/<release>/contrib/studio-slot/proxmox/setup-host.sh
#   bash setup-host.sh --router http://<router>:11435
#
# It asks for the router address (unless --router) and the enrollment code, then:
#   1. installs Docker, git and ssh, and creates the `studio` user (uid 1000, the image's);
#   2. trades the code for this slot's key and settings (a code works once);
#   3. lets the workstation in over ssh (its public key comes from the router);
#   4. fetches Foundry at the router's version and makes the mirrors Foundry pushes to;
#   5. writes the slot's .env, builds the image of the router's release and starts the container
#      (20-40 min the first time);
#   6. waits until the container has pulled its secrets, then tells the router the slot is ready.
# Left for you: signing Studio in once (it prints how).
#
# Non-interactive: setup-host.sh --router <url> --code-stdin < file-with-the-code
# Also: --no-build (stop after step 4, for testing), --fingerprint <sha256> (an https router with
# its own certificate; without it and with none stored, one this host trusts by itself is needed,
# as a DNS name with a public certificate has, else it asks; none = forget the stored one),
# --min-free-gb <n> (refuse under n GB free: default 40 for a new slot, 5 for a repair; 0 = no check).
# Re-running is safe and needs NO code on an enrolled slot: it repairs / upgrades with the key it
# has (press Enter at the code question, or --repair; the settings are read again from the
# router). A code re-enrolls (a fresh key): --reenrol asks for one even on an enrolled slot.
# The image is built from its own checkout of the release ($ROOT/image-src), tagged
# foundry/studio-slot:v<release>; the container switches to it only while the slot is idle (no
# gate, Studio MCP or Blender job), else at the next idle (foundry-slot-switch.timer).
#   --update          image only, no apt and no router key: `foundry-slot update` (also as studio)
#   --switch-if-idle  switch to a built image now if the slot is idle: `foundry-slot switch-if-idle`
#   --uninstall       remove this slot from the host. Needs both choices, nothing is assumed:
#                     --keep-state | --delete-state (slot.env, its key, the Foundry checkouts, the
#                     Studio sign-in volume, the images) and --keep-game | --delete-game (the game
#                     mirror); --yes skips typing the slot id. The router is not told: Revoke or
#                     Delete the slot on Access → Machines.
#   --upgrade-docker  upgrade Docker from apt (it restarts every container on the host): only when
#                     every slot on the host is idle, holding their slot locks; a repair never
#                     upgrades Docker or anything else (it installs only what is missing)
# FOUNDRY_REPO=<git url> takes Foundry (and the image) from a fork or a local mirror; this script
# then runs as it is, without fetching the router's copy of itself. It is kept in slot.env, so a
# later repair, foundry-slot update and the switch timer use the same one.
# Before the code is asked for, this script runs the router's own copy of itself, checked against
# the release's SHA256SUMS (from v0.181.300 on, no SHA256SUMS = stop; FOUNDRY_ALLOW_UNVERIFIED=1
# runs it anyway, FOUNDRY_SETUP_SHA256=<hex> pins the hash by hand).
# The host is checked against the router's recommended specs (Fleet → Setup) after the
# enrolment: cores, RAM and disk size for its slots (plus the host's own share outside a
# container), 40 GB free for a new slot, GPU, OS. Below a minimum a new slot asks "install
# anyway?" (--install-anyway answers yes; with no terminal at all it stops, and the code is
# used: a New code is needed); a slot already in service only warns. `foundry-slot spec-check`
# runs it again.
# Several slots on one host: the router gives the second slot on a host its own folder
# (/srv/studio-slot/<slot>), container and ports; --slot <id> picks the slot to repair. A host
# with one slot keeps /srv/studio-slot as before.
set -euo pipefail

BASE=/srv/studio-slot
USER_NAME=studio
SLOT_UID=1000
DEFAULT_REPO=https://github.com/Vipast82/foundry-router.git
REPO="${FOUNDRY_REPO:-$DEFAULT_REPO}"   # a fork or a local mirror
ROUTER="" ; CODE="" ; FINGERPRINT="" ; BUILD=1 ; CODE_STDIN=0 ; MODE=auto ; SLOT_ARG=""
MIN_FREE="" ; UN_STATE="" ; UN_GAME="" ; YES=0 ; PASS=() ; INSTALL_ANYWAY=0
ORIG_ARGS=("$@")
while [ $# -gt 0 ]; do
    case "$1" in
        --router) ROUTER="$2"; shift 2 ;;
        --code-stdin) CODE_STDIN=1; shift ;;
        --fingerprint) FINGERPRINT="$2"; shift 2 ;;
        --no-build) BUILD=0; shift ;;
        --install-anyway) INSTALL_ANYWAY=1; shift ;;
        --repair) MODE=repair; shift ;;
        --reenrol|--reenroll) MODE=enrol; shift ;;
        --slot) SLOT_ARG="$2"; PASS+=(--slot "$2"); shift 2 ;;
        --min-free-gb) MIN_FREE="$2"; PASS+=(--min-free-gb "$2"); shift 2 ;;
        --update) MODE=update; shift ;;
        --switch-if-idle) MODE=switch; shift ;;
        --uninstall) MODE=uninstall; shift ;;
        --upgrade-docker) MODE=upgrade-docker; shift ;;
        --keep-state|--delete-state) UN_STATE="${1#--}"; shift ;;
        --keep-game|--delete-game) UN_GAME="${1#--}"; shift ;;
        --yes) YES=1; shift ;;
        -h|--help) sed -n '2,56p' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done
case "$MIN_FREE" in ''|[0-9]|[0-9][0-9]|[0-9][0-9][0-9]|[0-9][0-9][0-9][0-9]) ;;
    *) echo "--min-free-gb takes a number of GB (see --help)" >&2; exit 2 ;; esac
if [ "$MODE" = uninstall ] && { [ -z "$UN_STATE" ] || [ -z "$UN_GAME" ]; }; then
    echo "--uninstall needs both choices, nothing is assumed: --keep-state or --delete-state," >&2
    echo "and --keep-game or --delete-game (see --help)" >&2
    exit 2
fi
if [ "$MODE" != uninstall ] && [ -n "$UN_STATE$UN_GAME" ]; then
    echo "--keep-/--delete-state and -game go with --uninstall only" >&2; exit 2
fi
# image-only work needs no root, no apt and no router key: foundry-slot (as root it runs as studio)
if [ "$MODE" = update ] || [ "$MODE" = switch ]; then
    command -v foundry-slot >/dev/null 2>&1 || {
        echo "this slot has no foundry-slot yet (setup-host.sh v0.181.300 or later installs it):" >&2
        echo "run setup-host.sh --repair once" >&2; exit 1; }
    if [ "$MODE" = update ]; then exec foundry-slot update "${PASS[@]}"; fi
    exec foundry-slot switch-if-idle "${PASS[@]}"
fi

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
# the studio user with its own HOME (git reads ~/.gitconfig, docker build ~/.docker), not root's
as_studio() {
    local h
    h="$(getent passwd "$USER_NAME" | cut -d: -f6)"
    runuser -u "$USER_NAME" -- env HOME="${h:-/home/$USER_NAME}" USER="$USER_NAME" LOGNAME="$USER_NAME" "$@"
}
# v0.181.366: foundry-slot (as studio) writes these files of a slot's folder in place. One that
# root made (the first installs opened build.log as root; --upgrade-docker made the slot lock) stops
# it, so they become studio's. That user can put a link at any of these names: only a plain
# file with one name is changed, and chown -h never follows a link.
own_slot_files() {              # own_slot_files <slot folder>
    local d="$1" f o
    for f in "$d/build.log" "$d/.update.lock" "$d/.slot.lock" "$d/.busy.out" "$d/switch-pending" \
             "$d/slot-switching" "$d/compose-dir" "$d"/slot-busy.*; do
        [ -f "$f" ] && [ ! -L "$f" ] || continue
        o="$(stat -c '%h %U' -- "$f" 2>/dev/null || true)"
        [ "${o#* }" != "$USER_NAME" ] || continue
        if [ "${o%% *}" = 1 ] && chown -h -- "$USER_NAME:$USER_NAME" "$f"; then
            ok "$f belongs to $USER_NAME now (it was ${o#* }'s)"
        else
            warn "$f is not $USER_NAME's and stays so: foundry-slot may not be able to write it"
        fi
    done
}
[ "$(id -u)" = 0 ] || die "run this as root (the Proxmox console of the LXC)"

# the game mirror's name: AnimalUprising for that project (every slot so far), else the
# project id (foundry_coordinator/slots.py game_repo_name)
game_name() { case "${1,,}" in ''|animaluprising) echo AnimalUprising ;; *) echo "$1" ;; esac; }
envget() { sed -n "s/^$2=//p" "$1/slot.env" 2>/dev/null | tail -1; }

# ---- an enrolment already on this host? (repair / upgrade without a code)
ENROLLED=()
if [ -f "$BASE/slot-key/slot-key.txt" ] && [ -f "$BASE/slot.env" ]; then ENROLLED+=("$BASE"); fi
for d in "$BASE"/*/; do
    [ -d "$d" ] || continue
    d="${d%/}"
    if [ -f "$d/slot-key/slot-key.txt" ] && [ -f "$d/slot.env" ]; then ENROLLED+=("$d"); fi
done
ENR_ROOT=""
if [ -n "$SLOT_ARG" ]; then
    for d in "${ENROLLED[@]}"; do [ "$(envget "$d" FOUNDRY_SLOT)" = "$SLOT_ARG" ] && ENR_ROOT="$d"; done
    [ -n "$ENR_ROOT" ] || [ "$MODE" = enrol ] || [ "$MODE" = auto ] || die "no enrolled slot $SLOT_ARG on this host"
elif [ "${#ENROLLED[@]}" = 1 ]; then
    ENR_ROOT="${ENROLLED[0]}"
elif [ "${#ENROLLED[@]}" -gt 1 ] && { [ "$MODE" = repair ] || [ "$MODE" = uninstall ]; }; then
    die "several slots on this host ($(for d in "${ENROLLED[@]}"; do printf '%s ' "$(envget "$d" FOUNDRY_SLOT)"; done)): say which with --slot <id>"
fi
[ "$MODE" != repair ] || [ -n "$ENR_ROOT" ] || die "--repair: this host has no enrolled slot (run it with a code)"
# a fork or a mirror this slot was installed from (slot.env FOUNDRY_REPO) stays its source
if [ -z "${FOUNDRY_REPO:-}" ] && [ -n "$ENR_ROOT" ]; then
    KEPT_REPO="$(envget "$ENR_ROOT" FOUNDRY_REPO)"
    if [ -n "$KEPT_REPO" ] && [ "$KEPT_REPO" != "$DEFAULT_REPO" ]; then
        export FOUNDRY_REPO="$KEPT_REPO"; REPO="$KEPT_REPO"
        echo "   Foundry comes from $REPO (kept in slot.env)"
    fi
fi

# ---- --upgrade-docker: apt upgrades Docker, whose restart restarts every container on the host.
# Only when every slot here is idle, holding each slot's lock (no gate marker can be written and
# no switch can start meanwhile) until Docker answers again.
if [ "$MODE" = upgrade-docker ]; then
    command -v foundry-slot >/dev/null 2>&1 || die "--upgrade-docker needs foundry-slot: run setup-host.sh --repair first"
    command -v flock >/dev/null 2>&1 || die "--upgrade-docker needs flock (util-linux)"
    [ "${#ENROLLED[@]}" -gt 0 ] || die "--upgrade-docker: no enrolled slot on this host"
    for d in "${ENROLLED[@]}"; do
        own_slot_files "$d"
        as_studio touch "$d/.slot.lock" || die "$USER_NAME cannot write $d/.slot.lock (nothing upgraded)"
        exec {LFD}<"$d/.slot.lock"      # read only: root makes no file in that user's folder
        flock -w 300 "$LFD" || die "slot $(envget "$d" FOUNDRY_SLOT) is switching its image: try again later (nothing upgraded)"
        if ! why=$(foundry-slot idle --root "$d" 2>&1); then
            die "slot $(envget "$d" FOUNDRY_SLOT) is in use ($why): Docker's restart would stop it. Nothing upgraded; try again when it is idle"
        fi
    done
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq --only-upgrade docker.io docker-compose docker-compose-v2 >/dev/null 2>&1 \
        || die "apt could not upgrade Docker (apt-get install --only-upgrade docker.io)"
    for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
    docker info >/dev/null 2>&1 || die "Docker does not answer after the upgrade: systemctl status docker"
    ok "Docker $(docker version --format '{{.Server.Version}}' 2>/dev/null); the slots' containers start again by themselves (restart: unless-stopped)"
    exit 0
fi

# ---- --uninstall (B13): only with both explicit choices (checked above); never asks the router
# every folder an uninstall deletes: absolute, not / or a system folder, no .. (a slot.env
# edited by hand, an empty value)
safe_dir() {
    local p="${1%/}" s
    case "$p" in
        ''|*/..|*/../*|*/.|*//*) die "refusing to delete '$1' (not a clean absolute path): nothing more removed" ;;
        /*) ;;
        *) die "refusing to delete '$1' (not an absolute path): nothing more removed" ;;
    esac
    for s in / /srv /home /root /usr /usr/local /etc /var /opt /bin /sbin /lib /lib64 /boot /tmp /proc /sys /dev /run /mnt /media "/home/$USER_NAME"; do
        [ "$p" = "$s" ] && die "refusing to delete '$1': nothing more removed"
    done
    return 0
}
safe_name() { case "$1" in ''|.|..|*/*|*[!A-Za-z0-9_.-]*) die "refusing to delete a folder named '$1': nothing more removed" ;; esac; }
if [ "$MODE" = uninstall ]; then
    [ -n "$ENR_ROOT" ] || die "--uninstall: no enrolled slot on this host${SLOT_ARG:+ named $SLOT_ARG}"
    R="$ENR_ROOT"; S="$(envget "$R" FOUNDRY_SLOT)"; C="$(envget "$R" SLOT_CONTAINER)"; C="${C:-studio-slot}"
    G="$(envget "$R" SLOT_GAME)"; G="${G:-$(game_name "$(envget "$R" FOUNDRY_PROJECT)")}"
    P="$(envget "$R" COMPOSE_PROJECT_NAME)"; P="${P:-proxmox}"
    safe_dir "$R"; safe_name "$G"
    case "$R" in "$BASE"|"$BASE"/*) ;; *) die "refusing to uninstall from $R: not under $BASE" ;; esac
    OTHERS=0; for d in "${ENROLLED[@]}"; do [ "$d" = "$R" ] || OTHERS=$((OTHERS + 1)); done
    echo
    echo "Uninstalling Studio slot $S from this host ($R):"
    echo "   container $C: stopped and removed"
    echo "   state (slot.env, key, Foundry checkouts, Studio sign-in volume ${P}_studio-home, images): ${UN_STATE%-state}"
    echo "   game mirror $R/$G.git: ${UN_GAME%-game}"
    if [ "$YES" != 1 ]; then
        read -r -p "Type the slot id ($S) to go ahead: " ANS
        [ "$ANS" = "$S" ] || die "not confirmed: nothing changed"
    fi
    if [ "$R" = "$BASE" ]; then U=""; else U="-$S"; fi
    for unit in "foundry-slot-keys$U" "foundry-slot-switch$U"; do
        systemctl disable --now "$unit.timer" >/dev/null 2>&1 || true
        rm -f "/etc/systemd/system/$unit.timer" "/etc/systemd/system/$unit.service"
    done
    systemctl daemon-reload >/dev/null 2>&1 || true
    ok "timers removed"
    docker rm -f "$C" >/dev/null 2>&1 && ok "container $C removed" || warn "no container $C"
    if [ "$UN_STATE" = delete-state ]; then
        docker volume rm "${P}_studio-home" >/dev/null 2>&1 && ok "volume ${P}_studio-home removed" || true
        LR="$(envget "$R" SLOT_LANES_ROOT)"; PJ="$(envget "$R" FOUNDRY_PROJECT)"
        if [ -n "$LR" ] && [ -n "$PJ" ]; then safe_dir "$LR"; safe_name "$PJ"; rm -rf "${LR:?}/${PJ:?}.git"; fi
        rm -rf "${R:?}/foundry" "$R/foundry.git" "$R/image-src" "$R/slot-key" "$R/slot.env" \
               "$R/build.log" "$R/compose-dir" "$R/switch-pending" "$R"/slot-busy.* "$R/slot-switching" \
               "$R/.slot.lock" "$R/.update.lock" "$R/.busy.out"
        if [ "$OTHERS" = 0 ]; then
            for t in $(docker image ls --format '{{.Tag}}' foundry/studio-slot 2>/dev/null || true); do
                docker image rm "foundry/studio-slot:$t" >/dev/null 2>&1 || true
            done
            rm -f "$BASE/specs.json" "$BASE/specs-result.json"     # v0.181.312: the spec check's
        fi
        ok "state removed (the slot's key file is gone: Revoke it on Access → Machines too)"
    else
        ok "state kept: setup-host.sh --repair reinstalls it with the same key"
    fi
    if [ "$UN_GAME" = delete-game ]; then rm -rf "${R:?}/${G:?}.git"; ok "game mirror removed"
    else ok "game mirror kept ($R/$G.git)"; fi
    U="${R#/}"; U="/var/lib/foundry-slot/${U//\//_}"
    rm -f "$U.json" "$U.json.restart" "$U.json.left"                          # its user's key starts nothing more
    [ "$UN_STATE" != delete-state ] || rm -f "$U.host" "$U.had"
    if [ "$OTHERS" = 0 ]; then
        AK="/home/$USER_NAME/.ssh/authorized_keys"
        if [ -f "$AK" ]; then
            sed -i '/^# >>> foundry-managed keys/,/^# <<< foundry-managed keys/d' "$AK"
            ok "the workstations' ssh keys removed from $AK (keys you added by hand stay)"
        fi
        rm -f /usr/local/sbin/foundry-slot-keys /usr/local/bin/foundry-slot
        rm -f /usr/local/lib/foundry-slot/slot-access.py /usr/local/lib/foundry-slot/slot-trim.py
        rmdir /usr/local/lib/foundry-slot 2>/dev/null || true
        rmdir /var/lib/foundry-slot 2>/dev/null || true
    fi
    [ "$R" = "$BASE" ] || rmdir "$R" 2>/dev/null || true
    echo
    echo "Done. Left on this host: Docker, git, the $USER_NAME user$([ "$OTHERS" = 0 ] || echo ", the other slot(s)")."
    echo "The router was not told: Access → Machines → Revoke (or Delete) $S."
    exit 0
fi

echo
echo "Foundry Studio slot installer"
echo "-----------------------------"
if [ -z "$ROUTER" ] && [ -n "$ENR_ROOT" ]; then ROUTER="$(envget "$ENR_ROOT" FOUNDRY_URL)"; fi
export NO_PIN=0
if [ "$FINGERPRINT" = none ]; then FINGERPRINT="" ; NO_PIN=1     # the stored one is forgotten; nothing is asked
elif [ -z "$FINGERPRINT" ] && [ -n "$ENR_ROOT" ]; then FINGERPRINT="$(envget "$ENR_ROOT" FOUNDRY_TLS_FINGERPRINT)"; fi
if [ -z "$ROUTER" ]; then
    read -r -p "Foundry router address (e.g. http://192.168.0.10:11435): " ROUTER
fi
[ -n "$ROUTER" ] || die "no router address (--router http://<router>:11435)"
ROUTER="${ROUTER%/}"
with_scheme() {                 # with_scheme <address>: with its scheme, or 1 = the person must say which
    # Ports 443 and 11436, and a DNS name alone, are https: a code must never go to a public name in
    # clear. An IP address, a single name (router), a home-only name (router.lan) with a port and the
    # router's plain port 11435 stay http, as before. A home-only name alone, or a public name with
    # another port, can be either: asked for, never guessed
    local a="$1" h n
    case "$a" in http://*|https://*) printf '%s' "$a"; return 0 ;; esac
    h="${a%%/*}"; h="${h,,}"; n="${h%%:*}"
    case "$h" in
        *:443|*:11436) printf 'https://%s' "$a"; return 0 ;;
        \[*|*:11435) ;;
        *.*) if [[ "$n" =~ [^0-9.] ]]; then
                 case "${n%.}" in
                     *.lan|*.local|*.home|*.internal|*.localdomain|*.localhost|*.home.arpa)
                         [ "$h" != "$n" ] || return 1 ;;
                     *)  [ "$h" = "$n" ] || return 1
                         printf 'https://%s' "$a"; return 0 ;;
                 esac
             fi ;;
    esac
    printf 'http://%s' "$a"
}
NAMED="$ROUTER"
ROUTER="$(with_scheme "$NAMED")" || die "$NAMED: write http:// or https:// before it (for example https://$NAMED)"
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
# v0.181.365 (R2b): before a code is used (a code works once): is the router's release signed? The
# release's own check comes after the enrolment (its answer names the sources), so a release that is
# still being built or that nobody signed would cost the code. Nothing to do with no key pinned, with
# FOUNDRY_REPO, or with no release from the router (the enrolment then says why).
signed_first() {
    local rv d rc=0
    [ -n "$RELEASE_SIGNERS" ] && [ -z "${FOUNDRY_REPO:-}" ] || return 0
    rv=$(curl -fsS -m 10 -k "$ROUTER/health" 2>/dev/null | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' || true)
    [[ "$rv" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]] || return 0
    d=$(mktemp -d) || die "cannot make a temp folder for v$rv's SHA256SUMS: stopped, the code is not used"
    curl -fsSL -m 20 --max-filesize 1048576 -o "$d/SHA256SUMS" "https://github.com/Vipast82/foundry-router/releases/download/v$rv/SHA256SUMS" 2>/dev/null \
        || rm -f "$d/SHA256SUMS"
    ( sums_sig_check "$rv" "$d/SHA256SUMS" ) || rc=1
    if [ "$rc" = 0 ] && ! [ -f "$d/SHA256SUMS" ] && [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" != 1 ]; then
        warn "cannot read v$rv's SHA256SUMS (a release's files appear a few minutes after its tag)"
        rc=1
    fi
    rm -rf "$d"
    [ "$rc" = 0 ] || die "stopped before the enrolment: the code is not used, run this again with it later"
}
# This installer must match the router's release: an older copy left from an earlier install
# writes an old slot.env (2026-11-01: slot-1's VNC stayed on localhost). Before the code is
# asked for (a code works once), fetch the router's own installer and run that one instead.
# Not with FOUNDRY_REPO set (a fork or a local mirror: this copy is the one meant).
# This installer's own newer copy and its SHA256SUMS always come from GitHub: no router is trusted yet.
# B11 (v0.181.300): the copy is checked against the release's published SHA256SUMS (a mismatch
# stops before anything changes); FOUNDRY_SETUP_SHA256=<hex> pins it by hand. From v0.181.300 on
# every release publishes SHA256SUMS, so none read (network, rate limit, a release still being
# built) stops too, unless FOUNDRY_ALLOW_UNVERIFIED=1; an older release has none: warn and run.
# This script reads no other downloaded file (no pins.env: the image's versions come from the
# release's own git checkout).
SUMS_FROM=0.181.300
rel_ge() {                      # rel_ge A B: release A >= B (X.Y.Z); an A that is not n.n.n stops
    local a b i s
    if ! [[ "$1" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]]; then
        s="${1:0:40}"
        die "the release ${s//[![:print:]]/?} is not a release number (n.n.n): stopped, nothing changed"
    fi
    IFS=. read -r -a a <<< "$1"; IFS=. read -r -a b <<< "$2"
    for i in 0 1 2; do
        [ "${a[$i]}" -gt "${b[$i]}" ] && return 0
        [ "${a[$i]}" -lt "${b[$i]}" ] && return 1
    done
    return 0
}
verify_copy() {                 # verify_copy <file> <release>
    local want="${FOUNDRY_SETUP_SHA256:-}" got sd
    if [ -z "$want" ] && [ -n "$RELEASE_SIGNERS" ]; then
        # a key is pinned: check the exact bytes downloaded, then read that file's text (a
        # release before SIGS_FROM is checked even when it has no SHA256SUMS)
        sd=$(mktemp -d) || die "cannot make a temp folder for v$2's SHA256SUMS: stopped, nothing changed"
        curl -fsSL -m 20 --max-filesize 1048576 -o "$sd/SHA256SUMS" "https://github.com/Vipast82/foundry-router/releases/download/v$2/SHA256SUMS" 2>/dev/null \
            || rm -f "$sd/SHA256SUMS"
        ( sums_sig_check "$2" "$sd/SHA256SUMS" ) || { rm -rf "$sd"; exit 1; }
        if [ -f "$sd/SHA256SUMS" ]; then
            want=$(awk '$2 ~ /(^|[*\/])setup-host\.sh$/ {print $1; exit}' < "$sd/SHA256SUMS" || true)
        fi
        rm -rf "$sd"
    elif [ -z "$want" ]; then
        want=$(curl -fsSL -m 20 "https://github.com/Vipast82/foundry-router/releases/download/v$2/SHA256SUMS" 2>/dev/null \
               | awk '$2 ~ /(^|[*\/])setup-host\.sh$/ {print $1; exit}' || true)
    fi
    if [ -z "$want" ]; then
        if rel_ge "$2" "$SUMS_FROM"; then
            if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" = 1 ]; then
                warn "!!! v$2's setup-host.sh is NOT VERIFIED: its SHA256SUMS could not be read, and"
                warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 runs it anyway on GitHub's TLS alone"
                return 0
            fi
            die "cannot read v$2's SHA256SUMS to check its setup-host.sh: stopped, nothing changed. Try again in a few minutes (a release's files appear a few minutes after its tag), pin the hash with FOUNDRY_SETUP_SHA256=<hex>, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
        fi
        warn "v$2 publishes no SHA-256 for setup-host.sh (releases before v$SUMS_FROM): running it on GitHub's TLS alone"
        return 0
    fi
    command -v sha256sum >/dev/null 2>&1 || die "cannot check v$2's installer against its SHA-256 (no sha256sum)"
    got=$(sha256sum "$1" | cut -d' ' -f1)
    [ "${got,,}" = "${want,,}" ] \
        || die "v$2's setup-host.sh has SHA-256 $got, not the published $want: stopped, nothing changed"
    ok "v$2's setup-host.sh matches its published SHA-256"
}
if [ -z "${FOUNDRY_SETUP_MATCHED:-}" ] && [ -z "${FOUNDRY_REPO:-}" ] && command -v curl >/dev/null 2>&1; then
    RV=$(curl -fsS -m 10 -k "$ROUTER/health" 2>/dev/null | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' || true)
    # v0.181.358: /health is read with -k (before any certificate check), and its answer goes into
    # the download's URL: a release number only (an empty answer: no router, this copy goes on)
    if [ -n "$RV" ] && ! [[ "$RV" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]]; then
        RV="${RV:0:40}"
        die "the router's release is not a release number (n.n.n): ${RV//[![:print:]]/?}"
    fi
    NEWDIR=$(mktemp -d /tmp/setup-host.XXXXXX); NEW="$NEWDIR/setup-host.sh"   # private (mode 700)
    if [ -n "$RV" ] && curl -fsSLo "$NEW" \
            "https://raw.githubusercontent.com/Vipast82/foundry-router/v$RV/contrib/studio-slot/proxmox/setup-host.sh" \
            && ! cmp -s "$NEW" "$0"; then
        echo "   this installer is older or newer than the router (v$RV): running v$RV's installer"
        verify_copy "$NEW" "$RV"
        cp "$NEW" "$0" 2>/dev/null || true
        FOUNDRY_SETUP_MATCHED=1 exec bash "$NEW" "${ORIG_ARGS[@]}" --router "$ROUTER"
    fi
    rm -rf "$NEWDIR"
fi
REPAIR=0
if [ "$MODE" = repair ]; then
    REPAIR=1
elif [ "$CODE_STDIN" = 1 ]; then
    read -r CODE || true
elif [ -n "$ENR_ROOT" ] && [ "$MODE" = auto ]; then
    echo "   this host is enrolled as $(envget "$ENR_ROOT" FOUNDRY_SLOT) ($(envget "$ENR_ROOT" FOUNDRY_PROJECT))"
    read -r -s -p "Enrollment code to re-enrol, or Enter to repair / upgrade with this enrolment: " CODE; echo
else
    read -r -s -p "Enrollment code from Access → Machines (typing is hidden): " CODE; echo
fi
if [ "$REPAIR" = 0 ] && [ -z "$CODE" ]; then
    { [ -n "$ENR_ROOT" ] && [ "$MODE" = auto ]; } || die "no enrollment code"
    REPAIR=1
fi

bold "1/6 packages"
export DEBIAN_FRONTEND=noninteractive
# only what is missing, never an upgrade: a newer docker.io restarts the daemon and with it every
# container (a gate in progress dies). Docker is upgraded only by --upgrade-docker, when idle.
NEED=()
for pkg in ca-certificates curl git openssh-server python3 docker.io util-linux; do
    dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q 'install ok installed' || NEED+=("$pkg")
done
if [ "${#NEED[@]}" -gt 0 ]; then
    apt-get update -qq
    apt-get install -y -qq --no-upgrade "${NEED[@]}" >/dev/null
    ok "installed ${NEED[*]}"
else
    ok "packages already installed (nothing upgraded; Docker upgrades: --upgrade-docker)"
fi
if ! docker compose version >/dev/null 2>&1; then
    [ "${#NEED[@]}" -gt 0 ] || apt-get update -qq
    apt-get install -y -qq --no-upgrade docker-compose >/dev/null 2>&1 \
        || apt-get install -y -qq --no-upgrade docker-compose-v2 >/dev/null
fi
systemctl enable --now docker ssh >/dev/null 2>&1 || true
if docker info >/dev/null 2>&1; then
    ok "Docker $(docker version --format '{{.Server.Version}}' 2>/dev/null), compose $(docker compose version --short 2>/dev/null)"
elif [ "$BUILD" = 0 ]; then
    warn "Docker is not running here (--no-build: carrying on)"
else
    die "Docker does not start. A Proxmox LXC needs features: nesting=1,keyctl=1 (lxc.conf.example)"
fi
if ! id "$USER_NAME" >/dev/null 2>&1; then
    if getent passwd "$SLOT_UID" >/dev/null; then
        die "uid $SLOT_UID is taken by $(getent passwd "$SLOT_UID" | cut -d: -f1); the slot image runs as uid $SLOT_UID"
    fi
    useradd -m -s /bin/bash -u "$SLOT_UID" "$USER_NAME"
fi
usermod -aG docker "$USER_NAME"
ok "user $USER_NAME (uid $(id -u "$USER_NAME"), docker group)"

# the router calls (enroll, repair, ready) and reading the answer; values never printed. The
# answer holds the slot key until it is saved: a private folder, removed whatever happens.
install -d -m 755 -o "$USER_NAME" -g "$USER_NAME" "$BASE"
WORK=$(mktemp -d /tmp/foundry-slot.XXXXXX); chmod 700 "$WORK"
ENROLL="$WORK/enroll.json"
API="$WORK/installer-api.py"
trap 'rm -rf "$WORK"' EXIT
cat > "$API" <<'PY'
import hashlib, http.client, json, os, socket, ssl, sys, urllib.parse

def conn(router, fp, ask=True):
    # (connection, the certificate to pin or "", trusted by the normal check)
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30), "", False
    bad = ""
    if not fp:
        # no fingerprint: this machine's normal check (chain, name, dates). Passed: go on, nothing
        # is asked and nothing pinned. Only a certificate that fails it is shown and asked about
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30,
                                        context=ssl.create_default_context())
        try:
            c.connect()
            return c, "", True
        except ssl.SSLCertVerificationError as e:
            c.close()
            bad = e.verify_message or str(e)
            if os.environ.get("NO_PIN") == "1":     # --fingerprint none: this check alone decides
                sys.exit("\n✗ the router's certificate is not trusted here (" + bad + "): stopped, nothing sent. "
                         "With --fingerprint none only a trusted certificate counts: is the address your "
                         "DNS name, and its certificate in date")
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
    c.connect()
    got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
    got = ":".join(got[i:i + 2] for i in range(0, len(got), 2))
    if fp and fp.replace(":", "").upper() != got.replace(":", ""):
        sys.exit(f"\n✗ the router's certificate is {got}, not the one expected: stopped. (For your DNS "
                 "name with a trusted certificate: --fingerprint none forgets the stored one)")
    if not fp and not ask:
        sys.exit(f"the router's certificate is not trusted here ({bad})")
    if not fp:
        print(f"   router certificate SHA-256: {got}")
        print(f"   This machine does not trust it by itself ({bad}).")
        print("   If you gave your DNS name, stop: a trusted certificate asks nothing, so something is\n   wrong there.")
        try:
            yes = input("   Same as Access → Secrets → Transport shows? [y/N] ").strip().lower() == "y"
        except EOFError:                     # nobody to ask (--code-stdin)
            yes = False
        if not yes:
            sys.exit("\n✗ stopped: certificate not confirmed")
    return c, got, False

def call(c, method, path, body=None, key=""):
    h = {"Content-Type": "application/json", "User-Agent": "foundry-slot-installer/1"}
    if key:
        h["Authorization"] = "Bearer " + key
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    raw = r.read()
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    return r.status, data

def http_said(status):
    # nothing here follows a redirect
    return (f"HTTP {status}, a redirect and not the router's own answer. Does your reverse proxy ask for "
            "its own sign-in? It must leave out the paths that machines use (docs/INSTALL_ROUTER.md, "
            "section 6)" if 300 <= status < 400 else f"HTTP {status}")

def why(status, data):
    e = data.get("error") or {}
    return (e.get("message") if isinstance(e, dict) else str(e)) or http_said(status)

def save(out, data):
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)

def check(data):
    if data.get("kind") == "workstation":
        sys.exit("\n✗ this code is for a workstation: run install/workstation.sh there")
    if data.get("os") == "windows":
        sys.exit("\n✗ this slot is a Windows slot on the router: run install/slot.ps1 on it")

cmd = sys.argv[1]
if cmd in ("enroll", "repair"):
    router, out = os.environ["ROUTER"], os.environ["OUT"]
    try:
        c, fp, trusted = conn(router, os.environ.get("FINGERPRINT", ""))
        if cmd == "enroll":
            st, data = call(c, "POST", "/v1/foundry/enroll",
                            {"code": os.environ["CODE"], "hostname": socket.gethostname()})
        else:                            # the key this slot has: the settings again, no new key
            key = open(os.environ["KEYFILE"]).read().strip()
            st, data = call(c, "GET", "/v1/foundry/secrets/enrollment", key=key)
            key = None
    except OSError as e:
        sys.exit(f"\n✗ cannot reach the router at {router} ({e}): is the address right, and can "
                 "this machine reach it?")
    if st != 200:
        sys.exit(f"\n✗ the router refused the code: {why(st, data)}" if cmd == "enroll" else
                 f"\n✗ the router refused this slot's key: {why(st, data)} (revoked? run this "
                 "again with a New code from Access → Machines)")
    check(data)
    # always over what the router sent; tls_trusted = the normal check passed
    data["router"], data["tls_pinned"], data["tls_trusted"] = router, fp, trusted
    save(out, data)
    print(f"   ✓ {'enrolled' if cmd == 'enroll' else 'enrolment read again'} as {data['machine']} "
          f"({data['project']}/{data['slot']}); router v{data['router_version']}")
elif cmd == "get":                       # get <dotted.key>  (from the answer)
    d = json.load(open(os.environ["OUT"]))
    for k in sys.argv[2].split("."):
        d = d.get(k) if isinstance(d, dict) else None
    print(" ".join(str(x) for x in d) if isinstance(d, list) else ("" if d is None else d))
elif cmd == "sources":                   # the router's release source list, for a pipe only
    print(json.dumps(json.load(open(os.environ["OUT"])).get("release_sources") or {}))
elif cmd == "specs-file":                # specs-file <path>: the recommended-spec values
    d = json.load(open(os.environ["OUT"]))
    if isinstance(d.get("specs"), dict):
        # root writing in the studio user's folder: a fresh file renamed into place
        tmp = f"{sys.argv[2]}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d["specs"], f)
        os.replace(tmp, sys.argv[2])
elif cmd == "write-key":                 # write-key <path>
    d = json.load(open(os.environ["OUT"]))
    fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, (d["key"] + "\n").encode())
    os.close(fd)
elif cmd == "write-host-key":            # write-host-key <path>: the host's own, never the container's
    d = json.load(open(os.environ["OUT"]))
    if d.get("host_key"):                # a router from v0.181.375
        os.makedirs(os.path.dirname(sys.argv[2]), mode=0o755, exist_ok=True)
        fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, (d["host_key"] + "\n").encode())
        os.close(fd)
elif cmd == "ready":                     # ready <key file>
    d = json.load(open(os.environ["OUT"]))
    key = open(sys.argv[2]).read().strip()
    try:
        c, _, _ = conn(d["router"], d.get("tls_pinned") or "", ask=False)
        st, data = call(c, "POST", "/v1/foundry/secrets/ready", key=key)
    except OSError as e:
        sys.exit(f"cannot reach the router ({e})")
    if st != 200:
        sys.exit(why(st, data))
PY
chmod 600 "$API"
py() { OUT="$ENROLL" python3 "$API" "$@"; }

KEYS_CHANGED=0
if [ "$REPAIR" = 1 ]; then
    bold "2/6 repairing / upgrading with this slot's enrolment (no code)"
    KEYFILE="$ENR_ROOT/slot-key/slot-key.txt" ROUTER="$ROUTER" FINGERPRINT="$FINGERPRINT" \
        OUT="$ENROLL" python3 "$API" repair
else
    bold "2/6 enrolling with the router"
    signed_first
    umask 077
    CODE="$CODE" ROUTER="$ROUTER" FINGERPRINT="$FINGERPRINT" OUT="$ENROLL" python3 "$API" enroll
    umask 022
    KEYS_CHANGED=1
fi
CODE=""
SLOT="$(py get slot)"; PROJECT="$(py get project)"; VERSION="$(py get router_version)"
case "$SLOT" in ''|*[!A-Za-z0-9_-]*) die "the router's slot id is not usable: '$SLOT'" ;; esac
GAME="$(game_name "$PROJECT")"
# B18: the router names the game mirror in the slot's settings (au_push_url, written when the slot
# was added on Access → Machines, foundry_router/machines.py derived_slot); the project rule above
# is for settings made before that
PUSH_NAME="$(py get settings.game_push_url)"; [ -n "$PUSH_NAME" ] || PUSH_NAME="$(py get settings.au_push_url)"
PUSH_NAME="${PUSH_NAME##*/}"
case "$PUSH_NAME" in *.git) PUSH_NAME="${PUSH_NAME%.git}"
    case "$PUSH_NAME" in ''|*[!A-Za-z0-9_.-]*) ;; *) GAME="$PUSH_NAME" ;; esac ;; esac
# this slot's folder: /srv/studio-slot, or /srv/studio-slot/<slot> when the router gave it its
# own (several slots on one host: foundry_host_dir = /srv/studio-slot/<slot>/foundry)
HOST_DIR="$(py get settings.foundry_host_dir)"
case "$HOST_DIR" in
    "$BASE"/*/foundry) ROOT="${HOST_DIR%/foundry}" ;;
    *) ROOT="$BASE" ;;
esac
if [ -n "$ENR_ROOT" ] && [ "$REPAIR" = 1 ] && [ "$ENR_ROOT" != "$ROOT" ]; then
    warn "this slot lives in $ENR_ROOT here (the router says $ROOT): kept as it is"
    ROOT="$ENR_ROOT"
fi
SHARED=0; [ "$ROOT" = "$BASE" ] || SHARED=1
CONTAINER="$(py get settings.container)"; CONTAINER="${CONTAINER:-studio-slot}"
PLACE="$(py get settings.place_id)"; UNIVERSE="$(py get settings.universe_id)"
NEVER="$(py get settings.rojo_never_place_ids)"
# noVNC: on the LAN unless the slot's "VNC on the LAN" setting is off (Access → Machines → VNC)
VNC_LAN="$(py get vnc.lan)"; VNC_PORT="$(py get vnc.port)"; VNC_PW="$(py get vnc.password)"
# v0.181.325 (D30): the optional "Require a VNC password" switch (Access → Machines → VNC)
if [ "$(py get vnc.required)" = True ]; then VNC_REQUIRED=1; else VNC_REQUIRED=0; fi
case "$VNC_PORT" in ''|*[!0-9]*) VNC_PORT=6080 ;; esac
if [ "$VNC_LAN" = False ]; then VNC_BIND=127.0.0.1; else VNC_BIND=0.0.0.0; fi
port_or() { case "$1" in ''|*[!0-9]*) echo "$2" ;; *) echo "$1" ;; esac; }
AGENT_PORT=$(port_or "$(py get settings.agent_port)" 47811)
KILO_PORT=$(port_or "$(py get settings.kilo_port)" 4096)
OPENCODE_PORT=$(port_or "$(py get settings.opencode_port)" 4097)
LANES_ROOT="$(py get settings.lanes_root)"; LANES_ROOT="${LANES_ROOT:-/srv/foundry-lanes}"
install -d -m 755 -o "$USER_NAME" -g "$USER_NAME" "$ROOT"
install -d -m 700 -o "$SLOT_UID" -g "$SLOT_UID" "$ROOT/slot-key"
if [ "$REPAIR" = 0 ]; then
    py write-key "$ROOT/slot-key/slot-key.txt"
    chown "$SLOT_UID:$SLOT_UID" "$ROOT/slot-key/slot-key.txt"
    U="${ROOT#/}"; py write-host-key "/var/lib/foundry-slot/${U//\//_}.host"
    ok "slot key saved in $ROOT/slot-key/slot-key.txt (mode 600, never shown)"
else
    ok "slot key kept ($ROOT/slot-key/slot-key.txt)"
fi
WAS_RUNNING=0
if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)" = true ]; then WAS_RUNNING=1; fi
# B9: room for the build. A new slot needs ~40 GB (image ~6, build cache ~3, the game copy, Studio's
# checkout and the Blender checkouts grow to 30+); a repair rebuilds mostly from the build cache
if [ -z "$MIN_FREE" ]; then if [ -n "$ENR_ROOT" ]; then MIN_FREE=5; else MIN_FREE=40; fi; fi
FREE_GB=$(df -Pk "$ROOT" 2>/dev/null | awk 'NR==2 {print int($4 / 1048576)}')
if [ "$BUILD" = 1 ] && [ "$MIN_FREE" -gt 0 ] && [ "${FREE_GB:-0}" -lt "$MIN_FREE" ]; then
    die "only ${FREE_GB:-0} GB free on $ROOT's disk, under $MIN_FREE GB: give the LXC a bigger disk (Proxmox → the LXC → Resources → Root Disk → Resize), free space, or --min-free-gb <n>"
fi
ok "${FREE_GB:-?} GB free on $ROOT's disk"

# phase 8 R5b: the answer's release_sources says where Foundry comes from. With a release key pinned
# (v0.181.365), or when it names more than GitHub, the block reads v$VERSION from every source, checks it, and FROM becomes that folder: both
# checkouts below fetch from it. FROM is never kept: slot.env's FOUNDRY_REPO stays $REPO.
# FOUNDRY_REPO given, or a fork kept in slot.env (exported above): the list is not used.
FROM="$REPO"
release_source() {
    local rc=0 trusted=no
    [ -z "${FOUNDRY_REPO:-}" ] || return 0
    if [ -n "$(py get tls_pinned)" ] || [ "$(py get tls_trusted)" = True ]; then trusted=yes; fi
    cat > "$WORK/release-fetch.py" <<'RELEASE_FETCH'
# ---- release fetch (phase 8 R5b): the same text in every installer (install/release-fetch.py)
"""Foundry at one release from the router's release sources, read and checked, in a bare
repository the installer then clones from. Standard library and git only.

    python release-fetch.py <release> <new folder> <trusted: yes|no>   (the list on stdin)

The list is the `release_sources` of an enrolment or repair answer, or GET
/v1/foundry/release-source. Trusted = read over https with the router's certificate pinned, or
trusted here; else only GitHub's default repository in it counts. Exit codes:
  0   the folder holds refs/tags/v<release> and refs/heads/main
  10  nothing to do: GitHub's default repository only and no release key (nothing was requested)
  12  stopped: no source, or no signature, could be read now. Try again later
  1   stopped: another certificate, different commits, a signature that does not fit
Environment: RELEASE_SIGNERS and SIGS_FROM (the installer's own constants), SSH_KEYGEN (its path
on Windows), FOUNDRY_ALLOW_UNVERIFIED=1 (GitHub only; never opens the LAN copy).
The read-only account's token goes to git through the environment and to the LAN server in a
header: never into an argument, a file or a message."""
import base64, hashlib, http.client, json, os, re, shutil, ssl, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request

REPO, CAP = "Vipast82/foundry-router", 1 << 20
GITHUB = "https://github.com"
REPO_RE = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}"
HOST_RE = r"https://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)(:\d{1,5})?"


class Away(Exception):
    """No usable answer from this source: the next one is tried."""


def stop(text, code=1):
    sys.stderr.write("\n\u2717 " + text + ": stopped, nothing changed\n")
    sys.exit(code)


def line(text, n=300):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", str(text or "")).strip()[:n]


def note(text):
    print("   ! " + text, flush=True)


def ver(v):
    return tuple(int(x) for x in v.split("."))


class Source:
    def __init__(self, repo, host="", cert="", user="", token=""):
        self.repo, self.host, self.cert, self.user, self.token = repo, host, cert, user, token
        self.id = "local" if host else "github"
        self.name = f"the LAN copy ({host})" if host else "GitHub"
        self.web = f"{host or GITHUB}/{repo}"
        self.auth = "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode() \
            if user and token else ""

    def clean(self, text):
        t = str(text or "")
        if self.auth:
            t = t.replace(self.auth[6:], "[secret]").replace(self.token, "[secret]")
        return line(t)

    def connect(self):
        """A connection to the LAN server: its certificate is the pinned one, or the run stops."""
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        u = urllib.parse.urlsplit(self.host)
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=20, context=ctx)
        try:
            c.connect()
        except (OSError, http.client.HTTPException) as e:
            raise Away(line(e) or type(e).__name__)
        der = c.sock.getpeercert(binary_form=True) or b""
        got = hashlib.sha256(der).hexdigest()
        if got != self.cert:
            c.close()
            stop(f"{self.name} showed a certificate (SHA-256 {got}) that is not the pinned one "
                 f"({self.cert})")
        return c, der

    def read(self, url):
        """The body of one of this source's own files (404 = Away)."""
        end = time.monotonic() + 60
        try:
            if not self.host:
                with urllib.request.urlopen(url, timeout=20) as r:
                    return drain(r, end)
            for _ in range(5):
                c, _der = self.connect()
                try:
                    c.request("GET", url[len(self.host):], headers={
                        "User-Agent": "foundry-installer",
                        **({"Authorization": self.auth} if self.auth else {})})
                    r = c.getresponse()
                    loc = r.getheader("Location")
                    if r.status == 200:
                        return drain(r, end)
                    if r.status in (401, 403):
                        raise Away("it asks for a sign-in")
                    if r.status not in (301, 302, 303, 307, 308) or not loc:
                        raise Away(f"HTTP {r.status}")
                    url = urllib.parse.urljoin(url, loc)
                    if url.split("?")[0].rstrip("/").endswith("/user/login"):
                        raise Away("it asks for a sign-in")     # its page is no SHA256SUMS
                finally:
                    c.close()
                if not url.startswith(self.host + "/"):
                    raise Away("a redirect to another server")
            raise Away("too many redirects")
        except urllib.error.HTTPError as e:
            raise Away(f"HTTP {e.code}")
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise Away(self.clean(e) or type(e).__name__)


def drain(r, end):
    buf = b""
    while True:
        if time.monotonic() > end:
            raise Away("no answer within the time allowed")
        part = r.read1(65536)
        if not part:
            if getattr(r, "length", None):
                raise Away("the answer was cut off")
            return buf
        buf += part
        if len(buf) > CAP:
            raise Away("the answer is too large")


def sources(doc, trusted):
    """The list's usable entries, in its order (GitHub's default repository when none is)."""
    rows = doc.get("sources") if isinstance(doc, dict) else None
    out = []
    for e in rows if isinstance(rows, list) else []:
        e = e if isinstance(e, dict) else {}
        repo, cert, url = (str(e.get(k) or "") for k in ("repo", "cert_sha256", "git_url"))
        if not re.fullmatch(REPO_RE, repo) or ".." in repo or repo.endswith((".git", "/.")):
            continue
        if e.get("id") == "github" and (repo == REPO or trusted):
            src = Source(repo)
        elif e.get("id") == "local":
            host = url[:-len(repo) - 5] if url.endswith(f"/{repo}.git") else ""
            if not re.fullmatch(HOST_RE, host) or not re.fullmatch(r"[0-9a-fA-F]{64}", cert):
                note("the LAN copy in the router's list has no usable address or certificate")
                continue
            if not trusted:
                note("the router names a LAN copy, but its answer did not come over https with its "
                     "certificate pinned or trusted: only GitHub is used (give the router's https "
                     "address)")
                continue
            user, token = str(e.get("read_user") or ""), str(e.get("read_token") or "")
            if not (re.fullmatch(r"[A-Za-z0-9._-]{1,40}", user)
                    and re.fullmatch(r"[A-Za-z0-9]{20,128}", token)):
                user = token = ""
            src = Source(repo, host, cert.lower(), user, token)
        else:
            continue
        if all(src.id != s.id for s in out):
            out.append(src)
    return out or [Source(REPO)]


def git(dest, *args, env=None, timeout=900):
    """(exit code, output) of one git command in the folder."""
    full = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("GIT_SSL_", "GIT_TRACE", "GIT_CURL_", "GIT_CONFIG", "GIT_DIR", "GIT_WORK_TREE",
         "GIT_INDEX_FILE", "GIT_OBJECT", "GIT_ALTERNATE"))}
    full.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "GCM_INTERACTIVE": "never",
                 "LC_ALL": "C", "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
                 "GIT_HTTP_LOW_SPEED_TIME": "60", **(env or {})})
    # its output goes to a file: after a timeout a child of git may hold a pipe open for good
    with tempfile.TemporaryFile() as out:
        try:
            # --git-dir: -C would be refused where safe.bareRepository is explicit
            p = subprocess.run(["git", "--git-dir", dest, *args], env=full, timeout=timeout,
                               stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            return 124, "git did not finish in time"
        except OSError as e:
            stop(f"git cannot be started ({line(e)})")
        out.seek(0)
        return p.returncode, out.read(CAP).decode("utf-8", "replace")


def lan_env(src, tmp):
    """git's settings for the LAN copy: the pinned certificate is its only authority. Bound to
    the repository's own address, so this machine's git settings cannot weaken them."""
    c, der = src.connect()
    c.close()
    ca, none = os.path.join(tmp, "ca.pem"), os.path.join(tmp, "none")
    os.makedirs(none, exist_ok=True)
    with open(ca, "w", encoding="ascii", newline="\n") as f:
        f.write(ssl.DER_cert_to_PEM_cert(der))
    at = f"http.{src.web}.git."
    kv = [("credential.helper", ""), (at + "sslCAInfo", ca.replace("\\", "/")),
          (at + "sslCAPath", none.replace("\\", "/")), (at + "sslVerify", "true"),
          (at + "followRedirects", "false"), (at + "proxy", ""), (at + "extraHeader", "")]
    if src.auth:
        kv.append((at + "extraHeader", "Authorization: " + src.auth))
    if os.name == "nt":
        kv.append((at + "sslBackend", "openssl"))           # schannel ignores sslCAInfo
    env = {"GIT_CONFIG_COUNT": str(len(kv))}
    for i, (k, v) in enumerate(kv):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def fetch(src, dest, tag, tmp):
    """The commit and the tag object of `tag` at this source, read into its own refs."""
    env = None
    if src.host:
        m = re.search(r"version (\d+)\.(\d+)", git(dest, "version")[1])
        if not m or (int(m[1]), int(m[2])) < (2, 31):
            raise Away("this machine's git is older than 2.31, which the LAN copy needs")
        env = lan_env(src, tmp)
    ns = f"refs/foundry/src/{src.id}"
    code, out = git(dest, "fetch", "--quiet", "--no-tags", src.web + ".git",
                    f"+refs/tags/{tag}:{ns}/tag", f"+refs/heads/main:{ns}/main", env=env)
    if code:
        if src.host:
            # only what can mean another certificate (not "has expired": that is the pinned one)
            if re.search(r"self[- ]signed certificate|unable to get (?:local )?issuer|"
                         r"unable to verify the first certificate", out, re.I):
                stop(f"git was shown another certificate by {src.name} than the pinned one")
            src.connect()[0].close()                        # changed meanwhile: this stops
        raise Away(f"it has no tag {tag}" if "find remote ref refs/tags/" in out
                   else src.clean(out) or f"git fetch exit {code}")
    got = []
    for ref in (f"{ns}/tag^{{commit}}", f"{ns}/tag"):
        code, oid = git(dest, "rev-parse", "--verify", "--quiet", ref)
        if code or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid.strip()):
            stop(f"the tag {tag} of {src.name} is not a commit")
        got.append(oid.strip())
    if git(dest, "merge-base", "--is-ancestor", got[0], f"{ns}/main")[0]:
        stop(f"{tag} is not on main of {src.name}")
    return got


def signed(src, release, commit, signers, tmp):
    """The release key's signature over this source's SHA256SUMS names the release, the file and
    the commit."""
    files = []
    for name in ("SHA256SUMS", "SHA256SUMS.sig"):
        files.append(src.read(f"{src.web}/releases/download/v{release}/{name}"))
    allowed, sig = os.path.join(tmp, "allowed"), os.path.join(tmp, "sig")
    with open(allowed, "w", encoding="ascii", newline="\n") as f:
        for key in signers:
            f.write(f'foundry-release namespaces="foundry-release" {key}\n')
    with open(sig, "wb") as f:
        f.write(files[1])
    # on Windows never from PATH: the installer names the one it found
    keygen = os.environ.get("SSH_KEYGEN") or ("" if os.name == "nt" else "ssh-keygen")
    try:
        if not keygen:
            raise OSError("no ssh-keygen")
        p = subprocess.run([keygen, "-Y", "verify", "-f", allowed, "-I", "foundry-release",
                            "-n", "foundry-release", "-s", sig], input=files[0], timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if p.returncode and re.search(rb"(unknown|illegal|invalid) option", p.stderr):
            raise OSError("too old for -Y verify")
    except (OSError, subprocess.TimeoutExpired):
        why = "no ssh-keygen with -Y verify here"
        if os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1":
            raise Away(why) from None                # as an unread one: GitHub goes on, loudly
        stop(f"cannot check v{release}'s signature: {why}")
    if p.returncode:
        stop(f"v{release}'s SHA256SUMS from {src.name} is not signed by the release key")
    at = {}
    for ln in files[0].decode("utf-8", "replace").splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[0][0] == "@":
            at.setdefault(parts[0], []).append(parts[1])
    if at.get("@release") != [release] or at.get("@file") != ["SHA256SUMS"]:
        stop(f"v{release}'s SHA256SUMS from {src.name} is signed for another release or file")
    if at.get("@commit") != [commit]:
        stop(f"v{release}'s signed SHA256SUMS from {src.name} names another commit than its tag "
             f"({commit})")


def main():
    release, dest, trusted = sys.argv[1], sys.argv[2], sys.argv[3] == "yes"
    if not re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", release):
        stop("the release is not a release number (n.n.n)")
    signers = [k.strip() for k in os.environ.get("RELEASE_SIGNERS", "").splitlines() if k.strip()]
    since = os.environ.get("SIGS_FROM", "").strip()
    allow = os.environ.get("FOUNDRY_ALLOW_UNVERIFIED") == "1"
    try:
        doc = json.loads(sys.stdin.buffer.read(CAP) or b"{}")
    except (ValueError, RecursionError):
        doc = {}
    srcs = sources(doc, trusted)
    if len(srcs) == 1 and not srcs[0].host and srcs[0].repo == REPO and not signers:
        sys.exit(10)
    old = bool(signers and since and ver(release) < ver(since))
    if old and not allow:
        stop(f"v{release} is older than v{since}, the first signed release. Use a router at "
             f"v{since} or later, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
    tag, tmp = f"v{release}", tempfile.mkdtemp(prefix="foundry-rel-")
    try:
        os.mkdir(dest, 0o755)
        if git(dest, "init", "--quiet", "--bare")[0]:
            stop("git could not make a folder for the release")
        got = []
        for src in srcs:
            try:
                got.append((src, *fetch(src, dest, tag, tmp)))
            except Away as e:
                note(f"{src.name} did not give {tag}: {e}")
        if not got:
            stop(f"cannot download Foundry {tag} from any source", 12)
        if len({g[1] for g in got}) > 1:
            stop(f"the release sources name different commits for {tag}: "
                 + ", ".join(f"{g[0].name} {g[1]}" for g in got))
        commit, why, checked = got[0][1], [], False
        for src, *_ in got if signers and not old else []:
            try:
                signed(src, release, commit, signers, tmp)
                checked = True
                break
            except Away as e:
                why.append(f"{src.name}: {e}")
        if not checked:
            if all(g[0].host for g in got):
                stop(f"only {got[0][0].name} answered, and it counts alone only with a signature "
                     "by the release key" + (f" ({'; '.join(why)})" if why else
                     f". v{release} is older than the first signed release" if old else
                     ", which this installer does not know yet"), 12)
            if why and not allow:
                stop(f"the signed SHA256SUMS of {tag} could not be read ({'; '.join(why)})", 12)
            if why or old:
                note(f"!!! {tag} is NOT VERIFIED by a signature ({'; '.join(why) or 'too old'}): "
                     "FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway")
        # only what was compared: main is the tag's commit, and the tag object is GitHub's (it
        # holds a name of its own) or none. The LAN server's own main never leaves this folder
        obj = next((g[2] for g in got if not g[0].host), commit)
        for args in (("update-ref", f"refs/tags/{tag}", obj),
                     ("update-ref", "refs/heads/main", commit),
                     ("symbolic-ref", "HEAD", "refs/heads/main")):
            if git(dest, *args)[0]:
                stop("git could not write the release's refs")
        for src in srcs:
            for name in ("tag", "main"):
                git(dest, "update-ref", "-d", f"refs/foundry/src/{src.id}/{name}")
        print(f"   \u2713 Foundry {tag} read from " + " and ".join(g[0].name for g in got)
              + (", signed by the release key" if checked else "")
              + (": the same commit" if len(got) > 1 else ""), flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")
main()
# ---- end release fetch
RELEASE_FETCH
    # the studio user runs it, as the git commands below (git refuses another owner's folder): it
    # may pass through $WORK to its own folder in it, and can read neither the answer nor the key
    chmod 644 "$WORK/release-fetch.py"; chmod 711 "$WORK"
    install -d -m 700 -o "$USER_NAME" -g "$USER_NAME" "$WORK/rel"
    # the list goes through a pipe: it can hold the read-only account's token
    py sources | as_studio RELEASE_SIGNERS="$RELEASE_SIGNERS" SIGS_FROM="$SIGS_FROM" SSH_KEYGEN="" \
        python3 "$WORK/release-fetch.py" "$VERSION" "$WORK/rel/release.git" "$trusted" || rc=$?
    case "$rc" in
        0) FROM="$WORK/rel/release.git" ;;
        10) ;;                          # GitHub only and no release key: as without a list
        *) if [ "$REPAIR" = 0 ] && [ ! -f "$ROOT/slot.env" ]; then
               warn "the code is used now: make a New code (Access → Machines) to run this again"
           elif [ "$REPAIR" = 0 ]; then
               warn "this slot's new key is saved already (the code is used, the old key is off): run this again"
               warn "with --repair and the same --router and --fingerprint (no code) when the reason is gone,"
               warn "then: docker restart $CONTAINER"
           fi
           exit 1 ;;
    esac
}
bold "3/6 Foundry v$VERSION and the mirrors"
cd "$ROOT"
release_source
[ -d "$GAME.git" ] || as_studio git init -q --bare -b master "$GAME.git"
as_studio git -C "$GAME.git" config receive.shallowUpdate true      # it holds the recent history only (v0.181.379)
[ -d foundry.git ] || as_studio git init -q --bare -b deploy foundry.git
if [ ! -d foundry/.git ]; then
    rm -rf foundry
    # a full clone (~7 MB): a shallow one cannot be pushed to the foundry.git mirror
    as_studio git -c advice.detachedHead=false clone -q --branch "v$VERSION" "$FROM" foundry \
        || die "cannot download Foundry v$VERSION from GitHub"
    # from now on the workstation pushes its deployed Foundry to foundry.git and this checkout follows
    as_studio git -C foundry push -q --force "$ROOT/foundry.git" HEAD:refs/heads/deploy
    as_studio git -C foundry remote set-url origin "$ROOT/foundry.git"
elif [ "$WAS_RUNNING" = 1 ]; then
    # the coordinator moves this checkout to its deployed Foundry before every gate: moving it
    # here under a running slot could change the files of a gate in progress
    ok "Foundry checkout kept at $(as_studio git -C foundry describe --tags --always) (the slot is running; the coordinator moves it to its deployed release before each gate)"
else
    as_studio git -C foundry fetch -q "$FROM" "+refs/tags/v$VERSION:refs/tags/v$VERSION" \
        || die "cannot download Foundry v$VERSION from GitHub"
    as_studio git -C foundry -c advice.detachedHead=false checkout -q --force "v$VERSION"
    as_studio git -C foundry push -q --force "$ROOT/foundry.git" HEAD:refs/heads/deploy
    as_studio git -C foundry remote set-url origin "$ROOT/foundry.git"
fi
chmod -R a+rX "$GAME.git" foundry.git foundry
ok "Foundry $(as_studio git -C foundry describe --tags --always) in $ROOT/foundry; game mirror $ROOT/$GAME.git"
# B2 (v0.181.300): the image's own checkout, always at the router's release and never moved by the
# coordinator. The image used to be built from the checkout above, which is whatever the
# coordinator pushed last, and a repair under a running slot rebuilt it from that.
IMG_SRC="$ROOT/image-src"
[ -d "$IMG_SRC/.git" ] || as_studio git init -q "$IMG_SRC"
as_studio git -C "$IMG_SRC" fetch -q --depth 1 "$FROM" "+refs/tags/v$VERSION:refs/tags/v$VERSION" \
    || die "cannot download Foundry v$VERSION from $REPO (the image's checkout)"
as_studio git -C "$IMG_SRC" -c advice.detachedHead=false checkout -q --force "v$VERSION"
ok "the image's checkout: v$VERSION in $IMG_SRC"
# v0.181.312: the host against the router's recommended specs (its values from the enrolment
# answer, kept in $BASE/specs.json for `foundry-slot spec-check`). A new slot below a minimum
# asks first; a repair only warns
py specs-file "$BASE/specs.json" || true
SPEC_N=0 ; SPEC_NEW=()
[ -f "$BASE/slot.env" ] && SPEC_N=$((SPEC_N + 1))
for d in "$BASE"/*/; do [ -f "${d%/}/slot.env" ] && SPEC_N=$((SPEC_N + 1)); done
# a slot already in service here (its slot.env, whether repaired or re-enrolled) only warns
SPEC_IN_SERVICE=0
if [ -f "$ROOT/slot.env" ]; then SPEC_IN_SERVICE=1; else SPEC_N=$((SPEC_N + 1)); SPEC_NEW=(--new); fi
if [ -f "$IMG_SRC/contrib/studio-slot/proxmox/foundry-slot.sh" ]; then
    echo "   recommended specs for $SPEC_N slot(s) on this host:"
    SPEC_RC=0
    FOUNDRY_SLOT_BASE="$BASE" bash "$IMG_SRC/contrib/studio-slot/proxmox/foundry-slot.sh" spec-check --slots "$SPEC_N" \
        "${SPEC_NEW[@]}" || SPEC_RC=$?
    if [ "$SPEC_RC" = 4 ]; then
        SPEC_AGAIN="the code is used now: make a New code (Access → Machines) and run it again with --install-anyway to install anyway"
        if [ "$SPEC_IN_SERVICE" = 1 ] || [ "$INSTALL_ANYWAY" = 1 ]; then
            warn "this host is below the recommended minimum (the LOW lines)$([ "$SPEC_IN_SERVICE" = 1 ] && echo ': a slot already in service, a warning only')"
        elif [ -t 0 ] || { [ "$CODE_STDIN" = 1 ] && (exec < /dev/tty) 2>/dev/null; }; then
            if [ -t 0 ]; then
                read -r -p "   This host is below the recommended minimum. Install anyway? Type yes to go on: " SPEC_YES || SPEC_YES=""
            else
                read -r -p "   This host is below the recommended minimum. Install anyway? Type yes to go on: " SPEC_YES < /dev/tty || SPEC_YES=""
            fi
            [ "$SPEC_YES" = yes ] || die "stopped: below the recommended minimum ($SPEC_AGAIN)"
        else
            die "below the recommended minimum: $SPEC_AGAIN"
        fi
    fi
fi

bold "4/6 ssh access for Foundry"
# The main PC's coordinator registers its own ssh key with the router (v0.162.0), and this host
# reports its ssh host keys there. slot-keys.py does both now and every 5 minutes after (a
# systemd timer), so a new or replaced main PC gets in without reinstalling this slot.
install -d -m 700 -o "$USER_NAME" -g "$USER_NAME" "/home/$USER_NAME/.ssh"
AK="/home/$USER_NAME/.ssh/authorized_keys"
touch "$AK"; chown "$USER_NAME:$USER_NAME" "$AK"; chmod 600 "$AK"
# from the image's checkout (this release), not the Foundry checkout a running slot keeps
install -m 755 "$IMG_SRC/contrib/studio-slot/proxmox/slot-keys.py" /usr/local/sbin/foundry-slot-keys
# v0.181.375 (D73): the forced command of a user's own key (slot-keys.py writes the key lines)
install -d -m 755 /usr/local/lib/foundry-slot
# (a release before v0.181.375 has none, and its router names no user's key)
[ ! -f "$IMG_SRC/contrib/studio-slot/proxmox/slot-access.py" ] \
    || install -m 644 "$IMG_SRC/contrib/studio-slot/proxmox/slot-access.py" /usr/local/lib/foundry-slot/slot-access.py
# v0.181.378: what `foundry-slot-access trim` runs (the slot clean-up of a user's own workstation)
[ ! -f "$IMG_SRC/foundry_coordinator/slot_trim.py" ] \
    || install -m 644 "$IMG_SRC/foundry_coordinator/slot_trim.py" /usr/local/lib/foundry-slot/slot-trim.py
if ! /usr/local/sbin/foundry-slot-keys --root "$ROOT" --router "$(py get router)" --fingerprint "$(py get tls_pinned)"; then
    warn "could not sync the ssh keys with the router now; the timer retries every 5 minutes"
fi
# one timer per slot folder: foundry-slot-keys (the host's /srv/studio-slot slot) and
# foundry-slot-keys-<slot> for a slot in its own folder
UNIT=foundry-slot-keys; [ "$SHARED" = 0 ] || UNIT="foundry-slot-keys-$SLOT"
cat > "/etc/systemd/system/$UNIT.service" <<EOU
[Unit]
Description=Foundry: sync Studio slot $SLOT's ssh keys with the router
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /usr/local/sbin/foundry-slot-keys --root $ROOT
EOU
cat > "/etc/systemd/system/$UNIT.timer" <<EOU
[Unit]
Description=Foundry: sync Studio slot $SLOT's ssh keys with the router every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOU
if systemctl daemon-reload >/dev/null 2>&1 && systemctl enable --now "$UNIT.timer" >/dev/null 2>&1; then
    ok "key refresh every 5 minutes ($UNIT.timer)"
else
    warn "could not start $UNIT.timer: run 'foundry-slot-keys --root $ROOT' after adding a main PC"
fi
NKEYS=$(sed -n '/^# >>> foundry-managed keys/,/^# <<< foundry-managed keys/p' "$AK" | grep -c '^ssh-\|^ecdsa-\|^sk-' || true)
if [ "${NKEYS:-0}" = 0 ] && [ "$(grep -c '^ssh-\|^ecdsa-\|^sk-' "$AK" || true)" = 0 ]; then
    warn "no main PC has registered its ssh key yet: start the coordinator on your main PC (it"
    warn "registers itself), or add a key on Access → Machines; this slot allows it within 5 minutes."
else
    ok "${NKEYS:-0} workstation key(s) allowed from the router"
fi

bold "5/6 the slot container ($CONTAINER)"
# compose runs from the image's checkout (B2): its compose files match the image it builds. The
# directory is still called proxmox, so compose's project name (and the studio-home volume of the
# host's first slot) stays the same
COMPOSE_DIR="$IMG_SRC/contrib/studio-slot/proxmox"
OLD_DIR="$ROOT/foundry/contrib/studio-slot/proxmox"
# the old place's .env link: compose there would build from the checkout the coordinator moves
[ -L "$OLD_DIR/.env" ] && rm -f "$OLD_DIR/.env"
STUDIO_OPEN=""
if [ -n "$PLACE" ] && [ "$PLACE" != 0 ]; then
    STUDIO_OPEN="roblox-studio:1+launchmode:edit+task:EditPlace+placeId:$PLACE"
    if [ -n "$UNIVERSE" ] && [ "$UNIVERSE" != 0 ]; then STUDIO_OPEN="$STUDIO_OPEN+universeId:$UNIVERSE"; fi
else
    warn "no place set for $SLOT on the router: Studio opens its start page (set place_id on Access → Machines)"
fi
MEM_G=$(( $(awk '/MemTotal/{print $2}' /proc/meminfo) / 1048576 - 3 )); [ "$MEM_G" -ge 6 ] || MEM_G=6
# CPU: the slot's cpu_limit (Access → Machines → Settings), 0 = a third of the cores (at least 4).
# Without a GPU, Studio redraws its view in software on every core it gets, even when idle; the
# renderer's threads (LP_NUM_THREADS) follow the limit. foundry-slot-keys keeps both in step later.
NPROC=$(nproc); CPU_SET="$(py get settings.cpu_limit)"
case "$CPU_SET" in ''|*[!0-9]*) CPU_SET=0 ;; esac
if [ "$CPU_SET" -gt 0 ]; then CPUS=$CPU_SET; else CPUS=$(( NPROC / 3 )); [ "$CPUS" -ge 4 ] || CPUS=4; fi
[ "$CPUS" -le "$NPROC" ] || CPUS=$NPROC
SIZE="$(py get settings.desktop_size)"
case "$SIZE" in [0-9]*x[0-9]*) ;; *) SIZE=2560x1440 ;; esac
# GPU (v0.162.4): the host's iGPU draws Studio's view when the LXC has one (Proxmox → the LXC →
# Resources → Device Passthrough /dev/dri/renderD128, mode 0666) and "Use the GPU" is on.
COMPOSE_FILES=docker-compose.yml; GPU_TXT="software drawing (no GPU in this machine)"
if [ "$(py get settings.gpu)" = False ]; then
    GPU_TXT="software drawing (Use the GPU is off on Access → Machines)"
elif [ -e /dev/dri/renderD128 ]; then
    if [ "$(stat -c %a /dev/dri/renderD128 | cut -c3)" -ge 6 ] 2>/dev/null; then
        COMPOSE_FILES=docker-compose.yml:docker-compose.gpu.yml; GPU_TXT="the GPU (/dev/dri)"
    else
        warn "/dev/dri/renderD128 is here, but the slot (uid $SLOT_UID) cannot open it: set mode 0666 in"
        warn "Proxmox → the LXC → Resources → Device Passthrough, restart the LXC, run this again"
        GPU_TXT="software drawing (the GPU's mode is not 0666)"
    fi
fi
# B3 (SLOT_BLENDER_PLAN): with the GPU drawing, Studio needs ~1.5 cores, so the automatic CPU
# limit is all cores but 2 (at least 4) and Blender gets the rest; foundry-slot-keys keeps it so
if [ "$CPU_SET" -eq 0 ] && [ "$COMPOSE_FILES" != docker-compose.yml ]; then
    CPUS=$(( NPROC - 2 )); [ "$CPUS" -ge 4 ] || CPUS=4; [ "$CPUS" -le "$NPROC" ] || CPUS=$NPROC
fi
# Lanes on this slot (Distributed Foundry phase b, docs/plans/DISTRIBUTED_FOUNDRY_PHASE_B.md B2):
# the slot's `lanes` setting (Automation → Settings → Studio slots). On: the lane store
# <lanes_root>/<project>.git (bare, borrowing the game copy's objects) and the compose
# override that starts the lane agent, Kilo and OpenCode (ports on this host's 127.0.0.1 only).
lane_store() {        # <game copy> <store>: `clone --shared` would copy a shortened history instead of borrowing it
    if [ -s "$1/shallow" ]; then
        as_studio git init -q --bare "$2" && echo "$1/objects" | as_studio tee "$2/objects/info/alternates" >/dev/null \
            && as_studio cp "$1/shallow" "$2/shallow" && as_studio git -C "$2" config receive.shallowUpdate true \
            && as_studio git -C "$2" remote add origin "$1" && as_studio git -C "$2" fetch -q origin "+refs/heads/*:refs/heads/*"
    else as_studio git clone -q --bare --shared "$1" "$2"; fi
}
LANES_TXT="off (Studio only)"
if [ "$(py get settings.lanes)" = True ]; then
    install -d -m 755 -o "$USER_NAME" -g "$USER_NAME" "$LANES_ROOT"
    LSTORE="$LANES_ROOT/$PROJECT.git"
    if [ ! -d "$LSTORE" ]; then
        if lane_store "$ROOT/$GAME.git" "$LSTORE"; then
            ok "lane store $LSTORE (shares $ROOT/$GAME.git's objects)"
        else
            warn "could not make the lane store $LSTORE; lanes stay off until this runs again"
        fi
    fi
    if [ -d "$LSTORE" ]; then
        COMPOSE_FILES="$COMPOSE_FILES:docker-compose.lanes.yml"; LANES_TXT="on ($LSTORE)"
    fi
fi
# a trial override from 2026-11-01 (it also added /dev/dri) would add the device twice
for OVR in "$COMPOSE_DIR/docker-compose.override.yml" "$OLD_DIR/docker-compose.override.yml"; do
    if [ -f "$OVR" ] && head -1 "$OVR" | grep -q '^# TRIAL'; then rm -f "$OVR"; fi
done
# B18: the never-sync places come from the slot's settings on the router (rojo_never_place_ids,
# Access → Machines). Only an AnimalUprising slot whose settings name none keeps AU's LIVE place
# there, the compose file's default since the first slot, so the live slots change nothing
if [ -z "$NEVER" ] && [ "$GAME" = AnimalUprising ]; then NEVER=138024886323256; fi
# the image the container runs stays the one this slot has: foundry-slot update (below) names
# this release's once it is built, so a build that fails leaves a tag that exists
OLD_TAG="$(envget "$ROOT" SLOT_IMAGE_TAG || true)" ; OLD_REL="$(envget "$ROOT" SLOT_IMAGE_RELEASE || true)"
umask 077
{
    echo "# written by setup-host.sh for $SLOT ($PROJECT) on $(date -u +%FT%TZ); re-run the installer to change it"
    echo "STUDIO_OPEN=$STUDIO_OPEN"
    echo "SLOT_CONTAINER=$CONTAINER"
    echo "SLOT_NOVNC_BIND=$VNC_BIND"
    echo "SLOT_NOVNC_PORT=$VNC_PORT"
    echo "SLOT_VNC_REQUIRED=$VNC_REQUIRED"
    echo "SLOT_CPUS=$CPUS"
    echo "SLOT_RENDER_THREADS=$CPUS"
    echo "SLOT_GEOMETRY=$SIZE"
    echo "COMPOSE_FILE=$COMPOSE_FILES"
    echo "SLOT_MEM=${MEM_G}g"
    echo "SLOT_MULTIPLAYER=$([ "$MEM_G" -ge 14 ] && echo 1 || echo 0)"
    echo "FOUNDRY_URL=$(py get router)"
    echo "FOUNDRY_TLS_FINGERPRINT=$(py get tls_pinned)"
    echo "FOUNDRY_PROJECT=$PROJECT"
    echo "FOUNDRY_SLOT=$SLOT"
    echo "ROJO_NEVER_PLACE_IDS=$NEVER"
    # this slot's folder and game mirror name (docker-compose*.yml), its lane ports and folder
    echo "SLOT_ROOT=$ROOT"
    echo "SLOT_GAME=$GAME"
    echo "SLOT_AGENT_PORT=$AGENT_PORT"
    echo "SLOT_KILO_PORT=$KILO_PORT"
    echo "SLOT_OPENCODE_PORT=$OPENCODE_PORT"
    echo "SLOT_LANES_ROOT=$LANES_ROOT"
    # the image the container runs: foundry/studio-slot:v<release>, built by foundry-slot update
    echo "SLOT_IMAGE_TAG=${OLD_TAG:-v$VERSION}"
    echo "SLOT_IMAGE_RELEASE=${OLD_REL:-$VERSION}"
    # where Foundry and the image come from (a fork or a mirror stays one for later updates)
    echo "FOUNDRY_REPO=$REPO"
    # a slot in its own folder is its own compose project (its own studio-home volume); the
    # host's first slot keeps compose's default name, so its volume stays the same
    if [ "$SHARED" = 1 ]; then echo "COMPOSE_PROJECT_NAME=studio-$(echo "$SLOT" | tr '[:upper:]' '[:lower:]')"; fi
} > "$ROOT/slot.env"
umask 022
chown "$USER_NAME:$USER_NAME" "$ROOT/slot.env"; chmod 600 "$ROOT/slot.env"
ln -sf "$ROOT/slot.env" "$COMPOSE_DIR/.env"
ok "$ROOT/slot.env: $CPUS of $NPROC CPUs, ${MEM_G} GB, desktop $SIZE, place ${PLACE:-none}"
ok "Studio draws with $GPU_TXT"
ok "lanes: $LANES_TXT"
own_slot_files "$ROOT"
# foundry-slot (image builds and idle-safe switches, also as studio and over ssh) and its timer,
# which switches the container to a built image at the slot's next idle
install -m 755 "$IMG_SRC/contrib/studio-slot/proxmox/foundry-slot.sh" /usr/local/bin/foundry-slot
SUNIT=foundry-slot-switch; [ "$SHARED" = 0 ] || SUNIT="foundry-slot-switch-$SLOT"
cat > "/etc/systemd/system/$SUNIT.service" <<EOU
[Unit]
Description=Foundry: switch Studio slot $SLOT to its built image when it is idle
After=docker.service

[Service]
Type=oneshot
User=$USER_NAME
# 3 = built, waiting: the slot is busy
SuccessExitStatus=3
ExecStart=/usr/local/bin/foundry-slot switch-if-idle --root $ROOT --quiet
EOU
cat > "/etc/systemd/system/$SUNIT.timer" <<EOU
[Unit]
Description=Foundry: switch Studio slot $SLOT to its built image at the next idle (every 10 minutes)

[Timer]
OnBootSec=10min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
EOU
if systemctl daemon-reload >/dev/null 2>&1 && systemctl enable --now "$SUNIT.timer" >/dev/null 2>&1; then
    ok "foundry-slot installed; $SUNIT.timer switches to a built image at the next idle"
else
    warn "could not start $SUNIT.timer: run 'foundry-slot switch-if-idle --root $ROOT' when the slot is idle"
fi
if [ "$BUILD" = 0 ]; then
    echo; echo "--no-build: stopped before the build. Build and start later with:"
    echo "   foundry-slot update --root $ROOT --version $VERSION"
    exit 0
fi
# the image of this release, from its own checkout; the container switches to it only while the
# slot is idle (no gate, Studio MCP or Blender job: foundry-slot idle), else at the next idle
SW=0
as_studio /usr/local/bin/foundry-slot update --root "$ROOT" --version "$VERSION" \
    --source "$IMG_SRC" --min-free-gb 0 || SW=$?
case "$SW" in
    0) ;;
    3) warn "the slot is busy: it keeps running its current image and switches to v$VERSION's at its next idle"
       warn "(foundry-slot status shows it; foundry-slot update --switch-now switches now and restarts Studio)" ;;
    *) die "the image was not built or not started: foundry-slot says why above (the build's log: $ROOT/build.log)" ;;
esac
if [ "$KEYS_CHANGED" = 1 ] && [ "$WAS_RUNNING" = 1 ]; then
    # re-enrolled: the old key is revoked; the running slot starts again with the new one
    docker restart "$CONTAINER" >/dev/null && ok "container $CONTAINER restarted with the new key" \
        || warn "could not restart $CONTAINER: docker restart $CONTAINER"
fi
ok "container $CONTAINER is running"

bold "6/6 checking the slot"
pulled=0
for _ in $(seq 1 45); do
    if docker exec "$CONTAINER" slot-secrets --status 2>/dev/null | grep -q "^pulled"; then pulled=1; break; fi
    sleep 4
done
if [ "$pulled" = 1 ]; then
    ok "$(docker exec "$CONTAINER" slot-secrets --status 2>/dev/null)"
else
    warn "no secrets pull yet: docker exec $CONTAINER cat /home/studio/slot-secrets.log"
fi
if why=$(py ready "$ROOT/slot-key/slot-key.txt" 2>&1); then
    ok "the router switched $SLOT on: Foundry sends its gates here from now on"
else
    warn "could not tell the router the slot is ready ($why): switch $SLOT on under Automation → Settings → Studio slots"
fi

IP=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
if [ "$VNC_BIND" = 0.0.0.0 ]; then
    OPEN="Open from any PC on your LAN:  http://$IP:$VNC_PORT/"
    if [ "$VNC_PW" = True ]; then OPEN="$OPEN   (it asks for the VNC password)"
    elif [ "$VNC_REQUIRED" = 1 ]; then OPEN="closed: a VNC password is required and none is set (the SLOT_VNC_PASSWORD secret on Access → Secrets, then restart the container)"
    else OPEN="$OPEN   (no password; optional: the SLOT_VNC_PASSWORD secret on Access → Secrets)"; fi
else
    OPEN="On your PC:  ssh -L $VNC_PORT:localhost:$VNC_PORT $USER_NAME@$IP
     then open:  http://localhost:$VNC_PORT/"
fi
cat <<EOF

$(printf '\033[1m')Done: $SLOT is installed and connected.$(printf '\033[0m')

One step left, once: sign Studio in (a repaired slot stays signed in).
  1. $OPEN
  2. Sign in to Roblox in the Studio window; it stays signed in across restarts and rebuilds.

Useful later:
  status      docker exec $CONTAINER slot-secrets --status
  logs        docker logs $CONTAINER
  image       foundry-slot status  (the image's release, a built one waiting, busy or idle)
  update      foundry-slot update  (the image of the router's release; switches when idle)
  repair      run this installer again and press Enter at the code (no code needed)
  reinstall   run it with a new code (Access → Machines → New code): a fresh key
  uninstall   setup-host.sh --uninstall --keep-state|--delete-state --keep-game|--delete-game
EOF
