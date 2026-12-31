#!/bin/bash
# The Foundry router's update helper (v0.181.404, docs/ROUTER_UPDATE.md).
#
# The router runs in Docker and cannot replace itself. This script does it on the router's own
# machine. `setup` installs it once as a service. From then on "Update now" on the router's page
# leaves a request, and the service does the work and writes back how it goes.
#
#   bash install/router-update.sh setup      install the service (run it in the router's folder)
#   bash install/router-update.sh now        update now, from this machine (no service needed)
#   bash install/router-update.sh status     what it found here, and the last update
#   bash install/router-update.sh back       after "a person has to look": try the way back again
#   bash install/router-update.sh clear      the router runs again: allow updates again
#   bash install/router-update.sh remove     take the service away (the router stays as it is)
#
# Options: --container NAME   the router's container (default foundry-router)
#          now X.Y.Z          that release instead of the newest one
#          now --no-copy      without a copy of the databases (when there is no room for one)
#          --yes              do not ask
#
# What the router may ask for is a version number and nothing else. The helper takes only a release
# that is newer and signed by the release key, builds it beside the running one from exactly the
# signed commit, tries it, and only then stops the router, copies its databases and settings, and
# starts the new version. One that does not come back is replaced by the version before, with the
# databases as they were. It never opens a file in the router's data or settings folder itself: a
# container without network does that, as the user the router runs as (foundry_router/update_copy.py).
set -euo pipefail
unset FOUNDRY_ALLOW_UNVERIFIED FOUNDRY_REPO     # there is no way around the signature here
unset DOCKER_HOST DOCKER_CONTEXT                # this machine's Docker, for every command alike

ROOT=""                                         # (tests put a folder here)
ST="$ROOT/var/lib/foundry-router-update"        # root's alone: the steps, the copy, the releases
LIB="$ROOT/usr/local/lib/foundry-router-update/router-update.sh"
UNIT="$ROOT/etc/systemd/system/foundry-router-update.service"
REPO=https://github.com/Vipast82/foundry-router.git
HELPER=1                                        # what it can do, for the router's page
SPARE_KB=4194304                                # Docker's disk: room for the image and its build
WAIT_TRIES=900 ; WAIT_S=1800 ; SETTLE_S=60      # 30 minutes, as long as it runs without a crash
FRESH_S=21600                                   # an older copy is put back only when a person says so

C="" ; YES=0 ; COPY=1 ; ASKED="" ; CMD="${1:-help}" ; [ $# = 0 ] || shift
while [ $# -gt 0 ]; do
    case "$1" in
        --container) C="$2"; shift 2 ;;
        --no-copy) COPY=0; shift ;;
        --yes|-y) YES=1; shift ;;
        [0-9]*|v[0-9]*) ASKED="${1#v}"; shift ;;
        *) echo "unknown option: $1 (see: router-update.sh help)" >&2; exit 2 ;;
    esac
done
[ -n "$C" ] || C=$(sed -n 's/^C=//p' "$ST/conf" 2>/dev/null | head -1 || true)      # as `setup` noted it
C="${C:-foundry-router}"
[[ "$C" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$ ]] || { echo "not a container name: $C" >&2; exit 2; }

say()  { printf '   %s\n' "$*"; }
ok()   { printf '   ✓ %s\n' "$*"; }
warn() { printf '   ! %s\n' "$*"; }
die()  { printf '✗ %s\n' "$*" >&2; [ ! -d "$ST" ] || printf '%s' "$*" > "$ST/why"; exit 1; }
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

newer() {                                       # newer A B: is A a later version than B?
    local a b i
    [[ "$1" =~ ^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$ && "$2" =~ ^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$ ]] || return 1
    IFS=. read -r -a a <<< "$1"; IFS=. read -r -a b <<< "$2"
    for i in 0 1 2; do
        [ "$((10#${a[$i]}))" -eq "$((10#${b[$i]}))" ] || { [ "$((10#${a[$i]}))" -gt "$((10#${b[$i]}))" ]; return; }
    done
    return 1
}

