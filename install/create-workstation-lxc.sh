#!/bin/bash
# Create a Foundry main workstation on a Proxmox host in one go (LINUX_WORKSTATION_PLAN W3, D-L2):
# makes the LXC (Debian 13, unprivileged, Docker-ready for the Studio container) and runs
# install/workstation.sh inside it, so it ends enrolled and running.
#
# Before you run it: Foundry router → Access → Machines → "Add a workstation" (give it this LXC's
# IP if it gets a Studio for main sprints). That shows a one-time enrollment code.
#
# Run as root in the Proxmox HOST shell (Datacenter → <node> → Shell):
#   curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/<release>/install/create-workstation-lxc.sh
#   bash create-workstation-lxc.sh
# To check the copy first (v0.181.356): `sha256sum create-workstation-lxc.sh` must equal its line
# (install/create-workstation-lxc.sh) in https://github.com/Vipast82/foundry-router/releases/download/<release>/SHA256SUMS
#
# Sizes (D-L4): 8 cores, 32 GB memory (Studio + Wine is the heavy part; 2-player playtests need
# ~14 GB on their own), 120 GB disk. With 16 GB, multiplayer playtest rows stay MANUAL.
set -euo pipefail

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { local v; read -r -p "$1 [$2]: " v; printf '%s' "${v:-$2}"; }
[ "$(id -u)" = 0 ] || die "run this as root on the Proxmox host"
command -v pct >/dev/null || die "this is not a Proxmox host (no pct): run it in the Proxmox host shell"

echo
echo "Foundry: create a main workstation (Proxmox LXC)"
echo "-------------------------------------------------"
NEXT=$(pvesh get /cluster/nextid 2>/dev/null || echo 200)
CTID=$(ask "Container id" "$NEXT")
pct status "$CTID" >/dev/null 2>&1 && die "container $CTID already exists"
NAME=$(ask "Name" "foundry-workstation-$CTID")
while :; do
    IP=$(ask "Static IP with prefix (the IP you gave the workstation on Access → Machines)" "192.168.0.120/24")
    [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] && break
    echo "   like 192.168.0.120/24"
done
GW_DEF=$(ip route | awk '/^default/{print $3; exit}')
GW=$(ask "Gateway" "${GW_DEF:-192.168.0.1}")
BR=$(ask "Network bridge" "vmbr0")
ST_DEF=$(pvesm status -content rootdir 2>/dev/null | awk 'NR>1 && $3=="active"{print $1; exit}')
STORAGE=$(ask "Storage for the disk" "${ST_DEF:-local-lvm}")
DISK=$(ask "Disk size, GB (game + tracks ~30 GB, Studio image ~10 GB, Blender + library ~10 GB)" "120")
MEM=$(ask "Memory, MB (32 GB: Studio + Wine + a 2-player playtest)" "32768")
CORES=$(ask "CPU cores" "8")
IGPU=n
if [ -e /dev/dri/renderD128 ]; then IGPU=$(ask "Pass the Intel iGPU in (Studio's view and Blender's viewport)? y/n" "n"); fi
read -r -p "Foundry router address (e.g. http://192.168.0.10:11435): " ROUTER
[ -n "$ROUTER" ] || die "no router address"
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
ROUTER="${ROUTER%/}"
NAMED="$ROUTER"
ROUTER="$(with_scheme "$NAMED")" || die "$NAMED: write http:// or https:// before it (for example https://$NAMED)"
read -r -s -p "Enrollment code from Access → Machines (typing is hidden): " CODE; echo
[ -n "$CODE" ] || die "no enrollment code"

bold "checking the router"
VERSION=$(curl -fsS -m 10 -k "$ROUTER/health" | python3 -c "import json,sys; print(json.load(sys.stdin)['version'])") \
    || die "cannot reach the router at $ROUTER from this host"
# v0.181.356 (sums): /health is read with -k (before the certificate is confirmed), and its
# answer goes into the download's URL: a release number only
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    VERSION="${VERSION:0:40}"
    die "the router's release is not a release number (n.n.n): ${VERSION//[![:print:]]/?}"
fi
ok "router v$VERSION"
# is an https router's certificate one this host trusts by itself (chain, name, dates)? Else why
# not, in $TLS_WHY. Sends nothing but a GET /health (-q: no option from a ~/.curlrc)
TLS_WHY=""
router_trusted() { TLS_WHY=$(curl -q -sS -m 15 -o /dev/null "$1/health" 2>&1) && return 0; TLS_WHY="${TLS_WHY%%$'\n'*}"; return 1; }
FP=""                           # stays empty when the certificate is trusted: nothing is asked or pinned
if [[ "$ROUTER" == https://* ]] && ! router_trusted "$ROUTER"; then
    hp="${ROUTER#https://}"; hp="${hp%%/*}"
    case "$hp" in *:*) ;; *) hp="$hp:443" ;; esac
    FP=$(echo | openssl s_client -connect "$hp" 2>/dev/null | openssl x509 -noout -fingerprint -sha256 | cut -d= -f2)
    echo "   router certificate SHA-256: $FP"
    echo "   This host does not trust it by itself (${TLS_WHY})."
    echo "   If you gave your DNS name, stop: a trusted certificate asks nothing, so something is"
    echo "   wrong there."
    [ "$(ask "Same as Access → Secrets → Transport shows? y/n" "n")" = y ] || die "stopped: certificate not confirmed"
