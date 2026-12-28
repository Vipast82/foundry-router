#!/bin/bash
# What takes the room on the router's machine (v0.181.414, docs/STORAGE.md), for the router's Storage page.
#
# The router runs in Docker and sees neither Docker nor the other containers. This script does it on the
# router's own machine, once a day. It measures, and it lists the pictures that Meridian's sessions left in
# that container's /tmp. Those it removes only while that is on, on the router's page (Logs -> Storage; off as
# delivered): plain files older than the days set there, in /tmp/claude-1000/-app/<session>/images and nowhere
# else. It deletes nothing else.
#
#   bash install/router-storage.sh setup      check what is needed, install the daily look, measure once now
#   bash install/router-storage.sh now        measure now and tell the router
#   bash install/router-storage.sh status     is it installed, when did it run, what did it say
#   bash install/router-storage.sh remove     take all of it away again
#
# Options: --container NAME   the router's container (default foundry-router)
#          --meridian NAME    Meridian's container (default meridian); --no-meridian: there is none here
#
# Run it as root in the router's folder. The figures go to the router through `docker exec`, as the router's
# own user: this script opens no file in the router's data folder. What cannot be measured is said, never 0.
set -euo pipefail
unset DOCKER_HOST DOCKER_CONTEXT                # this machine's Docker

ROOT=""                                         # (tests put a folder here)
NAME=foundry-router-storage
LIBDIR="$ROOT/usr/local/lib/$NAME"
LIB="$LIBDIR/router-storage.sh"
SERVICE="$ROOT/etc/systemd/system/$NAME.service"
TIMER="$ROOT/etc/systemd/system/$NAME.timer"
STAMP="$ROOT/var/lib/systemd/timers/stamp-$NAME.timer"
OWED="$LIBDIR/removed"                          # what was removed and the router has not heard yet: files, bytes
HELPER=2                                        # what it can do, for the router's page
MOST=3600                                       # seconds that one measurement may take
T=$'\t'

C="" ; M="" ; NO_M=0 ; CMD="${1:-help}" ; [ $# = 0 ] || shift
while [ $# -gt 0 ]; do
    case "$1" in
        --container) C="${2:?--container needs a name}"; shift 2 ;;
        --meridian) M="${2:?--meridian needs a name}"; shift 2 ;;
        --no-meridian) NO_M=1; shift ;;
        *) echo "unknown option: $1 (see: router-storage.sh help)" >&2; exit 2 ;;
    esac
done
if [ -f "$SERVICE" ]; then                      # the names that setup was given stay, until others are given
    was=$(sed -n 's/^ExecStart=.* now //p' "$SERVICE" | head -n 1)
    C="${C:-$(sed -n 's/.*--container \([^ ]*\).*/\1/p' <<< "$was")}"
    M="${M:-$(sed -n 's/.*--meridian \([^ ]*\).*/\1/p' <<< "$was")}"
fi
C="${C:-foundry-router}" ; M="${M:-meridian}"
for n in "$C" "$M"; do
    [[ "$n" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$ ]] || { echo "not a container's name: $n" >&2; exit 2; }
done
[ "$NO_M" = 0 ] || M=""

ok() { echo "✓ $*"; }
warn() { echo "! $*" >&2; }
die() { echo "✗ $*" >&2; exit 1; }
tm() { local s="$1"; shift; timeout -k 30 "$s" "$@"; }

