#!/bin/bash
# Create a Studio slot on a Proxmox host in one go: makes the LXC (Debian 13, unprivileged, Docker
# ready) and runs the slot installer (setup-host.sh) inside it, so it ends connected and running.
#
# Before you run it: Foundry router → Access → Machines → "Add a Studio slot" (give it this LXC's
# IP). That shows a one-time enrollment code.
#
# Run as root in the Proxmox HOST shell (Datacenter → <node> → Shell):
#   curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/<release>/contrib/studio-slot/proxmox/create-slot-lxc.sh
#   bash create-slot-lxc.sh
#
# It asks (with defaults; Enter accepts): container id, name, IP, gateway, bridge, storage, disk,
# memory, cores, the router address and the enrollment code. Nothing else to edit by hand.
#
# v0.181.337: the size check reads the router's recommended specs (Fleet → Setup) when the
# command from Access → Machines passes them (--min-cores, --min-ram-gb, --min-disk-gb,
# --rec-ram-gb, --host-cores, --host-ram-gb: whole numbers); without them, the defaults below.
set -euo pipefail
S_CORES=6 S_RAM=16 S_DISK=160 S_RAM_REC=20 H_CORES=2 H_RAM=4
while [ $# -gt 0 ]; do
    case "$1" in
        --min-cores|--min-ram-gb|--min-disk-gb|--rec-ram-gb|--host-cores|--host-ram-gb)
            [ $# -ge 2 ] || { echo "$1 needs a value" >&2; exit 2; }
            case "$2" in ''|*[!0-9]*|0?*) echo "$1: a whole number (no leading 0)" >&2; exit 2 ;; esac
            [ "${#2}" -le 5 ] || { echo "$1: too large" >&2; exit 2; }
            case "$1" in
                --min-cores) S_CORES=$2 ;; --min-ram-gb) S_RAM=$2 ;; --min-disk-gb) S_DISK=$2 ;;
                --rec-ram-gb) S_RAM_REC=$2 ;; --host-cores) H_CORES=$2 ;; --host-ram-gb) H_RAM=$2 ;;
            esac
            shift 2 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { local v; read -r -p "$1 [$2]: " v; printf '%s' "${v:-$2}"; }
[ "$(id -u)" = 0 ] || die "run this as root on the Proxmox host"
command -v pct >/dev/null || die "this is not a Proxmox host (no pct): run it in the Proxmox host shell"

echo
echo "Foundry: create a Studio slot (Proxmox LXC)"
echo "--------------------------------------------"
NEXT=$(pvesh get /cluster/nextid 2>/dev/null || echo 200)
CTID=$(ask "Container id" "$NEXT")
pct status "$CTID" >/dev/null 2>&1 && die "container $CTID already exists"
NAME=$(ask "Name" "foundry-slot-$CTID")
while :; do
    IP=$(ask "Static IP with prefix (the IP you gave the slot on Access → Machines)" "192.168.0.50/24")
    [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] && break
    echo "   like 192.168.0.52/24"