# ---- what is installed here
# Ctrl-C reaches the commands of an update (FRONT, set in one_update) and none of the way back: Docker's
# programs and git listen for it themselves, also where this script ignores it, so they get a group of their own.
FRONT=""
docker() { timeout $FRONT -k 30 900 docker "$@"; }
insp() { docker inspect -f "$1" "$C" 2>/dev/null; }
label() { insp "{{index .Config.Labels \"com.docker.compose.$1\"}}"; }
mount_of() { insp "{{range .Mounts}}{{if eq .Destination \"$1\"}}type={{.Type}},source={{if eq .Type \"volume\"}}{{.Name}}{{else}}{{.Source}}{{end}}{{end}}{{end}}"; }
clean_env() { env -i PATH="$PATH" HOME="$1" LC_ALL=C GIT_TERMINAL_PROMPT=0 ${https_proxy:+https_proxy="$https_proxy"} ${HTTPS_PROXY:+HTTPS_PROXY="$HTTPS_PROXY"} "${@:2}"; }
g() (                                           # git in the router's checkout, as its owner; no hooks
    as=(); umask 022                            # (the service's own umask is not for the checkout's files)
    [ "$OUID" = "$(id -u)" ] || as=(setpriv --reuid="$OUID" --regid="$OGID" --clear-groups)
    clean_env "$OHOME" timeout $FRONT -k 30 3600 ${as[@]+"${as[@]}"} git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c gc.auto=0 \
        -c maintenance.auto=false -c advice.detachedHead=false -c safe.directory="$APP" -C "$APP" "$@"
)
rg() { clean_env "$ST" GIT_CONFIG_NOSYSTEM=1 git -C "$ST/git" "$@"; }       # root's own copy of the releases
dc() {                                          # compose, with the files and the project the router runs with
    ( cd "$WD" && clean_env "${HOME:-/root}" timeout $FRONT -k 30 900 docker compose --project-directory "$WD" -p "$PROJ" "${CFILES[@]}" "$@" )
}
find_router() {                                 # everything comes from the running (or stopped) container
    local f files envs over
    docker inspect "$C" >/dev/null 2>&1 || die "there is no container named $C here (--container NAME, when it has another name)"
    WD=$(label project.working_dir); PROJ=$(label project); SVC=$(label service)
    files=$(label project.config_files); envs=$(label project.environment_file)
    [ -n "$WD" ] && [ -n "$PROJ" ] && [ -n "$SVC" ] && [ -n "$files" ] && [ -d "$WD" ] \
        || die "$C was not started with docker compose from a folder on this machine: update it the way it was installed"
    CFILES=(); FILES_AT=()
    while IFS= read -r f; do [ -z "$f" ] || { CFILES+=(-f "$f"); FILES_AT+=("$f"); }; done <<< "${files//,/$'\n'}"
    # an override that was put beside the file since the container was made, by compose's own rule
    case "$files" in "$WD"/compose.yml|"$WD"/compose.yaml|"$WD"/docker-compose.yml|"$WD"/docker-compose.yaml)
        for over in compose.override.yml compose.override.yaml docker-compose.override.yml docker-compose.override.yaml; do
            [ ! -f "$WD/$over" ] || { CFILES+=(-f "$WD/$over"); FILES_AT+=("$WD/$over"); break; }
        done ;;
    esac
    while IFS= read -r f; do [ -z "$f" ] || { CFILES+=(--env-file "$f"); FILES_AT+=("$f"); }; done <<< "${envs//,/$'\n'}"
    IMG_REF=$(insp '{{.Config.Image}}'); IMG_ID=$(insp '{{.Image}}'); CUSER=$(insp '{{.Config.User}}')
    case "$IMG_REF" in ''|sha256:*|*@*) die "$C runs an image without a name of its own ($IMG_REF)" ;; esac
    BASE="${IMG_REF%:*}"; [[ "$IMG_REF" == *:* && "${IMG_REF##*:}" != */* ]] || BASE="$IMG_REF"
    M_DATA=$(mount_of /data); M_CONF=$(mount_of /config)
    [ -n "$M_DATA" ] && [ -n "$M_CONF" ] || die "$C has no folder of its own for /data and /config: they would be lost with the container"
    DATA_AT=$(insp '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}')
    APP="$WD"; while [ "$APP" != / ] && ! [ -e "$APP/.git" ]; do APP=$(dirname "$APP"); done
    [ -e "$APP/.git" ] || die "$WD is no git checkout: update the router the way it was installed"
    OUID=$(stat -c %u "$APP/.git"); OGID=$(stat -c %g "$APP/.git")
    OHOME=$(getent passwd "$OUID" 2>/dev/null | cut -d: -f6 || true); OHOME="${OHOME:-/}"
    g cat-file -e HEAD:foundry_router/__init__.py 2>/dev/null || die "$APP is not the router's own repository"
    BRANCH=$(g symbolic-ref -q --short HEAD || true)
    case "$WD$APP$PROJ$SVC$files$envs$IMG_REF$M_DATA$M_CONF$BRANCH$CUSER" in *$'\n'*) die "a name of this installation has a line break in it" ;; esac
}
FILES_AT=() ; CFILES=()
WHERE="WD PROJ SVC IMG_REF BASE M_DATA M_CONF APP OUID OGID OHOME BRANCH CUSER"
remember() {                                    # for the way back, when there may be no container to ask
    local k
    { for k in $WHERE; do printf '%s=%s\n' "$k" "${!k}"; done; printf 'CFILE=%s\n' "${CFILES[@]}"; } > "$ST/where.new"
    mv -f -- "$ST/where.new" "$ST/where"
}
recall() {
    local k v
    CFILES=()
    while IFS= read -r v; do
        k="${v%%=*}"; v="${v#*=}"
        case " $WHERE CFILE " in *" $k "*) if [ "$k" = CFILE ]; then CFILES+=("$v"); else printf -v "$k" '%s' "$v"; fi ;; esac
    done < "$ST/where"
}
out_of_reach() {                                # what root runs must not be the router's (or anybody's) to write
    local p s src up
    src=$(insp '{{range .Mounts}}{{if eq .Type "bind"}}{{println .Source}}{{end}}{{end}}')
    for p in "${FILES_AT[@]}"; do               # (compose reads more files then, which are not looked at here)
        ! grep -Eqs "^[^#]*(^|[[:space:]{,\"'])(include|extends)[\"']?[[:space:]]*:" -- "$p" \
            || die "$p uses include or extends: the helper cannot tell where all of its files lie. Put that part into docker-compose.override.yml itself"
    done
    for p in "$WD" "$APP" "$APP/.git" "$(g rev-parse --absolute-git-dir)" "$WD/.env" "${FILES_AT[@]}" "${FILES_AT[@]%/*}"; do
        [ -e "$p" ] || continue
        p=$(realpath -- "$p")
        while IFS= read -r s; do
            [ -n "$s" ] && s=$(realpath -m -- "$s") || continue
            case "$p/" in "${s%/}"/*) die "$p lies in $s, which the router itself can write: then a program in it could decide what root starts here. Move the checkout out of that folder first" ;; esac
        done <<< "$src"
        [ -L "$p" ] || [ "$(( 0$(stat -c %a "$p") & 2 ))" = 0 ] || die "$p can be written by everybody on this machine: chmod o-w it first"
        up=$(dirname -- "$p")                   # whoever may rename a folder above it may replace it
        while :; do
            case "$(stat -c %a "$up")" in [1357]???|*[0145]) ;; *) die "$up, a folder above $p, can be written by everybody on this machine: chmod o-w it first" ;; esac
            [ "$up" != / ] || break
            up=$(dirname -- "$up")
        done
    done
}
runs() {                                        # the version that the router says it is, or nothing: to see that
                                                # one answers. What is installed says its image (version_of)
    timeout 20 docker exec "$C" python -c \
        'import json,urllib.request as u; print(json.load(u.urlopen("http://127.0.0.1:11435/health", timeout=8))["version"])' 2>/dev/null \
        | head -c 40 | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' || true
}
version_of() {
    in_box --entrypoint python "$1" -c 'import foundry_router as f; print(f.__version__)' 2>/dev/null \
        | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' || true
}
in_box() {                                      # a container that can do nothing but what its folders allow
    box_gone
    timeout $FRONT -k 30 "${BOX_S:-600}" docker run --rm --init --name "$C-update-work" --network none --read-only --tmpfs /tmp \
        --cap-drop ALL --security-opt no-new-privileges "$@"
}
box_gone() { docker rm -f "$C-update-work" >/dev/null 2>&1 || true; }       # (it outlives a helper that was stopped)
docker_there() {                                # Docker itself may be restarting
    local i
    for i in $(seq 1 120); do docker info >/dev/null 2>&1 && return 0; sleep 5; done
    return 1
}
image_id() { docker image inspect -f '{{.Id}}' "$1" 2>/dev/null || true; }
alive() { [ "$(insp '{{.State.Status}}:{{.RestartCount}}')" = "running:$1" ]; }
NOT_OPEN=""
reachable() {                                   # its network and its ports: after a start that failed, for instance
                                                # because another program had the port, Docker starts it without them
    local want has nets
    NOT_OPEN=""
    case "$(insp '{{.HostConfig.NetworkMode}}')" in host|none|container:*) return 0 ;; esac      # (none of its own)
    nets=$(insp '{{range $n, $x := .NetworkSettings.Networks}}{{println $n}}{{end}}')
    want=$(insp '{{range $p, $b := .HostConfig.PortBindings}}{{if $b}}{{println $p}}{{end}}{{end}}' | sort)
    has=$(insp '{{range $p, $b := .NetworkSettings.Ports}}{{if $b}}{{println $p}}{{end}}{{end}}' | sort)
    [ -z "$nets" ] || [ -n "$(comm -23 <(printf '%s\n' "$want") <(printf '%s\n' "$has"))" ] || return 0
    [ "$(insp '{{.State.Running}}')" != true ] || NOT_OPEN="Docker did not open its port on this machine: another program may be using it"
    return 1
}
no_longer_set() {                               # settings with a value before, which are empty or gone now
    local n now f its=()
    for f in docker-compose.yml "${FILES_AT[@]}"; do case "$f" in /*) [[ "$f" == "$APP"/* ]] || continue ;; esac; its+=(":(literal)${f#"$APP"/}"); done
    now=$(insp '{{range .Config.Env}}{{println .}}{{end}}')
    while IFS= read -r n; do
        [ -n "$n" ] && ! grep -q "^$n=." <<< "$now" || continue
        # gone altogether: not when the image or the compose file of the release had set it
        grep -q "^$n=" <<< "$now" || ! g grep -qwF -e "$n" "$OLD_HEAD" -- "${its[@]}" >/dev/null 2>&1 || continue
        printf '%s ' "$n"
    done < <(comm -23 <(printf '%s\n' "$1" | sort -u) \
                      <(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$OLD_IMG" 2>/dev/null | sort -u) \
             | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=..*/\1/p' | sort -u)
}
shape() { insp '{{range $p, $b := .HostConfig.PortBindings}}{{range $b}}{{println "port" .HostIp .HostPort $p}}{{end}}{{end}}{{range .Mounts}}{{println "mount" .Source .Destination}}{{end}}{{range .HostConfig.ExtraHosts}}{{println "host" .}}{{end}}{{range $n, $x := .NetworkSettings.Networks}}{{println "network" $n}}{{end}}' | sort; }

# ---- what the page is told
js() {                                          # a text as the inside of a JSON string
    printf '%s' "$1" | tr '\t\r' '  ' | tr -d '\000-\010\013-\037\177' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | awk 'NR > 1 {printf "\\n"} {printf "%s", $0}'
}
tell() {                                        # tell STATE STEP [reason] [log]
    install -m 600 /dev/null "$ST/result.new"
    printf '{"state": "%s", "step": "%s", "version": "%s", "from": "%s", "id": "%s", "at": %s, "reason": "%s", "log": "%s", "copy": %s}' \
        "$1" "$2" "$(js "${V:-}")" "$(js "${FROM:-}")" "$(js "${ID:-}")" "$(date +%s)" "$(js "${3:-}")" "$(js "${4:-}")" "$(copy_facts)" > "$ST/result.new"
    mv -f -- "$ST/result.new" "$ST/result"
    push
}
copy_facts() { if [ -s "$ST/copy.json" ]; then cat "$ST/copy.json"; else printf null; fi; }
push() {                                        # hand the page what is known; the router may be down just now
    { printf '{"helper": "%s", "service": %s, "beat": %s, "facts": ' "$HELPER" "$([ -f "$UNIT" ] && echo true || echo false)" "$(date +%s)"
      if [ -s "$ST/facts" ]; then cat "$ST/facts"; else printf null; fi
      printf ', "last": '; if [ -s "$ST/result" ]; then cat "$ST/result"; else printf null; fi
      printf ', "stuck": '; if [ -e "$ST/stuck" ]; then printf '"%s"' "$(js "$(cat "$ST/stuck")")"; else printf null; fi
      printf '}'; } | timeout 30 docker exec -i "$C" python -m foundry_router.update_box put >/dev/null 2>&1 || true
}
facts() {                                       # what the page says before a click
    local why="" changed free
    changed=$(g status --porcelain --untracked-files=no 2>/dev/null | cut -c4- | head -20 || true)
    why=$( ( out_of_reach ) 2>&1 | sed 's/^✗ //' ) || true
    free=$(df -Pk "$ST" | awk 'NR == 2 {print $4}')
    printf '{"container": "%s", "folder": "%s", "branch": "%s", "changed": "%s", "blocked": "%s", "free_kb": %s, "keep_kb": %s, "docker_free_kb": %s, "docker": "%s", "compose": "%s"}' \
        "$(js "$C")" "$(js "$APP")" "$(js "$BRANCH")" "$(js "$changed")" "$(js "$why")" "${free:-0}" "$(du -sk "$ST/keep" 2>/dev/null | cut -f1 | grep -E '^[0-9]+$' || echo 0)" "$(docker_free)" \
        "$(js "$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)")" \
        "$(js "$(docker compose version --short 2>/dev/null || true)")" > "$ST/facts.new"
    mv -f -- "$ST/facts.new" "$ST/facts"
}
docker_free() {
    local d; d=$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || true)
    df -Pk "${d:-/}" 2>/dev/null | awk 'NR == 2 {print $4}' | grep -E '^[0-9]+$' || printf 0
}