# ---- measuring
OUT="" ; ERR="" ; W=""
line() { local IFS="$T"; printf '%s\n' "$*" >> "$OUT"; }
clean() { printf '%s' "$1" | tr '\t\r\n' '   ' | tr -d '\000-\037\177' | cut -c1-160; }
cannot() { line error "$(clean "$1")" "$2"; warn "could not measure: $1: $2"; }
failed() {                                      # failed WHAT RC: with what the command itself said
    local why; why=$(clean "$(tail -n 1 "$ERR" 2>/dev/null || true)")
    if [ "$2" = 124 ] || [ "$2" = 137 ]; then why="it took longer than $((MOST / 60)) minutes"
    elif [ "$2" = 0 ]; then why="the command answered nothing that is a size${why:+: $why}"; fi
    cannot "$1" "${why:-the command ended with $2}"
}
kb() {                                          # kb KIND CONTAINER PATH command...: one `du -sk` and its answer
    local kind="$1" who="$2" at="$3" rc=0 got; shift 3
    tm "$MOST" "$@" > "$W/du" 2> "$ERR" || rc=$?
    got=$(awk 'END {print $1}' "$W/du")
    # 1 = it could not read a part. A file that has just gone is none; anything else means that the number
    # is not the whole, so it is no answer
    if [ "$rc" = 1 ] && [ -s "$ERR" ] && ! grep -qv 'No such file or directory' "$ERR"; then rc=0; fi
    if [ "$rc" = 0 ] && [[ "$got" =~ ^[0-9]+$ ]]; then line "$kind" "$who" "$(clean "$at")" "$got"
    else failed "Container $who: $at" "$rc"; fi
}
disk() {                                        # disk WHAT PATH
    local rc=0 a
    tm 60 df -Pk "$2" > "$W/df" 2> "$ERR" || rc=$?
    a=$(awk 'NR == 2 && $2 ~ /^[0-9]+$/ && $4 ~ /^[0-9]+$/ {print $2 "\t" $4}' "$W/df")
    if [ "$rc" = 0 ] && [ -n "$a" ]; then line disk "$1" "$(clean "$2")" "${a%%"$T"*}" "${a##*"$T"}"
    else failed "The disk of $2" "$rc"; fi
}
table() {                                       # table KIND WHAT command...: lines of a name and a size
    local kind="$1" what="$2" rc=0 a b; shift 2
    tm "$MOST" "$@" > "$W/table" 2> "$ERR" || rc=$?
    if [ "$rc" = 0 ] && grep -q "$T" "$W/table"; then
        while IFS="$T" read -r a b; do [ -z "$a" ] || line "$kind" "$(clean "$a")" "$(clean "$b")"; done < "$W/table"
    else failed "$what" "$rc"; fi
}
measure() {
    local a at root
    disk root "$ROOT/"
    root=$(tm 60 docker info -f '{{.DockerRootDir}}' 2> "$ERR" || true)
    if [ -n "$root" ]; then disk docker "$root"; else failed "Docker's folder" 1; fi
    table docker "Docker's images, volumes and build cache" docker system df --format "{{.Type}}$T{{.Size}}"
    table container "What the containers wrote" docker ps -a --size --format "{{.Names}}$T{{.Size}}"
    [ -n "$M" ] || return 0
    a=$(tm 60 docker inspect -f '{{.State.Running}}' "$M" 2> "$ERR" || true)
    if [ -z "$a" ]; then failed "Container $M" 1; return 0; fi
    # its folders outside (login, saved conversations), measured where they lie
    tm 60 docker inspect -f "{{range .Mounts}}{{.Source}}$T{{.Destination}}{{println}}{{end}}" "$M" > "$W/mounts" 2> "$ERR" \
        || failed "The folders of container $M" 1
    while IFS="$T" read -r root at; do
        [ -n "$root" ] && [ -n "$at" ] || continue
        if [ -d "$root" ]; then kb folder "$M" "$at" du -sk -- "$root/"      # (with the / also when it is a link)
        else [ -f "$root" ] || cannot "Container $M: $at" "its folder is not there"; fi
    done < "$W/mounts"
    # what it keeps in /tmp: asked inside it, as its own user, with the plainest form of du there is
    if [ "$a" = true ]; then kb inside "$M" /tmp docker exec "$M" du -sk /tmp/
    else cannot "Container $M: /tmp" "the container is not running"; fi
}
# The old pictures of Meridian's sessions. This text runs in ITS container, as that container's own user, with
# what a small image has (sh, find, stat, rm). It goes into each folder and works from there, follows no link,
# and touches plain files only. $1 = list or clean, $2 = days.
# shellcheck disable=SC2016
PICTURES='
top=/tmp/claude-1000/-app
case "$1" in list|clean) ;; *) echo "bad question" >&2; exit 3 ;; esac
case "$2" in ""|0*|*[!0-9]*) echo "bad number of days" >&2; exit 3 ;; esac
for d in /tmp /tmp/claude-1000 "$top"; do
    if [ -L "$d" ]; then echo "$d is a link" >&2; exit 4; fi
    [ -d "$d" ] || { echo none; exit 0; }
