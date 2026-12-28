#!/bin/bash
# foundry-slot: look after a Studio slot's image on its host (v0.181.300). Runs as the `studio`
# user (it is in the docker group) or as root (it then runs itself as studio): no root, no
# enrolment code and no router key are needed. setup-host.sh installs it as
# /usr/local/bin/foundry-slot and builds the image with it; the coordinator runs it over ssh for
# an image-only update (python -m foundry_coordinator slot-keep <project> image --yes).
#
#   foundry-slot status           the running image's release, a built image waiting, busy or idle
#   foundry-slot idle             exit 0 when nothing uses the slot, 1 (and why) when busy
#   foundry-slot update           build foundry/studio-slot:v<release> from a checkout of that
#                                 release ($ROOT/image-src, never the Foundry checkout a gate
#                                 runs), then switch the container to it when the slot is idle.
#                                 Busy: it says "will switch at the next idle" and
#                                 foundry-slot-switch.timer switches it then (every 10 minutes)
#   foundry-slot switch-if-idle   switch to the built image when one waits and the slot is idle
#   foundry-slot reseed --project <id> [--game <Name>] [--signout]
#                                 serve another project (v0.181.308, the router's Assign to): make
#                                 its game mirror <root>/<Name>.git, set FOUNDRY_PROJECT and
#                                 SLOT_GAME in slot.env and recreate the container when idle (the
#                                 Studio sign-in stays). --signout (v0.181.324, a move to another
#                                 user's project): remove the Studio sign-in volume first (the
#                                 old user's Roblox session never stays; Studio installs again
#                                 on start). Busy: exit 3, nothing changed
#   foundry-slot spec-check [--slots <n>] [--new] [--json]
#                                 this host against the router's recommended specs (v0.181.312):
#                                 cores, RAM, the disk's size at the slot base, GPU, OS, for n
#                                 slots (default: the slots on this host), plus the host's own
#                                 share when this is not a container (in a slot's LXC that share
#                                 is the Proxmox node's). --new: a slot about to be installed
#                                 (40 GB free to build). The values come from $BASE/specs.json
#                                 (setup-host.sh saves the router's), else the defaults. Exit 4
#                                 below a minimum, else 0
#   foundry-slot doctor [--project <id>] [--place-id <n>] [--roblox-user <id> [--account-only]]
#                       [--sync mcp_push]
#                                 check the slot: container up, serving <id>, its game mirror,
#                                 Studio running, the Studio MCP answering on place <n> with HTTP;
#                                 with --roblox-user, Studio signed in to that Roblox account
#                                 ("FAIL account: ..." when not: the slot needs a sign-in);
#                                 --account-only: only the container, Studio and the account
#                                 requests on. One "ok"/"FAIL" line per check; exit 1 on a FAIL.
#                                 --sync mcp_push (v0.181.329): the project pushes its scripts
#                                 to Studio itself: Rojo must be stopped, and a dry-run push from
#                                 the slot's checkout must work; with --push (v0.181.337) the
#                                 real push runs instead, so Studio holds the checkout's scripts
#                                 (the coordinator asks for it after a reseed)
#
# Options:
#   --slot <id>         the slot, when this host has several (default: the only one)
#   --root <dir>        the slot's folder (default: found from /srv/studio-slot)
#   --version <X.Y.Z>   the release to build (default: the router's, from its /health)
#   --source <dir>      build from this Foundry folder instead of fetching the release
#   --no-switch         build only; the timer (or switch-if-idle) switches at the next idle
#   --switch-now        switch even while busy (restarts Studio: a gate in progress fails)
#   --rebuild           build again even when the image of that release exists
#   --min-free-gb <n>   refuse to build with less free disk (default 5; 0 = no check)
#   --quiet             switch-if-idle: print nothing when there is nothing to do
#   --project <id>      reseed / doctor: the project (a-z, 0-9, _ . -)
#   --game <Name>       reseed: the game's folder (default: AnimalUprising for animaluprising,
#                       else the project id)
#   --place-id <n>      doctor: the place Studio should have open
#   --place-ids <ids>   doctor with --sync mcp_push: the places the push may (never) use, as the
#                       coordinator writes them (test_place=1,live_universe=2,never=3+4)
#   --roblox-user <id>  doctor: the Roblox user id Studio should be signed in as
#   --signout           reseed: remove the Studio sign-in volume first
#   --account-only      doctor: check only the container, Studio and the Roblox account
#   --sync <mode>       doctor: the project's studio_sync (mcp_push adds the push checks)
#   --push              doctor with --sync mcp_push: push the checkout to Studio for real
#
# Busy means any of: a live gate marker ($ROOT/slot-busy.gate.<run>: one per gate run, written by
# the coordinator under the slot lock and renewed every 15 minutes, foundry_coordinator/slots.py),
# a live coordinator lease ($ROOT/slot-busy.lease.<owner>: renewed every 10 minutes while a track
# holds the slot, foundry_coordinator/slotkeep.py), a gate, slot-checkout, Blender or Studio MCP
# process inside the container, or a docker that cannot say (fail safe). Switching recreates the
# container, which restarts Studio, so it never happens while busy (unless --switch-now); the last
# check and `docker compose up` run under the slot lock ($ROOT/.slot.lock) the gate takes too.
# Exit codes: 0 done (switched, or nothing to do), 3 built and waiting for the next idle (reseed: busy),
# 1 failed, 2 bad arguments.
set -euo pipefail
ACCESS_DIR=/var/lib/foundry-slot

BASE="${FOUNDRY_SLOT_BASE:-/srv/studio-slot}"
USER_NAME=studio
IMAGE=foundry/studio-slot
DEFAULT_REPO=https://github.com/Vipast82/foundry-router.git
BUSY_PATTERN='foundry_coordinator[.]|slot-checkout|/blender/blender|robloxstudio-mcp|studio-mcp-official'
CMD="" ; SLOT_ARG="" ; ROOT="" ; VERSION="" ; SOURCE="" ; SWITCH=auto ; REBUILD=0 ; MIN_FREE=5 ; QUIET=0
PROJECT_ARG="" ; GAME_ARG="" ; PLACE_ARG="" ; IDS_ARG="" ; ROBLOX_ARG="" ; SIGNOUT=0 ; ACCOUNT_ONLY=0 ; SPEC_SLOTS="" ; SPEC_JSON=0 ; SPEC_NEW=0 ; PUSH_REAL=0
SYNC_ARG=rojo
ORIG_ARGS=("$@")