# ---- one update, step by step. Each step is written down before it is taken
STEP="" ; V="" ; FROM="" ; ID="" ; WANT="" ; OLD_HEAD="" ; OLD_IMG="" ; NEW_IMG="" ; COPIED=0 ; T=0
note() {                                        # note STEP: on the disk, or the step before stays noted
    STEP="$1"; T=$(date +%s)
    printf 'STEP=%s\nV=%s\nFROM=%s\nID=%s\nWANT=%s\nOLD_HEAD=%s\nOLD_IMG=%s\nNEW_IMG=%s\nCOPIED=%s\nCOPY=%s\nT=%s\n' \
        "$STEP" "$V" "$FROM" "$ID" "$WANT" "$OLD_HEAD" "$OLD_IMG" "$NEW_IMG" "$COPIED" "$COPY" "$T" > "$ST/state.new" \
        && { sync "$ST/state.new" 2>/dev/null || sync; } && mv -f -- "$ST/state.new" "$ST/state" && { sync "$ST" 2>/dev/null || true; }
}
step() {
    note "$1" || return 1
    say "$2"
    tell working "$1"
}
noted() {                                       # read the steps back (never run as code)
    local k v
    while IFS='=' read -r k v; do
        case "$k" in STEP|V|FROM|ID|WANT|OLD_HEAD|OLD_IMG|NEW_IMG|COPIED|COPY|T) printf -v "$k" '%s' "$v" ;; esac
    done < "$ST/state"
}
tool() {                                        # tool IMAGE ARGS: a look at the data and settings from inside a container
    local img="$1" as=(); shift
    [ -z "$CUSER" ] || as=(--user "$CUSER")
    BOX_S=7200 in_box ${as[@]+"${as[@]}"} \
        --mount "$M_DATA,target=/data" --mount "$M_CONF,target=/config" --mount "type=bind,source=$ST/keep,target=/keep" \
        "$img" python -m foundry_router.update_copy "$@"
}
error_in() { local e; e=$(error_text "$1"); printf '%s' "${e:-it ended without an answer}"; }
error_text() { sed -n 's/.*"error": "\(.*\)", "code".*/\1/p' <<< "$1" | tail -n 1 | sed -e 's/\\"/"/g' -e 's/\\\\/\\/g'; }

