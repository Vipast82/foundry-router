#!/bin/bash
# Create Foundry's LAN git server on a Proxmox host in one go: makes the LXC (Debian 13,
# unprivileged) and runs the git server installer (git-server.sh) inside it, so it ends enrolled
# and running (Roblox game factory plan 12.3, D33).
#
# Before you run it: Foundry router → Access → Git servers → "Add a git server". That shows a
# one-time enrollment code.
#
# Run as root in the Proxmox HOST shell (Datacenter → <node> → Shell):
#   curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/<release>/install/create-git-lxc.sh
#   bash create-git-lxc.sh
#
# It asks (with defaults; Enter accepts): container id, name, IP, gateway, bridge, storage, disk,
# memory, cores, the router's HTTPS address, the enrollment code, the Forgejo admin's name and the
# NAS folder for backups as the LXC will see it (mount it in the LXC first, or set it later).
set -euo pipefail

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { local v; read -r -p "$1 [$2]: " v; printf '%s' "${v:-$2}"; }
[ "$(id -u)" = 0 ] || die "run this as root on the Proxmox host"
command -v pct >/dev/null || die "this is not a Proxmox host (no pct): run it in the Proxmox host shell"

echo
echo "Foundry: create the LAN git server (Proxmox LXC, Forgejo)"
echo "-----------------------------------------------------------"
NEXT=$(pvesh get /cluster/nextid 2>/dev/null || echo 210)
CTID=$(ask "Container id" "$NEXT")
pct status "$CTID" >/dev/null 2>&1 && die "container $CTID already exists"
NAME=$(ask "Name" "foundry-git")
while :; do
    IP=$(ask "Static IP with prefix" "192.168.0.60/24")
    [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] && break
    echo "   like 192.168.0.60/24"
done
GW_DEF=$(ip route | awk '/^default/{print $3; exit}')
GW=$(ask "Gateway" "${GW_DEF:-192.168.0.1}")
BR=$(ask "Network bridge" "vmbr0")
ST_DEF=$(pvesm status -content rootdir 2>/dev/null | awk 'NR>1 && $3=="active"{print $1; exit}')
STORAGE=$(ask "Storage for the disk (one with snapshots)" "${ST_DEF:-local-lvm}")
# 200 GB (plan 12.3): AU's history alone passed GitHub's 2 GB per push; the slots' copy of AU is
# about 36 GB; a few games and their LFS assets fit with room for local dumps
DISK=$(ask "Disk size, GB" "200")
case "$DISK" in ''|*[!0-9]*) die "disk size: a number of GB" ;; esac
MEM=$(ask "Memory, MB" "4096")
CORES=$(ask "CPU cores" "2")
case "$MEM$CORES" in *[!0-9]*) die "memory and cores: numbers" ;; esac
[ "$DISK" -ge 100 ] || echo "   ! ${DISK} GB is small for game repos with their history"
read -r -p "Foundry router's HTTPS address (e.g. https://192.168.0.10:11436): " ROUTER
[ -n "$ROUTER" ] || die "no router address"
ROUTER="${ROUTER%/}"
case "$ROUTER" in https://*) ;; http://*) die "use the router's HTTPS address (Access → Secrets → Transport)" ;;
    *) ROUTER="https://$ROUTER" ;; esac
read -r -s -p "Enrollment code from Access → Git servers (typing is hidden): " CODE; echo
[ -n "$CODE" ] || die "no enrollment code"
ADMIN=$(ask "Forgejo admin user name" "victor")
[[ "$ADMIN" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$ ]] || die "admin name: letters, digits, _ . -"
case "${ADMIN,,}" in admin|api|assets|user|org|explore|login|ghost) die "Forgejo keeps the name $ADMIN for itself: choose another" ;; esac
read -r -p "NAS folder for the nightly backups as the LXC will see it (Enter = set it later): " BACKUP_DIR

bold "checking the router"
hp="${ROUTER#https://}"; hp="${hp%%/*}"
case "$hp" in *:*) ;; *) hp="$hp:443" ;; esac
# is an https router's certificate one this host trusts by itself (chain, name, dates)? Else why
# not, in $TLS_WHY. Sends nothing but a GET /health (-q: no option from a ~/.curlrc)
TLS_WHY=""
router_trusted() { TLS_WHY=$(curl -q -sS -m 15 -o /dev/null "$1/health" 2>&1) && return 0; TLS_WHY="${TLS_WHY%%$'\n'*}"; return 1; }
FP=""                           # stays empty when the certificate is trusted: nothing is asked or pinned
if ! router_trusted "$ROUTER"; then
    FP=$(echo | openssl s_client -connect "$hp" 2>/dev/null | openssl x509 -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2 || true)
    [ -n "$FP" ] || die "cannot read the router's certificate at $hp"
    echo "   router certificate SHA-256: $FP"
    echo "   This host does not trust it by itself (${TLS_WHY})."
    echo "   If you gave your DNS name, stop: a trusted certificate asks nothing, so something is"
    echo "   wrong there."
    [ "$(ask "Same as Access → Secrets → Transport shows? y/n" "n")" = y ] || die "stopped: certificate not confirmed"