usage() { sed -n '2,77p' "$0"; }
say()  { [ "$QUIET" = 1 ] || printf '%s\n' "$*"; }
die()  { printf 'foundry-slot: %s\n' "$*" >&2; exit 1; }
bad()  { printf 'foundry-slot: %s (see --help)\n' "$*" >&2; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        status|idle|update|switch-if-idle|reseed|doctor|spec-check) CMD="$1"; shift ;;
        --slots) SPEC_SLOTS="${2:-}"; shift 2 ;;
        --json) SPEC_JSON=1; shift ;;
        --new) SPEC_NEW=1; shift ;;
        --project) PROJECT_ARG="${2:-}"; shift 2 ;;
        --game) GAME_ARG="${2:-}"; shift 2 ;;
        --place-id) PLACE_ARG="${2:-}"; shift 2 ;;
        --place-ids) IDS_ARG="${2:-}"; shift 2 ;;
        --roblox-user) ROBLOX_ARG="${2:-}"; shift 2 ;;
        --signout) SIGNOUT=1; shift ;;
        --account-only) ACCOUNT_ONLY=1; shift ;;
        --sync) SYNC_ARG="${2:-}"; shift 2 ;;
        --push) PUSH_REAL=1; shift ;;
        --slot) SLOT_ARG="${2:-}"; shift 2 ;;
        --root) ROOT="${2:-}"; shift 2 ;;
        --version) VERSION="${2:-}"; VERSION="${VERSION#v}"; shift 2 ;;
        --source) SOURCE="${2:-}"; shift 2 ;;
        --no-switch) SWITCH=never; shift ;;
        --switch-now) SWITCH=now; shift ;;
        --rebuild) REBUILD=1; shift ;;
        --min-free-gb) MIN_FREE="${2:-}"; shift 2 ;;
        --quiet) QUIET=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) bad "unknown option: $1" ;;
    esac
done
[ -n "$CMD" ] || bad "say what to do: status, idle, update, switch-if-idle, reseed, doctor or spec-check"
case "$SPEC_SLOTS" in ''|[1-9]|[1-9][0-9]) ;; *) bad "--slots takes a number of slots (1-99)" ;; esac
case "$PROJECT_ARG" in .*|*[!a-z0-9_.-]*) bad "--project takes a project id (a-z, 0-9, _ . -)" ;; esac
case "$GAME_ARG" in .*|*[!A-Za-z0-9_.-]*) bad "--game takes a folder name (letters, digits, _ . -)" ;; esac
case "$PLACE_ARG" in *[!0-9]*) bad "--place-id takes a number" ;; esac
case "$IDS_ARG" in *[!A-Za-z0-9_.=,+-]*) bad "--place-ids takes name=number pairs" ;; esac
case "$ROBLOX_ARG" in *[!0-9]*) bad "--roblox-user takes a Roblox user id (a number)" ;; esac
case "$SYNC_ARG" in rojo|mcp_push|manual) ;; *) bad "--sync takes rojo, mcp_push or manual" ;; esac
[ "$ACCOUNT_ONLY" = 0 ] || [ -n "$ROBLOX_ARG" ] || bad "--account-only needs --roblox-user <id>"
[ "$PUSH_REAL" = 0 ] || [ "$SYNC_ARG" = mcp_push ] || bad "--push needs --sync mcp_push"
[ "$CMD" != reseed ] || [ -n "$PROJECT_ARG" ] || bad "reseed needs --project <id>"
case "$MIN_FREE" in ''|*[!0-9]*) bad "--min-free-gb takes a number of GB" ;; esac
if [ -n "$VERSION" ] && ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    bad "--version takes a release like 0.181.300"
fi