update() {
    local sd got out changed f shape_was env_was lost have
    find_router; out_of_reach
    OLD_IMG="$IMG_ID"; OLD_HEAD=$(g rev-parse HEAD)
    FROM=$(version_of "$IMG_ID")                 # (of the image: what a program in the router says does not count)
    remember
    step check "checking v$V"
    newer "$V" "$FROM" || die "v$V is not newer than what runs here (v${FROM:-?}): nothing was changed"
    have=$(g show "$OLD_HEAD:foundry_router/__init__.py" | sed -n 's/^__version__ = "\([0-9.]*\)".*/\1/p')
    [ "$have" = "$V" ] || newer "$V" "$have" || die "v$V is not newer than the checkout in $APP (v${have:-?}): nothing was changed"
    # the signed list of the release, and the one commit it names
    sd=$(mktemp -d)
    curl -fsSL -m 20 --max-filesize 1048576 -o "$sd/SHA256SUMS" \
        "https://github.com/Vipast82/foundry-router/releases/download/v$V/SHA256SUMS" 2>/dev/null || rm -f "$sd/SHA256SUMS"
    [ -f "$sd/SHA256SUMS" ] || { rm -rf "$sd"; die "the signed list of v$V could not be read: nothing was changed. A release's files appear a while after its tag"; }
    ( sums_sig_check "$V" "$sd/SHA256SUMS" ) || { rm -rf "$sd"
        printf ' (That is for an installer: this helper takes no release that is not signed.)' >> "$ST/why"; exit 1; }
    WANT=$(awk '$1 == "@commit" && $2 ~ /^[0-9a-f]+$/ && (length($2) == 40 || length($2) == 64) {print $2; exit}' "$sd/SHA256SUMS")
    rm -rf "$sd"
    [ -n "$WANT" ] || die "the signed list of v$V names no commit: nothing was changed"
    [ -d "$ST/git" ] || clean_env "$ST" GIT_CONFIG_NOSYSTEM=1 git init -q --bare "$ST/git"
    rg fetch -q -f --no-tags --depth 1 "$REPO" "+refs/tags/v$V:refs/tags/v$V" || die "v$V could not be downloaded: nothing was changed"
    have=$(rg rev-parse -q --verify "refs/tags/v$V^{commit}" || true)
    [ "$have" = "$WANT" ] || die "v$V is commit ${have:-?} and not $WANT, which its signed list names: nothing was changed"
    rg show "$WANT:foundry_router/__init__.py" | grep -qF "__version__ = \"$V\"" || die "the commit of v$V says it is another version: nothing was changed"
    # the checkout: can it go there, and does everything he changed stay?
    if [ -z "$BRANCH" ] && [ "$(g rev-parse --is-shallow-repository)" = true ]; then
        g fetch -q -f --no-tags --depth 1 "$REPO" "+refs/tags/v$V:refs/tags/v$V" || die "the checkout could not get v$V: nothing was changed"
    else
        [ "$(g rev-parse --is-shallow-repository)" != true ] || g fetch -q --no-tags --unshallow "$REPO" HEAD || die "the checkout could not get its history: nothing was changed"
        g fetch -q -f --no-tags "$REPO" "+refs/tags/v$V:refs/tags/v$V" || die "the checkout could not get v$V: nothing was changed"
    fi
    [ "$(g rev-parse "refs/tags/v$V^{commit}")" = "$WANT" ] || die "the checkout got another commit for v$V: nothing was changed"
    if ! g merge-base --is-ancestor "$OLD_HEAD" "$WANT" 2>/dev/null \
            && { [ -n "$BRANCH" ] || [ -z "$(g tag --points-at "$OLD_HEAD" 'v*')" ]; }; then
        die "the checkout in $APP has commits of its own, which v$V does not have: nothing was changed. Update it by hand"
    fi
    changed=$(g status --porcelain --untracked-files=no | cut -c4-) || die "git cannot read the checkout in $APP: nothing was changed"
    while IFS= read -r f; do
        case "$f" in
            Dockerfile|.dockerignore|requirements.txt|config.example.yaml|foundry_*|kits/*|\"foundry_*|\"kits/*)
                die "$f was changed in $APP, and it is part of the router itself: the update would leave that change out. Nothing was changed" ;;
        esac
    done <<< "$changed"
    g update-index -q --refresh >/dev/null 2>&1 || true
    if ! out=$(g read-tree -m -u --dry-run "$OLD_HEAD" "$WANT" 2>&1); then
        die "v$V changes files that were changed in $APP too, so nothing was changed. Put your changes into docker-compose.override.yml, or undo them. Git says: $(head -c 600 <<< "$out")"
    fi
    [ "$(docker_free)" -gt "$SPARE_KB" ] || die "Docker's disk has too little room to build the new version (4 GB must be free): nothing was changed"

    step build "building v$V beside the running router (a few minutes)"
    NEW_IMG="$BASE:u-$V"
    if ! rg archive --format=tar "$WANT" | timeout $FRONT -k 30 5400 docker build -t "$NEW_IMG" - > "$ST/build.log" 2>&1; then
        die "v$V could not be built: nothing was changed, and the router runs on"
    fi
    step try "trying v$V without data and without network"
    out=$(in_box "$NEW_IMG" python -m foundry_router.update_copy check 2>"$ST/build.log") || true
    grep -qF "{\"ok\": true, \"version\": \"$V\"}" <<< "$out" || { printf '%s\n' "$out" >> "$ST/build.log"
        die "v$V was built but does not load: nothing was changed, and the router runs on. $(error_in "$out")"; }
    install -d -m 700 "$ST/keep"
    got=$(in_box ${CUSER:+--user "$CUSER"} --entrypoint id "$NEW_IMG" -u); [[ "$got" =~ ^[0-9]{1,9}$ ]] || die "the new image names no user: nothing was changed"
    chown "$got" "$ST/keep"
    if [ "$COPY" = 1 ]; then
        out=$(tool "$NEW_IMG" plan 2>"$ST/build.log") || die "$(error_in "$out"): nothing was changed. Logs -> Storage on the router's page can shrink the database"
    fi

    step move "moving the checkout in $APP to v$V"
    if [ -n "$BRANCH" ]; then g merge -q --ff-only "$WANT" >/dev/null 2>"$ST/build.log"; else g checkout -q "v$V" 2>"$ST/build.log"; fi \
        || die "the checkout could not be moved to v$V"
    dc config -q >/dev/null 2>"$ST/build.log" || die "docker compose does not accept v$V's compose file together with your settings"
    shape_was=$(shape); env_was=$(insp '{{range .Config.Env}}{{println .}}{{end}}')

    step stop "stopping the router and copying its databases and settings"
    docker tag "$OLD_IMG" "$BASE:previous" || die "the image that runs now could not be kept"
    dc stop -t 60 "$SVC" >/dev/null 2>&1 || die "the router could not be stopped"
    [ "$(insp '{{.State.Running}}')" = false ] || die "the router did not stop"
    rm -f -- "$ST/copy.json"
    if [ "$COPY" = 1 ]; then
        out=$(tool "$NEW_IMG" save "$FROM" 2>"$ST/build.log") || die "the databases could not be copied: $(error_in "$out")"
        printf '%s' "$(tail -n 1 <<< "$out")" > "$ST/copy.json"
        COPIED=1
    else                                        # the stops and limits of Claude and ChatGPT go along all the same
        out=$(tool "$NEW_IMG" limits "$FROM" 2>"$ST/build.log") || die "the usage limits could not be noted: $(error_in "$out")"
    fi

    step switch "making the container of v$V"
    docker tag "$NEW_IMG" "$IMG_REF" || die "the new image could not be named $IMG_REF"
    dc up --no-start --no-deps --no-build "$SVC" >"$ST/build.log" 2>&1 || die "docker compose could not make the container of v$V"
    lost=$(comm -23 <(printf '%s\n' "$shape_was") <(shape) | tr -s ' \n' ' ')
    [ -z "$lost" ] || die "the new container would lack ports, folders, networks or hosts of the old one (${lost% }). Put what was added by hand into $WD/docker-compose.override.yml"
    lost=$(no_longer_set "$env_was"); env_was=""
    [ -z "$lost" ] || die "the new container would start without ${lost}which the running one has: they were set in the shell that started it. Put them into $WD/.env"
    box_gone
    step wait "starting v$V and waiting until it answers"       # (from here on it may have changed the databases)
    docker start "$C" >/dev/null 2>"$ST/build.log" || die "the container of v$V does not start"
    came_back "$V" || die "v$V did not start${NOT_OPEN:+ ($NOT_OPEN)}"
}
came_back() {                                   # came_back VERSION: does it answer, and is it still there a minute later?
    local i j crashes end=$((SECONDS + WAIT_S))
    crashes=$(insp '{{.RestartCount}}')
    for i in $(seq 1 "$WAIT_TRIES"); do                  # (a new version may convert its databases first)
        if [ "$(runs)" = "$1" ]; then
            sleep "$SETTLE_S"
            for j in 1 2 3 4 5; do              # (one slow answer is no reason to go back)
                alive "$crashes" || return 1
                [ "$(runs)" != "$1" ] || { reachable; return; }
                sleep 5
            done
            return 1
        fi
        [ $(( i % 15 )) != 0 ] || { alive "$crashes" && reachable; } || return 1
        [ "$SECONDS" -lt "$end" ] || return 1
        sleep 2
    done
    return 1
}
checkout_back() {
    [ "$(g rev-parse HEAD)" = "$OLD_HEAD" ] && return 0
    if [ -n "$BRANCH" ]; then g reset -q --keep "$OLD_HEAD"; else g checkout -q "$OLD_HEAD"; fi
}
old_up() { dc up -d --no-deps --no-build "$@" "$SVC" >>"$ST/failed.log" 2>&1 && reachable; }
old_runs() {                                    # the version before, as it was
    box_gone
    docker tag "$OLD_IMG" "$IMG_REF" && checkout_back \
        && { old_up || old_up --force-recreate; } && came_back "$FROM"
}
finish() {
    local t keep_a="$BASE:u-$V" keep_b
    rm -f -- "$ST/state"
    tell done "" ""
    # images that this helper built, but for the one that runs and the one before
    keep_b=$(image_id "$BASE:previous")
    while IFS= read -r t; do
        [ -n "$t" ] && [ "$t" != "$keep_a" ] || continue
        [ "$(image_id "$t")" = "$keep_b" ] || docker image rm "$t" >/dev/null 2>&1 || true
    done < <(docker image ls --format '{{.Repository}}:{{.Tag}}' "$BASE" 2>/dev/null | grep -F "$BASE:u-" || true)
    # the helper that came with this release, for the next update
    if [ -f "$LIB" ] && rg show "$WANT:install/router-update.sh" > "$LIB.new" 2>/dev/null && bash -n "$LIB.new"; then
        chmod 755 "$LIB.new"; mv -f -- "$LIB.new" "$LIB"
    else rm -f -- "$LIB.new"; fi
    ok "the router runs v$V"
}
started_anyway() {                              # made, but not started? Docker may do that after a restart of the machine
    if [ "$STEP" = switch ] && [ "$(insp '{{.Image}}')" = "$(image_id "$NEW_IMG")" ]; then
        case "$(insp '{{.State.StartedAt}}')" in ''|0001-*) ;; *) STEP=wait ;; esac
    fi
}
aside() {                                       # nobody knows which databases are the right ones: both stay
    local to
    ASIDE=""
    if [ "$COPIED" = 1 ] && [ -d "$ST/keep" ]; then
        to="$ST/keep-$(date +%Y%m%d-%H%M%S)"; mv -- "$ST/keep" "$to"
        ASIDE="The copy from before the update to v$V is in $to. Delete it when nothing is missing in the router"
    fi
}
after() {                                       # after REASON: an update that did not end well, now or before a restart
    local why="$1" log=""
    noted; recall
    docker_there || { stuck "$why, and Docker does not answer on this machine"; return 1; }
    box_gone
    started_anyway
    [ ! -s "$ST/build.log" ] || log=$(tail -n 25 "$ST/build.log" | cut -c1-400)
    case "$STEP" in
        check|build|try) docker image rm "$BASE:u-$V" >/dev/null 2>&1 || true
            rm -f -- "$ST/state"; tell failed "$STEP" "$why" "$log" ;;
        move|stop|switch)
            # (a stop that was cut off goes on in Docker: only a stopped one can be started)
            [ "$STEP" = move ] || docker stop -t 60 "$C" >/dev/null 2>&1 || true
            : > "$ST/failed.log"
            old_runs || { stuck "$why. The router of before could not be started again"; return 1; }
            rm -f -- "$ST/state"; warn "the router runs v$FROM as before"
            tell failed "$STEP" "$why. The router runs v$FROM as before" "$log" ;;
        *)  go_back "$why" ;;
    esac
}
go_back() {
    local why="$1" log out users=""
    if [ "$STEP" = wait ]; then
        docker logs --tail 200 "$C" > "$ST/failed.log" 2>&1 || true
        step back "$why: going back to v$FROM" || true
    fi
    log=$(tail -n 25 "$ST/failed.log" 2>/dev/null | cut -c1-400 || true)
    docker stop -t 60 "$C" >/dev/null 2>&1 || true
    [ "$(insp '{{.State.Running}}')" != true ] || { stuck "$why, and it cannot be stopped"; return 1; }
    if [ "$STEP" != again ]; then               # (else they are back, and the old version has worked with them)
        if [ "$COPIED" = 1 ] && ! out=$(tool "$NEW_IMG" restore "$FROM" 2>>"$ST/failed.log"); then
            stuck "$why, and the databases of before could not be put back: $(error_in "$out"). They are in $ST/keep"; return 1
        fi
        # who was an admin in that copy and is none now is an ordinary user in it
        names() { sed -n 's/.*"'"$1"'": \[\([^]]*\)\].*/\1/p' <<< "${out:-}" | tail -n 1 | tr -d '"'; }
        users=$(names users); admins=$(names admins); shut=$(names shut)
        note again || true
    fi
    old_runs || { stuck "$why, and v$FROM did not start again either${NOT_OPEN:+ ($NOT_OPEN)}$([ "$COPIED" = 0 ] || echo ". Its databases are in $ST/keep")"; return 1; }
    rm -f -- "$ST/state"
    if [ "$COPIED" = 1 ]; then why="$why. The router runs v$FROM again, with its databases and settings as they were${users:+. No admin any more, as before: $users}${admins:+. Admin again, for nobody else could sign in: $admins}${shut:+. Switched off, as before: $shut}"
    else why="$why. The router runs v$FROM again. No copy was made, so its databases are as v$V left them"; fi
    warn "$why"
    tell back wait "$why" "$log"
}
stuck() {
    printf '%s' "$1. A person has to look (docs/ROUTER_UPDATE.md), then: router-update.sh back, or clear" > "$ST/stuck"; warn "$(cat "$ST/stuck")"
    [ ! -s "$ST/failed.log" ] || { say "the end of $ST/failed.log:"; tail -n 4 "$ST/failed.log" | cut -c1-500; }
    tell stuck "$STEP" "$(cat "$ST/stuck")"
}
DONE=0
one_update() {                                  # one_update VERSION COPY ID: DONE=1 when it runs
    # (never call this as a condition: bash would then go on after a command that failed)
    local rc
    DONE=0
    [ ! -e "$ST/stuck" ] || { warn "$(cat "$ST/stuck")"; tell stuck "" "$(cat "$ST/stuck")"; return 0; }
    V="$1"; COPY="$2"; ID="$3"                   # (an update that was broken off before had its own)
    STEP=""; FROM=""; WANT=""; OLD_HEAD=""; OLD_IMG=""; NEW_IMG=""; COPIED=0
    rm -f -- "$ST/why" "$ST/build.log"
    # stopped by hand (Ctrl-C, a lost connection): the update ends there, and what it did is undone
    [ "$CMD" = serve ] || trap : HUP INT TERM PIPE
    set +e; ( set -e; FRONT=--foreground; update ); rc=$?; set -e
    [ "$CMD" = serve ] || trap '' HUP INT TERM PIPE           # (and a reader of the output that went away)
    [ -f "$ST/state" ] || { tell failed check "$(cat "$ST/why" 2>/dev/null || true)"; return 0; }
    noted; recall
    if [ "$rc" = 0 ]; then finish; DONE=1; return 0; fi
    after "$(cat "$ST/why" 2>/dev/null || echo "it was broken off (exit $rc)")" || true
}
unfinished() {                                  # this machine or the helper went away in the middle of an update
    [ -f "$ST/state" ] && [ ! -e "$ST/stuck" ] || return 0
    noted; recall
    docker_there || return 0
    if changed_by_hand; then
        aside
        rm -f -- "$ST/state"
        tell failed "$STEP" "the update to v$V was broken off, and the router was changed by hand since: nothing was put back.${ASIDE:+ $ASIDE}"
        warn "an update to v$V was broken off, and the router was changed by hand since: nothing was put back.${ASIDE:+ $ASIDE}"
        return 0
    fi
    started_anyway
    if [ "$STEP" = wait ]; then
        if came_back "$V"; then finish; return 0; fi
    fi
    case "$STEP" in wait|back)            # the databases may have been in use for long since then
        if [ $(( $(date +%s) - T )) -gt "$FRESH_S" ]; then
            stuck "the update to v$V was broken off more than $((FRESH_S / 3600)) hours ago, and v$V does not answer. The databases were not touched now"; return 0
        fi ;;
    esac
    after "the update to v$V was broken off (step: $STEP)" || true
}
changed_by_hand() {                             # another image or another commit than this update's own two
    local i h
    i=$(insp '{{.Image}}' || true); h=$(g rev-parse HEAD 2>/dev/null || true)
    { [ -n "$i" ] && [ "$i" != "$OLD_IMG" ] && [ "$i" != "$(image_id "$NEW_IMG")" ]; } \
        || { [ -n "$h" ] && [ -n "$WANT" ] && [ "$h" != "$OLD_HEAD" ] && [ "$h" != "$WANT" ]; }
}
locked() {                                      # one at a time; the service waits for its turn
    exec 9>"$ST/lock"; flock ${1:+-n} 9 || { echo "✗ another update is at work here" >&2; exit 1; }
}
unlocked() { exec 9>&-; }
prepare() { install -d -m 700 "$ST"; }
helper_file() { stat -c '%i %Y' "$LIB" 2>/dev/null || true; }