fi
# v0.181.356 (sums): the downloaded installer is checked against the release's SHA256SUMS
# before the container is made, setup-host.sh's rule (B11): its line is matched by the full repo
# path; FOUNDRY_SETUP_SHA256=<hex> pins it by hand; from v0.181.300 on every release publishes
# SHA256SUMS, so none read (network, rate limit, a release still being built) stops, unless
# FOUNDRY_ALLOW_UNVERIFIED=1; an older release has none: warn and run. A mismatch removes it and
# stops. A copy beside this script is used only when beside_check (below) finds it safe.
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
verify_copy() {                 # verify_copy <file> <release> <repo path>
    local want="${FOUNDRY_SETUP_SHA256:-}" got sd
    if [ -z "$want" ] && [ -n "$RELEASE_SIGNERS" ]; then
        # a key is pinned: check the exact bytes downloaded, then read that file's text (a
        # release before SIGS_FROM is checked even when it has no SHA256SUMS)
        sd=$(mktemp -d) || die "cannot make a temp folder for v$2's SHA256SUMS: stopped, nothing changed"
        curl -fsSL -m 20 --max-filesize 1048576 -o "$sd/SHA256SUMS" "https://github.com/Vipast82/foundry-router/releases/download/v$2/SHA256SUMS" 2>/dev/null \
            || rm -f "$sd/SHA256SUMS"
        ( sums_sig_check "$2" "$sd/SHA256SUMS" ) || { rm -rf "$sd"; rm -f "$1"; exit 1; }
        if [ -f "$sd/SHA256SUMS" ]; then
            want=$(awk -v p="$3" '{sub(/\r$/, "")} ($2 == p || $2 == "*" p) && length($1) == 64 && $1 !~ /[^0-9A-Fa-f]/ {print $1; exit}' \
                   < "$sd/SHA256SUMS" || true)
        fi
        rm -rf "$sd"
    elif [ -z "$want" ]; then
        want=$(curl -fsSL -m 20 "https://github.com/Vipast82/foundry-router/releases/download/v$2/SHA256SUMS" 2>/dev/null \
               | awk -v p="$3" '{sub(/\r$/, "")} ($2 == p || $2 == "*" p) && length($1) == 64 && $1 !~ /[^0-9A-Fa-f]/ {print $1; exit}' \
               || true)
    fi
    if [ -z "$want" ]; then
        if rel_ge "$2" "$SUMS_FROM"; then
            if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" = 1 ]; then
                warn "!!! v$2's $3 is NOT VERIFIED: its SHA256SUMS could not be read, and"
                warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 runs it anyway on GitHub's TLS alone"
                return 0
            fi
            die "cannot read v$2's SHA256SUMS to check its $3: stopped, nothing changed. Try again in a few minutes (a release's files appear a few minutes after its tag), pin the installer's hash with FOUNDRY_SETUP_SHA256=<hex>, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
        fi
        warn "v$2 publishes no SHA-256 for $3 (releases before v$SUMS_FROM): running it on GitHub's TLS alone"
        return 0
    fi
    command -v sha256sum >/dev/null 2>&1 || die "cannot check v$2's $3 against its SHA-256 (no sha256sum): stopped, nothing changed"
    got=$(sha256sum < "$1" | cut -d' ' -f1)
    if [ "${got,,}" != "${want,,}" ]; then
        rm -f "$1"
        die "v$2's $3 has SHA-256 $got, not the published $want: stopped, nothing changed"
    fi
    ok "v$2's $3 matches its published SHA-256"
}
# v0.181.356 (sums): a copy beside this script is used only when no other local account can
# have put it there or changed it (security review): a regular file (not a link) owned by root,
# in a folder owned by root, neither writable by group or others, and every folder above owned by
# root and not writable by group or others unless sticky (/tmp's 1777). A copy in /tmp or in a
# user's home fails that. Otherwise it is ignored (it says why) and the release's installer is
# downloaded and checked as above. A stat that fails or answers oddly counts as not safe.
beside_check() {                # beside_check <file>: prints "safe", else why the copy is not
    local p="$1" st u m t kind lvl=0
    if [ -L "$p" ]; then echo "$p is a link"; return 0; fi
    while :; do
        st=$(stat -c '%u %a %F' -- "$p" 2>/dev/null) || st=""
        u=""; m=""; t=""
        read -r u m t <<< "$st" || true
        if ! [[ "$u" =~ ^[0-9]+$ && "$m" =~ ^[0-7]{1,4}$ ]]; then
            echo "the owner and mode of $p cannot be read"; return 0
        fi
        if [ "$lvl" = 0 ]; then kind="regular file"; else kind="directory"; fi
        if [ "$t" != "$kind" ] && ! { [ "$lvl" = 0 ] && [ "$t" = "regular empty file" ]; }; then
            echo "$p is a ${t:-file of unknown type}, not a ${kind/directory/folder}"; return 0
        fi
        if [ "$u" != 0 ]; then echo "$p is owned by uid $u, not root"; return 0; fi
        if (( 8#$m & 8#022 )) && { [ "$lvl" -lt 2 ] || ! (( 8#$m & 8#1000 )); }; then
            echo "$p is writable by group or others (mode $m)"; return 0
        fi
        [ "$p" = / ] && break
        p="${p%/*}"; [ -n "$p" ] || p=/
        lvl=$((lvl + 1))
    done
    echo safe
}
WORK=$(mktemp -d "${TMPDIR:-/tmp}/foundry-create.XXXXXX")   # private (mode 700)
trap 'rm -rf "$WORK"' EXIT
INST="$WORK/workstation.sh"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BESIDE="$HERE/workstation.sh"
USE_BESIDE=0
if [ -e "$BESIDE" ] || [ -L "$BESIDE" ]; then
    why=$(beside_check "$BESIDE" || true)
    if [ "$why" = safe ]; then
        USE_BESIDE=1
    else
        why="${why:-its check failed}"
        warn "ignoring the copy beside this script: ${why//[![:print:]]/?}"
        warn "(only a root-owned copy no other account can change is used); downloading v$VERSION's and checking it"
    fi
fi
if [ "$USE_BESIDE" = 1 ]; then
    cp "$BESIDE" "$INST"
    warn "using the copy beside this script (${BESIDE//[![:print:]]/?}), not checked against SHA256SUMS"
else
    curl -fsSLo "$INST" "https://raw.githubusercontent.com/Vipast82/foundry-router/v$VERSION/install/workstation.sh" \
        || die "cannot download workstation.sh for v$VERSION"
    verify_copy "$INST" "$VERSION" install/workstation.sh
fi
ok "workstation installer for v$VERSION"

bold "Debian 13 template"
pveam update >/dev/null 2>&1 || true
TPL=$(pveam available --section system 2>/dev/null | awk '/debian-13-standard/{print $2}' | sort -V | tail -1)
[ -n "$TPL" ] || die "no debian-13-standard template in 'pveam available'"
TPL_ST=$(pvesm status -content vztmpl 2>/dev/null | awk 'NR>1 && $3=="active"{print $1; exit}')
TPL_ST="${TPL_ST:-local}"
if ! pveam list "$TPL_ST" 2>/dev/null | grep -q "$TPL"; then
    echo "   downloading $TPL to $TPL_ST ..."
    pveam download "$TPL_ST" "$TPL" >/dev/null || die "template download failed"
fi
ok "$TPL_ST:vztmpl/$TPL"

bold "creating container $CTID ($NAME, $IP)"
pct create "$CTID" "$TPL_ST:vztmpl/$TPL" --hostname "$NAME" --ostype debian \
    --unprivileged 1 --features nesting=1,keyctl=1 \
    --cores "$CORES" --memory "$MEM" --swap 8192 \
    --rootfs "$STORAGE:$DISK" \
    --net0 "name=eth0,bridge=$BR,ip=$IP,gw=$GW" --onboot 1 >/dev/null
if [ "$IGPU" = y ]; then
    cat >> "/etc/pve/lxc/$CTID.conf" <<EOF
lxc.cgroup2.devices.allow: c 226:* rwm
lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir
EOF
fi
pct start "$CTID"
for _ in $(seq 1 30); do
    pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1 && break
    sleep 2
done
pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1 \
    || die "the container has no network (check IP $IP, gateway $GW, bridge $BR); remove it with: pct destroy $CTID"
ok "container $CTID is up"

bold "running the workstation installer inside it"
pct push "$CTID" "$INST" /root/workstation.sh
args=(--router "$ROUTER" --code-stdin)
[ -n "$FP" ] && args+=(--fingerprint "$FP")
printf '%s\n' "$CODE" | FOUNDRY_SETUP_MATCHED=1 pct exec "$CTID" -- env FOUNDRY_SETUP_MATCHED=1 \
    ${FOUNDRY_ALLOW_UNVERIFIED:+FOUNDRY_ALLOW_UNVERIFIED="$FOUNDRY_ALLOW_UNVERIFIED"} bash /root/workstation.sh "${args[@]}"
CODE=""
echo
echo "Container $CTID ($NAME) is the workstation. Proxmox: it starts at boot (onboot=1)."
echo "To bring the work over from the old one: export there (foundry-client workstation export),"
echo "copy the file in (pct push $CTID FILE /root/move.fwx), then:"
echo "   pct exec $CTID -- bash /root/workstation.sh --import-only /root/move.fwx"