# ---- spec-check (v0.181.312): read-only, host-wide, before the slot lookup (a new host has none)
spec_check() {
    local n=0 d out=""
    [ -f "$BASE/slot.env" ] && n=$((n + 1))
    for d in "$BASE"/*/; do [ -f "${d%/}/slot.env" ] && n=$((n + 1)); done
    [ -n "$SPEC_SLOTS" ] && n="$SPEC_SLOTS"
    [ "$n" -gt 0 ] || n=1
    if [ -d "$BASE" ] && [ -w "$BASE" ]; then out="$BASE/specs-result.json"; fi
    SPEC_N="$n" SPEC_FILE="$BASE/specs.json" SPEC_DISK="$BASE" SPEC_OUT="$out" SPEC_AS_JSON="$SPEC_JSON" \
        SPEC_NEW="$SPEC_NEW" python3 - <<'PY'
import json, os, shutil, subprocess, time
D = {"slot": {"min_cores": 6, "rec_cores": 6, "min_ram_gb": 16, "rec_ram_gb": 20,
              "min_disk_gb": 160, "rec_disk_gb": 160},
     "slot_host_extra": {"min_cores": 2, "rec_cores": 2, "min_ram_gb": 4, "rec_ram_gb": 4,
                         "min_disk_gb": 20, "rec_disk_gb": 20}}
NEW_FREE_GB = 40                    # a new slot's image build and checkout (plan 9.4)
SLACK = 0.06                        # sizes in GiB, OS overhead: a 160 GB disk shows ~157
try:
    th = json.load(open(os.environ["SPEC_FILE"], encoding="utf-8"))
    th = th if isinstance(th, dict) else {}
except (OSError, ValueError):
    th = {}
def row_of(k):
    v = th.get(k)
    return {**D[k], **{a: b for a, b in v.items() if isinstance(b, (int, float))}} \
        if isinstance(v, dict) else dict(D[k])
n = int(os.environ["SPEC_N"])
def container():
    # /run/systemd/container is readable by anyone; /proc/1/environ only by root
    try:
        if open("/run/systemd/container").read().strip():
            return True
    except OSError:
        pass
    try:
        if b"container=" in open("/proc/1/environ", "rb").read():
            return True
    except OSError:
        pass
    if os.path.exists("/.dockerenv"):
        return True
    try:
        return subprocess.run(["systemd-detect-virt", "-cq"], capture_output=True,
                              timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
inside = container()
# inside a slot's LXC only the slots count; the host's own share is the Proxmox node's
# (create-slot-lxc.sh checks it there)
a, b = row_of("slot"), ({k: 0 for k in D["slot_host_extra"]} if inside else row_of("slot_host_extra"))
need = {k: (a.get(k) or 0) * n + (b.get(k) or 0) for k in D["slot"]}
try:
    cores = len(os.sched_getaffinity(0))
except AttributeError:
    cores = os.cpu_count() or 0
ram = 0.0
try:
    for line in open("/proc/meminfo"):
        if line.startswith("MemTotal:"):
            ram = round(int(line.split()[1]) / 1048576, 1)
except (OSError, ValueError):
    pass
p = os.environ["SPEC_DISK"]
while not os.path.exists(p) and p not in ("", "/"):
    p = os.path.dirname(p)
du = shutil.disk_usage(p or "/")
total, free = round(du.total / 1024 ** 3, 1), round(du.free / 1024 ** 3, 1)
rel = {}
try:
    for line in open("/etc/os-release"):
        k, _, v = line.strip().partition("=")
        rel[k] = v.strip('"')
except OSError:
    pass
os_ok = (rel.get("ID") == "debian" and rel.get("VERSION_ID", "").split(".")[0] == "13") or \
    (rel.get("ID") == "ubuntu" and rel.get("VERSION_ID") == "24.04")
def run(argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
gpu = [l.split(": ", 1)[-1].strip() for l in run(["lspci"]).splitlines()
       if "VGA compatible" in l or "3D controller" in l or "Display controller" in l]
if not gpu and os.path.exists("/dev/dri/renderD128"):
    gpu = ["a GPU at /dev/dri/renderD128"]
def lvl(have, lo, hi, slack=0.0):
    eff = have * (1 + slack)
    return "red" if lo and eff < lo else "yellow" if hi and eff < hi else "ok"
what = f"{n} slot(s)" + ("" if inside else " and the host")
rows = []
for rid, label, have, lo, hi, unit, slack in (
        ("cores", "CPU cores", cores, need["min_cores"], need["rec_cores"], "", 0.0),
        ("ram", "RAM", ram, need["min_ram_gb"], need["rec_ram_gb"], " GB", SLACK),
        ("disk", "Disk size", total, need["min_disk_gb"], need["rec_disk_gb"], " GB", SLACK)):
    l = lvl(have, lo, hi, slack)
    rows.append({"id": rid, "label": label, "have": f"{have}{unit}", "min": lo or None,
                 "rec": hi or None, "level": l,
                 "text": f"below the minimum of {lo}{unit} for {what}" if l == "red" else
                 f"under the recommended {hi}{unit} for {what}" if l == "yellow" else ""})
if os.environ.get("SPEC_NEW") == "1":
    l = "red" if free < NEW_FREE_GB else "ok"
    rows.append({"id": "free", "label": "Free disk", "have": f"{free} GB", "min": NEW_FREE_GB,
                 "rec": None, "level": l,
                 "text": f"a new slot needs {NEW_FREE_GB} GB free to build" if l == "red" else ""})
else:
    rows.append({"id": "free", "label": "Free disk", "have": f"{free} GB", "min": None,
                 "rec": None, "level": "ok", "text": ""})
if inside:
    rows.append({"id": "host", "label": "Host's own share", "have": "not checked here",
                 "min": None, "rec": None, "level": "info",
                 "text": "this is a container: the Proxmox node's share is checked there "
                         "(create-slot-lxc.sh)"})
rows.append({"id": "gpu", "label": "GPU", "have": ", ".join(gpu)[:80] or "none found",
             "min": None, "rec": None, "level": "ok",
             "text": "" if gpu else "optional; an iGPU passed in helps Studio's view and Blender"})
rows.append({"id": "os", "label": "Operating system", "have": rel.get("PRETTY_NAME", "?"),
             "min": None, "rec": None, "level": "ok" if os_ok else "red",
             "text": "" if os_ok else "Debian 13 or Ubuntu 24.04 is supported"})
order = {"ok": 0, "info": 0, "yellow": 1, "red": 2}
level = max((r["level"] for r in rows), key=order.get)
level = "ok" if level == "info" else level
res = {"kind": "slot_host", "slots": n, "container": inside, "ts": time.time(), "level": level,
       "rows": rows}
out = os.environ.get("SPEC_OUT")
if out:
    # this may run as root in the studio user's folder: a fresh file renamed into place, never
    # a write through whatever the name points at
    tmp = f"{out}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=1)
        os.replace(tmp, out)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
if os.environ.get("SPEC_AS_JSON") == "1":
    print(json.dumps(res, indent=1))
else:
    mark = {"ok": "ok   ", "yellow": "note ", "red": "LOW  ", "info": "?    "}
    for r in rows:
        bits = ([f"minimum {r['min']}"] if r["min"] else []) + ([f"recommended {r['rec']}"] if r["rec"] else [])
        print(f"   {mark[r['level']]}{r['label']:<18} {r['have']}" + (f" ({', '.join(bits)})" if bits else "")
              + (f": {r['text']}" if r["text"] else ""))
raise SystemExit(4 if level == "red" else 0)
PY
}
if [ "$CMD" = spec-check ]; then
    rc=0; spec_check || rc=$?
    exit "$rc"
fi

# root runs this as the studio user: the image checkout, slot.env and docker all belong to it.
# With studio's own HOME (docker build reads ~/.docker, git ~/.gitconfig), not root's.
if [ "$(id -u)" = 0 ] && id "$USER_NAME" >/dev/null 2>&1 && [ -z "${FOUNDRY_SLOT_AS_ROOT:-}" ]; then
    SH="$(getent passwd "$USER_NAME" | cut -d: -f6)"; SH="${SH:-/home/$USER_NAME}"
    exec runuser -u "$USER_NAME" -- env HOME="$SH" USER="$USER_NAME" LOGNAME="$USER_NAME" \
        ${FOUNDRY_REPO:+FOUNDRY_REPO="$FOUNDRY_REPO"} "$(readlink -f "$0")" "${ORIG_ARGS[@]}"
fi

envget() { sed -n "s/^$1=//p" "$ROOT/slot.env" 2>/dev/null | tail -1; }
envset() {                      # envset KEY value: slot.env with KEY=value (added when missing)
    local t
    t=$(mktemp "$ROOT/.slot.env.XXXXXX")
    { grep -v "^$1=" "$ROOT/slot.env" 2>/dev/null || true; printf '%s=%s\n' "$1" "$2"; } > "$t"
    chmod 600 "$t"
    mv -f "$t" "$ROOT/slot.env"
}

# ---- the slot: --root, else --slot among the enrolled ones, else the only one
if [ -z "$ROOT" ]; then
    FOUND=()
    [ -f "$BASE/slot.env" ] && FOUND+=("$BASE")
    for d in "$BASE"/*/; do
        d="${d%/}"
        [ -f "$d/slot.env" ] && FOUND+=("$d")
    done
    if [ -n "$SLOT_ARG" ]; then
        for d in "${FOUND[@]}"; do
            [ "$(sed -n 's/^FOUNDRY_SLOT=//p' "$d/slot.env" | tail -1)" = "$SLOT_ARG" ] && ROOT="$d"
        done
        [ -n "$ROOT" ] || die "no slot $SLOT_ARG on this host"
    elif [ "${#FOUND[@]}" = 1 ]; then
        ROOT="${FOUND[0]}"
    elif [ "${#FOUND[@]}" = 0 ]; then
        die "no slot on this host ($BASE/slot.env is missing): run setup-host.sh first"
    else
        die "several slots on this host: say which with --slot <id>"
    fi
fi
[ -f "$ROOT/slot.env" ] || die "$ROOT/slot.env is missing: run setup-host.sh first"
SLOT="$(envget FOUNDRY_SLOT)"
CONTAINER="$(envget SLOT_CONTAINER)"; CONTAINER="${CONTAINER:-studio-slot}"
# a fork or a mirror: FOUNDRY_REPO now, else the one setup-host.sh kept in slot.env
REPO="${FOUNDRY_REPO:-$(envget FOUNDRY_REPO)}"; REPO="${REPO:-$DEFAULT_REPO}"
HAVE_FLOCK=0; command -v flock >/dev/null 2>&1 && HAVE_FLOCK=1

busy_reason() {                 # prints why the slot is busy and returns 0; returns 1 when idle
    local now f until by st err rc
    now=$(date +%s)
    for f in "$ROOT"/slot-busy.*; do
        [ -f "$f" ] || continue
        until=$(sed -n 's/^until=//p' "$f" | tail -1)
        case "$until" in ''|*[!0-9]*) until=0 ;; esac
        if [ "$until" -gt "$now" ]; then
            by=$(sed -n 's/^by=//p' "$f" | tail -1)
            echo "${by:-$(basename "$f")} (until $(date -d "@$until" '+%H:%M' 2>/dev/null || echo "$until"))"
            return 0
        fi
        # dead for 10 minutes past its own end (nobody renewed it): only age clears a marker
        [ "$until" -lt $((now - 600)) ] && rm -f "$f" 2>/dev/null || true
    done
    # fail safe: anything but a clear "not running" or "no match" is busy
    st=$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>&1) && rc=0 || rc=$?
    case "$st" in
        false) return 1 ;;
        true) ;;
        *'No such'*) return 1 ;;
        *) echo "docker does not answer about $CONTAINER (rc $rc): ${st:0:120}"; return 0 ;;
    esac
    err=$(docker exec "$CONTAINER" pgrep -fa "$BUSY_PATTERN" 2>&1 >"$ROOT/.busy.out") && rc=0 || rc=$?
    if [ "$rc" = 0 ]; then
        echo "running in $CONTAINER: $(head -1 "$ROOT/.busy.out" | cut -c1-120)"
        return 0
    fi
    if [ "$rc" != 1 ] || [ -n "$err" ]; then
        echo "cannot check the processes in $CONTAINER (docker exec rc $rc${err:+: ${err:0:120}})"
        return 0
    fi
    return 1
}