# ---- commands
[ "$CMD" = help ] || [ "$CMD" = -h ] || [ "$CMD" = --help ] || [ "$(id -u)" = 0 ] || die "run this as root (bash router-update.sh $CMD)"
for x in docker git curl awk sed setpriv flock timeout ssh-keygen; do
    [ "$CMD" = help ] || type -P "$x" >/dev/null || die "$x is missing on this machine"
done
newest() {
    clean_env "$ST" GIT_CONFIG_NOSYSTEM=1 git ls-remote --tags --refs "$REPO" 'v*' 2>/dev/null | sed 's#.*refs/tags/v##' \
        | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -1 || true
}
case "$CMD" in
    setup)
        find_router; out_of_reach; prepare; locked now
        docker compose version >/dev/null 2>&1 || die "docker compose (v2) is missing"
        docker exec "$C" python -c 'import foundry_router.update_box' 2>/dev/null \
            || die "the router that runs here is older than v0.181.404: update it by hand once, then run this again"
        printf 'C=%s\n' "$C" > "$ST/conf"
        if ! command -v systemctl >/dev/null 2>&1 || ! [ -d "$ROOT/run/systemd/system" ]; then
            warn "this machine has no systemd, so the router's page cannot start an update. Do it here:"
            say "bash $APP/install/router-update.sh now"; exit 0
        fi
        install -d -m 755 "$(dirname "$LIB")"
        install -m 755 "$0" "$LIB.new" && mv -f -- "$LIB.new" "$LIB"
        cat > "$UNIT" <<EOU