fi
# the version names the release to download: read it only over the trusted or confirmed certificate
VERSION=$(python3 - "$hp" "$FP" <<'PY' || true
import hashlib, http.client, json, ssl, sys
host, _, port = sys.argv[1].rpartition(":")
ctx, fp = ssl.create_default_context(), sys.argv[2].replace(":", "").upper()
if fp:
    ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
c = http.client.HTTPSConnection(host.strip("[]"), int(port), timeout=15, context=ctx)
c.connect()
if fp and hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper() != fp:
    sys.exit(1)
c.request("GET", "/health")
print(json.loads(c.getresponse().read() or b"{}").get("version", ""))
PY
)
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "cannot read the router's version at $ROUTER (with its certificate checked)"
ok "router v$VERSION"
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
SETUP=$(mktemp /tmp/foundry-git-server.XXXXXX.sh)
trap 'rm -f "$SETUP"' EXIT
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ "${FOUNDRY_LOCAL_INSTALLER:-}" = 1 ] && [ -f "$HERE/git-server.sh" ]; then
    cp "$HERE/git-server.sh" "$SETUP"          # a developer's own copy, on purpose
    echo "   ! using $HERE/git-server.sh as it is (FOUNDRY_LOCAL_INSTALLER=1)"
else
    curl -fsSLo "$SETUP" "https://raw.githubusercontent.com/Vipast82/foundry-router/v$VERSION/install/git-server.sh" \
        || die "cannot download git-server.sh for v$VERSION"
    if [ -n "$RELEASE_SIGNERS" ]; then
        # a key is pinned: check the exact bytes downloaded, then read that file's text (a
        # release before SIGS_FROM is checked even when it has no SHA256SUMS)
        want=""; SD=$(mktemp -d) || die "cannot make a temp folder for v$VERSION's SHA256SUMS: stopped"
        curl -fsSL -m 20 --max-filesize 1048576 -o "$SD/SHA256SUMS" "https://github.com/Vipast82/foundry-router/releases/download/v$VERSION/SHA256SUMS" 2>/dev/null \
            || rm -f "$SD/SHA256SUMS"
        ( sums_sig_check "$VERSION" "$SD/SHA256SUMS" ) || { rm -rf "$SD"; exit 1; }
        if [ -f "$SD/SHA256SUMS" ]; then
            want=$(awk '$2 ~ /(^|[*\/])git-server\.sh$/ {print $1; exit}' < "$SD/SHA256SUMS" || true)
        fi
        rm -rf "$SD"
    else
        want=$(curl -fsSL -m 20 "https://github.com/Vipast82/foundry-router/releases/download/v$VERSION/SHA256SUMS" 2>/dev/null \
               | awk '$2 ~ /(^|[*\/])git-server\.sh$/ {print $1; exit}' || true)
    fi
    got=$(sha256sum "$SETUP" | cut -d' ' -f1)
    if [ -n "$want" ]; then
        [ "${got,,}" = "${want,,}" ] || die "v$VERSION's git-server.sh has SHA-256 $got, not the published $want: stopped"
        ok "git-server.sh matches its published SHA-256"
    elif [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" != 1 ]; then
        die "cannot read v$VERSION's SHA256SUMS to check git-server.sh: try again in a few minutes, or FOUNDRY_ALLOW_UNVERIFIED=1"
    fi
fi
ok "git server installer for v$VERSION"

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
    --unprivileged 1 --features nesting=1 \
    --cores "$CORES" --memory "$MEM" --swap 1024 \
    --rootfs "$STORAGE:$DISK" \
    --net0 "name=eth0,bridge=$BR,ip=$IP,gw=$GW" --onboot 1 >/dev/null
pct start "$CTID"
for _ in $(seq 1 30); do
    pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1 && break
    sleep 2
done
pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1 \
    || die "the container has no network (check IP $IP, gateway $GW, bridge $BR); remove it with: pct destroy $CTID"
ok "container $CTID is up"

bold "running the git server installer inside it"
pct push "$CTID" "$SETUP" /root/git-server.sh
EXTRA=()
[ -n "$FP" ] && EXTRA=(--fingerprint "$FP")
[ -n "$BACKUP_DIR" ] && EXTRA+=(--backup-dir "$BACKUP_DIR")
printf '%s\n' "$CODE" | pct exec "$CTID" -- bash /root/git-server.sh install \
    --router "$ROUTER" --admin "$ADMIN" --code-stdin "${EXTRA[@]}"
CODE=""
echo
echo "Container $CTID ($NAME) runs the git server. Proxmox: it starts at boot (onboot=1)."
echo "Also set a weekly Proxmox backup of container $CTID (Datacenter → Backup), and mount the NAS"
echo "folder for the nightly dumps in it (then: git-server.sh install --backup-dir <folder>)."