running_image() { docker inspect -f '{{.Image}}' "$CONTAINER" 2>/dev/null || true; }
label_of() {                    # the org.foundry.release label of an image ('' = none)
    local v
    v=$(docker image inspect -f '{{index .Config.Labels "org.foundry.release"}}' "$1" 2>/dev/null || true)
    case "$v" in '<no value>'|'map[]') v="" ;; esac
    echo "$v"
}
pending() {                     # a built image (SLOT_IMAGE_TAG) the container does not run yet
    local tag want
    [ -f "$ROOT/switch-pending" ] && return 0
    tag="$(envget SLOT_IMAGE_TAG)"
    [ -n "$tag" ] || return 1
    want=$(docker image inspect -f '{{.Id}}' "$IMAGE:$tag" 2>/dev/null || true)
    [ -n "$want" ] && [ "$want" != "$(running_image)" ]
}
compose_dir() {
    local d
    d=$(cat "$ROOT/compose-dir" 2>/dev/null || true)
    [ -n "$d" ] && [ -f "$d/docker-compose.yml" ] || d="$ROOT/image-src/contrib/studio-slot/proxmox"
    echo "$d"
}

# build.log (v0.181.366): log_start before a step that writes to it, log_tail when the step fails.
# So a failure shows that step's own lines, never an older build's, and a log that cannot be
# written is named as the reason instead of the build.
LOG_AT=0
log_start() {                   # log_start new|add <step>   (new: emptied first)
    local f="$ROOT/build.log" err=""
    # root's, from an install as root: the folder is studio's, so studio can put a new one there
    if [ -e "$f" ] && [ ! -w "$f" ]; then rm -f -- "$f" 2>/dev/null || true; fi
    # the system's own reason (a full or read-only disk, a folder at that name)
    if [ "$1" = new ]; then err=$({ : > "$f"; } 2>&1); else err=$({ : >> "$f"; } 2>&1); fi || {
        [ -w "$ROOT" ] || err="$err ($ROOT is not $(id -un)'s to write: run setup-host.sh --repair as root)"
        die "cannot write the log $f, so $2 did not run: ${err##*"$f": }"; }
    LOG_AT=$(stat -c %s -- "$f" 2>/dev/null || echo 0)
}
log_tail() { tail -c "+$((LOG_AT + 1))" "$ROOT/build.log" 2>/dev/null | tail -20 >&2 || true; }

switch() {                      # recreate the container on the built image (compose decides)
    local d tag keep why
    d="$(compose_dir)"
    [ -f "$d/docker-compose.yml" ] || die "no compose file in $d: run foundry-slot update"
    # the slot lock: a gate writes its marker under it, so none starts between this last check and
    # compose up; a gate that wants it now waits until the container is up again
    if [ "$HAVE_FLOCK" = 1 ]; then
        exec 8>>"$ROOT/.slot.lock"
        if ! flock -w 300 8; then say "the slot lock is held: switches at the next idle"; touch "$ROOT/switch-pending"; exit 3; fi
    fi
    if [ "$SWITCH" != now ] && why=$(busy_reason); then
        touch "$ROOT/switch-pending"
        say "$SLOT is busy ($why): will switch at the next idle (foundry-slot-switch.timer, every 10 minutes)"
        exit 3
    fi
    ln -sf "$ROOT/slot.env" "$d/.env"
    log_start add "docker compose up"
    say "switching $CONTAINER to $IMAGE:$(envget SLOT_IMAGE_TAG) (Studio restarts; it stays signed in)"
    printf 'since=%s\n' "$(date +%s)" > "$ROOT/slot-switching"
    if ! (cd "$d" && docker compose up -d) >>"$ROOT/build.log" 2>&1; then
        rm -f "$ROOT/slot-switching"
        log_tail
        die "docker compose up failed (log: $ROOT/build.log)"
    fi
    rm -f "$ROOT/switch-pending" "$ROOT/slot-switching"
    [ "$HAVE_FLOCK" = 1 ] && exec 8>&-
    # the old images: keep the running one and the newest other release (to go back); docker
    # refuses to remove an image a container still uses (another slot on this host)
    tag="$(envget SLOT_IMAGE_TAG)"
    keep=$(docker image ls --format '{{.Tag}}' "$IMAGE" 2>/dev/null | grep '^v[0-9]' | grep -vx "$tag" \
           | sort -V | tail -1 || true)
    for t in $(docker image ls --format '{{.Tag}}' "$IMAGE" 2>/dev/null || true); do
        [ "$t" = "$tag" ] || [ "$t" = "$keep" ] || docker image rm "$IMAGE:$t" >/dev/null 2>&1 || true
    done
    docker image prune -f >/dev/null 2>&1 || true
    say "$CONTAINER runs $IMAGE:$tag"
}