[Unit]
Description=Foundry router: updates from its own page
After=docker.service network-online.target
Wants=network-online.target

[Service]
ExecStart=/bin/bash $LIB serve
Restart=always
RestartSec=15
UMask=0077

[Install]
WantedBy=multi-user.target
EOU
        unlocked
        systemctl daemon-reload; systemctl enable -q foundry-router-update.service; systemctl restart foundry-router-update.service
        ok "ready: the router in $APP can be updated from its page (Overview -> Update)" ;;
    serve)
        prepare; mine=$(helper_file)
        until docker info >/dev/null 2>&1; do sleep 10; done
        locked; unfinished; unlocked
        n=0
        while :; do
            if [ $((n % 120)) = 0 ]; then ( find_router; facts ) >/dev/null 2>&1 || true; fi
            [ $((n % 24)) != 0 ] || push
            n=$((n + 1))
            sleep "${POLL_S:-5}"
            # an update by hand put the helper of its release there: this one makes way for it
            [ ! -f "$LIB" ] || [ "$(helper_file)" = "$mine" ] || exec /bin/bash "$LIB" serve
            # one that was started by hand and cut off (`now` holds the lock as long as it is there)
            if [ -f "$ST/state" ] && [ ! -e "$ST/stuck" ]; then locked; unfinished; unlocked; fi
            DATA_AT=$(insp '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' || true)
            [ -n "$DATA_AT" ] && [ -n "$(find -P "$DATA_AT/update" -maxdepth 1 -name request -type f 2>/dev/null)" ] || continue
            line=$(timeout 30 docker exec "$C" python -m foundry_router.update_box take 2>/dev/null | head -c 200 || true)
            [[ "$line" =~ ^update\ ([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})\ ([0-9a-f]{32})$ ]] || continue
            asked="${BASH_REMATCH[1]}"; id="${BASH_REMATCH[2]}"
            locked; unfinished; one_update "$asked" 1 "$id"
            [ "${ONCE:-0}" = 0 ] || exit 0
            exec /bin/bash "$LIB" serve         # with the helper of the release that runs now
        done ;;
    now)
        copy="$COPY"
        find_router; prepare; locked now
        trap '' HUP INT TERM PIPE; unfinished; trap - HUP INT TERM PIPE
        find_router; out_of_reach
        [ ! -e "$ST/stuck" ] || die "$(cat "$ST/stuck")"
        [ -n "$ASKED" ] || ASKED=$(newest)
        [ -n "$ASKED" ] || die "the list of releases could not be read: is there internet access?"
        have=$(version_of "$IMG_ID")
        newer "$ASKED" "$have" || { ok "the router runs v$have, and there is nothing newer"; exit 0; }
        echo "The router in $APP: v$have -> v$ASKED. It is stopped for some minutes near the end; its secret store is locked afterwards."
        [ "$copy" = 1 ] || warn "without a copy: if v$ASKED does not start, v$have comes back with the databases as v$ASKED left them"
        if [ "$YES" != 1 ]; then read -r -p "Go on [y/N]? " a < /dev/tty || a=n; case "$a" in y|Y|yes) ;; *) exit 0 ;; esac; fi
        one_update "$ASKED" "$copy" ""
        [ "$DONE" = 1 ] || exit 1 ;;
    status)
        find_router; prepare; facts
        have=$(runs); echo "Router: $C in $APP, ${BRANCH:+branch $BRANCH, }${have:+v}${have:-it does not answer}"
        [ ! -s "$ST/result" ] || { echo "Last update:"; cat "$ST/result"; echo; }
        [ ! -e "$ST/stuck" ] || cat "$ST/stuck"
        ( out_of_reach ) || true ;;
    back)
        prepare; locked now
        [ -e "$ST/stuck" ] && [ -f "$ST/state" ] || die "no update is waiting for a person here"
        noted; recall
        ! changed_by_hand || die "the router was changed by hand since: put it in order yourself, then use clear (docs/ROUTER_UPDATE.md)"
        rm -f -- "$ST/stuck"
        trap '' HUP INT TERM PIPE
        after "the update to v$V did not end well" || true
        [ ! -e "$ST/stuck" ] || exit 1 ;;
    clear)
        prepare; locked now; find_router
        [ -n "$(runs)" ] || die "the router does not answer: first bring it back (docs/ROUTER_UPDATE.md)"
        [ ! -f "$ST/state" ] || noted
        aside
        [ -z "$ASIDE" ] || warn "$ASIDE"
        rm -f -- "$ST/stuck" "$ST/state"; ok "updates are possible again" ;;
    remove)
        [ ! -d "$ST" ] || locked now
        systemctl disable --now foundry-router-update.service 2>/dev/null || true
        rm -f -- "$UNIT" "$LIB"; systemctl daemon-reload 2>/dev/null || true
        [ ! -d "$ST" ] || push
        ok "the service is gone. The copy of the last update stays in $ST/keep" ;;
    help|-h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//' ;;
    *) echo "unknown command: $CMD (see: router-update.sh help)" >&2; exit 2 ;;
esac