done
echo ok
bad=0
for s in "$top"/*/; do
    s=${s%/}; i=$s/images; n=${s##*/}
    case "$n" in "*"|""|*[!A-Za-z0-9._-]*) continue ;; esac
    if [ -L "$s" ] || [ -L "$i" ]; then echo "link $n"; continue; fi
    [ -d "$i" ] || continue
    (
        cd "$i" || exit 5
        [ "$(pwd -P)" = "$i" ] || { echo "$i is not where it says" >&2; exit 5; }
        echo "session $n"
        if [ "$1" = clean ]; then
            find . -type f -mtime "+$(($2 - 1))" -exec stat -c "file %s %Y" {} \; -exec rm -f {} \; -exec echo gone \; || exit 5
        else find . -type f -mtime "+$(($2 - 1))" -exec stat -c "file %s %Y" {} \; || exit 5; fi
    ) || bad=5
done
exit $bad
'
pictures() {                                    # pictures list|clean DAYS -> $W/pics; 0 when it is a whole answer
    local rc=0
    tm "$MOST" docker exec "$M" sh -c "$PICTURES" pictures "$1" "$2" > "$W/pics" 2> "$ERR" || rc=$?
    # a file that has just gone is none; anything else it says is an error, also when it carried on
    if [ "$rc" != 0 ] || { [ -s "$ERR" ] && grep -qv 'No such file or directory' "$ERR"; }; then
        [ "$rc" != 0 ] || rc=1
        failed "Container $M: old pictures" "$rc"; return 1
    fi
    if [ "$(head -n 1 "$W/pics")" != ok ] && [ "$(head -n 1 "$W/pics")" != none ]; then
        cannot "Container $M: old pictures" "the container gave no answer that can be read"; return 1; fi
}
sum() {                                         # from $W/pics: session, files, bytes, oldest (a time)
    awk '$1 == "session" && NF == 2 {if (s != "" && n) print s, n, b, o; s = $2; n = b = 0; o = 0}
         $1 == "file" && NF == 3 && $2 ~ /^[0-9]+$/ && $3 ~ /^[0-9]+$/ {n++; b += $2; if (!o || $3 < o) o = $3}
         END {if (s != "" && n) print s, n, b, o}' OFMT='%.0f' CONVFMT='%.0f' "$W/pics"
}
owe() { [ ! -d "$LIBDIR" ] || printf '%s %s\n' "$GONE" "$GONEB" > "$OWED" || true; }
clean_up() {
    local want on days a b c d n=0 size=0
    [ -n "$M" ] || return 0
    # on or off, and a number of days: nothing else can be asked from there
    want=$(tm 60 docker exec "$C" python -m foundry_router.host_box wanted 2> "$ERR") || want=""
    if ! [[ "$want" =~ ^pictures\ (on|off)\ ([1-9][0-9]{0,2})$ ]]; then
        cannot "Container $M: old pictures" "the router did not say whether they may go: $(clean "${want:-$(tail -n 1 "$ERR")}")"; return 0; fi
    on="${BASH_REMATCH[1]}"; days="${BASH_REMATCH[2]}"
    line pictures "$on" "$days"
    a=$(tm 60 docker inspect -f '{{.State.Running}}' "$M" 2> "$ERR") || { failed "Container $M: old pictures" 1; return 0; }
    [ "$a" = true ] || { cannot "Container $M: old pictures" "the container is not running"; return 0; }
    pictures list "$days" || return 0
    sum > "$W/before"
    while read -r a; do [ -z "$a" ] || line picturelink "$M" "$(clean "$a")"; done < <(sed -n 's/^link //p' "$W/pics")
    if [ "$on" = on ] && [ -s "$W/before" ]; then
        pictures clean "$days" || true          # (what it could not remove is in the next list, and is said)
        # what went, counted one by one: said also when the look after it fails
        read -r n size < <(awk '$1 == "file" && $2 ~ /^[0-9]+$/ {s = $2} $1 == "gone" {n++; b += s} END {printf "%d %.0f\n", n, b}' "$W/pics")
        TRIED=1; GONE=$((GONE + n)); GONEB=$((GONEB + size)); owe
        ok "removed $n old pictures of $M ($((size / 1000000)) MB)"
        pictures list "$days" || return 0
        sum > "$W/before"
    fi
    sort -k3,3nr "$W/before" | sed -n '1,40p' > "$W/rows"
    while read -r a b c d; do line picture "$M" "$a" "$b" "$c" "$d"; done < "$W/rows"
    line picturesum "$M" "$(awk '{n++; f += $2; b += $3} END {printf "%d\t%d\t%.0f", n, f, b}' "$W/before")"
}
now() {
    W=$(mktemp -d); trap 'rm -rf -- "${W:?}"' EXIT
    ulimit -f 20480 2>/dev/null || true         # whatever a container answers, no file here gets large
    OUT="$W/report" ; ERR="$W/err" ; : > "$OUT"; : > "$ERR"
    line version "$HELPER"; line at "$(date +%s)"
    # a removal is told until the router has it, also when this run or the router was cut off in between
    TRIED=0; GONE=0; GONEB=0
    if [ -f "$OWED" ] && [[ "$(head -c 60 "$OWED")" =~ ^([0-9]{1,9})\ ([0-9]{1,15})$ ]]; then
        GONE=$((10#${BASH_REMATCH[1]})); GONEB=$((10#${BASH_REMATCH[2]})); fi
    clean_up                                    # first: the sizes are those after it
    [ "$TRIED$GONE" = 00 ] || line cleaned "${M:-meridian}" "$GONE" "$GONEB"
    measure
    line done
    tm 120 docker exec -i "$C" python -m foundry_router.host_box put < "$OUT" 2> "$ERR" \
        || die "the router did not take the figures: $(clean "$(tail -n 1 "$ERR")")"
    rm -f -- "${OWED:?}"
    ok "measured, and the router has the figures ($(grep -c "^error$T" "$OUT" || true) could not be measured)"
}

# ---- setting up
need() {                                        # everything that is missing, at once; nothing is changed
    local miss=()
    [ "$(id -u)" = 0 ] || miss+=("it has to run as root (you are $(id -un 2>/dev/null || id -u))")
    if [ "${1:-}" = timer ]; then
        command -v systemctl >/dev/null 2>&1 && [ -d "$ROOT/run/systemd/system" ] \
            || miss+=("systemd is not running here; it starts the daily look")
    fi
    if ! command -v docker >/dev/null 2>&1; then miss+=("docker is not installed here: is this the router's machine?")
    elif ! tm 60 docker info >/dev/null 2>&1; then miss+=("Docker does not answer here (docker info)")
    elif ! tm 60 docker inspect "$C" >/dev/null 2>&1; then miss+=("there is no container named $C (--container NAME, when it has another name)")
    elif [ "$(tm 60 docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null)" != true ]; then miss+=("the router's container $C is not running")
    elif ! [[ "$(tm 60 docker exec "$C" python -m foundry_router.host_box check 2>/dev/null)" =~ ^([2-9]|[1-9][0-9]+)$ ]]; then
        miss+=("the router in $C is older than v0.181.414: update it first"); fi
    [ "${#miss[@]}" = 0 ] || { printf '✗ missing: %s\n' "${miss[@]}" >&2; echo "Nothing was changed." >&2; exit 1; }
}
put_file() {                                    # put_file FILE MODE < text: 0 when that changed something
    local new="${1:?}.new"
    { cat > "$new" && chmod "$2" "$new"; } || { rm -f -- "${new:?}"; die "$1 could not be written: is the disk full?"; }
    if [ -f "$1" ] && ! [ -L "$1" ] && cmp -s -- "$new" "$1"; then rm -f -- "${new:?}"; return 1; fi
    mv -f -- "$new" "$1" || die "$1 could not be written"
}
setup() {
    local self args changed=0
    need timer
    if [ -n "$M" ] && ! tm 60 docker inspect "$M" >/dev/null 2>&1; then
        warn "there is no container named $M here: Meridian is left out (--meridian NAME, when it has another name)"; M=""
    fi
    self=$(realpath -- "$0")
    args="--container $C"; if [ -n "$M" ]; then args="$args --meridian $M"; else args="$args --no-meridian"; fi
    install -d -m 755 "$LIBDIR"
    [ "$self" = "$(realpath -m -- "$LIB")" ] || { ! put_file "$LIB" 755 < "$self" || changed=1; }
    ! put_file "$SERVICE" 644 <<EOU || changed=1
[Unit]
Description=Foundry router: what takes the room on this machine
After=docker.service
StartLimitIntervalSec=20h
StartLimitBurst=4

[Service]
Type=oneshot
ExecStart=/bin/bash $LIB now $args
Nice=19
IOSchedulingClass=idle
TimeoutStartSec=6h
Restart=on-failure
RestartSec=30min
UMask=0077
EOU
    ! put_file "$TIMER" 644 <<EOU || changed=1
[Unit]
Description=Foundry router: once a day, what takes the room on this machine

[Timer]
OnCalendar=*-*-* 04:40:00
RandomizedDelaySec=10min
Persistent=true

[Install]
WantedBy=timers.target
EOU
    if [ "$changed" = 1 ]; then systemctl daemon-reload; ok "installed: once a day, at about 04:40"
    else ok "it was already installed like this"; fi
    systemctl enable -q --now "$NAME.timer"
    echo "Measuring once now; with many containers this takes some minutes."
    now
    ok "ready: the router's page shows it under Logs -> Storage"
}

case "$CMD" in
    setup) setup ;;
    now) need; now ;;
    status)
        if [ -f "$TIMER" ]; then
            ok "installed ($LIB)"
            systemctl list-timers --no-pager "$NAME.timer" 2>/dev/null | head -n 2 || true
            systemctl status --no-pager -n 12 "$NAME.service" 2>/dev/null || true
        else echo "not installed: bash install/router-storage.sh setup"; fi ;;
    remove)
        [ "$(id -u)" = 0 ] || die "it has to run as root"
        systemctl disable -q --now "$NAME.timer" 2>/dev/null || true
        systemctl stop "$NAME.service" 2>/dev/null || true
        rm -f -- "${TIMER:?}" "${SERVICE:?}" "${LIB:?}" "${STAMP:?}" "${TIMER:?}.new" "${SERVICE:?}.new" "${LIB:?}.new" "${OWED:?}"
        [ ! -d "$LIBDIR" ] || rmdir -- "$LIBDIR" || warn "$LIBDIR holds something that is not of this script; it stays"
        systemctl daemon-reload 2>/dev/null || true
        if tm 60 docker exec "$C" python -m foundry_router.host_box gone >/dev/null 2>&1; then
            ok "all of it is gone, and the router's page says \"not set up yet\" again"
        else warn "it is gone from this machine, but the router ($C) could not be told: its page shows the last figures as old"; fi ;;
    help|-h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//' ;;
    *) echo "unknown command: $CMD (see: router-storage.sh help)" >&2; exit 2 ;;
esac