# one update or switch at a time on a slot (the timer and a manual update)
one_at_a_time() {
    [ "$HAVE_FLOCK" = 1 ] || return 0
    exec 7>>"$ROOT/.update.lock"
    if ! flock -n 7; then
        if [ "$CMD" = switch-if-idle ] || [ "$CMD" = reseed ]; then echo "busy: another foundry-slot update or switch runs"; exit 3; fi
        die "another foundry-slot update or switch runs on $SLOT: try again when it ends"
    fi
}

router_version() {
    local url k=-k               # -k: http, or a pinned certificate (its own, self-signed)
    url="$(envget FOUNDRY_URL)"
    [ -n "$url" ] || return 0
    case "$url" in https://*) [ -n "$(envget FOUNDRY_TLS_FINGERPRINT)" ] || k="" ;; esac
    curl -fsS -m 10 $k "${url%/}/health" 2>/dev/null \
        | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' || true
}

game_name() { case "${1,,}" in ''|animaluprising) echo AnimalUprising ;; *) echo "$1" ;; esac; }

# has a user's own workstation key been on this slot (slot-keys.py keeps the mark)?
user_keys() { local u="${ROOT#/}"; [ -e "$ACCESS_DIR/${u//\//_}.had" ]; }

# That user could push any commit as the Foundry this slot runs: the next one starts with the
# release's own files, from the image's checkout. A coordinator's push moves it on from there.
foundry_back() {
    local src="$ROOT/image-src" d="$ROOT/foundry"
    [ -d "$d" ] || return 0
    [ -f "$src/foundry_coordinator/__init__.py" ] || return 1
    find "$d" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} + || return 1
    git -C "$src" archive HEAD | tar -x -C "$d" || return 1
    chmod -R a+rX "$d" || return 1
    if git --git-dir="$ROOT/foundry.git" show-ref -q --verify refs/heads/deploy; then
        git --git-dir="$ROOT/foundry.git" update-ref -d refs/heads/deploy || return 1
    fi
}

reseed() {                      # serve PROJECT_ARG: its mirror, slot.env, the container (idle only)
    local game d cur
    game="${GAME_ARG:-$(game_name "$PROJECT_ARG")}"
    d="$(compose_dir)"
    [ -f "$d/docker-compose.yml" ] || die "no compose file in $d: run foundry-slot update"
    if [ "$HAVE_FLOCK" = 1 ]; then
        exec 8>>"$ROOT/.slot.lock"
        if ! flock -w 300 8; then echo "busy: the slot lock is held"; exit 3; fi
    fi
    if why=$(busy_reason); then
        # a slot a user's own key reached changes users: a process left in the container ends with
        # the container (a gate or a lease has its marker, which still counts)
        case "$SIGNOUT$(user_keys && echo u):$why" in
            "1u:running in $CONTAINER: "*) say "$why: it ends with the sign-out" ;;
            *) echo "busy: $why"; exit 3 ;;
        esac
    fi
    if [ ! -d "$ROOT/$game.git" ]; then
        git init -q --bare -b master "$ROOT/$game.git" 2>/dev/null || git init -q --bare "$ROOT/$game.git" \
            || die "cannot make the game mirror $ROOT/$game.git"
        git -C "$ROOT/$game.git" config receive.shallowUpdate true      # it gets the recent history only (v0.181.379)
        say "made the game mirror $ROOT/$game.git"
    fi
    cur=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$CONTAINER" 2>/dev/null \
          | sed -n 's/^SLOT_PROJECT=//p' | tail -1 || true)
    if [ "$SIGNOUT" = 1 ]; then
        # v0.181.324: a move to another user's project: the old user's Roblox session goes
        # with the Studio sign-in volume (it also holds the Wine prefix and the Studio install,
        # which the entrypoint sets up again on start)
        local vol p
        # never with lanes: the lanes folder holds every project's lane store, and the new
        # owner's desktop and gates would read it (turn lanes off and run setup-host.sh again)
        case ":$(envget COMPOSE_FILE):" in
            *lanes*) die "lanes are on for $SLOT (COMPOSE_FILE names the lanes file): turn its lanes off and run setup-host.sh --repair before it changes users" ;;
        esac
        if docker inspect -f '{{range .Mounts}}{{println .Destination}}{{end}}' "$CONTAINER" 2>/dev/null \
                | grep -q '^/srv/foundry-lanes'; then
            die "lanes are on for $SLOT (its container mounts /srv/foundry-lanes): turn its lanes off and run setup-host.sh --repair before it changes users"
        fi
        # the volume the container really mounts at /home/studio (compose may have named it
        # differently), else the compose project's name for it
        vol=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/home/studio"}}{{.Name}}{{end}}{{end}}' \
              "$CONTAINER" 2>/dev/null || true)
        if [ -z "$vol" ]; then
            # no container: the compose project's studio-home volume by its labels (never a
            # guessed name, which could miss the real one and report a sign-out that did not
            # happen)
            p="$(envget COMPOSE_PROJECT_NAME)"; p="${p:-$(basename "$d")}"; p="${p,,}"
            vol=$(docker volume ls -q --filter "label=com.docker.compose.project=$p" \
                  --filter "label=com.docker.compose.volume=studio-home" 2>/dev/null | head -1)
            if [ -z "$vol" ]; then
                if docker volume ls -q 2>/dev/null | grep -q 'studio-home'; then
                    die "the Studio sign-in volume of $SLOT was not found (no container, and no studio-home volume of compose project $p): remove it by hand, then reseed"
                fi
                say "reseed: no Studio sign-in volume on this host"
            fi
        fi
        log_start add "docker compose down"
        if ! (cd "$d" && docker compose down) >>"$ROOT/build.log" 2>&1; then
            log_tail
            die "docker compose down failed (log: $ROOT/build.log)"
        fi
        if user_keys; then
            foundry_back || die "could not put $ROOT/foundry back to the release of $ROOT/image-src: run setup-host.sh --repair, then reseed"
            say "reseed: Foundry put back to the release's own files"
        fi
        if [ -n "$vol" ]; then
            if docker volume inspect "$vol" >/dev/null 2>&1; then
                docker volume rm "$vol" >/dev/null 2>&1 \
                    || die "could not remove the Studio sign-in volume $vol"
            fi
            ! docker volume inspect "$vol" >/dev/null 2>&1 \
                || die "the Studio sign-in volume $vol is still there: not signed out"
            say "reseed: signed out: removed the Studio sign-in volume $vol"
        else
            say "reseed: signed out: no Studio sign-in volume was left"
        fi
        cur=""
    fi
    if [ "$(envget FOUNDRY_PROJECT)" = "$PROJECT_ARG" ] && [ "$(envget SLOT_GAME)" = "$game" ] \
            && [ "$cur" = "$PROJECT_ARG" ]; then
        say "reseed: $SLOT already serves $PROJECT_ARG ($game)"
        return 0
    fi
    log_start add "docker compose up"
    envset FOUNDRY_PROJECT "$PROJECT_ARG"
    envset SLOT_GAME "$game"
    ln -sf "$ROOT/slot.env" "$d/.env"
    say "reseed: $SLOT now serves $PROJECT_ARG ($game): recreating $CONTAINER (Studio restarts; it stays signed in)"
    printf 'since=%s\n' "$(date +%s)" > "$ROOT/slot-switching"
    if ! (cd "$d" && docker compose up -d) >>"$ROOT/build.log" 2>&1; then
        rm -f "$ROOT/slot-switching"
        log_tail
        die "docker compose up failed (log: $ROOT/build.log)"
    fi
    rm -f "$ROOT/slot-switching"
    say "reseed: ok project=$PROJECT_ARG game=$game"
}