done
GW_DEF=$(ip route | awk '/^default/{print $3; exit}')
GW=$(ask "Gateway" "${GW_DEF:-192.168.0.1}")
BR=$(ask "Network bridge" "vmbr0")
ST_DEF=$(pvesm status -content rootdir 2>/dev/null | awk 'NR>1 && $3=="active"{print $1; exit}')
STORAGE=$(ask "Storage for the disk" "${ST_DEF:-local-lvm}")
# 160 GB (v0.181.300): the slots made with 80 stood at 90-92% within a month (the game copy ~36 GB,
# Blender checkouts 11-17 GB each, two images while one switches); setup-host.sh wants 40 GB free
DISK=$(ask "Disk size, GB (image ~6 GB, build cache ~3 GB, game copy ~36 GB, Blender checkouts 11-17 GB each)" "$S_DISK")
case "$DISK" in ''|*[!0-9]*) die "disk size: a number of GB" ;; esac
[ "$DISK" -ge 60 ] || echo "   ! ${DISK} GB is small: setup-host.sh refuses to build with under 40 GB free"
MEM=$(ask "Memory, MB (16 GB fits Studio + a solo playtest)" "$((S_RAM * 1024))")
CORES=$(ask "CPU cores" "$S_CORES")
IGPU=n
if [ -e /dev/dri/renderD128 ]; then IGPU=$(ask "Pass the Intel iGPU into the slot (faster rendering)? y/n" "n"); fi
# v0.181.312: the sizes against the recommended minimum for a slot, and this node's own share
# (Fleet → Setup on the router holds the values; these are its defaults). The slot installer
# checks the container again with the router's values once enrolled, and goes on because you
# accepted here.
case "$MEM$CORES" in *[!0-9]*) die "memory and cores: numbers" ;; esac
LOW=""
[ "$CORES" -ge "$S_CORES" ] || LOW="$LOW\n   LOW  CPU cores $CORES (minimum $S_CORES)"
[ "$MEM" -ge $((S_RAM * 1024)) ] || LOW="$LOW\n   LOW  memory $MEM MB (minimum $((S_RAM * 1024)); $((S_RAM_REC * 1024)) for two-player playtests)"
[ "$DISK" -ge "$S_DISK" ] || LOW="$LOW\n   LOW  disk $DISK GB (minimum $S_DISK)"
# the node's own share on top of the slot (+2 cores, +4 GB): its totals, as the slot installer
# cannot see them from inside the container
NODE_CORES=$(nproc 2>/dev/null || echo 0)
NODE_MB=$(awk '/^MemTotal:/ {print int($2 / 1024)}' /proc/meminfo 2>/dev/null || echo 0)
[ "$NODE_CORES" -ge $((CORES + H_CORES)) ] || LOW="$LOW\n   LOW  this node has $NODE_CORES CPU threads: the slot's $CORES plus $H_CORES for the node itself"
[ "$NODE_MB" -ge $((MEM + H_RAM * 1024 - 1024)) ] || LOW="$LOW\n   LOW  this node has $NODE_MB MB memory: the slot's $MEM plus $((H_RAM * 1024)) for the node itself"
ANYWAY=()
if [ -n "$LOW" ]; then
    printf "   This slot is below the recommended minimum:$LOW\n"
    [ "$(ask "Install anyway? yes/no" "no")" = yes ] || die "stopped: pick larger sizes, or answer yes"
    ANYWAY=(--install-anyway)          # answered here: the slot installer goes on too
fi
read -r -p "Foundry router address (e.g. http://192.168.0.10:11435): " ROUTER
[ -n "$ROUTER" ] || die "no router address"
ROUTER="${ROUTER%/}"; case "$ROUTER" in http://*|https://*) ;; *) ROUTER="http://$ROUTER" ;; esac
read -r -s -p "Enrollment code from Access → Machines (typing is hidden): " CODE; echo
[ -n "$CODE" ] || die "no enrollment code"

bold "checking the router"
VERSION=$(curl -fsS -m 10 -k "$ROUTER/health" | python3 -c "import json,sys; print(json.load(sys.stdin)['version'])") \
    || die "cannot reach the router at $ROUTER from this host"
ok "router v$VERSION"
FP=""
if [[ "$ROUTER" == https://* ]]; then
    hp="${ROUTER#https://}"; hp="${hp%%/*}"
    FP=$(echo | openssl s_client -connect "$hp" 2>/dev/null | openssl x509 -noout -fingerprint -sha256 | cut -d= -f2)
    echo "   router certificate SHA-256: $FP"
    [ "$(ask "Same as Access → Secrets → Transport shows? y/n" "n")" = y ] || die "stopped: certificate not confirmed"
fi
SETUP=/tmp/foundry-setup-host.sh
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$HERE/setup-host.sh" ]; then cp "$HERE/setup-host.sh" "$SETUP"
else
    curl -fsSLo "$SETUP" "https://raw.githubusercontent.com/Vipast82/foundry-router/v$VERSION/contrib/studio-slot/proxmox/setup-host.sh" \
        || die "cannot download setup-host.sh for v$VERSION"
fi
ok "slot installer for v$VERSION"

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
    --cores "$CORES" --memory "$MEM" --swap 4096 \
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

bold "running the slot installer inside it"
pct push "$CTID" "$SETUP" /root/setup-host.sh
args=(--router "$ROUTER" --code-stdin "${ANYWAY[@]}")
[ -n "$FP" ] && args+=(--fingerprint "$FP")
printf '%s\n' "$CODE" | pct exec "$CTID" -- bash /root/setup-host.sh "${args[@]}"
CODE=""
echo
echo "Container $CTID ($NAME) runs the slot. Proxmox: it starts at boot (onboot=1)."