doctor() {                      # one ok/FAIL line per check; returns 1 on any FAIL
    local bad=0 st proj game out line place http uid nonce
    nonce=$(od -An -N6 -tx1 /dev/urandom 2>/dev/null | tr -dc '0-9a-f'); nonce="${nonce:-$$}"
    ok()   { echo "ok $*"; }
    fail() { echo "FAIL $*"; bad=1; }
    st=$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>&1) || true
    if [ "$st" != true ]; then
        fail "container: $CONTAINER is not running (${st:0:120})"
        return 1
    fi
    ok "container: $CONTAINER is running"
    if [ "$ACCOUNT_ONLY" = 0 ]; then
    proj=$(docker exec "$CONTAINER" printenv SLOT_PROJECT 2>/dev/null || true)
    if [ -n "$PROJECT_ARG" ] && [ "$proj" != "$PROJECT_ARG" ]; then
        fail "project: the slot serves '${proj:-none}', not $PROJECT_ARG (foundry-slot reseed)"
    else
        ok "project: ${proj:-not set}"
    fi
    game="$(envget SLOT_GAME)"; game="${game:-$(game_name "$(envget FOUNDRY_PROJECT)")}"
    if [ "$(git --git-dir="$ROOT/$game.git" rev-parse --is-bare-repository 2>/dev/null)" = true ]; then
        if [ -n "$(git --git-dir="$ROOT/$game.git" for-each-ref --count=1 2>/dev/null)" ]; then
            ok "mirror: $ROOT/$game.git"
        else
            fail "mirror: $ROOT/$game.git has no commits yet (the coordinator pushes the game to it)"
        fi
    else
        fail "mirror: no game mirror $ROOT/$game.git"
    fi
    fi
    if ! docker exec "$CONTAINER" pgrep -f '[R]obloxStudioBeta' >/dev/null 2>&1; then
        fail "studio: Studio is not running in $CONTAINER (sign in on the slot desktop, or studio-reopen)"
        return 1
    fi
    ok "studio: running"
    # the Studio MCP: the open place and its HTTP setting (game settings, Security)
    out=$(docker exec -e WAIT_MS=8000 -e STEPS='[["execute_luau",{"code":"return \"DOCTOR-'"$nonce"' place=\" .. tostring(game.PlaceId) .. \" http=\" .. (function() local ok, v = pcall(function() return game:GetService(\"HttpService\").HttpEnabled end) if ok then return tostring(v) end return \"unreadable\" end)() .. \" uid=\" .. (function() local ok, v = pcall(function() return game:GetService(\"StudioService\"):GetUserId() end) if ok then return tostring(v) end return \"x\" end)()"}]]' \
          "$CONTAINER" timeout 180 node /opt/studio-slot/mcp-smoke.js 2>&1 || true)
    # the per-run nonce: printed text that only looks like the answer is not taken (v0.181.324)
    line=$(printf '%s' "$out" | grep -o "DOCTOR-$nonce place=[0-9]* http=[a-z]*\( uid=[0-9x]*\)\?" | tail -1 || true)
    if [ -z "$line" ]; then
        fail "mcp: the Studio MCP did not answer ($(printf '%s' "$out" | tail -1 | cut -c1-160))"
        return 1
    fi
    place=$(printf '%s' "$line" | sed -n 's/.*place=\([0-9]*\).*/\1/p')
    http=$(printf '%s' "$line" | sed -n 's/.*http=\([a-z]*\).*/\1/p')
    ok "mcp: answers (place $place)"
    if [ "$ACCOUNT_ONLY" = 0 ]; then
    if [ -n "$PLACE_ARG" ] && [ "$PLACE_ARG" != 0 ] && [ "$place" != "$PLACE_ARG" ]; then
        fail "place: Studio has place ${place:-none} open, not $PLACE_ARG (the project's TEST place)"
    else
        ok "place: $place"
    fi
    case "$http" in
        true) ok "http: HTTP requests are on" ;;
        false) fail "http: HTTP requests are off in the place (Game Settings, Security)" ;;
        *) fail "http: the Studio MCP cannot read the place's HTTP setting (${http:-no answer})" ;;
    esac
    if [ "$SYNC_ARG" = mcp_push ]; then     # v0.181.329 (plan 11 R1): the slot pushes
        if docker exec "$CONTAINER" pgrep -f '[r]ojo serve' >/dev/null 2>&1; then
            fail "sync: Rojo still serves in the slot, though the project pushes (slot-checkout --sync mcp_push stops it)"
        else
            ok "sync: Rojo stopped (the project pushes its scripts to Studio)"
        fi
        studio_id=$(printf '%s' "${SLOT_ARG:-$CONTAINER}" | tr -cd 'A-Za-z0-9_.-' | cut -c1-64)
        # --push (v0.181.337): the real push (Studio then holds the checkout's scripts), only
        # when every check so far passed and, with --roblox-user, Studio is signed in as that
        # user (never into a wrong place or another user's Studio); a real push that fails is
        # followed by the dry run, which gives the verdict (the first gate pushes then)
        real="$PUSH_REAL" push_note=""
        if [ "$real" = 1 ] && [ "$bad" != 0 ]; then real=0; push_note=" (no real push: a check above failed)"; fi
        if [ "$real" = 1 ] && { [ -z "$PLACE_ARG" ] || [ "$PLACE_ARG" = 0 ] || [ "$place" != "$PLACE_ARG" ]; }; then
            real=0; push_note=" (no real push: the slot has no TEST place id to check the open place against)"
        fi
        if [ "$real" = 1 ] && [ -n "$ROBLOX_ARG" ] \
                && [ "$(printf '%s' "$line" | sed -n 's/.*uid=\([0-9x]*\).*/\1/p')" != "$ROBLOX_ARG" ]; then
            real=0; push_note=" (no real push: Studio is not signed in as the owner)"
        fi
        for pass in 1 2; do
        if [ "$real" = 1 ]; then dry=""; t=600; else dry="--dry-run"; t=240; fi
        # v0.181.367: the gate runner takes this slot's own place for the TEST place (the
        # container's STUDIO_OPEN may still name the one before)
        ids="$IDS_ARG"
        if [ -z "$ids" ] && [ -n "$PLACE_ARG" ] && [ "$PLACE_ARG" != 0 ]; then ids="test_place=$PLACE_ARG"; fi
        out=$(docker exec -e FOUNDRY_GATE_PLACE_IDS="$ids" -e GAME="$game" -e FOUNDRY_STUDIO_ID="$studio_id" -e DRY="$dry" -e T="$t" "$CONTAINER" bash -lc '
            co="${GAME_CHECKOUT:-$HOME/work/$GAME}"
            if [ ! -d "$co/.git" ]; then echo "PUSH-CHECK none"; exit 0; fi
            m=foundry_coordinator.projects.roblox.studio_gate
            cd "$co" && PYTHONPATH=/opt/foundry PYTHONIOENCODING=utf-8 timeout "$T" python3 -m "$m" --repo . --sync mcp_push push $DRY > /tmp/foundry-push-check.txt 2>&1
            rc=$?
            if grep -q "^PUSH BUSY" /tmp/foundry-push-check.txt; then echo "PUSH-CHECK busy"; exit 0; fi
            tail -2 /tmp/foundry-push-check.txt | tr "\n" " "; echo; echo "PUSH-CHECK rc=$rc"' 2>&1 || true)
        res="$(printf '%s' "$out" | grep -o 'PUSH-CHECK [a-z=0-9]*' | tail -1)"
        if [ "$real" = 1 ] && [ "$pass" = 1 ] && [ "$res" != "PUSH-CHECK rc=0" ] \
                && [ "$res" != "PUSH-CHECK none" ] && [ "$res" != "PUSH-CHECK busy" ]; then
            push_note=" (the real push did not finish: $(printf '%s' "$out" | grep -v 'PUSH-CHECK' | tail -1 | cut -c1-160); the first gate pushes)"
            real=0
            continue
        fi
        break
        done
        case "$res" in
            "PUSH-CHECK rc=0") if [ "$real" = 1 ]; then ok "push: the slot's checkout was pushed to Studio (scripts left alone, if any, are in the push's summary)"; else ok "push: a dry-run push from the slot's checkout works$push_note"; fi ;;
            "PUSH-CHECK none") ok "push: no checkout yet (the first gate's checkout makes it)" ;;
            "PUSH-CHECK busy") ok "push: not checked now (a gate holds the slot's Studio)" ;;
            *) fail "push: a ${dry:+dry-run }push from the slot's checkout failed ($(printf '%s' "$out" | grep -v 'PUSH-CHECK' | tail -1 | cut -c1-200))$push_note" ;;
        esac
    fi
    fi
    if [ -n "$ROBLOX_ARG" ]; then           # v0.181.324: the project owner's Roblox account
        uid=$(printf '%s' "$line" | sed -n 's/.*uid=\([0-9x]*\).*/\1/p')
        case "$uid" in
            "$ROBLOX_ARG") ok "account: Studio is signed in as Roblox user $uid" ;;
            ''|x) fail "account: Studio cannot say which Roblox account is signed in (needs sign-in)" ;;
            0) fail "account: nobody is signed in to Roblox in Studio (needs sign-in on the slot desktop)" ;;
            *) fail "account: Studio is signed in as Roblox user $uid, not $ROBLOX_ARG (needs sign-in on the slot desktop)" ;;
        esac
    fi
    return $bad
}

case "$CMD" in
reseed)
    one_at_a_time
    reseed
    exit 0 ;;
doctor)
    if doctor; then exit 0; fi
    exit 1 ;;
idle)
    if why=$(busy_reason); then echo "busy: $why"; exit 1; fi
    echo "idle"; exit 0 ;;
status)
    img="$(running_image)"
    if [ -n "$img" ]; then
        rel="$(label_of "$img")"
        if [ -n "$rel" ]; then rel="v$rel"; else rel="without a release label (built before v0.181.300)"; fi
        echo "$SLOT ($CONTAINER): image $rel, built $(docker image inspect -f '{{.Created}}' "$img" 2>/dev/null | cut -c1-19)"
    else
        echo "$SLOT ($CONTAINER): no container"
    fi
    if pending; then echo "built and waiting for the next idle: $IMAGE:$(envget SLOT_IMAGE_TAG)"; fi
    if why=$(busy_reason); then echo "busy: $why"; else echo "idle"; fi
    exit 0 ;;
switch-if-idle)
    one_at_a_time
    if ! pending; then say "nothing to switch"; exit 0; fi
    if why=$(busy_reason); then say "busy ($why): switches at the next idle"; exit 3; fi
    switch
    exit 0 ;;
esac

# ---- where a release comes from (phase 8 R5b): the router's release source list. setup-host.sh
# reads it in its enrolment answer (and passes --source here); an update by itself asks the router.
# the release key (v0.181.365), as in setup-host.sh; never taken from the environment
RELEASE_SIGNERS='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIERk8LVDH+fvBkYNt88uG1WJ9ZsQt5TZmqnfEM69L84V foundry-release'
SIGS_FROM='0.181.365'
read_sources() {                # the list as JSON; anything wrong: nothing, and a note
    URL="$(envget FOUNDRY_URL)" FP="$(envget FOUNDRY_TLS_FINGERPRINT)" KEYFILE="$ROOT/slot-key/slot-key.txt" \
        python3 - <<'PY'
import hashlib, http.client, json, os, re, ssl, sys, urllib.parse
def note(text):
    print("   ! " + text, file=sys.stderr)
def away(why):
    note(f"the router's release source list could not be read ({why}): only GitHub is used")
    raise SystemExit(0)
url = os.environ["URL"]
try:                            # the slot's own key (mode 600, the studio user's): the router
    with open(os.environ["KEYFILE"], encoding="latin-1") as f:      # then adds the read account
        key = f.read().strip()
except OSError:
    key = ""
if not re.fullmatch(r"[\x21-\x7e]+", key):
    key = ""
ctx = ssl.create_default_context()
pin = os.environ["FP"].replace(":", "").strip().upper()
if pin:                         # else the normal check: chain, name, dates
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # compared below instead
try:
    u = urllib.parse.urlsplit(url)
    c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=20, context=ctx)
    c.connect()
    got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
    if pin and got != pin:
        # no key is sent and nothing it says counts; GitHub needs no router (as before this list)
        note(f"!!! the router at {url} showed a certificate (SHA-256 {got}) that is not "
             "FOUNDRY_TLS_FINGERPRINT in slot.env: only GitHub is used. Was the certificate made "
             "again? Compare it on Access -> Secrets -> Transport, then run setup-host.sh --repair "
             "with --fingerprint")
        raise SystemExit(0)
    c.request("GET", "/v1/foundry/release-source", headers={
        "Accept": "application/json", "User-Agent": "foundry-slot/1",
        **({"Authorization": "Bearer " + key} if key else {})})
    r = c.getresponse()
    raw = r.read(1 << 20)
except OSError as e:
    away(e)
except (http.client.HTTPException, ValueError) as e:
    away(type(e).__name__)
if r.status == 404:             # an older router has no list
    raise SystemExit(0)
if r.status != 200:
    away(f"HTTP {r.status}")
try:
    doc = json.loads(raw)
    rows = doc["sources"]
    asks = any(isinstance(e, dict) and e.get("read_account") == "key_needed" for e in rows)
except (ValueError, RecursionError, KeyError, TypeError):
    away("not a list")
if asks:
    note("the router gave no read account for the LAN copy: "
         + ("it does not know this slot's key" if key else "this account cannot read the slot's key")
         + " (setup-host.sh --repair)")
print(json.dumps(doc))
PY
}
release_source() {              # FROM = the folder the block made and checked, else $REPO as before
    local rc=0 trusted=no list=""
    FROM="$REPO"
    # a fork or a mirror (FOUNDRY_REPO now or in slot.env) wins; GitHub's default kept there does not
    if [ -n "${FOUNDRY_REPO:-}" ] || [ "$REPO" != "$DEFAULT_REPO" ]; then return 0; fi
    if ! command -v python3 >/dev/null 2>&1; then
        [ -z "$RELEASE_SIGNERS" ] || die "cannot check $TAG's signature: there is no python3 here: stopped, nothing changed"
        return 0
    fi
    case "$(envget FOUNDRY_URL)" in https://*)
        list=$(read_sources) || list=""     # nothing when the certificate fails its check
        [ -z "$list" ] || trusted=yes ;;
    esac
    RELDIR=$(mktemp -d) || die "cannot make a temp folder for $TAG"
    trap 'rm -rf "$RELDIR"' EXIT
    cat > "$RELDIR/release-fetch.py" <<'RELEASE_FETCH'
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
    # the list goes through a pipe: it can hold the read-only account's token
    printf '%s' "$list" | RELEASE_SIGNERS="$RELEASE_SIGNERS" SIGS_FROM="$SIGS_FROM" SSH_KEYGEN="" \
        python3 "$RELDIR/release-fetch.py" "$VERSION" "$RELDIR/release.git" "$trusted" || rc=$?
    list=""
    case "$rc" in
        0) FROM="$RELDIR/release.git" ;;
        10) ;;                  # GitHub only and no release key: as without a list
        *) exit 1 ;;
    esac
}

# ---- update
one_at_a_time
[ -n "$VERSION" ] || VERSION="$(router_version)"
[ -n "$VERSION" ] || die "cannot read the router's release (FOUNDRY_URL in $ROOT/slot.env): give --version X.Y.Z"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "the router's release '$VERSION' is not X.Y.Z"
TAG="v$VERSION"
if [ "$MIN_FREE" -gt 0 ]; then
    FREE=$(df -Pk "$ROOT" 2>/dev/null | awk 'NR==2 {print int($4 / 1048576)}')
    if [ "${FREE:-0}" -lt "$MIN_FREE" ]; then
        die "only ${FREE:-0} GB free on $ROOT's disk, under $MIN_FREE GB: free space first (slot-keep save-dirty / sparse / repack on the workstation), or --min-free-gb <n>"
    fi
fi
if [ -n "$SOURCE" ]; then
    SRC="$SOURCE"
else
    # the image's own checkout: at the release, never moved by the coordinator
    SRC="$ROOT/image-src"
    release_source
    [ -d "$SRC/.git" ] || git init -q "$SRC"
    git -C "$SRC" fetch -q --depth 1 "$FROM" "+refs/tags/$TAG:refs/tags/$TAG" \
        || die "cannot download Foundry $TAG from $REPO"
    git -C "$SRC" -c advice.detachedHead=false checkout -q --force "$TAG"
    rm -rf "${RELDIR:-}"
fi
[ -f "$SRC/contrib/studio-slot/Dockerfile" ] || die "$SRC has no contrib/studio-slot/Dockerfile"
if [ "$REBUILD" = 0 ] && [ "$(label_of "$IMAGE:$TAG")" = "$VERSION" ]; then
    say "$IMAGE:$TAG is already built"
else
    say "building $IMAGE:$TAG (minutes when only Foundry's files changed, 20-40 the first time; log: $ROOT/build.log)"
    log_start new "docker build"
    if ! docker build -t "$IMAGE:$TAG" --build-arg "FOUNDRY_RELEASE=$VERSION" \
            "$SRC/contrib/studio-slot" >"$ROOT/build.log" 2>&1; then
        log_tail
        die "the build failed (full log: $ROOT/build.log)"
    fi
    say "built $IMAGE:$TAG"
fi
envset SLOT_IMAGE_TAG "$TAG"
envset SLOT_IMAGE_RELEASE "$VERSION"
printf '%s\n' "$SRC/contrib/studio-slot/proxmox" > "$ROOT/compose-dir"
ln -sf "$ROOT/slot.env" "$SRC/contrib/studio-slot/proxmox/.env"
if [ "$SWITCH" = never ]; then
    touch "$ROOT/switch-pending"
    say "not switched (--no-switch): foundry-slot-switch.timer switches it at the next idle"
    exit 3
fi
if [ "$SWITCH" = now ] && why=$(busy_reason); then say "switching although busy ($why): --switch-now"; fi
switch
exit 0
